"""把浏览器无法直接播放的语音（SILK / AMR 等）转成 WAV 供控制台预览。

QQ 收到的语音在本地缓存里通常是 audio/silk（或 amr），浏览器 <audio> 无法
解码。这里在读取媒体时按需转成 PCM WAV，播放和拖动进度条都可用。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import subprocess
import tempfile
import threading
import wave
from collections import OrderedDict
from pathlib import Path

from astrbot.api import logger

_BROWSER_AUDIO = {"audio/wav", "audio/x-wav", "audio/mpeg", "audio/ogg", "audio/flac", "audio/mp4"}
_CACHE_MAX_BYTES = 64 * 1024 * 1024
_cache: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
_cache_lock = threading.Lock()
_SILK_HEADERS = (b"\x02#!SILK_V3", b"\x03#!SILK_V3", b"#!SILK_V3")
_RUNTIME_ROOT = Path(__file__).resolve().parent.parent / "silk_converter"


def _silk_to_wav(data: bytes) -> bytes:
    import pysilk

    raw = data
    # QQ/Tencent voice payloads may include a 0x02 or 0x03 marker before SILK.
    if raw.startswith((b"\x02#!SILK_V3", b"\x03#!SILK_V3")):
        raw = raw[1:]
    source = io.BytesIO(raw)
    pcm = io.BytesIO()
    pysilk.decode(source, pcm, 24000)
    pcm.seek(0)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(pcm.read())
    return output.getvalue()


def _ffmpeg_binary() -> str | None:
    bundled = _RUNTIME_ROOT / "linux-x64" / "ffmpeg"
    if bundled.is_file():
        try:
            if not os.access(bundled, os.X_OK):
                bundled.chmod(bundled.stat().st_mode | 0o111)
            return str(bundled)
        except OSError:
            pass
    import shutil

    return shutil.which("ffmpeg")


def _ffmpeg_to_wav(data: bytes) -> bytes:
    ffmpeg = _ffmpeg_binary()
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg")
    with tempfile.TemporaryDirectory(prefix="groupchat-audio-") as directory:
        source = Path(directory) / "input.audio"
        output = Path(directory) / "output.wav"
        source.write_bytes(data)
        process = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(source),
                "-acodec",
                "pcm_s16le",
                "-ar",
                "24000",
                "-ac",
                "1",
                str(output),
            ],
            capture_output=True,
            check=False,
            timeout=60,
        )
        if process.returncode != 0 or not output.is_file() or not output.stat().st_size:
            error = process.stderr.decode(errors="replace").strip()
            raise RuntimeError(error or f"ffmpeg 退出码 {process.returncode}")
        return output.read_bytes()


def convert_for_browser(data: bytes, mime: str) -> tuple[bytes, str]:
    """返回浏览器可直接播放的 (bytes, mime)；无需转换时原样返回。"""
    mime = (mime or "application/octet-stream").split(";", 1)[0].strip().lower()
    if not mime.startswith("audio/") or mime in _BROWSER_AUDIO:
        return data, mime or "application/octet-stream"
    if not data:
        return data, mime

    cache_key = hashlib.sha1(data, usedforsecurity=False).hexdigest() + "|" + mime
    with _cache_lock:
        cached = _cache.get(cache_key)
        if cached is not None:
            _cache.move_to_end(cache_key)
            return cached

    try:
        if mime == "audio/silk" or data.startswith(_SILK_HEADERS):
            converted = _silk_to_wav(data)
        else:
            converted = _ffmpeg_to_wav(data)
        result = (converted, "audio/wav")
    except Exception as exc:
        logger.warning(f"[群聊控制台] 语音转换为浏览器可播放格式失败（{mime}）：{exc}")
        return data, mime

    with _cache_lock:
        _cache[cache_key] = result
        total = sum(len(value[0]) for value in _cache.values())
        while total > _CACHE_MAX_BYTES and len(_cache) > 1:
            _, (old, _) = _cache.popitem(last=False)
            total -= len(old)
    return result


async def convert_for_browser_async(data: bytes, mime: str) -> tuple[bytes, str]:
    return await asyncio.to_thread(convert_for_browser, data, mime)
