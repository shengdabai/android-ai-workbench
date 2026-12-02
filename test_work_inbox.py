import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import diagnostics
import station
import work_inbox


class WorkInboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.directory = self.state / "inbox"
        override = patch.object(station, "STATE", self.state)
        override.start()
        self.addCleanup(override.stop)

    def test_voice_prefix_preserves_content_and_distinguishes_topics(self):
        station.intent("记录选题：小团队如何做离线 OCR？", source="voice", event_id="a" * 32)
        paths = work_inbox.entries(self.directory)
        entry = json.loads(paths[0].read_text())
        self.assertEqual(entry["kind"], "idea")
        self.assertEqual(entry["content"], "小团队如何做离线 OCR？")
        self.assertEqual(entry["source"], "voice")
        self.assertEqual(stat.S_IMODE(paths[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)

    def test_text_receipt_is_sent_after_save_and_dequeue_and_not_by_quick_status(self):
        event_id = "e" * 32
        name = f"text-{event_id}.json"
        quick = "quick-" + "f" * 32 + ".json"
        removed = []
        displayed = []

        def dequeue(*args):
            self.assertTrue((self.directory / f"{event_id}.json").is_file())
            removed.append(args[-1])

        def deliver(**fields):
            self.assertIn(station.FILES + "/" + name, removed)
            displayed.append(fields)

        with patch.object(station, "read_event", side_effect=[b'{"kind":"note","text":"synthetic"}',
                                                              b'{"command":"inbox-count"}']), \
             patch.object(station, "checked_exec", side_effect=dequeue), \
             patch.object(station, "display", side_effect=deliver):
            station.handle_events([quick, name], set())
        self.assertEqual(displayed[0]["inbox_receipt"], f"received:{event_id}")
        self.assertNotIn("synthetic", displayed[0]["message"])
        self.assertNotIn("inbox_receipt", displayed[1])

    def test_text_dequeue_can_succeed_without_phone_receipt(self):
        event_id = "d" * 32
        name = f"text-{event_id}.json"
        with patch.object(station, "read_event", return_value=b'{"kind":"note","text":"synthetic"}'), \
             patch.object(station, "checked_exec") as dequeue, \
             patch.object(station, "display", side_effect=station.StationError("USB disconnected")):
            station.handle_events([name], set())
        dequeue.assert_called_once_with("rm", "-f", station.FILES + "/" + name)
        self.assertEqual(len(work_inbox.records(self.directory)), 1)
        row = diagnostics.recent(self.state, 1)[0]
        self.assertEqual((row["phase"], row["result"]), ("receipt", "unavailable"))

    def test_offline_scan_without_text_is_saved_and_acknowledged_once(self):
        name = "scan-" + "1" * 32 + ".jpg"
        photo = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
        with patch.object(station, "read_scan", return_value=photo) as transfer, \
             patch.object(station, "analyze_photo", return_value={"text": []}) as recognize, \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display") as display:
            station.handle_events([name], {name})
            self.assertIn("未识别到文字", display.call_args.kwargs["message"])
            station.handle_events([name], {name})
            self.assertEqual(ack.call_count, 2)
            self.assertEqual(diagnostics.recent(self.state, 1)[0]["result"], "already_saved")
            row, = work_inbox.records(self.directory)
            attachment = Path(row["attachment"])
            self.assertEqual(attachment.read_bytes(), photo)
            self.assertEqual(row["ocr"]["total_lines"], 0)
            transfer.assert_called_once()
            recognize.assert_called_once()

            attachment.write_bytes(b"truncated")
            held = set()
            station.handle_events([name], {name}, held)
            self.assertEqual(held, {name})
            self.assertEqual(ack.call_count, 2)

    def test_failed_scan_retries_staged_original_and_regular_events_take_priority(self):
        name = "scan-" + "2" * 32 + ".jpg"
        other_scan = "scan-" + "3" * 32 + ".jpg"
        note = "text-" + "4" * 32 + ".json"
        photo = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
        with patch.object(station, "read_scan", return_value=photo) as transfer, \
             patch.object(station, "read_event", return_value=b'{"kind":"note","text":"test note"}'), \
             patch.object(station, "analyze_photo", side_effect=[station.StationError("OCR timeout"),
                                                                 {"text": ["文件内容"]}]), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display"):
            held = set()
            station.handle_events([note, other_scan, name], {note, other_scan, name}, held)
            self.assertEqual(held, {name})
            ack.assert_called_once_with("rm", "-f", f"{station.FILES}/{note}")
            self.assertEqual(transfer.call_count, 1)

            station.handle_events([name], {name})
            transfer.assert_called_once()
            self.assertEqual(ack.call_args.args, ("rm", "-f", f"{station.FILES}/{name}"))
            row, = work_inbox.records(self.directory, kind="ocr")
            self.assertEqual(row["content"], "文件内容")
            self.assertEqual(Path(row["attachment"]).read_bytes(), photo)

    def test_incomplete_and_oversized_scan_transfers_are_rejected(self):
        photo = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
        correct = str(len(photo)).encode() + b"\n" + photo
        with patch.object(station, "checked_exec", return_value=correct):
            self.assertEqual(station.read_scan("/test/scan.jpg", None), photo)
        for invalid in (correct[:-1], b"12582913\n", correct[:-2] + b"xx"):
            with self.subTest(payload_length=len(invalid)), \
                 patch.object(station, "checked_exec", return_value=invalid):
                with self.assertRaises(station.InvalidScan):
                    station.read_scan("/test/scan.jpg", None)

    def test_scan_ack_waits_for_successful_disk_sync_even_after_record_exists(self):
        event_id = "7" * 32
        name = f"scan-{event_id}.jpg"
        photo = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
        sync = station.sync_scan_commit
        with patch.object(station, "read_scan", return_value=photo) as transfer, \
             patch.object(station, "analyze_photo", return_value={"text": ["test"]}) as recognize, \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display"):
            with patch.object(station, "sync_scan_commit", side_effect=OSError("disk sync failed")):
                held = set()
                station.handle_events([name], {name}, held)
                self.assertEqual(held, {name})
                ack.assert_not_called()
            entry = self.directory / f"{event_id}.json"
            saved = entry.read_bytes()
            attachment = self.state / "photos" / f"wb-{name}"
            self.assertEqual(work_inbox.read_record(entry)["attachment"], str(attachment.resolve()))
            with patch.object(station, "sync_scan_commit", wraps=sync) as committed:
                ack.side_effect = lambda *_: committed.assert_called_once_with(attachment, entry)
                station.handle_events([name], {name})
                ack.assert_called_once_with("rm", "-f", f"{station.FILES}/{name}")
            self.assertEqual(entry.read_bytes(), saved)
            self.assertEqual(attachment.read_bytes(), photo)
            transfer.assert_called_once()
            recognize.assert_called_once()

    def test_invalid_staged_scan_recovers_from_the_phone_before_ocr(self):
        event_id = "8" * 32
        name = f"scan-{event_id}.jpg"
        path = self.state / "photos" / f"wb-{name}"
        path.parent.mkdir()
        path.write_bytes(b"truncated")
        photo = b"\xff\xd8" + b"x" * 1200 + b"\xff\xd9"
        with patch.object(station, "read_scan", return_value=photo), \
             patch.object(station, "analyze_photo", return_value={"text": ["test"]}), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display"):
            station.handle_events([name], {name})
        self.assertEqual(path.read_bytes(), photo)
        rejected, = path.parent.glob(".*.invalid")
        self.assertEqual(rejected.read_bytes(), b"truncated")
        ack.assert_called_once_with("rm", "-f", f"{station.FILES}/{name}")

    def test_scan_ack_error_does_not_make_new_commands_stale(self):
        scan = "scan-" + "5" * 32 + ".jpg"
        quick = "quick-" + "6" * 32 + ".json"
        held = set()
        with patch.object(station, "consume_scan", return_value=("saved", False)) as ingest, \
             patch.object(station, "usb_transport", return_value="25"), \
             patch.object(station, "checked_exec", side_effect=[station.StationError("file busy"), b""]) as ack, \
             patch.object(station, "read_event", return_value=b'{"command":"inbox-count"}'), \
             patch.object(station, "display") as display:
            station.handle_events([scan], set(), held, transport="25")
            self.assertEqual(held, {scan})
            station.handle_events([quick, scan], set(), held, transport="25")
        ingest.assert_called_once()
        self.assertEqual(ack.call_args.args, ("rm", "-f", f"{station.FILES}/{quick}"))
        self.assertIn("有 0 条记录", display.call_args.kwargs["message"])

    def test_empty_note_is_rejected(self):
        with self.assertRaises(station.StationError):
            station.intent("记一条。")
        self.assertEqual(work_inbox.entries(self.directory), [])

    def test_identical_event_writes_once_and_conflict_preserves_original(self):
        first = station.save_note("测试", "note", "voice", "b" * 32)
        self.assertEqual(first, station.save_note("测试", "note", "voice", "b" * 32))
        with self.assertRaises(work_inbox.InboxError):
            station.save_note("其他内容", "note", "voice", "b" * 32)
        self.assertEqual(len(work_inbox.entries(self.directory)), 1)
        self.assertEqual(json.loads(first.read_text())["content"], "测试")

    def test_ocr_keeps_attachment_and_does_not_write_blank(self):
        path = self.state / "sample.jpg"
        with patch.object(station, "analyze_photo", return_value={"text": ["  资料  ", " ", "More"]}):
            result = station.store_ocr(path)
        entry = json.loads(result.read_text())
        self.assertEqual(entry["attachment"], str(path.resolve()))
        self.assertEqual(entry["content"], "资料\nMore")
        with patch.object(station, "analyze_photo", return_value={"text": [" "], "qr_codes": None}):
            with self.assertRaisesRegex(station.StationError, "未识别到文字"):
                station.store_ocr(path)

    def test_qr_only_scan_is_saved_and_searchable_without_rendering_active_content(self):
        url = "https://example.invalid/reading-card\n# not a heading\u202e\x1b literal \\u202e"
        photo = self.state / "photo.jpg"
        with patch.object(station, "analyze_photo", return_value={"text": [], "qr_codes": [url]}):
            entry = station.store_ocr(photo, "9" * 32)
        row, = work_inbox.records(self.directory, query="reading-card")
        self.assertEqual(row["qr_codes"], [url])
        self.assertEqual(row["attachment"], str(photo.resolve()))
        self.assertEqual(work_inbox.read_record(entry), row)
        self.assertIn("1 个二维码", station.ocr_receipt(row))
        self.assertNotIn("example.invalid", station.ocr_receipt(row))
        exported = work_inbox.markdown([row])
        self.assertIn("    https://example.invalid/reading-card\\n# not a heading\\u202e\\u001b literal \\\\u202e", exported)
        self.assertNotIn("\n# not a heading", exported)
        self.assertNotIn("\x1b", exported)

    def test_qr_does_not_use_ocr_character_budget_or_break_blank_legacy_behavior(self):
        text = "字" * work_inbox.MAX_CONTENT_CHARS
        result = {"text": [text], "qr_codes": ["otpauth://totp/example?secret=SAMPLE"]}
        with patch.object(station, "analyze_photo", return_value=result):
            entry = station.store_ocr(self.state / "photo.jpg")
        row = work_inbox.read_record(entry)
        self.assertEqual(row["content"], text)
        self.assertFalse(row["ocr"]["truncated"])
        self.assertIn("1 个二维码", station.ocr_receipt(row))
        with patch.object(station, "analyze_photo", return_value={"text": ["ok"], "qr_codes": ["x" * 5000]}):
            with self.assertRaises(station.StationError):
                station.store_ocr(self.state / "photo.jpg")
        self.assertEqual(len(work_inbox.entries(self.directory)), 1)

    def test_quick_request_is_fixed_and_rejects_extra_fields(self):
        name = "quick-" + "c" * 32 + ".json"
        self.assertEqual(station.consume_event(name, b'{"command":"inbox-count"}'),
                         "Mac 工作收件箱有 0 条记录。")
        with self.assertRaisesRegex(station.StationError, "未登记"):
            station.consume_event(name, b'{"command":"reboot"}')
        with self.assertRaisesRegex(station.StationError, "格式无效"):
            station.consume_event(name, b'{"command":"quota","args":["fake"]}')

    def test_expired_commands_are_dropped_but_offline_notes_are_saved(self):
        note = "note-" + "d" * 32 + ".m4a"
        command = "quick-" + "e" * 32 + ".json"
        with patch.object(station, "checked_exec", return_value=b"recording") as exec_checked, \
             patch.object(station, "display"), \
             patch("providers.transcribe", return_value="用户的语音笔记"):
            station.handle_events([note, command], {note, command})
            operations = [call.args[0] for call in exec_checked.call_args_list]
            self.assertEqual(operations, ["rm", "/system/bin/sh", "rm"])
        entry = json.loads(work_inbox.entries(self.directory)[0].read_text())
        self.assertEqual(entry["content"], "用户的语音笔记")

    def test_transport_failure_does_not_remove_recording(self):
        note = "note-" + "f" * 32 + ".m4a"
        with patch.object(station, "checked_exec", side_effect=station.StationError("USB 断开")) as exec_checked, \
             patch.object(station, "display") as display:
            with self.assertRaisesRegex(station.StationError, "USB 断开"):
                station.handle_events([note], set())
        self.assertEqual(exec_checked.call_count, 1)
        self.assertEqual(exec_checked.call_args.args[-2], station.FILES + "/" + note)
        display.assert_not_called()

    def test_local_write_failure_preserves_note(self):
        name = "note-" + "1" * 32 + ".m4a"
        held = set()
        with patch.object(station, "checked_exec", return_value=b"recording") as exec_checked, \
             patch.object(station, "display"), patch.object(station, "consume_event", side_effect=OSError("磁盘不可写")):
            station.handle_events([name], set(), held)
            station.handle_events([name], set(), held)
            self.assertEqual(exec_checked.call_count, 1)
        self.assertEqual(exec_checked.call_args.args[-2], station.FILES + "/" + name)
        self.assertEqual(held, {name})

    def test_committed_note_is_acknowledged_without_reading_or_transcribing_again(self):
        event_id = "2" * 32
        name = f"note-{event_id}.m4a"
        with patch.object(station, "read_event", return_value=b"recording") as read, \
             patch.object(station, "checked_exec", side_effect=[station.StationError("确认中断"), b""]) as ack, \
             patch.object(station, "display"), \
             patch("providers.transcribe", side_effect=["首版速记", RuntimeError("ASR 不可用")]) as transcribe:
            with self.assertRaisesRegex(station.StationError, "确认中断"):
                station.handle_events([name], set())
            station.handle_events([name], {name})
        read.assert_called_once()
        transcribe.assert_called_once()
        self.assertEqual(ack.call_count, 2)
        rows = work_inbox.records(self.directory)
        self.assertEqual([row["content"] for row in rows], ["首版速记"])
        self.assertEqual(diagnostics.recent(self.state, 1)[0]["result"], "already_saved")

    def test_oversized_note_stays_on_phone_and_is_not_presented_as_retryable(self):
        name = "note-" + "3" * 32 + ".m4a"
        held = set()
        with patch.object(station, "read_event", return_value=b"x" * (station.MAX_AUDIO_BYTES + 1)), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display") as display, \
             patch("providers.transcribe") as transcribe:
            station.handle_events([name], set(), held)
        self.assertEqual(held, {name})
        ack.assert_not_called()
        transcribe.assert_not_called()
        self.assertIn("超过 2 MB", display.call_args.kwargs["message"])
        self.assertNotIn("重启", display.call_args.kwargs["message"])

    def test_unexpected_audio_failure_does_not_block_other_events_or_log_transcript(self):
        note = "note-" + "4" * 32 + ".m4a"
        quick = "quick-" + "5" * 32 + ".json"
        held = set()
        with patch.object(station, "read_event", side_effect=[b"sample", b'{"command":"inbox-count"}']), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display") as display, \
             patch("providers.transcribe", side_effect=RuntimeError("PRIVATE_TRANSCRIPT")):
            station.handle_events([quick, note], set(), held)
        self.assertEqual(held, {note})
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + quick)
        self.assertIn("有 0 条记录", display.call_args.kwargs["message"])
        rows = diagnostics.recent(self.state, 5)
        self.assertTrue(any(row.get("error_type") == "RuntimeError" for row in rows))
        self.assertNotIn("PRIVATE_TRANSCRIPT", json.dumps(rows))

    def test_failed_phone_receipt_does_not_discard_later_command(self):
        first, second = (f"quick-{character * 32}.json" for character in "bc")
        with patch.object(station, "read_event", return_value=b'{"command":"inbox-count"}'), \
             patch.object(station, "checked_exec") as ack, \
             patch.object(station, "display", side_effect=[station.StationError("显示失败"), None]):
            station.handle_events([second, first], set())
        self.assertEqual([call.args[-1] for call in ack.call_args_list],
                         [station.FILES + "/" + name for name in (first, second)])
        rows = diagnostics.recent(self.state, 4)
        self.assertEqual(rows[0]["result"], "processed")
        self.assertEqual(rows[1]["phase"], "receipt")
        self.assertEqual(rows[1]["result"], "unavailable")

    def test_corrupt_note_record_is_held_without_reading_phone_audio(self):
        event_id = "6" * 32
        self.directory.mkdir(mode=0o700)
        broken = self.directory / f"{event_id}.json"
        name = f"note-{event_id}.m4a"
        blank = json.dumps({"id": event_id, "kind": "note", "source": "voice",
                            "content": " ", "timestamp": "2026-11-12T13:30:00+08:00"}).encode()
        for payload in (b"broken", blank):
            with self.subTest(payload=payload):
                broken.write_bytes(payload)
                held = set()
                with patch.object(station, "read_event") as read, patch.object(station, "display"):
                    station.handle_events([name], set(), held)
                self.assertEqual(held, {name})
                read.assert_not_called()
                self.assertEqual(broken.read_bytes(), payload)

    def test_old_voice_intent_does_not_run_after_mid_transcription_reconnect(self):
        name = "voice-" + "7" * 32 + ".m4a"
        with patch.object(station, "read_event", return_value=b"recording"), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "intent") as intent, \
             patch.object(station, "usb_transport", return_value="replacement"), \
             patch("providers.transcribe", return_value="打开电视"):
            with self.assertRaises(station.EventTransportError):
                station.handle_events([name], set(), transport="old")
        intent.assert_not_called()
        ack.assert_not_called()

    def test_old_voice_intent_cannot_wake_tv_after_reconnect_during_power_check(self):
        name = "voice-" + "9" * 32 + ".m4a"
        target = {"serial": "test-tv", "hardware_id": "test-hardware"}
        (self.state / "tv-target.json").write_text(json.dumps(target))
        with patch.object(station, "read_event", return_value=b"recording"), \
             patch.object(station, "checked_exec") as ack, \
             patch.object(station, "usb_transport", side_effect=["old", "replacement"]), \
             patch("providers.transcribe", return_value="打开电视"), \
             patch.object(station, "tv_target", return_value=target["serial"]), \
             patch.object(station, "tv_hardware_id", return_value=target["hardware_id"]), \
             patch.object(station, "run", return_value=b"mWakefulness=Asleep") as run:
            with self.assertRaises(station.EventTransportError):
                station.handle_events([name], set(), transport="old")
        self.assertEqual(run.call_args.args[0][-2:], ["dumpsys", "power"])
        self.assertEqual(run.call_count, 1)
        ack.assert_not_called()

    def test_ocr_resume_uses_original_and_never_captures_on_reconnect(self):
        event_id = "8" * 32
        name = f"quick-{event_id}.json"
        held = set()

        def capture(_camera, output, **_kwargs):
            output.write_bytes(b"original JPEG")
            return output

        with patch.object(station, "read_event", return_value=b'{"command":"ocr-inbox"}'), \
             patch.object(station, "capture", side_effect=capture) as camera, \
             patch.object(station, "analyze_photo", side_effect=[
                 station.StationError("Vision 超时"),
                 {"text": ["恢复原图"], "ocr": {"total_lines": 1, "truncated": False, "processed_max_edge": 2592}},
             ]), patch.object(station, "checked_exec") as ack, patch.object(station, "display"):
            station.handle_events([name], set(), held)
            self.assertEqual(held, {name})
            station.handle_events([name], {name})
        camera.assert_called_once()
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + name)
        record = work_inbox.records(self.directory)[0]
        self.assertEqual(record["content"], "恢复原图")
        self.assertEqual(Path(record["attachment"]).read_bytes(), b"original JPEG")

    def test_spoken_ocr_retains_photo_and_resumes_without_replaying_voice(self):
        event_id = "a" * 32
        name = f"voice-{event_id}.m4a"
        held = set()

        def capture(_camera, output, **_kwargs):
            output.write_bytes(b"spoken OCR JPEG")
            return output

        with patch.object(station, "read_event", return_value=b"audio") as read, \
             patch("providers.transcribe", return_value="拍照识字") as transcribe, \
             patch.object(station, "capture", side_effect=capture) as camera, \
             patch.object(station, "analyze_photo", side_effect=[OSError("Vision failed"), {"text": ["恢复语音原图"]}]), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display"):
            station.handle_events([name], set(), held)
            self.assertEqual(held, {name})
            station.handle_events([name], {name})
        read.assert_called_once()
        transcribe.assert_called_once()
        camera.assert_called_once()
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + name)
        record = work_inbox.records(self.directory)[0]
        self.assertEqual(record["content"], "恢复语音原图")
        self.assertEqual(Path(record["attachment"]).read_bytes(), b"spoken OCR JPEG")

    def test_ocr_truncation_is_saved_and_visible_in_export_and_receipt(self):
        result = {"text": ["字" * 12_005], "ocr": {"total_lines": 60, "truncated": True, "processed_max_edge": 2592}}
        with patch.object(station, "analyze_photo", return_value=result):
            output = station.store_ocr(self.state / "photo.jpg")
        record = work_inbox.read_record(output)
        self.assertEqual(len(record["content"]), work_inbox.MAX_CONTENT_CHARS)
        self.assertEqual(record["ocr"]["total_lines"], 60)
        self.assertTrue(record["ocr"]["truncated"])
        self.assertIn("部分识别文字", station.ocr_receipt(record))
        self.assertIn("已截断", work_inbox.markdown([record]))

    def test_zero_exit_truncated_adb_payload_is_not_accepted(self):
        with patch.object(station, "adb", return_value=b"partial recording"):
            with self.assertRaisesRegex(station.StationError, "未确认文件操作"):
                station.checked_exec("cat", "test.m4a")

    def test_records_filter_before_limit_and_ignore_case(self):
        station.save_note("Android 选题", "idea", "manual")
        station.save_note("一般速记", "note", "manual")
        rows = work_inbox.records(self.directory, limit=1, kind="idea", query=" android ")
        self.assertEqual([row["content"] for row in rows], ["Android 选题"])
        self.assertIn("速记 1，选题 1，识字 0", station.inbox_status())

    def test_atomic_export_does_not_overwrite(self):
        export = self.state / "export.md"
        station.save_new(export, b"existing")
        with self.assertRaises(FileExistsError):
            station.save_new(export, b"new data")
        self.assertEqual(export.read_bytes(), b"existing")
        self.assertEqual(list(self.state.glob(".wb-write-*")), [])

    def test_markdown_renders_user_text_as_text(self):
        result = station.save_note("<img src=malicious>\n# a heading", "note", "manual")
        text = work_inbox.markdown([json.loads(result.read_text())])
        self.assertIn("    <img src=malicious>\n    # a heading", text)


class TextInboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.directory = self.state / "inbox"
        override = patch.object(station, "STATE", self.state)
        override.start()
        self.addCleanup(override.stop)

    @staticmethod
    def payload(kind, text):
        return json.dumps({"kind": kind, "text": text}, ensure_ascii=False).encode("utf-8")

    def run_events(self, names, payloads, stale=()):
        held = set()
        with patch.object(station, "read_event", side_effect=list(payloads)) as read, \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display") as display:
            station.handle_events(names, set(stale), held)
        return held, read, ack, display

    def test_text_note_and_idea_saved_with_exact_id_kind_and_manual_source(self):
        note_id, idea_id = "1" * 32, "2" * 32
        names = [f"text-{idea_id}.json", f"text-{note_id}.json"]
        held, read, ack, _ = self.run_events(
            names, [self.payload("note", "  买牛奶\n明天  "), self.payload("idea", "离线 OCR 选题")])
        self.assertEqual(held, set())
        for call in read.call_args_list:
            self.assertEqual(call.kwargs["limit"], station.MAX_TEXT_BYTES)
        self.assertEqual(sorted(call.args[-1] for call in ack.call_args_list),
                         sorted(station.FILES + "/" + name for name in names))
        note = work_inbox.read_record(self.directory / f"{note_id}.json")
        idea = work_inbox.read_record(self.directory / f"{idea_id}.json")
        self.assertEqual((note["id"], note["kind"], note["source"], note["content"]),
                         (note_id, "note", "manual", "买牛奶\n明天"))
        self.assertEqual((idea["id"], idea["kind"], idea["source"]), (idea_id, "idea", "manual"))

    def test_stale_offline_text_is_still_consumed(self):
        name = "text-" + "3" * 32 + ".json"
        held, read, ack, _ = self.run_events([name], [self.payload("note", "离线写的")], stale=[name])
        read.assert_called_once()
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + name)
        self.assertEqual(work_inbox.records(self.directory)[0]["content"], "离线写的")

    def test_read_event_uses_checked_dd_with_8193_byte_bound(self):
        with patch.object(station, "checked_exec", return_value=b"{}") as exec_checked:
            station.read_event("/remote/text.json", False, limit=station.MAX_TEXT_BYTES)
        args = exec_checked.call_args.args
        self.assertIn("dd", args[2])
        self.assertEqual(args[-1], "8193")

    def test_malformed_payloads_are_retained_without_logging_content(self):
        secret = "PRIVATE_NOTE_CONTENT"
        bad = {
            "duplicate": ('{"kind":"note","text":"%s","text":"x"}' % secret).encode(),
            "duplicate_kind": ('{"kind":"note","kind":"idea","text":"%s"}' % secret).encode(),
            "invalid_utf8": b'{"kind":"note","text":"\xff\xfe' + secret.encode() + b'"}',
            "encoded_surrogate": b'{"kind":"note","text":"\xed\xa0\x80' + secret.encode() + b'"}',
            "escaped_unpaired_surrogate": ('{"kind":"note","text":"%s\\ud800"}' % secret).encode(),
            "low_surrogate": ('{"kind":"note","text":"\\udc00%s"}' % secret).encode(),
            "nul": ('{"kind":"note","text":"%s\\u0000"}' % secret).encode(),
            "blank": b'{"kind":"note","text":" \\n\\t "}',
            "empty": b'{"kind":"note","text":""}',
            "overlong": self.payload("note", secret + "x" * station.MAX_TEXT_BYTES),
            "overlong_text": self.payload("note", "x" * (station.MAX_TEXT_UNITS + 1)),
            "overlong_emoji": self.payload("note", "\U0001F600" * (station.MAX_TEXT_UNITS // 2 + 1)),
            "extra_field": ('{"kind":"note","text":"%s","source":"voice"}' % secret).encode(),
            "missing_kind": ('{"text":"%s"}' % secret).encode(),
            "ocr_kind": self.payload("ocr", secret),
            "non_string_text": b'{"kind":"note","text":["x"]}',
            "not_object": b'["note"]',
            "bom": b"\xef\xbb\xbf" + self.payload("note", secret),
            "utf16": json.dumps({"kind": "note", "text": secret}).encode("utf-16"),
            "trailing": self.payload("note", secret) + b"x",
        }
        for label, data in bad.items():
            with self.subTest(label):
                name = f"text-{label.encode().hex()[:32].ljust(32, 'a')}.json"
                self.assertTrue(station.TEXT_NOTE.fullmatch(name))
                held, _, ack, display = self.run_events([name], [data])
                self.assertEqual(held, {name})
                ack.assert_not_called()
                self.assertNotIn(secret, display.call_args.kwargs["message"])
        self.assertEqual(work_inbox.entries(self.directory), [])
        self.assertNotIn(secret, json.dumps(diagnostics.recent(self.state, 100), ensure_ascii=False))

    def test_valid_surrogate_pair_and_exact_byte_bound_are_accepted(self):
        name = "text-" + "4" * 32 + ".json"
        emoji = b'{"kind":"idea","text":"\\ud83d\\ude00 ok"}'
        held, *_ = self.run_events([name], [emoji])
        self.assertEqual(held, set())
        self.assertEqual(work_inbox.records(self.directory)[0]["content"], "\U0001F600 ok")
        payload = self.payload("note", "x" * station.MAX_TEXT_UNITS)
        exact = payload.ljust(station.MAX_TEXT_BYTES, b" ")
        self.assertEqual(len(exact), station.MAX_TEXT_BYTES)
        self.assertEqual(station.parse_text_note(exact)[0], "note")

    def test_malformed_text_does_not_block_other_events(self):
        text = "text-" + "5" * 32 + ".json"
        quick = "quick-" + "6" * 32 + ".json"
        held, _, ack, display = self.run_events([quick, text], [b"broken", b'{"command":"inbox-count"}'])
        self.assertEqual(held, {text})
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + quick)
        self.assertIn("有 0 条记录", display.call_args.kwargs["message"])

    def test_storage_failure_retains_phone_file_and_continues(self):
        first, second = ("text-" + c * 32 + ".json" for c in "78")
        held = set()
        with patch.object(station, "read_event", side_effect=[self.payload("note", "甲"), self.payload("note", "乙")]), \
             patch.object(station, "checked_exec") as ack, patch.object(station, "display"), \
             patch.object(work_inbox, "save", side_effect=[OSError("磁盘不可写"), self.directory / "x.json"]):
            station.handle_events([second, first], set(), held)
        self.assertEqual(held, {first})
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + second)

    def test_identical_committed_text_is_acknowledged_without_overwrite(self):
        event_id = "9" * 32
        name = f"text-{event_id}.json"
        original = station.save_note("同一条", "idea", "manual", event_id)
        before = original.read_bytes()
        held, _, ack, _ = self.run_events([name], [self.payload("idea", "  同一条 ")])
        self.assertEqual(held, set())
        ack.assert_called_once_with("rm", "-f", station.FILES + "/" + name)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(diagnostics.recent(self.state, 1)[0]["result"], "already_saved")

    def test_conflicting_committed_text_retains_phone_file_and_original(self):
        event_id = "b" * 32
        name = f"text-{event_id}.json"
        original = station.save_note("原始内容", "note", "manual", event_id)
        before = original.read_bytes()
        conflicts = [self.payload("note", "不同内容"), self.payload("idea", "原始内容")]
        for data in conflicts:
            with self.subTest(data=data):
                held, _, ack, _ = self.run_events([name], [data])
                self.assertEqual(held, {name})
                ack.assert_not_called()
                self.assertEqual(original.read_bytes(), before)
        voice_id = "c" * 32
        station.save_note("原始内容", "note", "voice", voice_id)
        held, _, ack, _ = self.run_events([f"text-{voice_id}.json"], [self.payload("note", "原始内容")])
        self.assertEqual(held, {f"text-{voice_id}.json"})
        ack.assert_not_called()

    def test_text_listing_is_separate_from_audio_discard(self):
        listing = "\n".join(["text-" + "d" * 32 + ".json", "note-" + "e" * 32 + ".m4a", "other.txt"]).encode()
        with patch.object(station, "checked_exec", return_value=listing):
            self.assertEqual(station.pending_notes(), ["note-" + "e" * 32 + ".m4a"])
            self.assertEqual(station.pending_texts(), ["text-" + "d" * 32 + ".json"])
            self.assertIn("text-" + "d" * 32 + ".json", station.event_files())

    def test_consume_event_accepts_text_name(self):
        message = station.consume_event("text-" + "f" * 32 + ".json", self.payload("note", "直接"))
        self.assertIn("已存入", message)
        self.assertNotIn("直接", message)


if __name__ == "__main__":
    unittest.main()
