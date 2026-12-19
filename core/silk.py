"""将常见音频转换为 Tencent SILK，参考伊蕾娜框架 core/message/silk.py。

QQ 官方机器人的语音消息（file_type=3）需要 SILK v3 格式；控制台上传的
MP3 / WAV / OGG / FLAC / M4A / AMR 等音频在发送前统一转成 SILK。
转换器随插件放在 silk_converter/ 下（Linux / Windows 两个平台）。
"""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import subprocess
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from astrbot.api import logger

SUPPORTED_RATES = (8000, 12000, 16000, 24000, 32000, 44100, 48000)
DEFAULT_RATE = 24000
DEFAULT_BITRATE = 24000
DEFAULT_COMPLEXITY = 0
_SILK_HEADERS = (b"\x02#!SILK_V3", b"#!SILK_V3")
_RUNTIME_ROOT = Path(__file__).resolve().parent.parent / "silk_converter"
_CONVERT_TIMEOUT = 60
_MAX_CONCURRENT_CONVERSIONS = 2
_semaphore = threading.BoundedSemaphore(_MAX_CONCURRENT_CONVERSIONS)


def is_silk(data: bytes) -> bool:
    """判断字节流是否已经是 SILK v3。"""
    return isinstance(data, bytes) and data.startswith(_SILK_HEADERS)


def is_audio_candidate(data: bytes) -> bool:
    """拒绝明显的网页/API 错误响应，其余格式交给 FFmpeg 判断。"""
    if not isinstance(data, bytes) or len(data) < 4:
        return False
    head = data[:64].lstrip().lower()
    return not head.startswith((b"<", b"{", b"["))


def _runtime_id() -> str | None:
    machine = platform.machine().lower()
    if machine not in {"amd64", "x86_64"}:
        return None
    if os.name == "nt":
        return "win-x64"
    if platform.system() == "Linux":
        return "linux-x64"
    return None


def _ensure_linux_executables(converter: Path) -> None:
    if os.name == "nt":
        return
    for executable in (converter, converter.with_name("ffmpeg")):
        if executable.is_file() and not os.access(executable, os.X_OK):
            with contextlib.suppress(OSError):
                executable.chmod(executable.stat().st_mode | 0o111)


@lru_cache(maxsize=1)
def _find_converter() -> str | None:
    configured = os.getenv("ASTRBOT_SILK_CONVERTER") or os.getenv(
        "ELAINA_SILK_CONVERTER", ""
    )
    configured = configured.strip()
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.is_file():
            _ensure_linux_executables(path)
            return str(path)
        return None

    runtime_id = _runtime_id()
    if runtime_id:
        name = "audio-to-silk.exe" if runtime_id == "win-x64" else "audio-to-silk"
        bundled = _RUNTIME_ROOT / runtime_id / name
        if bundled.is_file():
            _ensure_linux_executables(bundled)
            return str(bundled)

    return shutil.which("audio-to-silk")


def _encode_file(source: Path, output: Path, rate: int) -> None:
    converter = _find_converter()
    if not converter:
        raise RuntimeError("未找到当前平台的 audio-to-silk 转换器")

    command = [
        converter,
        str(source),
        "--output",
        str(output),
        "--rate",
        str(rate),
        "--bitrate",
        str(DEFAULT_BITRATE),
        "--complexity",
        str(DEFAULT_COMPLEXITY),
    ]
    try:
        process = subprocess.run(
            command,
            capture_output=True,
            check=False,
            timeout=_CONVERT_TIMEOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("语音转换超时") from exc
    if process.returncode != 0:
        error = process.stderr.decode(errors="replace").strip()
        raise RuntimeError(error or f"转换器退出码: {process.returncode}")
    with output.open("rb") as stream:
        if not is_silk(stream.read(10)):
            raise RuntimeError("转换器未生成有效的 Tencent SILK 数据")


def audio_to_silk(data: bytes, rate: int = DEFAULT_RATE) -> bytes:
    """调用独立转换器，将 FFmpeg 支持的音频字节转为 Tencent SILK。"""
    if is_silk(data):
        return data
    if rate not in SUPPORTED_RATES:
        raise ValueError(f"采样率 {rate} 不受支持, 可选: {SUPPORTED_RATES}")
    if not is_audio_candidate(data):
        raise ValueError("输入不是转换器支持的音频数据")

    with tempfile.TemporaryDirectory(prefix="groupchat-silk-") as directory:
        source = Path(directory) / "input.audio"
        output = Path(directory) / "output.silk"
        source.write_bytes(data)
        _encode_file(source, output, rate)
        return output.read_bytes()


async def convert_to_silk(data: bytes, rate: int = DEFAULT_RATE) -> bytes | None:
    """异步转换为 SILK；已经是 SILK 时原样返回，失败返回 None。"""
    if is_silk(data):
        return data
    if not is_audio_candidate(data):
        return None

    import asyncio

    def _run() -> bytes:
        with _semaphore:
            return audio_to_silk(data, rate)

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        logger.warning(f"[群聊控制台] 语音转换为 SILK 失败：{exc}")
        return None
