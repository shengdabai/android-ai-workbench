import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import diagnostics


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="wb-test-diagnostics-")
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.state = self.parent / "state"

    def record(self, index):
        diagnostics.record(self.state, "station", "note", "saved", event_id=f"{index:032x}",
                           error_type="RuntimeError")

    def test_private_permissions_and_newest_first(self):
        self.record(1)
        self.record(2)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        for name in (diagnostics.ACTIVE_LOG, diagnostics.LOCK_FILE):
            self.assertEqual(stat.S_IMODE((self.state / name).stat().st_mode), 0o600)
        rows = diagnostics.recent(self.state, 2)
        self.assertEqual([row["event_id"] for row in rows], [f"{2:032x}", f"{1:032x}"])
        self.assertEqual(rows[0]["error_type"], "RuntimeError")
        self.assertTrue(rows[0]["timestamp"].endswith("+08:00"))

    def test_invalid_metadata_is_never_written(self):
        diagnostics.record(self.state, "station", "literal user text", "saved")
        self.assertFalse(self.state.exists())
        diagnostics.record(self.state, "desk", "bridge", "deferred", event_id="/private/path",
                           error_type="RuntimeError: bearer material")
        self.assertEqual(set(diagnostics.recent(self.state, 1)[0]),
                         {"timestamp", "component", "phase", "result"})

    def test_rotation_bounds_files_and_keeps_newest_rows(self):
        with patch.object(diagnostics, "MAX_LOG_BYTES", 420):
            for index in range(18):
                self.record(index)
            active = self.state / diagnostics.ACTIVE_LOG
            previous = self.state / diagnostics.PREVIOUS_LOG
            for path in (active, previous):
                self.assertLessEqual(path.stat().st_size, 420)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual({p.name for p in self.state.iterdir()},
                             {diagnostics.ACTIVE_LOG, diagnostics.PREVIOUS_LOG, diagnostics.LOCK_FILE})
            rows = diagnostics.recent(self.state, 10)
            indexes = [int(row["event_id"], 16) for row in rows]
            self.assertGreater(len(indexes), 1)
            self.assertEqual(indexes, list(range(17, 17 - len(indexes), -1)))

    def test_ignores_corrupt_and_unsafe_records(self):
        self.record(1)
        valid = diagnostics.recent(self.state, 1)[0]
        extra = dict(valid, transcript="private text")
        invalid = dict(valid, component="/unexpected/path")
        with (self.state / diagnostics.ACTIVE_LOG).open("ab") as stream:
            for value in (extra, invalid):
                stream.write((json.dumps(value) + "\n").encode())
            stream.write(b'{"incomplete"')
        self.record(2)
        self.assertEqual([row["event_id"] for row in diagnostics.recent(self.state, 10)],
                         [f"{2:032x}", f"{1:032x}"])

    def test_absent_log_read_does_not_create_files(self):
        self.assertEqual(diagnostics.recent(self.state, 10), [])
        self.assertFalse(self.state.exists())

    def test_rejects_symlink_without_reading_or_overwriting_target(self):
        self.record(1)
        active = self.state / diagnostics.ACTIVE_LOG
        unrelated = self.parent / "unrelated"
        active.rename(unrelated)
        original = unrelated.read_bytes()
        active.symlink_to(unrelated)
        self.record(2)
        self.assertEqual(diagnostics.recent(self.state, 10), [])
        self.assertEqual(unrelated.read_bytes(), original)

    def test_disk_error_does_not_interrupt_work(self):
        self.record(1)
        with patch.object(diagnostics, "_append", side_effect=OSError("disk unavailable")):
            self.record(2)
        self.assertEqual([row["event_id"] for row in diagnostics.recent(self.state, 10)],
                         [f"{1:032x}"])

    def test_processes_share_one_log(self):
        script = (
            "import diagnostics, sys; from pathlib import Path\n"
            "state = Path(sys.argv[1]); index = int(sys.argv[2])\n"
            "for event in range(index, index + 15):\n"
            "    diagnostics.record(state, 'station', 'note', 'saved', event_id=f'{event:032x}')\n"
        )
        with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.state), "0"]) as first:
            result = subprocess.run([sys.executable, "-B", "-c", script, str(self.state), "15"],
                                    timeout=10, check=False)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(first.wait(timeout=10), 0)
        rows = diagnostics.recent(self.state, 30)
        self.assertEqual(len(rows), 30)
        self.assertEqual({int(row["event_id"], 16) for row in rows}, set(range(30)))


if __name__ == "__main__":
    unittest.main()
