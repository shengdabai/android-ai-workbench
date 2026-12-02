"""Local, private intake for ideas, voice notes, and camera OCR."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import unicodedata
import uuid
from zoneinfo import ZoneInfo

KINDS = {"note": "速记", "idea": "选题", "ocr": "拍照识字"}
SOURCES = {"voice", "manual", "camera"}
ID = re.compile(r"[a-f0-9]{32}")
MAX_CONTENT_CHARS = 12_000
MAX_QR_CODES = 6
MAX_QR_BYTES = 4096


class InboxError(RuntimeError):
    pass


def valid_qr_codes(codes):
    if not isinstance(codes, list) or len(codes) > MAX_QR_CODES:
        return False
    try:
        return (all(isinstance(code, str) and 1 <= len(code.encode("utf-8")) <= MAX_QR_BYTES
                    for code in codes) and len(set(codes)) == len(codes))
    except UnicodeError:
        return False


def save(directory, *, kind, content, source, attachment=None, entry_id=None, ocr=None, qr_codes=None):
    if kind not in KINDS or source not in SOURCES:
        raise InboxError("收件箱条目类型无效。")
    content = content.strip()
    if not content or len(content) > MAX_CONTENT_CHARS or "\x00" in content:
        raise InboxError("收件箱内容为空、过长或包含无效字符。")
    entry_id = entry_id or uuid.uuid4().hex
    if not ID.fullmatch(entry_id):
        raise InboxError("收件箱条目编号无效。")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"{entry_id}.json"
    entry = {
        "id": entry_id,
        "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
        "kind": kind,
        "source": source,
        "content": content,
    }
    if attachment is not None:
        entry["attachment"] = str(Path(attachment).resolve())
    if ocr is not None:
        entry["ocr"] = ocr
    if qr_codes is not None:
        if kind != "ocr" or source != "camera" or not valid_qr_codes(qr_codes):
            raise InboxError("二维码内容格式无效。")
        if qr_codes:
            entry["qr_codes"] = qr_codes
    staging = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=".pending-",
                                         dir=directory, delete=False) as stream:
            staging = Path(stream.name)
            json.dump(entry, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(staging, target)
        except FileExistsError:
            existing = read_record(target)
            stable_fields = ("id", "kind", "source", "content", "attachment", "ocr", "qr_codes")
            if not isinstance(existing, dict) or any(existing.get(key) != entry.get(key) for key in stable_fields):
                raise InboxError("收件箱条目编号冲突。") from None
        return target
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def read_record(path):
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
            raise ValueError("invalid record file")
        record = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(record, dict) or not isinstance(record.get("content"), str)
                or not isinstance(record.get("timestamp"), str)):
            raise ValueError("invalid record")
        content = record["content"]
        if not content.strip() or len(content) > MAX_CONTENT_CHARS or "\x00" in content:
            raise ValueError("invalid record content")
        if "qr_codes" in record and (record.get("kind") != "ocr" or record.get("source") != "camera"
                                     or not valid_qr_codes(record["qr_codes"])):
            raise ValueError("invalid QR payload")
    except (OSError, ValueError, RecursionError) as exc:
        raise InboxError(f"无法读取收件箱条目 {path.name}。") from exc
    return record


def committed(directory, event_id, *, kind, source):
    if not ID.fullmatch(event_id):
        raise InboxError("收件箱条目编号无效。")
    target = directory / f"{event_id}.json"
    if not target.exists() and not target.is_symlink():
        return None
    record = read_record(target)
    if (record.get("id"), record.get("kind"), record.get("source")) != (event_id, kind, source):
        raise InboxError("收件箱条目编号冲突。")
    return record


def entries(directory, limit=None):
    if not directory.is_dir():
        return []
    found = []
    for item in directory.iterdir():
        if item.suffix != ".json" or not ID.fullmatch(item.stem) or not item.is_file() or item.is_symlink():
            continue
        found.append(item)
    found.sort(key=lambda item: (item.stat().st_mtime_ns, item.name), reverse=True)
    if limit is None:
        return found
    return found[:limit]


def records(directory, *, limit=None, kind=None, query=None):
    keyword = query.strip().casefold() if query else ""
    result = []
    for path in entries(directory):
        record = read_record(path)
        if kind and record.get("kind") != kind:
            continue
        if (keyword and keyword not in record["content"].casefold()
                and not any(keyword in code.casefold() for code in record.get("qr_codes", []))):
            continue
        result.append(record)
        if limit is not None and len(result) >= limit:
            break
    return result


def display_qr(code):
    escaped = {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r"}
    parts = []
    for char in code:
        if char in escaped:
            parts.append(escaped[char])
        elif unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}:
            point = ord(char)
            parts.append(f"\\u{point:04x}" if point <= 0xffff else f"\\U{point:08x}")
        else:
            parts.append(char)
    return "".join(parts)


def markdown(records):
    output = ["# Android 工作收件箱", ""]
    for entry in records:
        kind = KINDS.get(entry.get("kind"), "条目")
        output.extend((f"## {kind} · {entry['timestamp']}", ""))
        output.extend(f"    {line}" for line in entry["content"].splitlines())
        ocr = entry.get("ocr")
        if isinstance(ocr, dict) and ocr.get("truncated") is True:
            output.extend(("", "识别文字达到保存上限，部分内容已截断，请查看原图。"))
        if isinstance(ocr, dict) and ocr.get("engine") == "tesseract-vertical":
            output.extend(("", "此条使用竖排识别，请对照原图校对。"))
        if entry.get("qr_codes"):
            output.extend(("", "二维码内容（纯文本）：", ""))
            output.extend(f"    {display_qr(code)}" for code in entry["qr_codes"])
        if entry.get("attachment"):
            output.extend(("", f"    本机附件：{entry['attachment']}"))
        output.append("")
    return "\n".join(output)
