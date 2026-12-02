#!/usr/bin/env python3
"""USB controls for an enrolled Android 6.0+ device, plus the local voice worker."""

import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import diagnostics
import work_inbox

ADB = os.environ.get("ANDROID_WORKBENCH_ADB") or shutil.which("adb") or "/opt/homebrew/bin/adb"
SERIAL = os.environ.get("ANDROID_WORKBENCH_SERIAL", "").strip()
PACKAGE = os.environ.get("ANDROID_WORKBENCH_PACKAGE", "dev.androidworkbench.station")
FILES = f"/data/data/{PACKAGE}/files"
TERMUX = "/data/data/com.termux/files"
ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
TESSERACT = Path(os.environ.get("ANDROID_WORKBENCH_TESSERACT") or shutil.which("tesseract") or "/opt/homebrew/bin/tesseract")
VERTICAL_TESSDATA = ROOT / "vendor" / "tessdata"
SUPPORTED_ABIS = {"arm64-v8a", "armeabi-v7a", "armeabi", "x86", "x86_64"}
SERIAL_RE = re.compile(r"[A-Za-z0-9._:-]{1,80}")
HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
PROFILE = {
    "com.android.gallery3d": "图库",
    "org.lineageos.jelly": "浏览器",
    "com.android.dialer": "拨号界面",
    "com.google.android.googlequicksearchbox": "搜索",
    "com.android.vending": "应用商店",
}
USER_STATE = re.compile(r"User 0:.*?\bhidden=(true|false)\b.*?\benabled=(\d+)\b")
VOICE = re.compile(r"voice-([a-f0-9]{32})\.m4a")
NOTE_AUDIO = re.compile(r"note-([a-f0-9]{32})\.m4a")
QUICK = re.compile(r"quick-([a-f0-9]{32})\.json")
TEXT_NOTE = re.compile(r"text-([a-f0-9]{32})\.json")
SCAN = re.compile(r"scan-([a-f0-9]{32})\.jpg")
TEXT_KINDS = ("note", "idea")
NOTE = re.compile(r"^\s*(记录选题|记个选题|记一条|记一下|记个灵感)[，。？！：:、,\s]*(.*?)\s*$", re.DOTALL)


MAX_AUDIO_BYTES = 2_000_000
MAX_QUICK_BYTES = 256
MAX_TEXT_BYTES = 8192
MAX_TEXT_UNITS = 1000
MAX_SCAN_BYTES = 12 * 1024 * 1024
PHOTO_TRANSFER_SECONDS = 25


class StationError(RuntimeError):
    pass


class MalformedText(StationError):
    """The phone text payload is invalid. Never carries user content."""


class EventTransportError(StationError):
    pass


class OversizedAudio(StationError):
    pass


class NoRecognizedText(StationError):
    pass


class InvalidScan(StationError):
    pass


def run(args, timeout=8):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StationError(f"{Path(args[0]).name} 运行失败或超时") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
        raise StationError(detail or f"{Path(args[0]).name} 退出码 {result.returncode}")
    return result.stdout


def enrolled_device():
    path = STATE / "device.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def configured_serial():
    if SERIAL and SERIAL.strip():
        return SERIAL.strip()
    device = enrolled_device()
    serial = device.get("serial") if device else None
    if isinstance(serial, str) and SERIAL_RE.fullmatch(serial):
        return serial
    return None


def active_serial():
    serial = configured_serial()
    if serial:
        return serial
    device_list = run([ADB, "devices", "-l"]).decode("utf-8", "replace")
    usb_rows = _usb_device_rows(device_list)
    if len(usb_rows) == 1:
        return usb_rows[0][0]
    if len(usb_rows) > 1:
        raise StationError("检测到多台 USB Android 设备，请先运行 ./station.py enroll --serial <序列号>。")
    raise StationError("未检测到 USB 连接的 Android 手机，请检查 USB 和 ADB。")


def _usb_device_rows(device_list):
    entries = [line.split() for line in device_list.splitlines()[1:]]
    return [
        row for row in entries
        if len(row) > 2 and row[1] == "device" and any(field.startswith("usb:") for field in row[2:])
    ]


def usb_target(device_list):
    usb_rows = _usb_device_rows(device_list)
    target = configured_serial()
    if target:
        for row in usb_rows:
            if row[0] == target:
                return next((field.partition(":")[2] for field in row[2:] if field.startswith("transport_id:")), None)
        raise StationError("登记的 Android 手机未通过 USB 上线，请检查 USB 和 ADB。")
    if len(usb_rows) == 1:
        return next((field.partition(":")[2] for field in usb_rows[0][2:] if field.startswith("transport_id:")), None)
    if len(usb_rows) > 1:
        raise StationError("检测到多台 USB Android 设备，请先运行 ./station.py enroll。")
    raise StationError("未检测到 USB 连接的 Android 手机，请检查 USB 和 ADB。")


def adb(*args, timeout=8):
    return run([ADB, "-s", active_serial(), *args], timeout=timeout)


def adb_on_transport(transport, *args, timeout=8):
    if not isinstance(transport, str) or not re.fullmatch(r"[0-9]+", transport):
        raise StationError("无法确认 Android 手机的 USB 会话编号。")
    return run([ADB, "-t", transport, *args], timeout=timeout)


def shell(*args, timeout=8):
    return adb("shell", shlex.join(args), timeout=timeout).decode("utf-8", "replace").strip()


def checked_exec(*args, timeout=8):
    """Android 6+ shell compatibility wrapper using an explicit completion marker."""
    marker = "wb-exit-" + uuid.uuid4().hex
    wrapper = '"$@"; code=$?; printf "\n%s:%s\n" "$0" "$code"'
    command = shlex.join(("/system/bin/sh", "-c", wrapper, marker, *args))
    result = adb("exec-out", command, timeout=timeout)
    data, separator, status = result.rpartition(("\n" + marker + ":").encode())
    if not separator or status.strip() != b"0":
        raise StationError("手机未确认文件操作完成。请检查 USB 后重试。")
    return data


def usb_transport():
    return usb_target(run([ADB, "devices", "-l"]).decode("utf-8", "replace"))


def _device_properties(serial):
    script = ("getprop ro.product.model && getprop ro.build.version.sdk && "
              "getprop ro.product.cpu.abi && id -u")
    marker = "wb-exit-" + uuid.uuid4().hex
    wrapper = '"$@"; code=$?; printf "\n%s:%s\n" "$0" "$code"'
    command = shlex.join(("/system/bin/sh", "-c", wrapper, marker, "/system/bin/sh", "-c", script))
    result = run([ADB, "-s", serial, "exec-out", command])
    data, separator, status = result.rpartition(("\n" + marker + ":").encode())
    if not separator or status.strip() != b"0":
        raise StationError("手机未确认设备属性检查。")
    lines = data.decode("utf-8", "replace").splitlines()
    if len(lines) < 4:
        raise StationError("手机返回的设备属性不完整。")
    return lines[0].strip(), lines[1].strip(), lines[2].strip(), lines[3].strip()


def enroll_device(serial=None):
    device_list = run([ADB, "devices", "-l"]).decode("utf-8", "replace")
    usb_rows = _usb_device_rows(device_list)
    if serial is not None:
        if not SERIAL_RE.fullmatch(serial):
            raise StationError("请输入合法的 ADB 设备序列号。")
        usb_rows = [row for row in usb_rows if row[0] == serial]
    if len(usb_rows) != 1:
        raise StationError("请连接且仅连接一台目标 Android USB 设备，或传入 --serial 指定序列号。")
    selected = usb_rows[0][0]
    model, sdk_raw, abi, uid = _device_properties(selected)
    if not sdk_raw.isdigit() or int(sdk_raw) < 23:
        raise StationError(f"Android API 版本 {sdk_raw} 过低，至少需要 Android 6.0（API 23）。")
    if abi not in SUPPORTED_ABIS:
        raise StationError(f"不支持的 CPU 架构：{abi}。")
    STATE.mkdir(mode=0o700, exist_ok=True)
    record = {"serial": selected, "model": model, "api": int(sdk_raw), "abi": abi}
    path = STATE / "device.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".wb-device-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    result = {**record, "root_adb": uid == "0"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def verify_usb():
    transport = usb_transport()
    script = ("getprop ro.product.model && getprop ro.build.version.sdk && "
              "getprop ro.product.cpu.abi && id -u")
    properties = checked_exec("/system/bin/sh", "-c", script).decode("utf-8", "replace").splitlines()
    if len(properties) < 4:
        raise StationError("Android 设备属性不完整。")
    model, sdk_raw, abi, uid = (part.strip() for part in properties[:4])
    if not sdk_raw.isdigit() or int(sdk_raw) < 23 or abi not in SUPPORTED_ABIS:
        raise StationError(f"设备系统或架构不受支持（model={model}, api={sdk_raw}, abi={abi}）。")
    enrolled = enrolled_device()
    if enrolled and (not SERIAL or SERIAL.strip() == enrolled.get("serial")):
        if (model, abi) != (enrolled.get("model"), enrolled.get("abi")):
            raise StationError("当前 USB 设备型号或架构与已登记设备不一致。")
    if uid != "0":
        raise StationError("当前 Android ADB 会话没有访问工作站私有文件所需的 root/system 权限。")
    return transport


def publish_desk_status(session, state, ack, message):
    reply = shell("am", "broadcast", "--user", "0", "-n", f"{PACKAGE}/.CommandReceiver",
                  "-a", f"{PACKAGE}.COMMAND", "--es", "command", "desk-status",
                  "--es", "desk_session", session, "--es", "desk_state", state,
                  "--es", "desk_ack", ack, "--es", "desk_message", message)
    if not re.search(r"^Broadcast completed: result=1(?:,|$)", reply, re.MULTILINE):
        raise StationError("手机未确认工作台状态。")


def usb_hardware():
    raw = run(["/usr/sbin/ioreg", "-a", "-p", "IOUSB", "-l"])
    tree = plistlib.loads(raw)
    target = configured_serial()

    def contains(value):
        if isinstance(value, dict):
            if target and value.get("USB Serial Number") == target:
                return True
            return any(contains(child) for child in value.values())
        if isinstance(value, list):
            return any(contains(child) for child in value)
        return False

    if target:
        return contains(tree)
    try:
        usb_transport()
        return True
    except StationError:
        return False


def doctor():
    hardware = usb_hardware()
    try:
        verify_usb()
    except StationError as exc:
        print(json.dumps({"usb_device_visible": hardware, "adb_ready": False,
                          "detail": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    info = request("info")
    print(json.dumps({"usb_device_visible": hardware, "adb_ready": True,
                      "model": info.get("model"), "android_api": info.get("android_api")},
                     ensure_ascii=False, indent=2))
    return 0


def request(command, *extras):
    request_id = uuid.uuid4().hex
    stem = f"{FILES}/{request_id}"
    try:
        output = shell("am", "broadcast", "--user", "0", "-n", f"{PACKAGE}/.CommandReceiver",
                       "-a", f"{PACKAGE}.COMMAND", "--es", "id", request_id,
                       "--es", "command", command, *extras, timeout=12)
        if "Permission Denial" in output or "Error:" in output:
            raise StationError(output)
        deadline = time.monotonic() + 2
        while True:
            raw = adb("exec-out", "cat", stem + ".json")
            try:
                response = json.loads(raw)
            except (UnicodeError, ValueError):
                if time.monotonic() >= deadline:
                    raise StationError("手机没有返回工作站结果。请检查应用安装状态。") from None
                time.sleep(0.15)
                continue
            if not isinstance(response, dict) or response.get("ok") is not True:
                detail = response.get("error", "未知错误") if isinstance(response, dict) else "响应格式错误"
                raise StationError(f"手机返回失败：{detail}")
            if command == "capture":
                data = checked_exec("cat", stem + ".jpg", timeout=PHOTO_TRANSFER_SECONDS)
                if (len(data) < 1024 or data[:2] != b"\xff\xd8" or data[-2:] != b"\xff\xd9"
                        or response.get("bytes") != len(data)):
                    raise StationError("手机返回的 JPEG 不完整。")
                return response, data
            return response
    finally:
        try:
            shell("rm", "-f", stem + ".json", stem + ".jpg")
        except StationError:
            pass


def save_new(path, data):
    staging = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".wb-write-", dir=path.parent, delete=False) as stream:
            staging = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def capture(camera, output=None, *, document=False, report=True):
    if output is None:
        destination = STATE / "photos"
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = destination / f"wb-{camera}-{uuid.uuid4().hex[:10]}.jpg"
    if output.exists() or not output.parent.is_dir():
        raise StationError("输出路径已存在，或父目录不存在。")
    extras = ["--ei", "camera", str(camera)]
    if document and camera == 0:
        extras.extend(("--ez", "document", "true"))
    response, data = request("capture", *extras)
    save_new(output, data)
    if report:
        print(json.dumps({**response, "bytes": len(data), "path": str(output.resolve())}, ensure_ascii=False), flush=True)
    return output


def vertical_text(path):
    if not TESSERACT.is_file() or not (VERTICAL_TESSDATA / "chi_sim_vert.traineddata").is_file():
        return []
    try:
        data = run([str(TESSERACT), str(path), "stdout", "--tessdata-dir", str(VERTICAL_TESSDATA),
                    "-l", "chi_sim_vert", "--psm", "5", "-c", "tessedit_create_tsv=1"], timeout=12)
    except StationError:
        return []
    columns = {}
    for row in csv.DictReader(data.decode("utf-8", "replace").splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") != "5" or not row.get("text"):
            continue
        word = row["text"].strip()
        try:
            confidence = float(row.get("conf", ""))
        except (TypeError, ValueError):
            continue
        if not HAN.search(word) and confidence < 30:
            continue
        key = tuple(row.get(field) for field in ("page_num", "block_num", "par_num", "line_num"))
        columns.setdefault(key, []).append(word)
    lines = ["".join(words) for words in columns.values()]
    # Ignore isolated marks and mostly non-Chinese artifacts from the background.
    return [line for line in lines if len(HAN.findall(line)) >= max(3, (len(line) + 1) // 2)]


def analyze_photo(path, ocr=False):
    options = ["--ocr"] if ocr else []
    path = path.resolve()
    data = run(["/usr/bin/swift", str(ROOT / "vision.swift"), *options, str(path)], timeout=30)
    result = json.loads(data)
    if not isinstance(result, dict) or not isinstance(result.get("labels"), list):
        raise StationError("本机图像识别结果格式错误。")
    if ocr and result.get("text") == []:
        lines = vertical_text(path)
        if lines:
            text = "\n".join(lines)
            limit = work_inbox.MAX_CONTENT_CHARS
            result["text"] = text[:limit].splitlines()
            result["ocr"] = {"engine": "tesseract-vertical", "total_lines": len(lines),
                             "truncated": len(text) > limit}
    return result


def tv_target(serial=None):
    listings = run([ADB, "devices", "-l"]).decode("utf-8", "replace").splitlines()[1:]
    peers = [line.split() for line in listings]
    tv_model = os.environ.get("ANDROID_WORKBENCH_TV_MODEL", "").strip()
    matching = [
        row[0] for row in peers
        if len(row) >= 3 and row[1] == "device"
        and (not tv_model or f"model:{tv_model}" in row[2:])
        and (serial is None or row[0] == serial)
    ]
    if len(matching) != 1:
        raise StationError("目标 Android TV 当前没有符合条件的唯一 ADB 连接，请先唤醒并确认连接标识。")
    args = [ADB, "-s", matching[0]]
    if tv_model and run([*args, "exec-out", "getprop", "ro.product.model"]).strip() != tv_model.encode():
        raise StationError("电视型号核验失败。")
    return matching[0]


def tv_hardware_id(serial):
    value = run([ADB, "-s", serial, "exec-out", "getprop", "ro.serialno"]).decode().strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{4,80}", value) or value.lower() in {"unknown", "null", "none"}:
        raise StationError("电视未提供可验证的硬件序列号。")
    return value


def bind_tv(serial):
    if not re.fullmatch(r"[A-Za-z0-9.:-]{1,80}", serial):
        raise StationError("请输入 ADB 列表中的完整电视连接标识。")
    selected = tv_target(serial)
    STATE.mkdir(mode=0o700, exist_ok=True)
    hardware_id = tv_hardware_id(selected)
    save_new(STATE / "tv-target.json", json.dumps({"serial": selected, "hardware_id": hardware_id}).encode())
    print("已绑定核验通过的 Android TV。")


def tv_power(wake=False, *, transport=None):
    path = STATE / "tv-target.json"
    if wake and not path.is_file():
        raise StationError("请先用 tv-bind 绑定确切的电视连接。没有发送唤醒命令。")
    configured = json.loads(path.read_text()) if path.is_file() else None
    serial = tv_target(configured.get("serial") if configured else None)
    if configured and tv_hardware_id(serial) != configured.get("hardware_id"):
        raise StationError("当前电视的硬件序列号与登记不符。")
    args = [ADB, "-s", serial]

    def awake():
        details = run([*args, "shell", "dumpsys", "power"]).decode("utf-8", "replace")
        state = re.search(r"\bmWakefulness=(Awake|Asleep|Dozing|Dreaming)\b", details)
        if state is None:
            raise StationError("电视未返回可识别的电源状态。")
        return state[1] == "Awake"

    if awake():
        return "Android TV 已开机。"
    if not wake:
        return "Android TV 处于待机状态。"
    require_event_transport(transport)
    run([*args, "shell", "input", "keyevent", "KEYCODE_WAKEUP"])
    for _ in range(4):
        if awake():
            return "Android TV 已开机。"
        time.sleep(0.8)
    raise StationError("Android TV 未确认开机。")


def display(*, message=None, quota=None, inbox_receipt=None):
    extras = []
    if message is not None:
        extras.extend(("--es", "message", message[:240]))
    if quota is not None:
        extras.extend(("--es", "quota", quota[:512]))
    if inbox_receipt is not None:
        extras.extend(("--es", "inbox_receipt", inbox_receipt))
    request("display", *extras)


def package_state(package):
    match = USER_STATE.search(shell("dumpsys", "package", package))
    if match is None:
        raise StationError(f"无法读出 {package} 的用户 0 状态。")
    return {"hidden": match[1] == "true", "enabled_state": int(match[2])}


def set_hidden(package, hidden):
    result = shell("pm", "hide" if hidden else "unhide", "--user", "0", package)
    if package_state(package)["hidden"] != hidden:
        raise StationError(f"{package} 状态未变更：{result}")


def restore_profile(path):
    if not path.is_file():
        raise StationError("当前没有工作站精简恢复记录。")
    previous = json.loads(path.read_text())
    if not isinstance(previous, dict) or not previous or any(
        package not in PROFILE or type(value) is not int or value not in (0, 1)
        for package, value in previous.items()
    ):
        raise StationError("恢复记录格式不正确。")
    for package, original in previous.items():
        current = package_state(package)
        if current["enabled_state"] != original:
            raise StationError(f"{package} 启用状态已有变化，恢复记录仍保留。")
        if current["hidden"]:
            set_hidden(package, False)
        if package_state(package) != {"hidden": False, "enabled_state": original}:
            raise StationError(f"{package} 恢复后与记录不一致，恢复记录仍保留。")
    path.unlink()
    print("已恢复本轮精简前的应用状态。")


def profile(mode):
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "profile.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        profile_locked(mode)


def profile_locked(mode):
    path = STATE / "profile.json"
    if mode == "restore":
        restore_profile(path)
        return
    baseline = {package: package_state(package) for package in PROFILE}
    candidates = {package: state["enabled_state"] for package, state in baseline.items()
                  if not state["hidden"] and state["enabled_state"] in (0, 1)}
    print(json.dumps({PROFILE[package]: {"package": package, **state, "candidate": package in candidates}
                      for package, state in baseline.items()}, ensure_ascii=False, indent=2))
    if mode == "plan":
        return
    if path.exists():
        raise StationError("已有精简恢复记录。请先检查当前状态，或运行 profile restore。")
    if not candidates:
        return
    if "com.android.dialer" in candidates and adb("exec-out", "getprop", "gsm.sim.state").strip() != b"ABSENT":
        raise StationError("检测到 SIM 状态变化。请先移除 SIM，再应用当前精简配置。")
    save_new(path, json.dumps(candidates, indent=2).encode())
    try:
        for package in candidates:
            set_hidden(package, True)
    except StationError:
        restore_profile(path)
        raise
    print(f"已隐藏 {len(candidates)} 个入口。恢复命令：station.py profile restore")


def refresh_quota():
    from providers import ProviderError, codex_quota

    try:
        quota = codex_quota()
    except ProviderError:
        display(quota="Codex 当前额度暂不可用。")
        raise
    display(quota=quota)
    return quota


def inbox_dir():
    return STATE / "inbox"


def save_note(content, kind, source, event_id=None):
    return work_inbox.save(inbox_dir(), content=content, kind=kind, source=source, entry_id=event_id)


def inbox_status():
    rows = work_inbox.records(inbox_dir())
    total = f"Mac 工作收件箱有 {len(rows)} 条记录。"
    if not rows:
        return total
    counts = {kind: sum(row.get("kind") == kind for row in rows) for kind in work_inbox.KINDS}
    return total + f"速记 {counts['note']}，选题 {counts['idea']}，识字 {counts['ocr']}。"


def store_ocr(path, event_id=None, *, keep_photo_only=False):
    result = analyze_photo(path, ocr=True)
    lines = result.get("text")
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise StationError("本机 OCR 返回的文字格式错误。")
    qr_codes = result.get("qr_codes")
    if qr_codes is None:
        qr_codes = []
    if not work_inbox.valid_qr_codes(qr_codes):
        raise StationError("本机二维码识别返回的格式错误。")
    visible = [line.strip() for line in lines if line.strip()]
    text = "\n".join(visible)
    if not text and not qr_codes:
        if keep_photo_only:
            return work_inbox.save(inbox_dir(), kind="ocr", content="未识别到文字。请查看原图。",
                                   source="camera", attachment=path, entry_id=event_id,
                                   ocr={"total_lines": 0, "truncated": False})
        raise NoRecognizedText("这张照片未识别到文字。原图已保存在 Mac。请让文字占满取景范围后重试。")
    meta = result.get("ocr")
    total_lines = len(visible)
    truncated = len(text) > work_inbox.MAX_CONTENT_CHARS
    if meta is not None:
        if (not isinstance(meta, dict) or type(meta.get("total_lines")) is not int
                or meta["total_lines"] < len(visible) or type(meta.get("truncated")) is not bool):
            raise StationError("本机 OCR 返回的完整性标记无效。")
        total_lines = meta["total_lines"]
        truncated = truncated or meta["truncated"] or total_lines > len(visible)
    record = {"total_lines": total_lines, "truncated": truncated}
    if isinstance(meta, dict) and type(meta.get("processed_max_edge")) is int:
        record["processed_max_edge"] = meta["processed_max_edge"]
    if isinstance(meta, dict) and meta.get("engine") == "tesseract-vertical":
        record["engine"] = "tesseract-vertical"
    return work_inbox.save(inbox_dir(), kind="ocr", content=text[:work_inbox.MAX_CONTENT_CHARS] or "识别到二维码。",
                           source="camera", attachment=path, entry_id=event_id, ocr=record, qr_codes=qr_codes)


def ocr_receipt(record):
    meta = record.get("ocr")
    qr_codes = record.get("qr_codes", [])
    qr_notice = f"已收录 {len(qr_codes)} 个二维码。" if qr_codes else ""
    if isinstance(meta, dict) and meta.get("total_lines") == 0:
        return qr_notice or "原照片已存入 Mac 工作收件箱，未识别到文字。"
    if isinstance(meta, dict) and meta.get("truncated") is True:
        return "已入箱部分识别文字。结果达到保存上限，原图仍保留。" + qr_notice
    if isinstance(meta, dict) and meta.get("engine") == "tesseract-vertical":
        return "竖排文字已入箱。请对照原图校对。" + qr_notice
    return "照片中的文字已存入 Mac 工作收件箱。" + qr_notice


def staged_photo(event_id):
    return STATE / "photos" / f"wb-ocr-{event_id}.jpg"


def ocr_can_resume(event_id):
    photo = staged_photo(event_id)
    if photo.is_file() and not photo.is_symlink():
        return True
    try:
        return work_inbox.committed(inbox_dir(), event_id, kind="ocr", source="camera") is not None
    except work_inbox.InboxError:
        return False


def quick_action(command, event_id=None, *, allow_capture=True):
    if command == "quota":
        refresh_quota()
        return "已刷新 Codex 额度。"
    if command == "ocr-inbox":
        photo = None
        if event_id is not None:
            record = work_inbox.committed(inbox_dir(), event_id, kind="ocr", source="camera")
            if record is not None:
                return ocr_receipt(record)
            photo = staged_photo(event_id)
        if photo is None or not photo.is_file() or photo.is_symlink():
            if not allow_capture:
                return None
            if photo is not None:
                photo.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            photo = capture(0, output=photo, document=True, report=False)
        entry = store_ocr(photo, event_id)
        return ocr_receipt(work_inbox.read_record(entry))
    if command == "inbox-count":
        return inbox_status()
    raise StationError("这条手机快捷操作未登记。")


def read_inbox(limit, export, *, kind=None, query=None):
    rows = work_inbox.records(inbox_dir(), limit=limit, kind=kind, query=query)
    if export:
        save_new(export, work_inbox.markdown(rows).encode())
        print(f"已将 {len(rows)} 条记录导出到 {export.resolve()}。")
        return
    print(work_inbox.markdown(rows), end="")


def normalize_intent(text):
    return re.sub(r"[\s，。？！、,.!?]", "", text.strip().lower())


def intent(text, *, source="manual", event_id=None, transport=None):
    from providers import home_status

    note = NOTE.fullmatch(text)
    if note:
        prefix, content = note.groups()
        if not content.strip("，。？！：:、, \t\r\n"):
            raise StationError("请在「记一条」或「记录选题」后说出内容。")
        kind = "idea" if prefix in {"记录选题", "记个选题"} else "note"
        save_note(content, kind, source, event_id)
        return "选题已存入 Mac 工作收件箱。" if kind == "idea" else "速记已存入 Mac 工作收件箱。"
    command = normalize_intent(text)
    if command in {"手机状态", "设备状态", "查看手机状态", "查看电池温度", "电池温度", "电量"}:
        info = request("info")
        level = info.get("battery_level_percent")
        temperature = info.get("battery_temperature_c")
        charge = f"电量 {level}%" if level is not None else "电量未知"
        heat = f"电池温度 {temperature}°C" if temperature is not None else "电池温度未知"
        return f"{charge}，{heat}。"
    if command in {"拍照", "拍一张", "后置拍照", "拍一张照片"}:
        capture(0, report=False)
        return "后置相机已拍照，照片保存在 Mac。"
    if command in {"前置拍照", "自拍", "自拍一张"}:
        capture(1, report=False)
        return "前置相机已拍照，照片保存在 Mac。"
    if command in {"查看额度", "查询额度", "额度", "codex额度", "查看codex额度"}:
        return quick_action("quota", event_id)
    if command in {"工作收件箱", "收件箱状态", "工作收件箱状态"}:
        return inbox_status()
    if command in {"拍照识字", "拍照识字入箱", "拍照存文字"}:
        return quick_action("ocr-inbox", event_id)
    if command in {"家庭状态", "查看家庭状态", "家庭服务状态"}:
        return home_status()
    if command in {"识别画面", "识别一下画面", "看看画面"}:
        result = analyze_photo(capture(0, report=False))
        labels = ", ".join(item["label"] for item in result["labels"])
        return f"图像识别结果：{labels or '无明确标签'}。"
    if command in {"电视状态", "查看电视状态"}:
        return tv_power()
    if command in {"打开电视", "开启电视"}:
        return tv_power(wake=True, transport=transport)
    if command in {"关掉电视", "关闭电视", "开灯", "关灯"}:
        raise StationError("这项家电动作尚未配置。")
    raise StationError("未识别到指令。可说：手机状态、拍照识字、查看额度，或「记一条」加内容。")


def _unique_object(pairs):
    keys = [key for key, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate field")
    return dict(pairs)


def _reject_constant(_name):
    raise ValueError("non-standard constant")


def parse_text_note(data):
    """Validate a phone text note; returns (kind, normalized text). Errors never include content."""
    try:
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_TEXT_BYTES:
            raise ValueError
        if bytes(data).startswith(b"\xef\xbb\xbf"):
            raise ValueError
        decoded = bytes(data).decode("utf-8", errors="strict")
        payload = json.loads(decoded, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
        if not isinstance(payload, dict) or set(payload) != {"kind", "text"}:
            raise ValueError
        kind, text = payload["kind"], payload["text"]
        if not isinstance(kind, str) or kind not in TEXT_KINDS or not isinstance(text, str):
            raise ValueError
        if "\x00" in text or len(text.encode("utf-16-le")) // 2 > MAX_TEXT_UNITS:
            raise ValueError
        content = text.strip()
        if not content:
            raise ValueError
    except (ValueError, UnicodeError, RecursionError, TypeError):
        raise MalformedText("手机文字速记格式无效。") from None
    return kind, content


def save_text_note(event_id, kind, content):
    """Returns True when an identical record was already committed (nothing is overwritten)."""
    directory = inbox_dir()
    target = directory / f"{event_id}.json"
    if target.exists() or target.is_symlink():
        record = work_inbox.read_record(target)
        if (record.get("id"), record.get("kind"), record.get("source"), record.get("content")) \
                != (event_id, kind, "manual", content) or "attachment" in record or "ocr" in record:
            raise work_inbox.InboxError("收件箱条目编号冲突。")
        return True
    work_inbox.save(directory, kind=kind, content=content, source="manual", entry_id=event_id)
    return False


def text_receipt(kind, already):
    label = "选题" if kind == "idea" else "速记"
    if already:
        return f"这条文字{label}已在 Mac 工作收件箱，已确认收录。"
    return f"文字{label}已存入 Mac 工作收件箱。"


def consume_text(event_id, data):
    kind, content = parse_text_note(data)
    already = save_text_note(event_id, kind, content)
    return text_receipt(kind, already), already


def event_files():
    listing = checked_exec("toybox", "ls", "-1t", FILES).decode("utf-8", "replace")
    return [line for line in listing.split()
            if VOICE.fullmatch(line) or NOTE_AUDIO.fullmatch(line) or QUICK.fullmatch(line)
            or TEXT_NOTE.fullmatch(line) or SCAN.fullmatch(line)]


def require_event_transport(expected):
    if expected is None:
        return
    try:
        if usb_transport() == expected:
            return
    except StationError as exc:
        raise EventTransportError(str(exc)) from exc
    raise EventTransportError("USB 已重连，本次旧操作已取消。")


def read_event(remote, is_quick, limit=None):
    if limit is None:
        limit = MAX_QUICK_BYTES if is_quick else MAX_AUDIO_BYTES
    try:
        return checked_exec("/system/bin/sh", "-c", 'exec /system/bin/dd if="$1" bs="$2" count=1 2>/dev/null',
                            "wb-event", remote, str(limit + 1))
    except StationError as exc:
        raise EventTransportError(str(exc)) from exc


def read_scan(remote, transport):
    require_event_transport(transport)
    script = ('size=$(toybox stat -c %s "$1") || exit 1; printf "%s\n" "$size"; '
              'if [ "$size" -le "$2" ]; then '
              'exec /system/bin/dd if="$1" bs="$3" count=1 2>/dev/null; fi')
    try:
        result = checked_exec("/system/bin/sh", "-c", script, "wb-scan", remote,
                              str(MAX_SCAN_BYTES), str(MAX_SCAN_BYTES + 1), timeout=PHOTO_TRANSFER_SECONDS)
    except StationError:
        require_event_transport(transport)
        raise
    length, separator, data = result.partition(b"\n")
    if (not separator or not length.isdigit() or len(length) > 10
            or not 1024 <= int(length) <= MAX_SCAN_BYTES or len(data) != int(length)
            or not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9")):
        raise InvalidScan("待入箱照片不完整或超过 12 MiB。")
    return data


def valid_staged_scan(photo):
    with photo.open("rb") as stream:
        if (not 1024 <= os.fstat(stream.fileno()).st_size <= MAX_SCAN_BYTES
                or stream.read(2) != b"\xff\xd8"):
            return False
        stream.seek(-2, os.SEEK_END)
        return stream.read(2) == b"\xff\xd9"


def sync_scan_commit(photo, entry):
    """Make both files and their directory entries durable before the phone ACK."""
    for path in (photo, entry, photo.parent, entry.parent, STATE):
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if path not in (photo, entry):
            flags |= os.O_DIRECTORY
        descriptor = os.open(path, flags)
        try:
            os.fsync(descriptor)
            if hasattr(fcntl, "F_FULLFSYNC"):
                fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
        finally:
            os.close(descriptor)


def consume_scan(event_id, remote, transport):
    photo = STATE / "photos" / f"wb-scan-{event_id}.jpg"
    directory = inbox_dir()
    entry = directory / f"{event_id}.json"
    record = work_inbox.committed(directory, event_id, kind="ocr", source="camera")
    if photo.is_symlink() or (photo.exists() and not photo.is_file()):
        raise InvalidScan("Mac 原图位置不可用。")
    if record is not None and record.get("attachment") != str(photo.resolve()):
        raise work_inbox.InboxError("待入箱照片编号与已有记录冲突。")
    exists = photo.is_file()
    if not exists or not valid_staged_scan(photo):
        if exists and record is not None:
            raise InvalidScan("Mac 已收录的原图不完整。")
        data = read_scan(remote, transport)
        photo.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if exists:
            rejected = photo.with_name(f".{photo.stem}-{uuid.uuid4().hex}.invalid")
            os.link(photo, rejected)
            photo.unlink()
        save_new(photo, data)
    already = record is not None
    if not already:
        entry = store_ocr(photo, event_id, keep_photo_only=True)
        record = work_inbox.read_record(entry)
    sync_scan_commit(photo, entry)
    return ocr_receipt(record), already


def consume_event(name, data, *, transport=None):
    from providers import transcribe

    quick = QUICK.fullmatch(name)
    voice = VOICE.fullmatch(name)
    note = NOTE_AUDIO.fullmatch(name)
    text = TEXT_NOTE.fullmatch(name)
    if not (quick or voice or note or text):
        raise StationError("工作站收到未知文件。")
    if text:
        return consume_text(text[1], data)[0]
    if quick:
        try:
            if len(data) > MAX_QUICK_BYTES:
                raise ValueError
            payload = json.loads(data)
            if not isinstance(payload, dict) or set(payload) != {"command"} or not isinstance(payload["command"], str):
                raise ValueError
        except (ValueError, UnicodeError, RecursionError):
            raise StationError("手机快捷操作格式无效。") from None
        require_event_transport(transport)
        return quick_action(payload["command"], quick[1])
    if len(data) > MAX_AUDIO_BYTES:
        raise OversizedAudio("录音超过 2 MB。")
    with tempfile.TemporaryDirectory(prefix="wb-voice-") as temporary:
        path = Path(temporary) / "voice.m4a"
        save_new(path, data)
        text = transcribe(path)
        if note:
            save_note(text, "note", "voice", note[1])
            return "速记已存入 Mac 工作收件箱。"
        require_event_transport(transport)
        return intent(text, source="voice", event_id=voice[1], transport=transport)


def report_event(message, event_id, transport, *, receipt=None):
    try:
        require_event_transport(transport)
        fields = {"inbox_receipt": f"{receipt}:{event_id}"} if receipt else {}
        display(message=message, **fields)
    except Exception as exc:
        diagnostics.record(STATE, "voice", "receipt", "unavailable", event_id=event_id,
                           error_type=type(exc).__name__)
    print(message, flush=True)


def handle_events(available, stale, held=None, *, transport=None):
    from providers import ProviderError

    held = set() if held is None else held
    expired = 0
    scan_attempted = False
    ordered = sorted(reversed(available), key=lambda name: SCAN.fullmatch(name) is not None)
    for name in ordered:
        if name in held:
            continue
        note = NOTE_AUDIO.fullmatch(name)
        quick = QUICK.fullmatch(name)
        text = TEXT_NOTE.fullmatch(name)
        scan = SCAN.fullmatch(name)
        if scan and scan_attempted:
            continue
        match = note or quick or text or scan or VOICE.fullmatch(name)
        if match is None:
            continue
        event_id = match[1]
        remote = f"{FILES}/{name}"
        old = name in stale
        outcome = "processed"
        try:
            if scan:
                scan_attempted = True
                result, already = consume_scan(event_id, remote, transport)
                if already:
                    outcome = "already_saved"
            elif text:
                # Text notes are explicit user data: consumed even when offline or stale.
                data = read_event(remote, False, limit=MAX_TEXT_BYTES)
                result, already = consume_text(event_id, data)
                if already:
                    outcome = "already_saved"
            elif note and work_inbox.committed(inbox_dir(), event_id, kind="note", source="voice") is not None:
                result = "这条速记已在 Mac 工作收件箱，已确认收录。"
                outcome = "already_saved"
            elif old and not note:
                result = quick_action("ocr-inbox", event_id, allow_capture=False) if ocr_can_resume(event_id) else None
            else:
                data = read_event(remote, quick is not None)
                result = consume_event(name, data, transport=transport)
        except EventTransportError as exc:
            diagnostics.record(STATE, "voice", "transport", "deferred",
                               event_id=event_id, error_type=type(exc).__name__)
            raise
        except Exception as exc:
            error_type = type(exc).__name__
            if scan or text or note or (ocr_can_resume(event_id) and not isinstance(exc, NoRecognizedText)):
                held.add(name)
                diagnostics.record(STATE, "voice", "process", "retained",
                                   event_id=event_id, error_type=error_type)
                if scan:
                    result = "照片仍保留在手机。排除故障后，重启 Mac 工作台可补传。"
                elif text and isinstance(exc, MalformedText):
                    result = "文字速记格式无效，原文件仍保留在手机。"
                elif text and isinstance(exc, work_inbox.InboxError):
                    result = "文字速记与 Mac 已有记录冲突或无法读取，原文件仍保留在手机。"
                elif text:
                    result = f"文字速记仍保留在手机（{error_type}）。可在 Mac 工作台恢复后重试。"
                elif isinstance(exc, OversizedAudio):
                    result = "速记超过 2 MB，原音频仍在手机。请先核对待转写列表。"
                elif note:
                    result = f"速记仍保留在手机（{error_type}）。可在 Mac 工作台恢复后重试。"
                else:
                    result = "原照片已保存。重启 Mac 工作台可继续识别这张原图。"
                report_event(result, event_id, transport, receipt="retained" if scan or text or note else None)
                continue
            outcome = "failed"
            diagnostics.record(STATE, "voice", "process", outcome,
                               event_id=event_id, error_type=error_type)
            result = str(exc) if isinstance(exc, (StationError, ProviderError)) else f"这条操作处理失败（{error_type}）。"
        try:
            require_event_transport(transport)
            checked_exec("rm", "-f", remote)
        except StationError as exc:
            diagnostics.record(STATE, "voice", "ack", "deferred",
                               event_id=event_id, error_type=type(exc).__name__)
            if scan and not isinstance(exc, EventTransportError):
                require_event_transport(transport)
                held.add(name)
                report_event("Mac 已入箱，手机确认未完成。重启 Mac 工作台可复查。",
                             event_id, transport, receipt="unconfirmed")
                continue
            if (text or note) and not isinstance(exc, EventTransportError):
                report_event("Mac 已入箱，手机确认未完成。", event_id, transport, receipt="unconfirmed")
            raise
        if result is None:
            diagnostics.record(STATE, "voice", "ack", "expired", event_id=event_id)
            expired += 1
            continue
        diagnostics.record(STATE, "voice", "ack", outcome, event_id=event_id)
        report_event(result, event_id, transport, receipt="received" if scan or text or note else None)
    if expired:
        message = f"已跳过 {expired} 条过期操作。请在 Mac 工作台在线时重试。"
        report_event(message, None, transport)


def voice_watch():
    STATE.mkdir(mode=0o700, exist_ok=True)
    with (STATE / "voice.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StationError("已有一个 Android 语音进程正在运行。") from None
        print("等待 Android 手机语音和快捷操作。按 Ctrl+C 停止。", flush=True)
        resync = True
        transport = None
        held = set()
        while True:
            try:
                current = verify_usb()
                available = event_files()
                if resync or current != transport:
                    held.clear()
                    stale = set(available)
                else:
                    stale = set()
                handle_events(available, stale, held, transport=current)
                transport = current
                resync = False
            except StationError as exc:
                resync = True
                print(f"等待 Android 手机：{exc}", file=sys.stderr, flush=True)
                time.sleep(2)
            time.sleep(0.8)


def pending_notes():
    """Audio notes only: discard-note relies on this and must never remove text notes."""
    return [name for name in event_files() if NOTE_AUDIO.fullmatch(name)]


def pending_texts():
    return [name for name in event_files() if TEXT_NOTE.fullmatch(name)]


def pending_scans():
    return [name for name in event_files() if SCAN.fullmatch(name)]


def main():
    from providers import ProviderError

    parser = argparse.ArgumentParser(description="Android AI 工作站，使用已连接或已登记的 USB 设备")
    sub = parser.add_subparsers(dest="action", required=True)
    for name, help_text in {
        "doctor": "定位 Mac USB 和 ADB 连接问题", "desk": "启动一体化桌面会话",
        "status": "查看传感器与电池", "open": "在手机打开 Android 工作站", "quota": "刷新 Codex 额度",
        "shell": "进入手机的 Android 命令行",
        "voice": "在 Mac 等待并执行语音指令",
        "pending-notes": "列出手机待转写的速记文件",
        "pending-texts": "列出手机待入箱的文字速记编号（只读，不可用 discard-note 删除）",
        "pending-scans": "列出手机待入箱的照片编号",
    }.items():
        sub.add_parser(name, help=help_text)
    enroll = sub.add_parser("enroll", help="登记当前 USB 连接的目标 Android 手机")
    enroll.add_argument("--serial", help="存在多台 USB 设备时显式指定 ADB 序列号")
    termux = sub.add_parser("termux", help="进入手机的 Termux 或执行一个程序")
    termux.add_argument("args", nargs=argparse.REMAINDER)
    discard = sub.add_parser("discard-note", help="删除指定的一条手机待转写速记")
    discard.add_argument("id")
    tv_bind = sub.add_parser("tv-bind", help="绑定 ADB 列表中的确切 Android TV")
    tv_bind.add_argument("serial")
    sub.add_parser("usb-bridge", help="通过 USB 让手机 Termux 访问 Mac 的固定命令")
    diagnostic = sub.add_parser("diagnostics", help="查看最近的本机事件状态和错误类型")
    diagnostic.add_argument("--limit", type=int, default=20)
    photo = sub.add_parser("photo", help="拍摄一张并保存 JPEG")
    photo.add_argument("--camera", type=int, choices=(0, 1), default=0)
    photo.add_argument("--output", type=Path)
    photo.add_argument("--analyze", action="store_true", help="在 Mac 离线识别画面")
    photo.add_argument("--ocr", action="store_true", help="同时识别画面中的中文或英文文字")
    photo.add_argument("--inbox", action="store_true", help="把识别文字与照片存入本机收件箱")
    photo.add_argument("--document", action="store_true", help="后摄文档模式，使用更高分辨率和短时对焦")
    note = sub.add_parser("note", help="在 Mac 直接记录一条内容")
    note.add_argument("text")
    note.add_argument("--idea", action="store_true", help="标记为选题")
    inbox = sub.add_parser("inbox", help="读取或显式导出本机收件箱")
    inbox.add_argument("--limit", type=int, default=20)
    inbox.add_argument("--export", type=Path)
    inbox.add_argument("--kind", choices=work_inbox.KINDS, help="按速记、选题或 OCR 筛选")
    inbox.add_argument("--find", help="按内容关键词筛选")
    config = sub.add_parser("profile", help="查看、应用或恢复应用精简配置")
    config.add_argument("mode", choices=("plan", "apply", "restore"))
    text_command = sub.add_parser("intent", help="从 Mac 运行一条语音支持的文字指令")
    text_command.add_argument("text")
    task_submit = sub.add_parser("task-submit", help="从本机标准输入保存合成任务，不运行模型")
    task_submit.add_argument("id")
    task_submit.add_argument("operation", choices=("summary", "todos"))
    task_status = sub.add_parser("task-status", help="查询本机任务回执")
    task_status.add_argument("id")
    options = parser.parse_args()
    os.umask(0o077)
    try:
        if options.action in ("task-submit", "task-status"):
            import sqlite3
            from dataclasses import asdict

            from task_store import TaskStore

            STATE.mkdir(mode=0o700, exist_ok=True)
            store = TaskStore(STATE / "tasks")
            try:
                if options.action == "task-submit":
                    data = sys.stdin.buffer.read(8193)
                    if len(data) > 8192:
                        raise StationError("任务文字超过字节上限。")
                    receipt = store.submit(options.id, options.operation, data.decode("utf-8"))
                else:
                    receipt = store.get(options.id)
            except sqlite3.Error:
                raise StationError("本机任务存储暂不可用，未确认任务状态。") from None
            print(json.dumps(asdict(receipt) if receipt else {"id": options.id, "state": "not_found"},
                             ensure_ascii=False))
            return 0
        if options.action == "doctor":
            return doctor()
        if options.action == "enroll":
            return enroll_device(options.serial)
        if options.action == "diagnostics":
            if not 1 <= options.limit <= 1000:
                raise StationError("请指定 1 至 1000 条诊断记录。")
            print(json.dumps(diagnostics.recent(STATE, options.limit), ensure_ascii=False, indent=2))
            return 0
        if options.action == "desk":
            from desk import run as run_desk
            return run_desk(sys.modules[__name__])
        if options.action == "note":
            path = save_note(options.text, "idea" if options.idea else "note", "manual")
            print(f"已存入工作收件箱：{path.resolve()}")
            return 0
        if options.action == "inbox":
            if not 1 <= options.limit <= 1000:
                raise StationError("请指定 1 至 1000 条记录。")
            read_inbox(options.limit, options.export, kind=options.kind, query=options.find)
            return 0
        verify_usb()
        if options.action == "status":
            print(json.dumps(request("info"), ensure_ascii=False, indent=2))
        elif options.action == "open":
            print(shell("am", "start", "--user", "0", "-n", f"{PACKAGE}/.MainActivity"))
        elif options.action == "quota":
            print(refresh_quota())
        elif options.action == "photo":
            path = capture(options.camera, options.output, document=options.document or options.ocr or options.inbox)
            if options.inbox:
                entry = store_ocr(path)
                print(f"{ocr_receipt(work_inbox.read_record(entry))} {entry.resolve()}")
            elif options.analyze or options.ocr:
                print(json.dumps(analyze_photo(path, ocr=options.ocr), ensure_ascii=False))
        elif options.action == "shell":
            return subprocess.call([ADB, "-s", active_serial(), "shell"])
        elif options.action == "termux":
            if shell("ls", f"{TERMUX}/usr/bin/bash") != f"{TERMUX}/usr/bin/bash":
                raise StationError("请先在手机打开 Termux，等待第一次初始化完成。")
            prefix = ("run-as", "com.termux", "/system/bin/env",
                      f"HOME={TERMUX}/home", f"PREFIX={TERMUX}/usr",
                      f"PATH={TERMUX}/usr/bin:/system/bin", f"TMPDIR={TERMUX}/usr/tmp",
                      f"LD_LIBRARY_PATH={TERMUX}/usr/lib", f"{TERMUX}/usr/bin/bash")
            args = options.args
            if args and args[0] == "--":
                args = args[1:]
            if args:
                marker = "wb-exit-" + uuid.uuid4().hex
                wrapper = '"$@"; code=$?; printf "\n%s:%s\n" "$0" "$code"'
                command = shlex.join((*prefix, "-c", wrapper, marker, *args))
                result = adb("exec-out", command, timeout=90)
                content, separator, status = result.rpartition(("\n" + marker + ":").encode())
                if not separator or not status.strip().isdigit():
                    raise StationError("Termux 未返回命令状态。")
                sys.stdout.buffer.write(content)
                return int(status.strip())
            return subprocess.call([ADB, "-s", active_serial(), "shell", "-t", shlex.join((*prefix, "-il"))])
        elif options.action == "pending-notes":
            print(json.dumps([NOTE_AUDIO.fullmatch(name)[1] for name in pending_notes()]))
        elif options.action == "pending-texts":
            print(json.dumps([TEXT_NOTE.fullmatch(name)[1] for name in pending_texts()]))
        elif options.action == "pending-scans":
            print(json.dumps([SCAN.fullmatch(name)[1] for name in pending_scans()]))
        elif options.action == "discard-note":
            name = f"note-{options.id}.m4a"
            if not NOTE_AUDIO.fullmatch(name) or name not in pending_notes():
                raise StationError("没有这个编号的待转写速记。")
            checked_exec("rm", "-f", f"{FILES}/{name}")
            print("已移除指定的待转写速记。")
        elif options.action == "profile":
            profile(options.mode)
        elif options.action == "tv-bind":
            bind_tv(options.serial)
        elif options.action == "intent":
            print(intent(options.text))
        elif options.action == "voice":
            voice_watch()
        elif options.action == "usb-bridge":
            from usb_bridge import serve
            serve(sys.modules[__name__])
    except KeyboardInterrupt:
        return 130
    except (StationError, ProviderError, work_inbox.InboxError, OSError, ValueError) as exc:
        print(f"Android 工作站：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
