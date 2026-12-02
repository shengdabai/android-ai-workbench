"""本地任务收查。不启动执行器，也不连接手机或模型。"""

import os
import re
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass


class TaskError(ValueError):
    pass


@dataclass(frozen=True)
class Receipt:
    id: str
    state: str
    output: str | None = None


class TaskStore:
    def __init__(self, directory):
        self.directory = directory

    @contextmanager
    def _transaction(self):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise TaskError("任务目录必须是当前用户的私有目录。")
        with closing(sqlite3.connect(self.directory / "tasks.sqlite3", timeout=5)) as db:
            db.execute("PRAGMA synchronous = FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS tasks (
                        id TEXT PRIMARY KEY,
                        operation TEXT NOT NULL,
                        input TEXT NOT NULL,
                        state TEXT NOT NULL,
                        output TEXT
                    )
                """)
                yield db

    @staticmethod
    def _validate_id(task_id):
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise TaskError("任务编号无效。")

    @staticmethod
    def _validate_text(text, limit):
        if not isinstance(text, str) or len(text) > limit or "\0" in text or not text.strip():
            raise TaskError("任务文字为空、无效或超过上限。")
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError:
            raise TaskError("任务文字编码无效。") from None
        if size > limit:
            raise TaskError("任务文字超过字节上限。")

    def submit(self, task_id, operation, text):
        self._validate_id(task_id)
        if operation not in ("summary", "todos"):
            raise TaskError("不支持该任务类型。")
        self._validate_text(text, 8192)
        with self._transaction() as db:
            db.execute("INSERT INTO tasks VALUES (?, ?, ?, 'queued', NULL) ON CONFLICT(id) DO NOTHING",
                       (task_id, operation, text))
            row = db.execute("SELECT operation, input, state, output FROM tasks WHERE id = ?",
                             (task_id,)).fetchone()
            if row[:2] != (operation, text):
                raise TaskError("任务编号已绑定到其他内容。")
            return Receipt(task_id, *row[2:])

    def get(self, task_id):
        self._validate_id(task_id)
        with self._transaction() as db:
            row = db.execute("SELECT state, output FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return Receipt(task_id, *row) if row is not None else None

    def claim(self, task_id):
        """只领取一次。提交处理状态后才返回输入，重连不会重新领取。"""
        self._validate_id(task_id)
        with self._transaction() as db:
            changed = db.execute("UPDATE tasks SET state = 'processing' WHERE id = ? AND state = 'queued'",
                                 (task_id,))
            if changed.rowcount != 1:
                return None
            return db.execute("SELECT operation, input FROM tasks WHERE id = ?", (task_id,)).fetchone()

    def finish(self, task_id, state, output=None):
        self._validate_id(task_id)
        if state == "succeeded":
            self._validate_text(output, 16384)
        elif state not in ("failed", "unknown") or output is not None:
            raise TaskError("任务终态无效。")
        with self._transaction() as db:
            changed = db.execute("UPDATE tasks SET state = ?, output = ? WHERE id = ? AND state = 'processing'",
                                 (state, output, task_id))
            if changed.rowcount != 1:
                raise TaskError("任务不在处理中，未修改原记录。")
            return Receipt(task_id, state, output)
