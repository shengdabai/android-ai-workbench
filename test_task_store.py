import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import station
import usb_bridge
from task_store import TaskError, TaskStore


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "tasks"
        self.store = TaskStore(self.path)
        self.id = "a" * 32

    def test_cli_submit_and_status_stay_local(self):
        with patch.object(station, "STATE", self.path.parent / "station-state"), \
             patch.object(station, "adb", side_effect=AssertionError("unexpected USB call")):
            for args in [("task-submit", self.id, "summary"), ("task-status", self.id)]:
                with patch.object(station.sys, "argv", ["station.py", *args]), \
                     patch.object(station.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"synthetic"))), \
                     patch.object(station.os, "umask"), redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(station.main(), 0)
                self.assertEqual(json.loads(output.getvalue()), {"id": self.id, "state": "queued", "output": None})
        self.assertNotIn(b"task-submit", usb_bridge.routes(station))
        self.assertNotIn(b"task-status", usb_bridge.routes(station))

    def test_submit_is_idempotent_and_conflicts_do_not_overwrite(self):
        first = self.store.submit(self.id, "summary", "合成内容")
        self.assertEqual(first, TaskStore(self.path).submit(self.id, "summary", "合成内容"))
        self.assertEqual(first.state, "queued")
        self.assertIsNone(self.store.get("b" * 32))
        for operation, text in [("todos", "合成内容"), ("summary", "不同内容")]:
            with self.assertRaises(TaskError):
                self.store.submit(self.id, operation, text)
        self.assertEqual(self.store.get(self.id), first)

    def test_concurrent_submits_and_claims(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            submitted = list(pool.map(lambda _: self.store.submit(self.id, "todos", "合成输入"), range(16)))
            claimed = list(pool.map(lambda _: self.store.claim(self.id), range(16)))
        self.assertTrue(all(receipt == submitted[0] for receipt in submitted))
        self.assertEqual([item for item in claimed if item is not None], [("todos", "合成输入")])

    def test_failed_commit_does_not_publish_uncommitted_transition(self):
        self.store.submit(self.id, "summary", "合成输入")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with self.store._transaction() as db:
                db.execute("UPDATE tasks SET state = 'processing' WHERE id = ?", (self.id,))
                raise RuntimeError("interrupted before commit")
        reopened = TaskStore(self.path)
        self.assertEqual(reopened.get(self.id).state, "queued")
        self.assertEqual(reopened.claim(self.id), ("summary", "合成输入"))

    def test_lost_response_does_not_requeue_started_work(self):
        self.store.submit(self.id, "summary", "合成输入")
        self.store.claim(self.id)
        reopened = TaskStore(self.path)
        self.assertEqual(reopened.submit(self.id, "summary", "合成输入").state, "processing")
        self.assertIsNone(reopened.claim(self.id))
        self.assertEqual(reopened.finish(self.id, "unknown").state, "unknown")
        self.assertIsNone(reopened.claim(self.id))
        with self.assertRaises(TaskError):
            reopened.finish(self.id, "succeeded", "不应覆盖未知结果")

    def test_result_is_durable_and_not_replaceable(self):
        self.store.submit(self.id, "summary", "合成输入")
        with self.assertRaises(TaskError):
            self.store.finish(self.id, "succeeded", "尚未领取")
        self.store.claim(self.id)
        self.store.finish(self.id, "succeeded", "合成结果")
        result = TaskStore(self.path).get(self.id)
        self.assertEqual((result.state, result.output), ("succeeded", "合成结果"))
        with self.assertRaises(TaskError):
            self.store.finish(self.id, "failed")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)

    def test_rejects_malformed_or_oversized_requests(self):
        for args in [("../a", "summary", "x"), (self.id, "shell", "x"),
                     (self.id, "summary", "\x00"), (self.id, "summary", " "),
                     (self.id, "summary", "中" * 8192), (self.id, "summary", "\ud800")]:
            with self.subTest(args=args[:2]), self.assertRaises(TaskError):
                self.store.submit(*args)
        self.assertIsNone(self.store.get(self.id))
