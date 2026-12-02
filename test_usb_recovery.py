import errno
import hashlib
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import usb_bridge


class FakeStation:
    class StationError(RuntimeError):
        pass

    SERIAL = "test-android"
    TERMUX = "/test-termux"

    def __init__(self, state):
        self.STATE = state
        self.target = None
        self.unreachable = False
        self.reverse_commands = []
        self.shell = Mock(side_effect=AssertionError("bridge must not use serial-based shell"))

    def verify_usb(self):
        return "42"

    def adb_on_transport(self, transport, *args):
        if transport != "42":
            raise AssertionError(transport)
        return self.adb(*args)

    def adb(self, *args):
        self.reverse_commands.append(args)
        if self.unreachable:
            raise self.StationError("USB unavailable")
        if args == ("reverse", "--list"):
            return f"(null) {usb_bridge.DEVICE_PORT} {self.target}\n".encode() if self.target else b""
        if args[:3] == ("reverse", "--no-rebind", usb_bridge.DEVICE_PORT):
            if self.target is not None:
                raise self.StationError("reverse occupied")
            self.target = args[3]
            return b""
        if args == ("reverse", "--remove", usb_bridge.DEVICE_PORT):
            self.target = None
            return b""
        raise AssertionError(args)


class UsbRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="test-wb-recovery-")
        self.addCleanup(tmp.cleanup)
        self.station = FakeStation(Path(tmp.name))
        self.server_context = self.patch("HTTPServer")
        self.server = self.server_context.return_value.__enter__.return_value
        self.server.server_port = 59123
        self.patch("handler_for")
        self.transport_shell = self.patch("transport_shell")
        self.transport_shell.side_effect = self.reply_transport_shell
        self.write_termux = self.patch("write_termux")
        self.probe = self.patch("socket.create_connection")
        self.probe.side_effect = ConnectionRefusedError(errno.ECONNREFUSED, "closed")

    def patch(self, name):
        patcher = patch(f"usb_bridge.{name}")
        self.addCleanup(patcher.stop)
        return patcher.start()

    def reply_transport_shell(self, station, transport, *args):
        self.assertIs(station, self.station)
        self.assertEqual(transport, "42")
        if args == ("ls", f"{station.TERMUX}/usr/bin/curl"):
            return args[1]
        return ""

    def stale_mapping(self):
        self.station.target = "tcp:59036"
        usb_bridge.write_lease(self.station, self.station.target)

    def reverse_removals(self):
        return self.station.reverse_commands.count(("reverse", "--remove", usb_bridge.DEVICE_PORT))

    def test_stale_owned_mapping_is_available_without_mutating_it(self):
        self.stale_mapping()
        self.assertFalse(usb_bridge.bridge_in_use(self.station))
        self.assertEqual(self.station.target, "tcp:59036")
        self.assertFalse((self.station.STATE / "bridge.lock").exists())
        self.probe.assert_called_once_with(("127.0.0.1", 59036), timeout=0.25)
        self.assertEqual(self.reverse_removals(), 0)

    def test_startup_reclaims_stale_mapping_then_cleans_its_new_mapping(self):
        self.stale_mapping()
        usb_bridge.serve(self.station)
        self.assertEqual(self.reverse_removals(), 2)
        self.assertIsNone(self.station.target)
        self.assertFalse(usb_bridge.lease_path(self.station).exists())
        self.server.serve_forever.assert_called_once()

    def test_reverse_is_published_only_after_termux_authentication_is_ready(self):
        def install(station, relative, _content, **_kwargs):
            self.assertIsNone(station.target, relative)

        self.write_termux.side_effect = install
        self.server.serve_forever.side_effect = lambda: self.assertEqual(self.station.target, "tcp:59123")
        usb_bridge.serve(self.station)
        self.assertEqual([call.args[1] for call in self.write_termux.call_args_list],
                         ["awbctl", ".android-workbench/curl.conf"])
        self.server.serve_forever.assert_called_once()

    def test_failed_termux_authentication_setup_never_publishes_reverse(self):
        self.write_termux.side_effect = [None, self.station.StationError("Termux setup failed")]
        with self.assertRaisesRegex(self.station.StationError, "Termux setup failed"):
            usb_bridge.serve(self.station)
        self.assertFalse(any(args[:2] == ("reverse", "--no-rebind") for args in self.station.reverse_commands))
        self.assertFalse(usb_bridge.lease_path(self.station).exists())

    def test_unknown_mapping_is_preserved_and_not_probed(self):
        self.stale_mapping()
        self.station.target = "tcp:59037"
        self.assertTrue(usb_bridge.bridge_in_use(self.station))
        with self.assertRaisesRegex(self.station.StationError, "端口正在使用"):
            usb_bridge.serve(self.station)
        self.assertEqual(self.station.target, "tcp:59037")
        self.assertEqual(self.reverse_removals(), 0)
        self.probe.assert_not_called()

    def test_only_connection_refused_counts_as_stale(self):
        self.stale_mapping()
        for error in (None, TimeoutError("probe timeout"), OSError(errno.EPERM, "not permitted")):
            with self.subTest(error=error):
                self.probe.side_effect = error
                self.assertTrue(usb_bridge.bridge_in_use(self.station))
        self.assertEqual(self.station.target, "tcp:59036")
        self.assertEqual(self.reverse_removals(), 0)

    def test_live_lock_prevents_probing_or_duplicate_start(self):
        with usb_bridge.bridge_lock(self.station.STATE, create=True) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(usb_bridge.bridge_in_use(self.station))
            with self.assertRaisesRegex(self.station.StationError, "正在运行"):
                usb_bridge.serve(self.station)
        self.assertEqual(self.station.reverse_commands, [])
        self.probe.assert_not_called()

    def test_cleanup_unavailable_preserves_lease_for_retry(self):
        def disconnect():
            self.station.unreachable = True

        self.server.serve_forever.side_effect = disconnect
        usb_bridge.serve(self.station)
        self.assertEqual(self.station.target, "tcp:59123")
        self.assertEqual(usb_bridge.read_lease(self.station), "tcp:59123")
        self.assertEqual(self.reverse_removals(), 0)
        self.station.unreachable = False
        self.assertFalse(usb_bridge.bridge_in_use(self.station))

    def test_cleanup_does_not_touch_mapping_that_has_changed(self):
        def change_target():
            self.station.target = "tcp:59037"

        self.server.serve_forever.side_effect = change_target
        usb_bridge.serve(self.station)
        self.assertEqual(self.station.target, "tcp:59037")
        self.assertEqual(self.reverse_removals(), 0)
        self.transport_shell.assert_called_once_with(self.station, "42", "ls", "/test-termux/usr/bin/curl")
        self.station.shell.assert_not_called()

    def test_live_bridge_restores_missing_mapping_at_most_three_times(self):
        monitor = usb_bridge.ReverseMonitor(self.station, "tcp:59123", "42")
        self.station.verify_usb = Mock(return_value="42")
        for now in (0, 5, 10):
            self.station.target = None
            monitor.check(now)
            self.assertEqual(self.station.target, "tcp:59123")
        self.station.target = None
        with self.assertRaises(self.station.StationError):
            monitor.check(15)
        self.assertIsNone(self.station.target)

    def test_live_bridge_leaves_unknown_or_foreign_mapping_untouched(self):
        monitor = usb_bridge.ReverseMonitor(self.station, "tcp:59123", "42")
        self.station.verify_usb = Mock(return_value="42")
        self.station.unreachable = True
        monitor.check(0)
        self.assertEqual(self.station.reverse_commands, [("reverse", "--list")])
        self.station.unreachable = False
        self.station.target = "tcp:59037"
        with self.assertRaises(self.station.StationError):
            monitor.check(5)
        self.assertEqual(self.station.target, "tcp:59037")
        self.assertEqual(self.reverse_removals(), 0)

    def test_live_bridge_leaves_new_transport_untouched(self):
        monitor = usb_bridge.ReverseMonitor(self.station, "tcp:59123", "42")
        self.station.verify_usb = Mock(return_value="43")
        with self.assertRaises(self.station.StationError):
            monitor.check(0)
        self.assertIsNone(self.station.target)

    def test_ambiguous_reverse_listing_fails_closed(self):
        with patch.object(self.station, "adb", return_value=b"tcp:38372 tcp:59036\n"):
            with self.assertRaisesRegex(self.station.StationError, "无法核对"):
                usb_bridge.bridge_in_use(self.station)
        self.probe.assert_not_called()


class TermuxTransportTests(unittest.TestCase):
    def setUp(self):
        self.station = FakeStation(None)
        self.station.ADB = "test-adb"
        self.station.adb_on_transport = Mock()
        self.station.verify_usb = Mock(return_value="43")
        self.payload = "合成测试"

    def assert_shell_calls(self, operations):
        calls = self.station.adb_on_transport.call_args_list
        self.assertEqual([call.args[:2] for call in calls], [("42", "exec-out")] * len(operations))
        self.assertEqual([shlex.split(call.args[2])[6].rsplit("/", 1)[-1] for call in calls], operations)
        self.station.verify_usb.assert_not_called()
        self.station.shell.assert_not_called()

    def test_write_verify_and_cleanup_stay_on_original_transport(self):
        digest = hashlib.sha256(self.payload.encode()).hexdigest().encode()
        outputs = iter((digest, b"", b"", digest, b""))

        def reply(_transport, _verb, command):
            marker = shlex.split(command)[3].encode()
            return next(outputs) + b"\n" + marker + b":0\n"

        self.station.adb_on_transport.side_effect = reply
        with patch("usb_bridge.subprocess.run", return_value=Mock(returncode=0)) as upload:
            usb_bridge.write_termux(self.station, "awbctl", self.payload, transport="42", executable=True)
        self.assertEqual(upload.call_args.args[0][:4], ["test-adb", "-t", "42", "exec-in"])
        self.assertEqual(upload.call_args.kwargs["input"], self.payload.encode())
        self.assert_shell_calls(["sh", "chmod", "mv", "env", "rm"])

    def test_disconnect_during_verification_never_falls_back_to_new_transport(self):
        self.station.adb_on_transport.side_effect = self.station.StationError("旧 USB 会话已断开")
        with (
            patch("usb_bridge.subprocess.run", return_value=Mock(returncode=0)),
            self.assertRaisesRegex(self.station.StationError, "旧 USB 会话已断开"),
        ):
            usb_bridge.write_termux(self.station, "awbctl", self.payload, transport="42")
        self.assert_shell_calls(["sh", "rm"])

    def test_remote_failure_or_missing_marker_is_rejected(self):
        def reply(_transport, _verb, command):
            marker = shlex.split(command)[3].encode()
            return b"\n" + marker + b":7\n"

        for output in (reply, lambda *_args: b"incomplete response"):
            with self.subTest(output=output), self.assertRaisesRegex(self.station.StationError, "未确认"):
                self.station.adb_on_transport.side_effect = output
                usb_bridge.transport_shell(self.station, "42", "/system/bin/false")


if __name__ == "__main__":
    unittest.main()
