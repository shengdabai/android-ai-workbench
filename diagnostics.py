"""Bounded, local diagnostics for Android workbench event handling."""

from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import stat
from zoneinfo import ZoneInfo


MAX_LOG_BYTES = 256 * 1024
ACTIVE_LOG = "diagnostics.jsonl"
PREVIOUS_LOG = "diagnostics.previous.jsonl"
LOCK_FILE = "diagnostics.lock"
SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
EVENT_ID = re.compile(r"[a-f0-9]{32}")
ERROR_TYPE = re.compile(r"[A-Z][A-Za-z0-9_]{0,47}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+08:00")
REQUIRED_FIELDS = {"timestamp", "component", "phase", "result"}
OPTIONAL_FIELDS = {"event_id": EVENT_ID, "error_type": ERROR_TYPE}


def _matches(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _check_directory(state):
    details = state.lstat()
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.geteuid() or details.st_mode & 0o077:
        raise OSError("Workbench diagnostics directory is not private")


def _check_file(details):
    if (not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid()
            or details.st_nlink != 1 or details.st_mode & 0o077):
        raise OSError("Workbench diagnostics file is not private")


def _open_private(path, flags, mode):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _check_file(os.fstat(fd))
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _lock(state, *, write):
    _check_directory(state)
    flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY
    with _open_private(state / LOCK_FILE, flags, "r+b" if write else "rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield


def _append(state, encoded):
    if len(encoded) > MAX_LOG_BYTES:
        return
    active = state / ACTIVE_LOG
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT
    with _open_private(active, flags, "a+b") as stream:
        size = os.fstat(stream.fileno()).st_size
        separator = b""
        if size:
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                separator = b"\n"
        if size + len(separator) + len(encoded) <= MAX_LOG_BYTES:
            stream.write(separator + encoded)
            return
    previous = state / PREVIOUS_LOG
    try:
        _check_file(previous.lstat())
    except FileNotFoundError:
        pass
    os.replace(active, previous)
    with _open_private(active, flags, "a+b") as stream:
        stream.write(encoded)


def record(
    state: Path,
    component: str,
    phase: str,
    result: str,
    *,
    event_id: str | None = None,
    error_type: str | None = None,
) -> None:
    """Record only diagnostic codes. A disk error must not interrupt an event."""
    if not all(_matches(value, CODE) for value in (component, phase, result)):
        return
    entry = {
        "timestamp": datetime.now(SHANGHAI).isoformat(timespec="seconds"),
        "component": component,
        "phase": phase,
        "result": result,
    }
    for name, value in (("event_id", event_id), ("error_type", error_type)):
        if _matches(value, OPTIONAL_FIELDS[name]):
            entry[name] = value
    encoded = (json.dumps(entry, separators=(",", ":")) + "\n").encode("ascii")
    try:
        state.mkdir(mode=0o700, exist_ok=True)
        with _lock(state, write=True):
            _append(state, encoded)
    except OSError:
        return


def _decode(raw):
    try:
        entry = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict):
        return None
    fields = entry.keys()
    if not REQUIRED_FIELDS <= fields or not fields <= REQUIRED_FIELDS | OPTIONAL_FIELDS.keys():
        return None
    if not _matches(entry["timestamp"], TIMESTAMP):
        return None
    try:
        datetime.fromisoformat(entry["timestamp"])
    except ValueError:
        return None
    if not all(_matches(entry[name], CODE) for name in ("component", "phase", "result")):
        return None
    if not all(_matches(entry[name], pattern)
               for name, pattern in OPTIONAL_FIELDS.items() if name in entry):
        return None
    return entry


def _latest_lines(path):
    with _open_private(path, os.O_RDONLY, "rb") as stream:
        offset = max(0, os.fstat(stream.fileno()).st_size - MAX_LOG_BYTES)
        stream.seek(offset)
        data = stream.read(MAX_LOG_BYTES)
        if offset:
            data = data.partition(b"\n")[2]
        return reversed(data.splitlines())


def recent(state: Path, limit: int) -> list[dict]:
    """Return validated records in reverse append order."""
    if type(limit) is not int or limit <= 0:
        return []
    results = []
    try:
        with _lock(state, write=False):
            for name in (ACTIVE_LOG, PREVIOUS_LOG):
                try:
                    for raw in _latest_lines(state / name):
                        entry = _decode(raw)
                        if entry is not None:
                            results.append(entry)
                            if len(results) >= limit:
                                return results
                except OSError:
                    continue
    except OSError:
        pass
    return results
