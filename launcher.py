#!/usr/bin/env python3
"""Accept explicit workbench requests from the enrolled Android phone over USB."""

import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import diagnostics
import station
from usb_bridge import DEVICE_PORT

REQUEST_FILE = re.compile(r"desk-([a-f0-9]{32})\.json")
SESSION_ID = re.compile(r"[a-f0-9]{32}")
MAX_REQUEST_BYTES = 256
MAX_REQUESTS_PER_POLL = 8
REQUEST_MAX_AGE_MS = 12_000
UPTIME_TOLERANCE_MS = 100
POLL_SECONDS = 1.5
HEARTBEAT_SECONDS = 3
STARTUP_SECONDS = 25
STOP_SECONDS = 18
# After our desk exits (even by SIGKILL), its lifetime guards need up to their
# grace period plus polling slack to stop the workers they own.
CLEANUP_SECONDS = 15
RUN_INTENT = b"android-workbench-running-v1\n"


def parse_request(raw, session, uptime_ms):
    if len(raw) > MAX_REQUEST_BYTES:
        return None

    def unique_fields(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate request fields")
        return result

    try:
        payload = json.loads(raw, object_pairs_hook=unique_fields)
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"action", "session", "sent_ms"}:
        return None

    action = payload["action"]
    sent = payload["sent_ms"]
    token = payload["session"]
    if (action not in ("start", "stop") or not isinstance(token, str)
            or SESSION_ID.fullmatch(token) is None or token != session
            or type(sent) is not int or sent < 0):
        return None

    age = uptime_ms - sent
    if not -UPTIME_TOLERANCE_MS <= age <= REQUEST_MAX_AGE_MS:
        return None
    return action


def lock_held(path):
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


class Launcher:
    def __init__(self, backend):
        self.backend = backend
        self.transport = None
        self.session = None
        self.ack = ""
        self.accepted = {}
        self.last_update = None
        self.last_heartbeat = 0.0
        self.link_error = None
        self.child = None
        self.start_deadline = None
        self.stop_deadline = None
        self.error = ""
        self.force_sent = False
        self.exit_requested = False
        self.cleanup_deadline = None
        self.run_intent = backend.STATE / "desk-run-intent"
        self.resume_pending = self.has_run_intent()
        self.resume_deadline = None

    def has_run_intent(self):
        try:
            fd = os.open(self.run_intent, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                        and info.st_nlink == 1
                        and stat.S_IMODE(info.st_mode) == 0o600
                        and info.st_size == len(RUN_INTENT) and stream.read() == RUN_INTENT)
        except OSError:
            return False

    def remember_running(self, running):
        try:
            if not running:
                self.run_intent.unlink(missing_ok=True)
                return True
            with tempfile.NamedTemporaryFile(dir=self.run_intent.parent,
                                             prefix=".desk-intent-", delete=False) as stream:
                temporary = self.run_intent.parent / os.path.basename(stream.name)
                try:
                    stream.write(RUN_INTENT)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temporary, self.run_intent)
                finally:
                    temporary.unlink(missing_ok=True)
            return True
        except OSError:
            self.error = "Mac 无法保存工作台恢复状态，请在 Mac 检查。"
            return False

    def verify_link(self):
        transport = self.backend.verify_usb()
        if not transport:
            raise self.backend.StationError("手机的 USB 连接没有可核对的传输编号。")
        script = ("printf 'service='; getprop service.adb.tcp.port; "
                  "printf 'persist='; getprop persist.adb.tcp.port; "
                  "cat /proc/net/tcp /proc/net/tcp6")
        network = self.backend.checked_exec("/system/bin/sh", "-c", script).splitlines()
        ports = (b"", b"0", b"-1")
        if (len(network) < 3
                or network[0] not in tuple(b"service=" + value for value in ports)
                or network[1] not in tuple(b"persist=" + value for value in ports)):
            raise self.backend.StationError("手机的网络 ADB 未确认关闭。")
        for line in network[2:]:
            fields = line.split()
            if len(fields) >= 4 and fields[3] == b"0A" and fields[1].upper().endswith(b":15B3"):
                raise self.backend.StationError("手机的网络 ADB 端口仍在监听。")
        return transport

    def new_link(self, transport, now):
        self.transport = transport
        self.session = uuid.uuid4().hex if transport is not None else None
        self.ack = ""
        self.accepted.clear()
        self.last_update = None
        if self.child is not None and self.stop_deadline is None and transport is not None:
            self.start_deadline = now + STARTUP_SECONDS

    def request_files(self):
        output = self.backend.checked_exec("toybox", "ls", "-1t", self.backend.FILES)
        names = [name for name in output.decode("utf-8", "replace").splitlines()
                 if REQUEST_FILE.fullmatch(name)]
        return reversed(names[:MAX_REQUESTS_PER_POLL])

    def read_uptime(self):
        raw = self.backend.checked_exec("cat", "/proc/uptime")
        try:
            uptime = int(float(raw.split()[0]) * 1000)
        except (IndexError, OverflowError, ValueError) as exc:
            raise self.backend.StationError("无法核对手机的开机时间。") from exc
        if uptime < 0:
            raise self.backend.StationError("无法核对手机的开机时间。")
        return uptime

    def check_session(self):
        if self.verify_link() != self.transport:
            raise self.backend.StationError("手机的 USB 传输已变化。")

    def consume_requests(self, now):
        names = list(self.request_files())
        if not names:
            return
        uptime = self.read_uptime()
        self.accepted = {request_id: seen for request_id, seen in self.accepted.items()
                         if uptime - seen <= REQUEST_MAX_AGE_MS + UPTIME_TOLERANCE_MS}
        for name in names:
            if self.exit_requested:
                return
            request_id = REQUEST_FILE.fullmatch(name)[1]
            path = f"{self.backend.FILES}/{name}"
            raw = self.backend.checked_exec(
                "/system/bin/sh", "-c",
                f'exec /system/bin/dd if="$1" bs={MAX_REQUEST_BYTES + 1} count=1 2>/dev/null',
                "wb-desk", path,
            )
            action = parse_request(raw, self.session, uptime)
            if self.backend.usb_transport() != self.transport:
                raise self.backend.StationError("手机的 USB 传输已变化。")
            self.backend.checked_exec("rm", "-f", path)
            if action is None or request_id in self.accepted:
                continue
            self.check_session()
            dispatch_uptime = self.read_uptime()
            if parse_request(raw, self.session, dispatch_uptime) is None:
                continue
            if self.exit_requested:
                return
            self.accepted[request_id] = dispatch_uptime
            self.ack = request_id
            self.resume_pending = False
            if action == "start":
                self.start(now, remember=True)
            else:
                self.remember_running(False)
                self.stop(now)

    def start(self, now, *, remember=False):
        if (self.exit_requested or self.child is not None or self.cleanup_deadline is not None
                or lock_held(self.backend.STATE / "desk.lock")):
            return
        self.error = ""
        if remember and not self.remember_running(True):
            return
        try:
            self.child = subprocess.Popen(
                [sys.executable, str(self.backend.ROOT / "station.py"), "desk"],
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            if remember:
                self.remember_running(False)
            self.error = "Mac 工作台未能启动，请再试一次。"
            return
        self.start_deadline = now + STARTUP_SECONDS
        self.cleanup_deadline = None

    def resume(self, now):
        self.check_session()
        if lock_held(self.backend.STATE / "desk.lock"):
            self.resume_pending = False
        elif (lock_held(self.backend.STATE / "voice.lock")
              or lock_held(self.backend.STATE / "bridge.lock")):
            if self.resume_deadline is None:
                self.resume_deadline = now + CLEANUP_SECONDS
            if now < self.resume_deadline:
                return
            self.resume_pending = False
            self.error = "检测到已有工作进程，Mac 未自动恢复工作台。"
        else:
            self.resume_pending = False
            self.start(now)
        diagnostics.record(self.backend.STATE, "launcher", "resume",
                           "started" if self.child is not None else "skipped")

    def stop(self, now):
        if self.child is None or self.stop_deadline is not None:
            return
        self.stop_deadline = now + STOP_SECONDS
        self.force_sent = False
        self.signal_child(signal.SIGTERM)

    def signal_child(self, signum):
        try:
            os.killpg(self.child.pid, signum)
        except ProcessLookupError:
            pass

    def poll_child(self, now):
        if self.child is None:
            return
        status = self.child.poll()
        if status is not None:
            unconfirmed = self.force_sent or status not in (0, 130, 143, -signal.SIGTERM)
            if self.stop_deadline is None:
                self.error = "Mac 工作台已退出，可以重新启动。"
                self.cleanup_deadline = now + CLEANUP_SECONDS
            elif unconfirmed:
                self.error = "Mac 工作台停止未确认，请在 Mac 检查工作进程。"
                self.cleanup_deadline = now + CLEANUP_SECONDS
            self.child = None
            self.start_deadline = None
            self.stop_deadline = None
        elif self.stop_deadline is not None and now >= self.stop_deadline and not self.force_sent:
            self.error = "Mac 工作台退出超时。"
            self.force_sent = True
            self.signal_child(signal.SIGKILL)

    def state(self, now):
        if self.child is not None:
            if self.stop_deadline is not None:
                return "stopping", "正在停止 Mac 工作台。"
            voice = lock_held(self.backend.STATE / "voice.lock")
            bridge = (lock_held(self.backend.STATE / "bridge.lock")
                      and DEVICE_PORT.encode() in self.backend.adb("reverse", "--list").split())
            if voice and bridge:
                self.start_deadline = None
                return "running", "Mac 工作台已运行。"
            if self.start_deadline is None:
                self.start_deadline = now + STARTUP_SECONDS
            if now >= self.start_deadline:
                self.error = "Mac 工作台未能启动完整服务，请再试一次。"
                self.stop(now)
                return "stopping", "Mac 工作台启动超时，正在停止。"
            return "starting", "正在启动 Mac 工作台。"

        if lock_held(self.backend.STATE / "desk.lock"):
            return "manual", "Mac 已有手动工作台，请在 Mac 停止。"
        if self.resume_pending and self.resume_deadline is not None:
            return "starting", "正在等待现有 Mac 工作进程退出。"
        if self.cleanup_deadline is not None:
            # Only right after our own desk exited: its guarded workers may still hold locks.
            if (lock_held(self.backend.STATE / "voice.lock")
                    or lock_held(self.backend.STATE / "bridge.lock")):
                if now < self.cleanup_deadline:
                    return "stopping", "正在等待 Mac 工作进程退出。"
                self.error = "Mac 工作进程状态仍未确认，请在 Mac 检查。"
            self.cleanup_deadline = None
        if self.error:
            return "error", self.error
        return "ready", "USB 已连接，可启动 Mac 工作台。"

    def publish(self, now):
        state, message = self.state(now)
        status = (state, self.ack, message)
        if status == self.last_update and now - self.last_heartbeat < HEARTBEAT_SECONDS:
            return
        self.check_session()
        self.backend.publish_desk_status(self.session, state, self.ack, message)
        self.last_update = status
        self.last_heartbeat = now

    def tick(self):
        now = time.monotonic()
        self.poll_child(now)
        try:
            transport = self.backend.usb_transport()
            if not transport:
                raise self.backend.StationError("手机的 USB 连接没有可核对的传输编号。")
            if transport != self.transport:
                self.new_link(self.verify_link(), now)
            if not self.exit_requested:
                self.consume_requests(now)
            if not self.exit_requested and self.resume_pending:
                self.resume(now)
            if not self.exit_requested:
                self.publish(now)
            self.link_error = None
        except self.backend.StationError as exc:
            issue = str(exc)
            if issue != self.link_error:
                print(f"Android USB 状态：{issue}", file=sys.stderr, flush=True)
                self.link_error = issue
            if self.transport is not None:
                self.new_link(None, now)

    def shutdown(self):
        if self.child is None:
            return
        self.stop(time.monotonic())
        try:
            self.child.wait(timeout=max(0, self.stop_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.signal_child(signal.SIGKILL)
            try:
                self.child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                print("Mac 工作台进程未能在预期时间内退出。", file=sys.stderr, flush=True)


def run(backend):
    backend.STATE.mkdir(mode=0o700, exist_ok=True)
    with (backend.STATE / "launcher.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Mac 工作台启动服务已在运行。", file=sys.stderr, flush=True)
            return 1
        runner = Launcher(backend)

        def request_exit(_signum, _frame):
            runner.exit_requested = True

        signals = (signal.SIGINT, signal.SIGTERM)
        previous = {signum: signal.signal(signum, request_exit) for signum in signals}
        try:
            while not runner.exit_requested:
                runner.tick()
                if not runner.exit_requested:
                    time.sleep(POLL_SECONDS)
        finally:
            try:
                runner.shutdown()
            finally:
                for signum in signals:
                    signal.signal(signum, previous[signum])
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(run(station))
