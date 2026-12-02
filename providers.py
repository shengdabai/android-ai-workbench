"""Mac-side providers for short offline voice input and read-only status."""

import array
from datetime import datetime
import http.client
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import stat
import subprocess
import sys
import time
from zoneinfo import ZoneInfo


class ProviderError(RuntimeError):
    """A provider could not return a valid result."""


VOICE_HOME = Path(
    os.environ.get("ANDROID_WORKBENCH_VOICE_HOME", str(Path.home() / ".local/share/android-workbench-voice"))
).expanduser()
SENSE_PYTHON = VOICE_HOME / "venv/bin/python"
SENSE_MODEL = Path(
    os.environ.get(
        "ANDROID_WORKBENCH_SENSE_MODEL",
        str(VOICE_HOME / "models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"),
    )
).expanduser()
FFMPEG = os.environ.get("ANDROID_WORKBENCH_FFMPEG") or shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
CODEX = Path(os.environ.get("ANDROID_WORKBENCH_CODEX") or shutil.which("codex") or str(Path.home() / ".local/bin/codex")).expanduser()
SHANGHAI = ZoneInfo("Asia/Shanghai")
HA_HOST = os.environ.get("ANDROID_WORKBENCH_HA_HOST", "").strip()
SAMPLE_RATE = 16000
MAX_AUDIO_SECONDS = 16
MAX_AUDIO_BYTES = 8 * 1024 * 1024

_SENSE_CHILD = """\
from pathlib import Path
import sys

import numpy as np
import sherpa_onnx

directory = Path(sys.argv[1])
recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
    model=str(directory / "model.int8.onnx"),
    tokens=str(directory / "tokens.txt"),
    language="zh",
    use_itn=True,
    num_threads=2,
    debug=False,
)
pcm = np.frombuffer(sys.stdin.buffer.read(), dtype="<i2")
stream = recognizer.create_stream()
stream.accept_waveform(16000, pcm.astype(np.float32) / 32768)
recognizer.decode_stream(stream)
print(stream.result.text)
"""


def _bounded_audio(path: Path) -> bytes:
    try:
        source = path.resolve(strict=True)
        details = source.stat()
    except OSError as exc:
        raise ProviderError("录音文件不可读。") from exc
    if not stat.S_ISREG(details.st_mode) or not 0 < details.st_size <= MAX_AUDIO_BYTES:
        raise ProviderError("录音文件为空、过大或格式不可用。")

    try:
        decoded = subprocess.run(
            [
                FFMPEG, "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                "-format_whitelist", "mov,wav,mp3,flac,ogg,aac",
                "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn",
                "-t", str(MAX_AUDIO_SECONDS + 1), "-ac", "1", "-ar", str(SAMPLE_RATE),
                "-f", "s16le", "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderError("Mac 无法解码录音。") from exc

    if len(decoded) > 2 * SAMPLE_RATE * MAX_AUDIO_SECONDS:
        raise ProviderError(f"录音超过 {MAX_AUDIO_SECONDS} 秒。")
    if len(decoded) < 2 * SAMPLE_RATE * 0.35:
        raise ProviderError("录音太短，请按住说完再松开。")
    samples = array.array("h", decoded)
    if sys.byteorder != "little":
        samples.byteswap()
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
    if rms < 75 or max(abs(sample) for sample in samples) < 250:
        raise ProviderError("录音太安静，请靠近手机麦克风再试。")
    return decoded


def transcribe(path: Path) -> str:
    """Decode a short local audio file to Mandarin text without network access."""
    pcm = _bounded_audio(Path(path))
    if not SENSE_PYTHON.is_file() or not (SENSE_MODEL / "model.int8.onnx").is_file():
        raise ProviderError("Mac 找不到现有 SenseVoice 环境或模型。")
    try:
        result = subprocess.run(
            [str(SENSE_PYTHON), "-I", "-B", "-c", _SENSE_CHILD, str(SENSE_MODEL)],
            input=pcm,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        )
        transcript = result.stdout.decode("utf-8").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ProviderError("Mac 离线语音识别失败。") from exc
    if not any(char.isalnum() for char in transcript):
        raise ProviderError("没有识别到可用语音。")
    return transcript


def _read_quota() -> dict:
    process = subprocess.Popen(
        [str(CODEX), "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 8
    buffer = bytearray()

    def send(message):
        process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        process.stdin.flush()

    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)

            def receive(request_id):
                while time.monotonic() < deadline:
                    newline = buffer.find(b"\n")
                    if newline >= 0:
                        response = json.loads(buffer[:newline])
                        del buffer[:newline + 1]
                        if isinstance(response, dict) and response.get("id") == request_id:
                            result = response.get("result")
                            if not isinstance(result, dict) or "error" in response:
                                raise ProviderError("Codex 官方客户端未返回可用的额度响应。")
                            return result
                        continue
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise ProviderError("Codex 官方客户端提前结束了额度查询。")
                    buffer.extend(chunk)
                    if len(buffer) > 1024 * 1024:
                        raise ProviderError("Codex 官方客户端的响应超出读取上限。")
                raise ProviderError("Codex 官方客户端额度查询超时。")

            send({
                "id": 0,
                "method": "initialize",
                "params": {"clientInfo": {"name": "android-ai-workbench", "version": "1.0"}},
            })
            receive(0)
            send({"method": "initialized"})
            send({"id": 1, "method": "account/rateLimits/read"})
            return receive(1)
    finally:
        process.stdin.close()
        process.stdout.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _quota_text(response: dict, fetched_at: datetime) -> str:
    by_limit = response.get("rateLimitsByLimitId")
    limits = by_limit.get("codex") if isinstance(by_limit, dict) else None
    if not isinstance(limits, dict):
        limits = response.get("rateLimits")
    if not isinstance(limits, dict):
        raise ProviderError("Codex 官方客户端暂未提供账户额度窗口。")

    windows = []
    for key in ("primary", "secondary"):
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("usedPercent")
        duration = window.get("windowDurationMins")
        if type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        if type(duration) is not int or duration <= 0:
            continue
        if duration == 10080:
            label = "7 天"
        elif duration % 60 == 0:
            label = f"{duration // 60} 小时"
        else:
            label = f"{duration} 分钟"
        reset = window.get("resetsAt")
        reset_text = "重置时间未回传"
        if type(reset) is int and 0 < reset < 4_102_444_800:
            reset_text = datetime.fromtimestamp(reset, SHANGHAI).strftime("%m-%d %H:%M 重置")
        windows.append(f"{label}窗口剩余 {100 - used:g}%（{reset_text}）")

    if not windows:
        raise ProviderError("Codex 官方客户端暂未提供账户额度窗口。")
    checked = fetched_at.astimezone(SHANGHAI).strftime("%m-%d %H:%M")
    return f"Codex {' · '.join(windows)}\n北京时间 {checked} 查询"


def codex_quota() -> str:
    """Read current account windows through official Codex app-server stdio."""
    try:
        response = _read_quota()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ProviderError("Mac 暂时无法从 Codex 官方客户端读取账户额度。") from exc
    return _quota_text(response, datetime.now(SHANGHAI))


def home_status() -> str:
    """Check a configured Home Assistant endpoint without credentials."""
    host = os.environ.get("ANDROID_WORKBENCH_HA_HOST", HA_HOST).strip()
    if not host:
        raise ProviderError("未配置 Home Assistant 地址，请设置环境变量 ANDROID_WORKBENCH_HA_HOST。")
    connection = http.client.HTTPConnection(host, 80, timeout=2)
    try:
        connection.request("GET", "/api/")
        with connection.getresponse() as response:
            if response.status in (200, 401):
                return "Home Assistant 可达。仅检查了 API 连通性。"
            raise ProviderError(f"Home Assistant API 返回 HTTP {response.status}。")
    except (OSError, http.client.HTTPException) as exc:
        raise ProviderError("Mac 暂时连不上 Home Assistant。") from exc
    finally:
        connection.close()
