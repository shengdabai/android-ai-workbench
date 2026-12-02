"""Exercise the launcher state machine without a USB device or processes."""

import json
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import Mock, patch

import diagnostics
import launcher

TOKEN = "1" * 32


def payload(action="start", session=TOKEN, sent_ms=100_000, **extra):
    return json.dumps(dict(action=action, session=session, sent_ms=sent_ms, **extra)).encode()


class RequestTests(unittest.TestCase):
    def test_accepts_current_short_lived_requests(self):
        self.assertEqual(launcher.parse_request(payload(), TOKEN, 100_050), "start")
        self.assertEqual(launcher.parse_request(payload("stop"), TOKEN, 99_995), "stop")

    def test_rejects_stale_foreign_and_malformed_requests(self):
        bad = (
            payload(sent_ms=84_000),
            payload(sent_ms=100_300),
            payload(session="2" * 32),
            payload(action="exec"),
            payload(sent_ms=True),
            payload(other="setting"),
            payload() + b" " * 256,
            b'{"action":"start","action":"stop","session":"' + TOKEN.encode() + b'","sent_ms":100000}',
            b"null",
            b"\xff",
        )
        for raw in bad:
            with self.subTest(raw=raw):
                self.assertIsNone(launcher.parse_request(raw, TOKEN, 100_000))


class FakeStation:
    class StationError(RuntimeError):
        pass

    ROOT = Path("/test-workbench")
    STATE = ROOT / "state"
    FILES = "/android/private"

    def __init__(self):
        self.transport = "17"
        self.port = b"0"
        self.persist_port = b""
        self.tcp_sockets = b"  sl  local_address rem_address   st\n"
        self.reverse = b""
        self.uptime = b"100.00 30.00\n"
        self.files = {}
        self.statuses = []
        self.private_reads = 0

    def usb_transport(self):
        if self.transport is None:
            raise self.StationError("offline")
        return self.transport

    def verify_usb(self):
        return self.usb_transport()

    def adb(self, *args):
        if args == ("exec-out", "getprop", "service.adb.tcp.port"):
            return self.port
        if args == ("reverse", "--list"):
            return self.reverse
        raise AssertionError(args)

    def checked_exec(self, *args):
        if args[:3] == ("toybox", "ls", "-1t"):
            self.private_reads += 1
            return "\n".join(reversed(self.files)).encode()
        if args == ("cat", "/proc/uptime"):
            return self.uptime
        if args[:2] == ("/system/bin/sh", "-c") and args[2].startswith("printf 'service='"):
            return b"service=" + self.port + b"\npersist=" + self.persist_port + b"\n" + self.tcp_sockets
        if args[:2] == ("/system/bin/sh", "-c"):
            assert args[2] == 'exec /system/bin/dd if="$1" bs=257 count=1 2>/dev/null'
            assert args[3] == "wb-desk"
            return self.files[Path(args[4]).name][:257]
        if args[:2] == ("rm", "-f"):
            del self.files[Path(args[2]).name]
            return b""
        raise AssertionError(args)

    def publish_desk_status(self, session, state, ack, message):
        self.statuses.append({
            "desk_session": session,
            "desk_state": state,
            "desk_ack": ack,
            "desk_message": message,
        })


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.backend = FakeStation()
        temporary = tempfile.TemporaryDirectory(prefix="wb-launcher-test-")
        self.addCleanup(temporary.cleanup)
        self.backend.STATE = Path(temporary.name)
        self.runner = launcher.Launcher(self.backend)
        self.locks = set()
        self.process = Mock(pid=12345)
        self.process.poll.return_value = None
        self.mock_patch("time.monotonic", side_effect=lambda: self.now)
        self.mock_patch("lock_held", side_effect=lambda path: path.name in self.locks)
        self.start = self.mock_patch("subprocess.Popen", return_value=self.process)
        self.signal = self.mock_patch("os.killpg")

    def mock_patch(self, name, **options):
        patcher = patch(f"launcher.{name}", **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def tick(self):
        self.runner.tick()
        return self.backend.statuses[-1] if self.backend.statuses else {}

    def send(self, request_id, action="start", **options):
        self.backend.files[f"desk-{request_id}.json"] = payload(
            action, session=options.pop("session", self.runner.session), **options)

    def test_start_requires_fresh_button_then_reports_both_workers_ready(self):
        self.assertEqual(self.tick()["desk_state"], "ready")
        self.start.assert_not_called()
        self.send("a" * 32)
        status = self.tick()
        self.assertEqual(status["desk_state"], "starting")
        self.assertEqual(status["desk_ack"], "a" * 32)
        self.assertEqual(self.start.call_args.args[0][1:], ["/test-workbench/station.py", "desk"])
        self.assertTrue(self.start.call_args.kwargs["start_new_session"])
        self.locks.add("voice.lock")
        self.assertEqual(self.tick()["desk_state"], "starting")
        self.locks.add("bridge.lock")
        self.backend.reverse = b"UsbFfs tcp:38372 tcp:49152\n"
        self.assertEqual(self.tick()["desk_state"], "running")
        self.assertEqual(self.backend.files, {})

    def test_duplicate_and_replayed_start_never_spawn_another_child(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.send("b" * 32)
        self.tick()
        self.send("c" * 32, "stop")
        self.assertEqual(self.tick()["desk_state"], "stopping")
        self.signal.assert_called_once_with(12345, signal.SIGTERM)
        self.process.poll.return_value = 0
        self.send("a" * 32)
        self.assertEqual(self.tick()["desk_state"], "ready")
        self.start.assert_called_once()

    def test_manual_desk_is_never_restarted_or_stopped(self):
        self.locks.add("desk.lock")
        self.assertEqual(self.tick()["desk_state"], "manual")
        self.send("a" * 32)
        self.send("b" * 32, "stop")
        self.assertEqual(self.tick()["desk_state"], "manual")
        self.start.assert_not_called()
        self.signal.assert_not_called()

    def test_only_authenticated_start_is_remembered_across_launcher_restart(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.assertTrue(self.runner.has_run_intent())
        self.runner.shutdown()
        self.assertTrue(self.runner.has_run_intent())
        self.runner = launcher.Launcher(self.backend)
        self.backend.port = b"5555"
        self.tick()
        self.start.assert_called_once()
        self.backend.port = b"0"
        self.tick()
        self.assertEqual(self.start.call_count, 2)
        self.assertEqual(self.backend.statuses[-1]["desk_ack"], "")
        self.assertEqual(diagnostics.recent(self.backend.STATE, 1)[0]["result"], "started")
        self.send("b" * 32, "stop")
        self.tick()
        self.assertFalse(self.runner.has_run_intent())
        self.runner = launcher.Launcher(self.backend)
        self.tick()
        self.assertEqual(self.start.call_count, 2)

    def test_auto_resume_does_not_replace_a_manual_desk(self):
        self.assertTrue(self.runner.remember_running(True))
        self.runner = launcher.Launcher(self.backend)
        self.locks.add("desk.lock")
        self.assertEqual(self.tick()["desk_state"], "manual")
        self.locks.clear()
        self.assertEqual(self.tick()["desk_state"], "ready")
        self.start.assert_not_called()

    def test_auto_resume_waits_for_old_workers_then_attempts_once(self):
        self.assertTrue(self.runner.remember_running(True))
        self.runner = launcher.Launcher(self.backend)
        self.locks.add("voice.lock")
        self.assertEqual(self.tick()["desk_state"], "starting")
        self.start.assert_not_called()
        self.locks.clear()
        self.assertEqual(self.tick()["desk_state"], "starting")
        self.start.assert_called_once()

    def test_auto_resume_leaves_standalone_workers_after_bounded_wait(self):
        self.assertTrue(self.runner.remember_running(True))
        self.runner = launcher.Launcher(self.backend)
        self.locks.add("bridge.lock")
        self.assertEqual(self.tick()["desk_state"], "starting")
        self.now += launcher.CLEANUP_SECONDS
        self.assertEqual(self.tick()["desk_state"], "error")
        self.locks.clear()
        self.tick()
        self.start.assert_not_called()
        self.signal.assert_not_called()

    def test_failed_explicit_start_does_not_leave_automatic_intent(self):
        self.tick()
        self.start.side_effect = OSError("cannot spawn")
        self.send("a" * 32)
        self.assertEqual(self.tick()["desk_state"], "error")
        self.assertFalse(self.runner.has_run_intent())

    def test_public_or_symlink_run_intent_is_not_used(self):
        self.assertTrue(self.runner.remember_running(True))
        self.runner.run_intent.chmod(0o644)
        self.assertFalse(launcher.Launcher(self.backend).resume_pending)
        other = self.backend.STATE / "other"
        self.runner.run_intent.rename(other)
        other.chmod(0o600)
        self.runner.run_intent.symlink_to(other)
        self.assertFalse(launcher.Launcher(self.backend).resume_pending)

    def test_tcp_adb_and_unverifiable_transport_refuse_phone_file_access(self):
        self.backend.port = b"5555"
        self.assertEqual(self.tick(), {})
        self.backend.port = b""
        self.backend.transport = ""
        self.assertEqual(self.tick(), {})
        self.assertEqual(self.backend.private_reads, 0)
        self.start.assert_not_called()

    def test_persistent_or_listening_tcp_adb_is_rejected(self):
        self.backend.port = b""
        self.backend.persist_port = b"7777"
        self.assertEqual(self.tick(), {})
        self.backend.persist_port = b""
        self.backend.tcp_sockets += b"  0: 00000000:15B3 00000000:0000 0A 0000\n"
        self.assertEqual(self.tick(), {})
        self.assertEqual(self.backend.private_reads, 0)

    def test_request_age_is_checked_again_after_slow_read(self):
        self.tick()
        self.send("a" * 32, sent_ms=90_000)
        original = self.backend.checked_exec

        def advance(*args):
            data = original(*args)
            if args[:2] == ("rm", "-f"):
                self.backend.uptime = b"103.00 30.00\n"
            return data

        with patch.object(self.backend, "checked_exec", side_effect=advance):
            self.tick()
        self.start.assert_not_called()

    def test_changed_transport_expires_old_commands_but_keeps_own_child(self):
        self.tick()
        session = self.runner.session
        self.send("a" * 32)
        self.tick()
        self.backend.transport = None
        self.tick()
        self.send("b" * 32, "stop", session=session)
        self.backend.transport = "18"
        status = self.tick()
        self.assertNotEqual(status["desk_session"], session)
        self.assertEqual(status["desk_ack"], "")
        self.assertEqual(self.backend.files, {})
        self.start.assert_called_once()
        self.signal.assert_not_called()

    def test_only_updates_status_on_change_or_heartbeat(self):
        self.tick()
        self.now += 2
        self.tick()
        self.assertEqual(len(self.backend.statuses), 1)
        self.now += 1
        self.tick()
        self.assertEqual(len(self.backend.statuses), 2)

    def test_startup_timeout_stops_only_owned_child_then_surfaces_error(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.now += launcher.STARTUP_SECONDS
        self.assertEqual(self.tick()["desk_state"], "stopping")
        self.signal.assert_called_once_with(12345, signal.SIGTERM)
        self.process.poll.return_value = 0
        self.assertEqual(self.tick()["desk_state"], "error")

    def test_killed_desk_reports_stopping_until_its_guarded_workers_release_locks(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.locks.update({"voice.lock", "bridge.lock"})
        self.process.poll.return_value = -signal.SIGKILL
        self.assertEqual(self.tick()["desk_state"], "stopping")
        self.locks.discard("voice.lock")
        self.now += 1
        self.assertEqual(self.tick()["desk_state"], "stopping")
        self.locks.clear()
        self.assertEqual(self.tick()["desk_state"], "error")
        self.assertIsNone(self.runner.cleanup_deadline)

    def test_start_request_during_old_worker_cleanup_cannot_spawn(self):
        self.runner.cleanup_deadline = self.now + launcher.CLEANUP_SECONDS
        self.runner.start(self.now)
        self.assertIsNone(self.runner.child)
        self.assertIsNotNone(self.runner.cleanup_deadline)

    def test_workers_outliving_the_cleanup_bound_surface_an_error_once(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.locks.add("bridge.lock")
        self.process.poll.return_value = 0
        self.send("b" * 32, "stop")
        self.tick()
        self.assertEqual(self.tick()["desk_state"], "stopping")
        self.now += launcher.CLEANUP_SECONDS
        status = self.tick()
        self.assertEqual(status["desk_state"], "error")
        self.assertIn("工作进程状态仍未确认", status["desk_message"])
        # A later bridge holder is not attributed to the old desk.
        self.runner.error = ""
        self.assertEqual(self.tick()["desk_state"], "ready")

    def test_normal_owned_stop_does_not_attribute_standalone_worker_to_desk(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.locks.add("voice.lock")
        self.runner.stop(self.now)
        self.process.poll.return_value = 143
        self.assertEqual(self.tick()["desk_state"], "ready")
        self.assertIsNone(self.runner.cleanup_deadline)
        self.signal.assert_called_once_with(12345, signal.SIGTERM)

    def test_shutdown_waits_for_existing_desk_cleanup(self):
        self.tick()
        self.send("a" * 32)
        self.tick()
        self.runner.shutdown()
        self.signal.assert_called_once_with(12345, signal.SIGTERM)
        self.process.wait.assert_called_once_with(timeout=launcher.STOP_SECONDS)

    def test_no_action_is_dispatched_after_service_shutdown_is_requested(self):
        self.tick()
        self.send("a" * 32)
        self.runner.exit_requested = True
        self.tick()
        self.start.assert_not_called()

    def test_request_is_not_executed_when_verified_transport_changes_mid_read(self):
        self.tick()
        self.send("a" * 32)
        original_checked = self.backend.checked_exec

        def changed_transport(*args):
            result = original_checked(*args)
            if args[:2] == ("/system/bin/sh", "-c") and "count=1" in args[2]:
                self.backend.transport = "18"
            return result

        with patch.object(self.backend, "checked_exec", side_effect=changed_transport):
            self.tick()
        self.start.assert_not_called()
        self.assertIn("desk-" + "a" * 32 + ".json", self.backend.files)


if __name__ == "__main__":
    unittest.main()
