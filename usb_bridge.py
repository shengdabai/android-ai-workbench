"""A USB-only command endpoint for Android Termux."""

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import re
import secrets
import shutil
import shlex
import socket
import subprocess
import tempfile
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

from providers import ProviderError, home_status

DEVICE_PORT = "tcp:38372"
HOST_PORT = re.compile(r"tcp:([1-9][0-9]{0,4})")
CLIENT = """#!/data/data/com.termux/files/usr/bin/bash
set -eu
case "${1:-}" in
  mac-status|phone-status|home-status|camera-back|camera-front|quota) ;;
  *) echo '用法: awbctl mac-status|phone-status|home-status|camera-back|camera-front|quota' >&2; exit 2 ;;
esac
curl --noproxy '*' --fail --silent --show-error --max-time 25 --config "$HOME/.android-workbench/curl.conf" \
  --data-binary "$1" http://127.0.0.1:38372/v1/command
"""


def mac_status():
    free_gib = shutil.disk_usage(Path.home()).free // (1024 ** 3)
    time_label = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%H:%M:%S")
    return f"Mac 在线，北京时间 {time_label}，磁盘可用 {free_gib} GiB。"


def routes(station):
    return {
        b"mac-status": mac_status,
        b"phone-status": lambda: station.intent("手机状态"),
        b"home-status": home_status,
        b"camera-back": lambda: station.intent("拍照"),
        b"camera-front": lambda: station.intent("前置拍照"),
        b"quota": lambda: station.intent("查看额度"),
    }


def handler_for(station, token):
    commands = routes(station)
    authorization = "Bearer " + token

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(4)
            super().setup()

        def log_message(self, *_args):
            return

        def reply(self, status, text):
            payload = (json.dumps({"ok": status == 200, "message": text}, ensure_ascii=False) + "\n").encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            if self.path != "/v1/command":
                self.reply(404, "未知接口。")
                return
            values = self.headers.get_all("Authorization", [])
            if len(values) != 1 or not hmac.compare_digest(values[0].encode(), authorization.encode()):
                self.reply(401, "USB 会话未认证。")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or lengths[0] not in {
                str(length) for length in range(1, 33)
            }:
                self.reply(400, "指令长度不符合要求。")
                return
            command = self.rfile.read(int(lengths[0]))
            action = commands.get(command)
            if action is None:
                self.reply(400, "指令不在允许列表。")
                return
            try:
                station.verify_usb()
                result = action()
            except (station.StationError, ProviderError, OSError):
                self.reply(503, "当前指令未完成，请检查 Mac 和 Android 工作站。")
            else:
                self.reply(200, result)

    return Handler


def transport_shell(station, transport, *args):
    marker = "wb-exit-" + secrets.token_hex(16)
    wrapper = '"$@"; code=$?; printf "\\n%s:%s\\n" "$0" "$code"'
    command = shlex.join(("/system/bin/sh", "-c", wrapper, marker, *args))
    result = station.adb_on_transport(transport, "exec-out", command)
    data, separator, status = result.rpartition(("\n" + marker + ":").encode())
    if not separator or status.strip() != b"0":
        raise station.StationError("手机未确认 USB 文件操作成功。")
    return data.decode("utf-8", "replace").strip()


def write_termux(station, relative, content, *, transport, executable=False):
    base = f"{station.TERMUX}/home"
    destination = f"{base}/{relative}"
    directory = str(Path(destination).parent)
    mode = "700" if executable else "600"
    temporary = destination + ".tmp"
    line = (f"umask 077; mkdir -p {shlex.quote(directory)} && "
            f"cat > {shlex.quote(temporary)}")
    command = shlex.join(("run-as", "com.termux", "/system/bin/sh", "-c", line))
    prefix = f"{station.TERMUX}/usr"
    hash_cmd = ("run-as", "com.termux", "/system/bin/env", f"LD_LIBRARY_PATH={prefix}/lib",
                f"{prefix}/bin/sha256sum")
    payload = content.encode()
    digest = hashlib.sha256(payload).hexdigest()
    try:
        result = subprocess.run([station.ADB, "-t", transport, "exec-in", command],
                                input=payload, capture_output=True, timeout=8, check=False)
        if result.returncode:
            raise station.StationError("无法向 Termux 传输 USB 命令。")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            # exec-in may return before the remote writer creates the file.
            actual = transport_shell(
                station, transport, "run-as", "com.termux", "/system/bin/sh", "-c",
                'file=$1; shift; if test -f "$file"; then exec "$@" "$file"; fi',
                "probe", temporary, *hash_cmd[2:],
            ).split()
            if actual and actual[0] == digest:
                break
            time.sleep(0.08)
        else:
            raise station.StationError("Termux 收到的 USB 命令文件不完整。")
        transport_shell(station, transport, "run-as", "com.termux", "/system/bin/chmod", mode, temporary)
        transport_shell(station, transport, "run-as", "com.termux", "/system/bin/mv", temporary, destination)
        installed = transport_shell(station, transport, *hash_cmd, destination).split()
        if not installed or installed[0] != digest:
            raise station.StationError("Termux 未能保存 USB 命令。")
    finally:
        try:
            transport_shell(station, transport, "run-as", "com.termux", "/system/bin/rm", "-f", temporary)
        except station.StationError:
            pass


@contextmanager
def bridge_lock(state, *, create=False):
    path = state / "bridge.lock"
    if create:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        stream = os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "rb")
    else:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            yield True
            return
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def host_port_number(host_port):
    match = HOST_PORT.fullmatch(host_port) if isinstance(host_port, str) else None
    if match and int(match[1]) <= 65535:
        return int(match[1])
    return None


def reverse_target(station, transport=None):
    if transport is None:
        listing = station.adb("reverse", "--list")
    else:
        listing = station.adb_on_transport(transport, "reverse", "--list")
    output = listing.decode("ascii", "replace")
    rows = [line.split() for line in output.splitlines()]
    rows = [row for row in rows if DEVICE_PORT in row]
    if not rows:
        return None
    if len(rows) != 1 or len(rows[0]) != 3 or rows[0][1] != DEVICE_PORT:
        raise station.StationError("手机的 USB 转发状态无法核对。")
    return rows[0][2]


def lease_path(station):
    return station.STATE / "bridge-lease.json"


def _station_serial(station):
    if hasattr(station, "active_serial"):
        try:
            return station.active_serial()
        except station.StationError:
            pass
    return getattr(station, "SERIAL", "")


def read_lease(station):
    try:
        lease = json.loads(lease_path(station).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(lease, dict) and lease.get("serial") == _station_serial(station)
            and host_port_number(lease.get("host_port")) is not None):
        return lease["host_port"]
    return None


def write_lease(station, host_port):
    path = lease_path(station)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".bridge-lease-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump({"serial": _station_serial(station), "host_port": host_port}, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def is_stale_owned_target(station, target):
    port = host_port_number(target)
    if port is None or target != read_lease(station):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def bridge_in_use(station):
    """A read-only availability check; the bridge repeats it under its lock."""
    with bridge_lock(station.STATE) as acquired:
        if not acquired:
            return True
        target = reverse_target(station)
        return target is not None and not is_stale_owned_target(station, target)


def release_reverse(station, host_port, transport):
    target = reverse_target(station, transport)
    if target == host_port:
        station.adb_on_transport(transport, "reverse", "--remove", DEVICE_PORT)
        target = reverse_target(station, transport)
    return target is None


class ReverseMonitor:
    """Restore only a confirmed missing mapping on this USB transport."""

    def __init__(self, station, host_port, transport):
        self.station = station
        self.host_port = host_port
        self.transport = transport
        self.next_probe = 0
        self.repairs = 0

    def check(self, now):
        if now < self.next_probe:
            return
        self.next_probe = now + 5
        station = self.station
        try:
            target = reverse_target(station, self.transport)
        except station.StationError:
            # A failed query does not establish that the mapping is missing.
            return
        if target == self.host_port:
            return
        if target is not None:
            raise station.StationError("手机转发端口已被其他映射占用。")
        try:
            transport = station.verify_usb()
        except station.StationError:
            return
        if transport != self.transport or transport is None:
            raise station.StationError("手机 USB 会话已改变，等待工作台重新连接。")
        if self.repairs >= 3:
            raise station.StationError("手机 USB 转发反复丢失，已停止当前桥会话。")
        self.repairs += 1
        station.adb_on_transport(transport, "reverse", "--no-rebind", DEVICE_PORT, self.host_port)


def serve(station):
    with bridge_lock(station.STATE, create=True) as acquired:
        if not acquired:
            raise station.StationError("已有 Android USB 命令桥正在运行。")
        transport = station.verify_usb()
        if transport is None:
            raise station.StationError("无法确认手机 USB 会话编号。")
        curl = f"{station.TERMUX}/usr/bin/curl"
        if transport_shell(station, transport, "ls", curl) != curl:
            raise station.StationError("请先在手机打开 Termux 完成初始化。")
        previous = reverse_target(station, transport)
        if previous is not None and (
            not is_stale_owned_target(station, previous) or not release_reverse(station, previous, transport)
        ):
            raise station.StationError("手机的 USB 命令端口正在使用。")

        token = secrets.token_urlsafe(32)
        with HTTPServer(("127.0.0.1", 0), handler_for(station, token)) as server:
            host_port = f"tcp:{server.server_port}"
            write_lease(station, host_port)
            wrote_config = False
            try:
                write_termux(station, "awbctl", CLIENT, transport=transport, executable=True)
                wrote_config = True
                write_termux(station, ".android-workbench/curl.conf", f'header = "Authorization: Bearer {token}"\n',
                             transport=transport)
                # The launcher uses the reverse mapping to report that the bridge is ready.
                station.adb_on_transport(transport, "reverse", "--no-rebind", DEVICE_PORT, host_port)
                monitor = ReverseMonitor(station, host_port, transport)
                server.service_actions = lambda: monitor.check(time.monotonic())
                print("USB 命令桥已启动。手机 Termux 运行 ~/awbctl mac-status，Ctrl+C 停止。", flush=True)
                server.serve_forever()
            finally:
                try:
                    if release_reverse(station, host_port, transport):
                        lease_path(station).unlink(missing_ok=True)
                        if wrote_config:
                            transport_shell(station, transport, "run-as", "com.termux", "/system/bin/rm", "-f",
                                          f"{station.TERMUX}/home/.android-workbench/curl.conf")
                except station.StationError:
                    pass
