import http.client
from http.server import HTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import station
from usb_bridge import handler_for


class UsbIdentityTests(unittest.TestCase):
    def test_photo_transfer_has_its_own_bound_and_still_validates_bytes(self):
        jpeg = b"\xff\xd8" + b"x" * 1024 + b"\xff\xd9"
        with patch.object(station, "shell", return_value=""), \
             patch.object(station, "adb", return_value=json.dumps({"ok": True, "bytes": len(jpeg)}).encode()), \
             patch.object(station, "checked_exec", return_value=jpeg) as transfer:
            self.assertEqual(station.request("capture")[1], jpeg)
            self.assertEqual(transfer.call_args.kwargs["timeout"], station.PHOTO_TRANSFER_SECONDS)
            transfer.return_value = jpeg[:-1]
            with self.assertRaisesRegex(station.StationError, "JPEG 不完整"):
                station.request("capture")

    def test_wifi_transport_does_not_substitute_for_usb(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(station, "STATE", Path(directory)), \
             patch.object(station, "SERIAL", "TEST-ANDROID-001"):
            for entry in ("TEST-ANDROID-001 offline usb:example", "TEST-ANDROID-001 device product:sample",
                          "other-device device usb:example"):
                with self.subTest(entry=entry), self.assertRaises(station.StationError):
                    station.usb_target(f"List of devices attached\n{entry}\n")
            self.assertEqual(
                station.usb_target("List of devices attached\nTEST-ANDROID-001 device usb:example transport_id:9\n"),
                "9",
            )

    def test_auto_selects_single_usb_device_and_rejects_multiple_without_enroll(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(station, "STATE", Path(directory)), \
             patch.object(station, "SERIAL", ""):
            self.assertEqual(
                station.usb_target("List of devices attached\nANDROID-01 device usb:1 transport_id:4\n"),
                "4",
            )
            with self.assertRaisesRegex(station.StationError, "多台 USB"):
                station.usb_target(
                    "List of devices attached\n"
                    "ANDROID-01 device usb:1 transport_id:4\n"
                    "ANDROID-02 device usb:2 transport_id:5\n"
                )

    def test_verify_usb_accepts_modern_arm64_and_rejects_legacy_api(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(station, "STATE", Path(directory)), \
             patch.object(station, "usb_transport", return_value="12"):
            with patch.object(station, "checked_exec", return_value=b"AndroidPhone\n34\narm64-v8a\n0\n"):
                self.assertEqual(station.verify_usb(), "12")
            with patch.object(station, "checked_exec", return_value=b"OldPhone\n22\narmeabi-v7a\n0\n"):
                with self.assertRaisesRegex(station.StationError, "不受支持"):
                    station.verify_usb()

    def test_enroll_device_writes_private_device_record(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            devices = b"List of devices attached\nANDROID-01 device usb:1 transport_id:7\n"
            props = ("DemoPhone", "34", "arm64-v8a", "0")
            with patch.object(station, "STATE", state_dir), \
                 patch.object(station, "run", return_value=devices), \
                 patch.object(station, "_device_properties", return_value=props):
                self.assertEqual(station.enroll_device(), 0)
            saved = json.loads((state_dir / "device.json").read_text(encoding="utf-8"))
            self.assertEqual(saved, {"serial": "ANDROID-01", "model": "DemoPhone", "api": 34, "abi": "arm64-v8a"})

    def test_tv_wake_requires_enrollment_without_even_listing_peers(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(station, "STATE", Path(directory)), \
             patch.object(station, "run") as run:
            with self.assertRaisesRegex(station.StationError, "tv-bind"):
                station.tv_power(wake=True)
            run.assert_not_called()

    def test_exact_enrollment_rejects_another_tv_of_same_model(self):
        devices = b"List of devices attached\n192.0.2.8:5555 device model:GenericTV\n"
        with patch.dict("os.environ", {"ANDROID_WORKBENCH_TV_MODEL": "GenericTV"}), \
             patch.object(station, "run", return_value=devices) as run:
            with self.assertRaisesRegex(station.StationError, "Android TV"):
                station.tv_target("192.0.2.9:5555")
            run.assert_called_once_with([station.ADB, "devices", "-l"])


class VerticalOcrTests(unittest.TestCase):
    def test_blank_vision_uses_vertical_columns_and_discards_edge_noise(self):
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tconf\ttext\n"
            "5\t1\t1\t1\t1\t84\t文字\n"
            "5\t1\t1\t1\t1\t71\t记录\n"
            "5\t1\t1\t1\t1\t10\t.\n"
            "5\t1\t1\t1\t2\t70\t27\n"
            "5\t1\t1\t1\t2\t61\t一\n"
        ).encode()
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            binary = folder / "tesseract"
            binary.touch()
            (folder / "chi_sim_vert.traineddata").touch()
            with patch.object(station, "TESSERACT", binary), patch.object(station, "VERTICAL_TESSDATA", folder), \
                 patch.object(station, "run", side_effect=[b'{"labels":[],"text":[]}', tsv]) as run:
                result = station.analyze_photo(folder / "paper.jpg", ocr=True)
        self.assertEqual(result["text"], ["文字记录"])
        self.assertEqual(result["ocr"], {"engine": "tesseract-vertical", "total_lines": 1, "truncated": False})
        self.assertIn("chi_sim_vert", run.call_args.args[0])

    def test_visible_horizontal_text_does_not_invoke_fallback(self):
        raw = '{"labels":[],"text":["横排文字"]}'.encode()
        with patch.object(station, "run", return_value=raw), patch.object(station, "vertical_text") as vertical:
            self.assertEqual(station.analyze_photo(Path("paper.jpg"), ocr=True)["text"], ["横排文字"])
        vertical.assert_not_called()


class UsbBridgeTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        server = HTTPServer(("127.0.0.1", 0), handler_for(station, "unit-test"))
        self.addCleanup(server.server_close)
        self.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 3)
        self.addCleanup(server.shutdown)

    def request(self, command, token=None):
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=2)
        try:
            conn.request("POST", "/v1/command", command, headers)
            reply = conn.getresponse()
            return reply.status, json.loads(reply.read())
        finally:
            conn.close()

    def test_missing_or_wrong_token_does_not_reach_adb(self):
        with patch.object(station, "verify_usb") as verify:
            self.assertEqual(self.request("phone-status")[0], 401)
            self.assertEqual(self.request("phone-status", "invalid")[0], 401)
            verify.assert_not_called()

    def test_unknown_or_oversized_command_does_not_reach_adb(self):
        with patch.object(station, "verify_usb") as verify:
            self.assertEqual(self.request("reboot", "unit-test")[0], 400)
            self.assertEqual(self.request("x" * 33, "unit-test")[0], 400)
            verify.assert_not_called()

    def test_registered_action_uses_verified_transport(self):
        with patch.object(station, "verify_usb") as verify, patch.object(station, "intent") as intent:
            intent.return_value = "手机有响应。"
            self.assertEqual(self.request("phone-status", "unit-test"),
                             (200, {"ok": True, "message": "手机有响应。"}))
            verify.assert_called_once_with()
            intent.assert_called_once_with("手机状态")

    def test_usb_loss_does_not_call_intent(self):
        with patch.object(station, "verify_usb", side_effect=station.StationError("离线")), \
             patch.object(station, "intent") as intent:
            self.assertEqual(self.request("phone-status", "unit-test")[0], 503)
            intent.assert_not_called()


if __name__ == "__main__":
    unittest.main()
