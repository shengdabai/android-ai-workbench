import contextlib
import io
from itertools import count
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import desk
from desk import Desk, Worker, run


class StationError(RuntimeError):
    pass


PIDS = count(12340)


def process(status=None):
    return Mock(pid=next(PIDS), poll=Mock(return_value=status))


def completed_group(_group, signum):
    if signum == 0:
        raise ProcessLookupError


def timed_out():
    error = StationError("probe timeout")
    error.__cause__ = subprocess.TimeoutExpired("adb", 8)
    return error


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.station = SimpleNamespace(
            StationError=StationError,
            ROOT=Path("/example"),
            verify_usb=Mock(),
            usb_transport=Mock(return_value="51001"),
        )
        self.desk = Desk(self.station)
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.occupied = self.enterContext(patch.object(self.desk, "in_use", return_value=False))
        self.launch = self.enterContext(patch("desk.subprocess.Popen"))
        self.now = self.enterContext(patch("desk.time.monotonic", return_value=10))
        self.mask = self.enterContext(patch("desk.signal.pthread_sigmask", return_value=set()))
        self.kill_group = self.enterContext(patch("desk.os.killpg", side_effect=completed_group))
        self.addCleanup(lambda: [worker.close_lifeline() for worker in self.desk.workers])

    def test_workers_start_under_lifetime_guard_with_only_the_read_end(self):
        self.launch.side_effect = [process(), process()]
        self.desk.tick()
        for entry, worker in zip(self.launch.call_args_list, self.desk.workers):
            argv, options = entry.args[0], entry.kwargs
            self.assertEqual(argv[1], str(desk.LIFETIME))
            self.assertEqual(argv[2:4], ["--grace", str(desk.WORKER_GRACE_SECONDS)])
            self.assertEqual(argv[5:], ["--", sys.executable, "/example/station.py", worker.command])
            self.assertEqual(options["pass_fds"], (int(argv[4]),))
            self.assertTrue(options["start_new_session"])
            # The parent closed its read copy and keeps only a non-inheritable write end.
            with self.assertRaises(OSError):
                os.fstat(int(argv[4]))
            self.assertFalse(os.get_inheritable(worker.lifeline))

    def test_lifeline_is_closed_on_stop_on_exit_and_on_failed_spawn(self):
        voice, bridge = process(), process(1)
        self.launch.side_effect = [voice, bridge]
        self.desk.tick()
        lifelines = [worker.lifeline for worker in self.desk.workers]
        self.desk.tick()  # the bridge guard exited by itself
        self.assertIsNone(self.desk.workers[1].lifeline)
        self.desk.stop()
        for fd in lifelines:
            with self.assertRaises(OSError):
                os.fstat(fd)

        opened = []
        real_pipe = os.pipe

        def tracked_pipe():
            opened.extend(real_pipe())
            return opened[-2:]

        self.launch.side_effect = OSError("spawn failed")
        with patch("desk.os.pipe", side_effect=tracked_pipe):
            self.desk.check_worker(Worker("voice", "语音"), 10)
        self.assertEqual(len(opened), 2)
        for fd in opened:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_missing_usb_waits_once_without_starting_workers(self):
        self.station.verify_usb.side_effect = StationError("offline")
        self.desk.tick()
        self.desk.tick()
        self.launch.assert_not_called()
        self.assertEqual(self.output.getvalue().count("等待登记的 Android 手机"), 1)

    def test_lost_usb_stops_own_workers_and_recovery_starts_fresh(self):
        first_voice, first_bridge, new_voice, new_bridge = [process() for _ in range(4)]
        self.launch.side_effect = [first_voice, first_bridge, new_voice, new_bridge]
        self.station.verify_usb.side_effect = [None, StationError("offline"), None]

        self.desk.tick()
        self.desk.tick()
        self.desk.tick()

        for old in (first_voice, first_bridge):
            self.assertIn(call(old.pid, signal.SIGINT), self.kill_group.call_args_list)
            old.wait.assert_called_once()
        for new in (new_voice, new_bridge):
            self.assertNotIn(call(new.pid, signal.SIGINT), self.kill_group.call_args_list)
        self.assertEqual([entry.args[0][-1] for entry in self.launch.call_args_list],
                         ["voice", "usb-bridge", "voice", "usb-bridge"])
        self.assertTrue(all(entry.kwargs["start_new_session"] for entry in self.launch.call_args_list))

    def test_changed_online_transport_restarts_both_workers(self):
        old_voice, old_bridge, new_voice, new_bridge = [process() for _ in range(4)]
        self.launch.side_effect = [old_voice, old_bridge, new_voice, new_bridge]
        self.station.verify_usb.side_effect = ["51001", "51002", "51002"]

        self.desk.tick()
        self.desk.tick()
        self.desk.tick()

        self.assertEqual(self.launch.call_count, 4)
        self.assertEqual(self.desk.transport_id, "51002")
        self.assertEqual(self.kill_group.call_args_list, [call(old_voice.pid, signal.SIGINT),
                                                         call(old_bridge.pid, signal.SIGINT),
                                                         call(old_voice.pid, 0),
                                                         call(old_bridge.pid, 0)])
        self.assertIn("检测到 Android 手机已重新连接", self.output.getvalue())

    def test_isolated_timeout_on_same_transport_keeps_both_workers(self):
        self.launch.side_effect = [process(), process()]
        self.station.verify_usb.side_effect = ["51001", timed_out(), "51001", timed_out()]
        for _ in range(4):
            self.desk.tick()
        self.assertTrue(self.desk.connected)
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.station.usb_transport.call_count, 2)
        self.kill_group.assert_not_called()

    def test_second_successive_timeout_stops_both_workers(self):
        self.launch.side_effect = [process(), process()]
        self.station.verify_usb.side_effect = ["51001", timed_out(), timed_out()]
        self.desk.tick()
        self.desk.tick()
        self.assertTrue(self.desk.connected)
        self.desk.tick()
        self.assertFalse(self.desk.connected)
        self.assertEqual(self.desk.workers, [])
        self.station.usb_transport.assert_called_once()

    def test_metadata_change_during_timeout_stops_old_workers_until_verified(self):
        self.launch.side_effect = [process(), process(), process(), process()]
        self.station.verify_usb.side_effect = ["51001", timed_out(), "51002"]
        self.station.usb_transport.return_value = "51002"
        self.desk.tick()
        self.desk.tick()
        self.assertFalse(self.desk.connected)
        self.assertEqual(self.launch.call_count, 2)
        self.desk.tick()
        self.assertTrue(self.desk.connected)
        self.assertEqual(self.launch.call_count, 4)

    def test_absent_metadata_during_timeout_stops_old_workers(self):
        self.launch.side_effect = [process(), process()]
        self.station.verify_usb.side_effect = ["51001", timed_out()]
        self.station.usb_transport.side_effect = StationError("no enrolled USB")
        self.desk.tick()
        self.desk.tick()
        self.assertFalse(self.desk.connected)
        self.assertEqual(self.desk.workers, [])

    def test_existing_sessions_are_left_alone_until_they_finish(self):
        self.occupied.return_value = True
        self.desk.tick()
        self.desk.tick()
        self.launch.assert_not_called()
        self.assertEqual(self.output.getvalue().count("会话，工作台等待其结束"), 2)
        self.occupied.return_value = False
        self.launch.side_effect = [process(), process()]
        self.desk.tick()
        self.assertEqual(self.launch.call_count, 2)

    def test_worker_failure_retries_with_a_bound_without_stopping_peer(self):
        bridge = process()
        self.launch.side_effect = [process(1), bridge, process(1), process(1)]
        self.desk.tick()
        for current in (12, 14, 16, 20, 22, 120):
            self.now.return_value = current
            self.desk.tick()
        self.assertEqual(self.launch.call_count, 4)
        self.assertIn("已暂停重试", self.output.getvalue())
        self.assertNotIn(call(bridge.pid, signal.SIGINT), self.kill_group.call_args_list)

    def test_stop_escalates_to_lingering_group_even_when_leader_has_exited(self):
        leader = process(130)
        self.desk.workers = [Worker("voice", "语音", process=leader)]
        self.kill_group.side_effect = None
        self.now.side_effect = [10, 22]

        self.desk.stop()

        self.assertEqual(self.kill_group.call_args_list, [call(leader.pid, signal.SIGINT),
                                                         call(leader.pid, 0),
                                                         call(leader.pid, signal.SIGKILL)])
        leader.wait.assert_called_once()
        self.assertEqual(self.desk.workers, [])

    def test_exit_signal_is_deferred_until_after_all_workers_are_reaped(self):
        voice, bridge = process(), process()
        self.desk.workers = [Worker("voice", "语音", process=voice),
                             Worker("usb-bridge", "USB 命令桥", process=bridge)]

        def restore_mask(how, signals):
            if how == signal.SIG_BLOCK:
                self.assertEqual(signals, {signal.SIGINT, signal.SIGTERM})
                return {signal.SIGUSR1}
            self.assertEqual((how, signals), (signal.SIG_SETMASK, {signal.SIGUSR1}))
            voice.wait.assert_called_once()
            bridge.wait.assert_called_once()
            self.assertEqual(self.desk.workers, [])
            raise KeyboardInterrupt

        self.mask.side_effect = restore_mask
        with self.assertRaises(KeyboardInterrupt):
            self.desk.stop()

    def test_foreground_interrupt_cleans_up(self):
        self.station.STATE = Mock()
        lock_path = self.station.STATE.__truediv__ = Mock()
        lock_path.return_value.open.return_value = contextlib.nullcontext(object())
        with (patch("desk.fcntl.flock"), patch("desk.signal.signal") as handlers,
              patch("desk.Desk") as supervisor, patch("desk.time.sleep", side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                run(self.station)
        supervisor.return_value.stop.assert_called_once()
        self.assertEqual(handlers.call_count, 2)


# Stand-in for station.py: reports inherited fds, leaves a grandchild in its group,
# then either cleans up on SIGINT (voice) or ignores it (usb-bridge).
FAKE_STATION = textwrap.dedent("""
    import json, os, signal, subprocess, sys, time
    from pathlib import Path
    here = Path(__file__).parent
    command = sys.argv[1]
    extra = []
    for fd in range(3, 256):
        try:
            os.fstat(fd)
        except OSError:
            continue
        extra.append(fd)
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    if command == "usb-bridge":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        (here / (command + ".tmp")).write_text(json.dumps({"fds": extra}))
        os.replace(here / (command + ".tmp"), here / (command + ".ready"))
        while True:
            time.sleep(0.05)
    except KeyboardInterrupt:
        time.sleep(0.4)  # a second SIGINT here would skip the marker
        (here / (command + ".clean")).write_text("ok")
        sys.exit(130)
""")

OWNER = textwrap.dedent("""
    import json, sys, time, types
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    try:
        import diagnostics
    except ImportError:
        sys.modules["diagnostics"] = types.ModuleType("diagnostics")
    import desk
    desk.WORKER_GRACE_SECONDS = 1
    supervisor = desk.Desk(types.SimpleNamespace(ROOT=Path(sys.argv[2])))
    workers = [desk.Worker("voice", "语音"), desk.Worker("usb-bridge", "USB 命令桥")]
    for worker in workers:
        supervisor.spawn(worker)
    print(json.dumps([worker.process.pid for worker in workers]), flush=True)
    time.sleep(60)
""")


def group_alive(group):
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LifetimeGuardProcessTests(unittest.TestCase):
    """Real processes, no device: SIGKILL the owner and check its groups disappear."""

    def wait_for(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    def test_owner_sigkill_stops_cooperative_and_stubborn_worker_groups(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "station.py").write_text(FAKE_STATION)
        owner = subprocess.Popen(
            [sys.executable, "-c", OWNER, str(Path(__file__).resolve().parent), str(root)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        self.addCleanup(owner.stdout.close)
        self.addCleanup(lambda: owner.poll() is None and (owner.kill(), owner.wait()))
        groups = json.loads(owner.stdout.readline())
        self.assertEqual(len(groups), 2)

        def kill_leftovers():
            # Only the groups this test's owner created and reported.
            for group in groups:
                if group_alive(group):
                    os.killpg(group, signal.SIGKILL)
        self.addCleanup(kill_leftovers)

        ready = [root / "voice.ready", root / "usb-bridge.ready"]
        self.assertTrue(self.wait_for(lambda: all(path.exists() for path in ready)))
        for path in ready:
            # Neither the read end nor any write end reached a payload.
            self.assertEqual(json.loads(path.read_text())["fds"], [], path.name)
        self.assertTrue(all(group_alive(group) for group in groups))

        os.kill(owner.pid, signal.SIGKILL)
        owner.wait()

        self.assertTrue(self.wait_for(lambda: not any(group_alive(group) for group in groups)),
                        "owned worker groups survived the owner")
        self.assertTrue((root / "voice.clean").exists(), "voice worker did not get a controlled SIGINT")
        self.assertFalse((root / "usb-bridge.clean").exists())

    def test_normal_stop_delivers_one_sigint_and_bounds_a_stubborn_worker(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "station.py").write_text(FAKE_STATION)
        self.enterContext(patch("desk.WORKER_GRACE_SECONDS", 1))
        supervisor = Desk(SimpleNamespace(ROOT=root))
        supervisor.workers = [Worker("voice", "语音"), Worker("usb-bridge", "USB 命令桥")]
        for worker in supervisor.workers:
            supervisor.spawn(worker)
        groups = [worker.process.pid for worker in supervisor.workers]
        self.addCleanup(lambda: [os.killpg(group, signal.SIGKILL) for group in groups if group_alive(group)])
        self.assertTrue(self.wait_for(lambda: all((root / f"{name}.ready").exists()
                                                  for name in ("voice", "usb-bridge"))))
        processes = [worker.process for worker in supervisor.workers]

        started = time.monotonic()
        supervisor.stop()

        self.assertLess(time.monotonic() - started, desk.SHUTDOWN_SECONDS)
        self.assertEqual(supervisor.workers, [])
        self.assertEqual(processes[0].returncode, -signal.SIGKILL)
        self.assertEqual(processes[1].returncode, -signal.SIGKILL)
        self.assertTrue((root / "voice.clean").exists(), "voice cleanup was interrupted")
        self.assertFalse(any(group_alive(group) for group in groups))

    def test_worker_exit_sweeps_descendants_while_owner_is_alive(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "station.py").write_text(textwrap.dedent("""
            import subprocess, sys
            subprocess.Popen([sys.executable, "-S", "-c", "import time; time.sleep(60)"])
            sys.exit(7)
        """))
        supervisor = Desk(SimpleNamespace(ROOT=root))
        worker = Worker("voice", "语音")
        supervisor.spawn(worker)
        group = worker.process.pid
        self.addCleanup(worker.close_lifeline)
        self.addCleanup(lambda: os.killpg(group, signal.SIGKILL) if group_alive(group) else None)
        self.assertEqual(worker.process.wait(timeout=5), -signal.SIGKILL)
        self.assertTrue(self.wait_for(lambda: not group_alive(group)))


if __name__ == "__main__":
    unittest.main()
