"""Supervise the Android voice worker and USB command bridge in the foreground."""

from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import diagnostics

POLL_SECONDS = 2
MAX_FAILURES = 3
HEALTHY_SECONDS = 30
SHUTDOWN_SECONDS = 12
SHUTDOWN_POLL_SECONDS = 0.1
# The guard escalates to SIGKILL before SHUTDOWN_SECONDS so its bound applies first.
WORKER_GRACE_SECONDS = 10
LIFETIME = Path(__file__).with_name("worker_lifetime.py")


@dataclass
class Worker:
    command: str
    label: str
    process: subprocess.Popen | None = None
    started_at: float = 0
    failures: int = 0
    retry_at: float = 0
    occupied: bool = False
    probe_issue: str | None = None
    # Write end of the guard's lifeline pipe; closed only after the guard is reaped.
    lifeline: int | None = None

    def close_lifeline(self):
        if self.lifeline is not None:
            os.close(self.lifeline)
            self.lifeline = None


class Desk:
    def __init__(self, station):
        self.station = station
        self.connected = None
        self.transport_id = None
        self.probe_timed_out = False
        self.workers = []

    def tick(self):
        try:
            transport_id = self.station.verify_usb()
            online = True
        except self.station.StationError as error:
            if self.keep_after_timeout(error):
                self.probe_timed_out = True
                return
            transport_id = None
            online = False
        self.probe_timed_out = False

        replaced = (online and self.connected and self.transport_id is not None
                    and transport_id is not None and transport_id != self.transport_id)
        if replaced:
            self.stop()
            print("检测到 Android 手机已重新连接，正在恢复工作台。", flush=True)

        if online != self.connected or replaced:
            if online:
                if not replaced:
                    print("已验证 Android 手机的 USB 连接。", flush=True)
                self.workers = [Worker("voice", "语音"), Worker("usb-bridge", "USB 命令桥")]
            else:
                self.stop()
                print("等待登记的 Android 手机通过 USB 连接。", flush=True)
            self.connected = online

        if transport_id is not None or not online:
            self.transport_id = transport_id

        if online:
            now = time.monotonic()
            for worker in self.workers:
                self.check_worker(worker, now)

    def keep_after_timeout(self, error):
        if (not self.connected or self.transport_id is None or self.probe_timed_out
                or not isinstance(error.__cause__, subprocess.TimeoutExpired)):
            return False
        try:
            return self.station.usb_transport() == self.transport_id
        except self.station.StationError:
            return False

    def check_worker(self, worker, now):
        if worker.process is not None:
            status = worker.process.poll()
            if status is None:
                return
            worker.process = None
            worker.close_lifeline()
            if now - worker.started_at >= HEALTHY_SECONDS:
                worker.failures = 0
            self.retry(worker, now, f"已退出（状态 {status}）")

        if worker.failures >= MAX_FAILURES or now < worker.retry_at:
            return

        try:
            occupied = self.in_use(worker.command)
        except self.station.StationError as exc:
            issue = str(exc)
            if issue != worker.probe_issue:
                diagnostics.record(self.station.STATE, "desk", worker.command, "blocked",
                                   error_type=type(exc.__cause__ or exc).__name__)
                worker.probe_issue = issue
            return
        if worker.probe_issue is not None:
            diagnostics.record(self.station.STATE, "desk", worker.command, "recovered")
            worker.probe_issue = None
        if occupied:
            if not worker.occupied:
                print(f"已有{worker.label}会话，工作台等待其结束。", flush=True)
            worker.occupied = True
            return
        worker.occupied = False

        try:
            self.spawn(worker)
        except OSError:
            self.retry(worker, now, "未能启动")
            return
        worker.started_at = now

    def spawn(self, worker):
        """Start the worker under a lifetime guard that leads its own process group.

        os.pipe() descriptors are non-inheritable and Popen closes other fds, so
        only this guard gets this read end; no guard or payload gets a write end.
        If the desk dies at any point, the kernel closes the write end and the
        guard sees EOF, even if the guard has not started the payload yet.
        """
        read_end, write_end = os.pipe()
        try:
            worker.process = subprocess.Popen(
                [sys.executable, str(LIFETIME), "--grace", str(WORKER_GRACE_SECONDS), str(read_end),
                 "--", sys.executable, str(self.station.ROOT / "station.py"), worker.command],
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(read_end,),
            )
        except BaseException:
            os.close(write_end)
            raise
        finally:
            os.close(read_end)
        worker.lifeline = write_end

    def retry(self, worker, now, detail):
        worker.failures += 1
        if worker.failures >= MAX_FAILURES:
            print(f"{worker.label}{detail}。已暂停重试，手机重连后再启动。", flush=True)
            return
        delay = POLL_SECONDS * (2 ** (worker.failures - 1))
        worker.retry_at = now + delay
        print(f"{worker.label}{detail}，{delay} 秒后重试。", flush=True)

    def in_use(self, command):
        if command == "usb-bridge":
            from usb_bridge import bridge_in_use
            return bridge_in_use(self.station)

        with (self.station.STATE / "voice.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def stop(self):
        processes = [worker.process for worker in self.workers if worker.process is not None]
        if not processes:
            self.workers = []
            return

        # Defer a second exit signal until every owned worker has been reaped.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            self.stop_workers(processes)
            for worker in self.workers:
                worker.close_lifeline()
            self.workers = []
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)

    @staticmethod
    def stop_workers(processes):
        # start_new_session makes each lifetime guard the leader of its worker's group;
        # SIGINT reaches the guard and payload together, and the guard bounds the wait.
        groups = [process.pid for process in processes if signal_group(process.pid, signal.SIGINT)]
        deadline = time.monotonic() + SHUTDOWN_SECONDS
        while groups:
            for process in processes:
                process.poll()
            groups = [group for group in groups if signal_group(group, 0)]
            if not groups:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                for group in groups:
                    signal_group(group, signal.SIGKILL)
                break
            time.sleep(min(SHUTDOWN_POLL_SECONDS, remaining))

        for process in processes:
            process.wait()


def signal_group(group, signum):
    try:
        os.killpg(group, signum)
    except ProcessLookupError:
        return False
    return True


def run(station):
    """Run until Ctrl+C and clean up only the processes this session starts."""
    station.STATE.mkdir(mode=0o700, exist_ok=True)
    with (station.STATE / "desk.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise station.StationError("已有一个 Android 工作台会话正在运行。") from exc

        desk = Desk(station)
        print("Android 工作台运行中。按 Ctrl+C 停止。", flush=True)

        def request_exit(signum, _frame):
            raise SystemExit(128 + signum)

        previous = signal.signal(signal.SIGTERM, request_exit)
        try:
            while True:
                desk.tick()
                time.sleep(POLL_SECONDS)
        finally:
            try:
                desk.stop()
            finally:
                signal.signal(signal.SIGTERM, previous)
