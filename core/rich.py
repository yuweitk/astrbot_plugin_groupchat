"""Synchronous, offline message snapshots. Run in a worker, e.g. asyncio.to_thread.

Only pass outgoing=True for trusted local sends. Raw QQ data is metadata only.
Media without a usable source keeps its position as a type/name placeholder.
"""

from __future__ import annotations

import base64
import inspect
import io
import os
import re
import stat
import sys
import wave
from itertools import islice
from pathlib import Path
from types import MemberDescriptorType
from typing import Any
from urllib.parse import unquote, urlsplit

from PIL import Image

_ITEM = 8 * 1024**2
_TOTAL = 12 * 1024**2
_MAX_PARTS = 128
_MAX_MEDIA = 32
_MAX_DEPTH = 6
_MAX_TEXT = 8192
_MAX_CHARS = 32768
_HOSTS = frozenset(
    {
        "multimedia.nt.qq.com.cn",
        "multimedia.nt.qq.com",
        "gchat.qpic.cn",
        "c2cpicdw.qpic.cn",
    }
)
_EXT = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "bmp"},
    "audio": {"mp3", "wav", "ogg", "opus", "amr", "silk", "m4a", "flac"},
    "video": {"mp4", "mov", "webm", "mkv", "avi"},
}
_MEDIA = {
    "image": "image",
    "record": "audio",
    "voice": "audio",
    "audio": "audio",
    "video": "video",
    "file": "file",
}
_LABEL = {"image": "图片", "audio": "语音", "video": "视频", "file": "文件"}
# Classic QQ face ids. Adapter-provided text always takes precedence.
_FACE_NAMES = {
    "0": "惊讶",
    "1": "撇嘴",
    "2": "色",
    "3": "发呆",
    "4": "得意",
    "5": "流泪",
    "6": "害羞",
    "7": "闭嘴",
    "8": "睡",
    "9": "大哭",
    "10": "尴尬",
    "11": "发怒",
    "12": "调皮",
    "13": "呲牙",
    "14": "微笑",
    "15": "难过",
    "16": "酷",
    "18": "抓狂",
    "19": "吐",
    "20": "偷笑",
    "21": "可爱",
    "22": "白眼",
    "23": "傲慢",
    "24": "饥饿",
    "25": "困",
    "26": "惊恐",
    "27": "流汗",
    "28": "憨笑",
    "29": "大兵",
    "30": "奋斗",
    "31": "咒骂",
    "32": "疑问",
    "33": "嘘",
    "34": "晕",
    "35": "折磨",
    "36": "衰",
    "37": "骷髅",
    "38": "敲打",
    "39": "再见",
    "41": "发抖",
    "42": "爱情",
    "43": "跳跳",
    "49": "拥抱",
    "53": "蛋糕",
    "54": "闪电",
    "55": "炸弹",
    "56": "刀",
    "57": "足球",
    "59": "便便",
    "60": "咖啡",
    "61": "饭",
    "63": "玫瑰",
    "64": "凋谢",
    "66": "爱心",
    "67": "心碎",
    "69": "礼物",
    "74": "太阳",
    "75": "月亮",
    "76": "赞",
    "77": "踩",
    "78": "握手",
    "79": "胜利",
    "85": "飞吻",
    "86": "怄火",
    "89": "西瓜",
    "96": "冷汗",
    "99": "擦汗",
    "100": "抠鼻",
    "101": "鼓掌",
    "102": "糗大了",
    "103": "坏笑",
    "104": "左哼哼",
    "105": "右哼哼",
    "106": "哈欠",
    "107": "鄙视",
    "108": "委屈",
    "109": "快哭了",
    "110": "阴险",
    "111": "亲亲",
    "112": "吓",
    "113": "可怜",
    "114": "菜刀",
    "115": "啤酒",
    "116": "篮球",
    "117": "乒乓",
    "118": "示爱",
    "119": "瓢虫",
    "120": "抱拳",
    "121": "勾引",
    "122": "拳头",
    "123": "差劲",
    "124": "爱你",
    "125": "NO",
    "126": "OK",
    "144": "灯笼",
    "145": "K歌",
    "146": "购物",
    "147": "邮件",
    "148": "帅",
    "151": "爆筋",
    "158": "高铁",
    "168": "闹钟",
    "169": "打伞",
    "171": "钻戒",
    "172": "沙发",
    "173": "纸巾",
    "174": "药",
    "175": "手枪",
    "176": "青蛙",
    "177": "茶",
    "178": "眨眼睛",
    "179": "泪奔",
    "180": "无奈",
    "181": "卖萌",
    "182": "小纠结",
    "183": "喷血",
    "184": "斜眼笑",
    "185": "doge",
    "187": "骚扰",
    "188": "笑哭",
    "190": "河蟹",
    "192": "栗子",
    "193": "幽灵",
    "194": "蛋",
    "197": "满血复活",
    "198": "衰",
    "199": "红包",
    "200": "大红包",
}


def _get(obj: Any, key: str):
    # File.file synchronously downloads on access. Never evaluate properties,
    # conversion methods, or a component's custom __getattr__.
    if obj is None:
        return None
    if isinstance(obj, dict):
        return dict.get(obj, key)
    value = inspect.getattr_static(obj, key, None)
    if isinstance(value, MemberDescriptorType):  # botpy uses __slots__
        try:
            return value.__get__(obj, type(obj))
        except (AttributeError, TypeError):
            return None
    return value


def _text(obj, *keys: str) -> str:
    for key in keys:
        value = _get(obj, key)
        if type(value) is str and value:
            return value
        if type(value) is int and value.bit_length() <= 128:
            return str(value)
    return ""


def _url(value: str) -> str:
    if not value or len(value) > 8192 or re.search(r"[\s\x00-\x1f\x7f\\#]", value):
        return ""
    # QQ also sends bare host/path. Compare the entire authority, excluding
    # userinfo, ports, trailing dots and all non-allowlisted subdomains.
    if value.startswith("//"):
        value = "https:" + value
    elif "://" not in value:
        value = "https://" + value
    try:
        u = urlsplit(value)
    except ValueError:
        return ""
    if u.scheme == "https" and u.netloc.isascii() and u.netloc.lower() in _HOSTS:
        return "https://" + u.netloc.lower() + value[len("https://") + len(u.netloc) :]
    return ""


def _name(obj) -> str:
    name = _text(obj, "filename", "name", "file_name")[:4096]
    if "://" in name or name.startswith("data:"):
        return ""
    name = re.split(r"[/\\]", name)[-1]
    name = re.sub(r'[\x00-\x1f\x7f:*?"<>|]', "_", name).strip(" .")
    return name[:180]


def _image_format(data: bytes) -> tuple[str, str]:
    formats = ("JPEG", "PNG", "GIF", "WEBP", "BMP")
    with Image.open(io.BytesIO(data), formats=formats) as im:
        if im.width * im.height > 24_000_000:
            raise ValueError("too many pixels")
        fmt = im.format.lower()
        im.verify()
    # verify() alone accepts some truncated JPEGs. Decode the first frame.
    with Image.open(io.BytesIO(data), formats=formats) as im:
        im.load()
    return ("jpg" if fmt == "jpeg" else fmt, "image/" + fmt)


def _av_format(data: bytes, kind: str) -> tuple[str, str]:
    # Check container headers and stream markers without invoking a player.
    if len(data) < 16:
        raise ValueError
    if data[4:8] == b"ftyp" and 16 <= int.from_bytes(data[:4], "big") <= len(data):
        if b"mdat" in data and b"moov" in data:
            if kind == "audio" and b"soun" in data and b"vide" not in data:
                return "m4a", "audio/mp4"
            if kind == "video" and b"vide" in data:
                return (
                    ("mov", "video/quicktime")
                    if data[8:12] == b"qt  "
                    else ("mp4", "video/mp4")
                )
    if kind == "video":
        if data.startswith(b"\x1aE\xdf\xa3") and b"\x18S\x80g" in data:
            if b"webm" in data[:128]:
                return "webm", "video/webm"
            if b"matroska" in data[:128]:
                return "mkv", "video/x-matroska"
        if data.startswith(b"RIFF") and data[8:12] == b"AVI " and b"movi" in data:
            return "avi", "video/x-msvideo"
    elif kind == "audio":
        if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            with wave.open(io.BytesIO(data), "rb") as stream:
                if stream.getnframes() and stream.readframes(1):
                    return "wav", "audio/wav"
        if data.startswith(b"OggS\x00") and (
            b"OpusHead" in data[:512] or b"\x01vorbis" in data[:512]
        ):
            return "ogg", "audio/ogg"
        if (
            data.startswith(b"fLaC")
            and len(data) > 42
            and data[4:8] in (b"\x00\x00\x00\x22", b"\x80\x00\x00\x22")
        ):
            return "flac", "audio/flac"
        if data.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
            return "amr", "audio/amr"
        if data.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
            return "silk", "audio/silk"
        offset = 0
        if data.startswith(b"ID3") and max(data[6:10]) < 128:
            offset = 10 + sum(v << (7 * i) for i, v in enumerate(reversed(data[6:10])))
        frame = data[offset : offset + 4]
        if (
            len(frame) == 4
            and frame[0] == 255
            and frame[1] & 0xFE in (0xFA, 0xF2, 0xE2)
            and 0 < frame[2] >> 4 < 15
            and frame[2] & 12 != 12
        ):
            return "mp3", "audio/mpeg"
    raise ValueError


def media_bytes(data: bytes, kind: str = "image") -> dict:
    """Build a validated inline segment. Invalid, mismatched or oversize data raises ValueError."""
    if (
        type(data) is not bytes
        or not 0 < len(data) <= _ITEM
        or type(kind) is not str
        or kind not in ("image", "audio", "video")
    ):
        raise ValueError("invalid media type or size")
    try:
        ext, mime = _image_format(data) if kind == "image" else _av_format(data, kind)
    except Exception:
        # Malformed input raises different exceptions across Pillow codecs.
        raise ValueError("invalid or unsupported media") from None
    return {"type": kind, "name": f"{kind}.{ext}", "blob": data, "mime": mime}


def _roots() -> tuple[Path, ...]:
    # Importing astrbot.core standalone initializes configuration and storage.
    # Only use the path helper from the already running host.
    paths = sys.modules.get("astrbot.core.utils.astrbot_path")
    if paths is None:
        return ()

    # Do not realpath individual subdirectories: even a linked media root is denied.
    data = Path(paths.get_astrbot_root()) / "data"
    return data / "temp", data / "plugin_data" / "astrbot_plugin_groupchat" / "media"


def _read_local(value: str, kind: str, limit: int) -> bytes:
    if value.startswith("file:///"):
        uri = urlsplit(value)
        if uri.query or uri.fragment:
            return b""
        value = unquote(uri.path, errors="strict")
    path = Path(value)
    if (
        not path.is_absolute()
        or path.anchor != "/"
        or ".." in path.parts
        or path.suffix.lower()[1:] not in _EXT[kind]
        or not any(path.is_relative_to(root) for root in _roots())
    ):
        return b""
    # Walk by descriptor. A rename/symlink swap between validation and open
    # must not redirect a read. Fail closed where this API is unavailable.
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        return b""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(
            os.open(path.name, flags | os.O_NONBLOCK, dir_fd=fd), "rb"
        ) as file:
            info = os.fstat(file.fileno())
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1
                and 0 < info.st_size <= limit
            ):
                return file.read(limit + 1)
    finally:
        os.close(fd)
    return b""


def _inline(source, kind: str, limit: int, outgoing: bool) -> dict | None:
    if not limit or kind == "file":
        return None
    try:
        if type(source) is bytes:
            data = source
        elif type(source) is not str or not source:
            return None
        elif source.startswith(("base64://", "data:")):
            start = 9
            if source.startswith("data:"):
                header = re.match(r"data:[\w.+/-]*;base64,", source[:128], re.I)
                if not header:
                    return None
                start = header.end()
            if len(source) - start > 4 * ((limit + 2) // 3):
                return None
            data = base64.b64decode(source[start:], validate=True)
        elif outgoing and len(source) <= 4096 and source.startswith(("/", "file:///")):
            data = _read_local(source, kind, limit)
        else:
            return None
        if 0 < len(data) <= limit:
            return media_bytes(data, kind)
    except (OSError, ValueError):
        pass
    return None


def _media(obj, kind: str, limit: int, outgoing: bool) -> dict:
    sources = [
        _get(obj, key) for key in ("url", "file_", "file", "path", "blob", "data")
    ]
    name = _name(obj) or _LABEL[kind]
    for value in sources:
        if type(value) is str and (url := _url(value)):
            return {"type": kind, "name": name, "url": url}
    for value in sources:
        if segment := _inline(value, kind, limit, outgoing):
            return segment
    return {"type": kind, "name": name}


def _attachment(obj) -> dict:
    name = _name(obj)
    mime = (
        _text(obj, "content_type", "contentType", "mime")[:256]
        .partition(";")[0]
        .strip()
        .lower()
    )
    kind = _MEDIA.get(mime.partition("/")[0], "file")
    url = _url(_text(obj, "url"))
    wav = _url(_text(obj, "voice_wav_url"))
    if kind == "file":
        suffix = Path(name or urlsplit(url).path).suffix.lower()[1:]
        kind = next((k for k, exts in _EXT.items() if suffix in exts), "file")
        if kind == "file" and wav:
            kind = "audio"
    row = {"type": kind, "name": name or _LABEL[kind]}
    if url:
        row["url"] = url
    if kind == "audio":
        # Keep the original URL for matching adapter Record components only.
        if wav:
            row["_original"] = url
            row["url"] = wav
        asr = _get(obj, "asr_refer_text")
        if type(asr) is str and (text := asr[:2048].strip()):
            row["_asr"] = text
    return row


def _take_match(unused: list[dict], extra: dict, *, exact_media=False) -> dict | None:
    """Consume one occurrence. Prefer URL identity over a source-less placeholder."""
    kind = extra["type"]
    fallback = None
    for i, row in enumerate(unused):
        if kind == "text" and row["type"] == "text" and not exact_media:
            if row["text"].strip() == extra["text"].strip():
                return unused.pop(i)
        if kind not in _LABEL or row["type"] not in _LABEL:
            continue
        if row.get("url") and extra.get("url"):
            sources = (extra["url"], extra.get("_original"))
            if row["url"] in sources or extra["url"] == row.get("_original"):
                return unused.pop(i)
        elif (
            not exact_media
            and fallback is None
            and kind == row["type"]
            and "blob" not in row
            and "blob" not in extra
        ):
            # The adapter may replace a voice URL with a local WAV path.
            fallback = i
    return unused.pop(fallback) if fallback is not None else None


def _enrich(row: dict, extra: dict) -> None:
    if row["type"] == "file" and extra["type"] != "file":
        row["type"] = extra["type"]
    if extra["name"] not in _LABEL.values():
        row["name"] = extra["name"]
    if "_original" in extra:
        row.update(url=extra["url"], _original=extra["_original"])
    elif "url" in extra:
        row.setdefault("url", extra["url"])
    if "_asr" in extra:
        row["_asr"] = extra["_asr"]


def _overlay(rows: list[dict], extras: list[dict], *, parent=False) -> list[dict]:
    """Keep raw-only parts before the next matched neighbor, if any."""
    if not rows or not extras:
        return rows or extras
    unused = list(rows)
    before = {}
    pending = []
    prefix = []
    for extra in extras:
        row = _take_match(unused, extra)
        if row is None:
            pending.append(extra)
            continue
        if parent and not before:
            prefix, pending = pending, []
        before[id(row)] = pending
        pending = []
        if row["type"] in _LABEL:
            _enrich(row, extra)
    if parent and not before:
        return extras + rows
    result = prefix
    for row in rows:
        result.extend(before.get(id(row), ()))
        result.append(row)
    return result + pending


def _quote(obj) -> str:
    if preview := _text(obj, "message_str", "text", "content"):
        return preview
    chain = _get(obj, "chain")
    if isinstance(chain, (list, tuple)):
        pieces = []
        for field in chain[:_MAX_PARTS]:
            tag = _tag(field)
            if tag in ("plain", "text"):
                pieces.append(_text(field, "text")[:_MAX_TEXT])
            elif tag in _MEDIA:
                pieces.append("[" + _LABEL[_MEDIA[tag]] + "]")
        if pieces:
            return "".join(pieces)
    return "[附件]" if _get(obj, "attachments") else "[引用]"


def _tag(part) -> str:
    value = _get(part, "type")
    # AstrBot's ComponentType is a str Enum, AtAll also carries type=At.
    return str.lower(value) if isinstance(value, str) else type(part).__name__.lower()


def _ordinary(tag: str, obj) -> dict:
    if tag in ("plain", "text"):
        return {"type": "text", "text": _text(obj, "text", "content")}
    if tag in ("at", "atall"):
        target = _text(obj, "qq", "user_id", "id")
        who = (
            "全体成员"
            if tag == "atall" or target == "all"
            else _text(obj, "name") or target
        )
        return {"type": "at", "text": "@" + who}
    if tag in ("reply", "quote"):
        return {"type": "quote", "text": _quote(obj)}
    if tag in ("markdown", "md"):
        return {"type": "markdown", "text": _text(obj, "content", "text", "markdown")}
    if tag == "face":
        raw_id = _text(obj, "id", "face_id", "faceId")
        label = _text(obj, "name", "text") or _FACE_NAMES.get(raw_id, "")
        row = {"type": "face", "text": "[" + (label or "表情") + "]"}
        # Only a bare numeric id may address a bundled asset.
        if raw_id.isdigit() and 0 < len(raw_id) <= 4:
            row["id"] = raw_id
        if label:
            row["name"] = label[:40]
        return row
    text = _text(obj, "text") if tag == "unknown" else ""
    return {"type": "unknown", "text": text or "[未知消息]"}


def _card(ark, rows: list[dict]) -> None:
    # ARK fields also contain arbitrary jump URLs, previews and source icons.
    fields = _get(ark, "fields")
    existing = "\n".join(r["text"] for r in rows if r["type"] == "text")
    summary = []
    for obj, keys in (
        (ark, ("ark_name", "ark_type")),
        (ark, ("prompt",)),
        (fields, ("title",)),
        (fields, ("desc",)),
        (fields, ("source",)),
        (fields, ("nickname",)),
        (fields, ("address",)),
    ):
        value = _text(obj, *keys)[:512].strip()
        if not value or re.search(r"//|(?:data|javascript|file):", value, re.I):
            continue
        if value not in existing and not any(value in line for line in summary):
            summary.append(value)
    if summary or not existing.strip():
        rows.append({"type": "text", "text": "[卡片]" + "\n".join(summary)})


def _combine(children: list[dict], rows: list[dict]) -> list[dict]:
    # QQ can mirror the concatenated child text and all images at the parent.
    # Keep the children's interleaving, including identical sibling messages.
    texts = [
        r["text"].strip()
        for r in children
        if r["type"] == "text" and not r.get("_heading")
    ]
    if len(texts) > 1:
        joined = {sep.join(texts) for sep in ("", "\n", " ")}
        for i, row in enumerate(rows):
            if row["type"] == "text" and row["text"].strip() in joined:
                rows.pop(i)
                break
    return _overlay(children, rows, parent=True)


def _quoted(children: list[dict], rows: list[dict]) -> list[dict]:
    # The outer text is the reply, even when identical to the quoted text.
    quote = next((r for r in rows if r["type"] == "quote"), None)
    if quote:
        rows.remove(quote)
    for child in children:
        if child["type"] in ("text", "markdown"):
            child["type"] = "quote"
    if (
        quote
        and children
        and children[0]["type"] == "quote"
        and children[0]["text"].strip() == quote["text"].strip()
    ):
        children[0] = quote
    if not children or children[0]["type"] != "quote":
        children.insert(
            0, quote or {"type": "quote", "text": "[附件]" if children else "[引用]"}
        )
    unused = list(children)
    reply = []
    for row in rows:
        match = _take_match(unused, row, exact_media=True)
        if match is None:
            reply.append(row)
        else:
            _enrich(match, row)
    return children + reply


class _QQ:
    """Share work limits across the entire tree, including cyclic input."""

    def __init__(self):
        self.nodes = _MAX_PARTS
        self.attachments = _MAX_PARTS

    def expand(self, obj, rows: list[dict], depth: int = 0) -> list[dict]:
        kind = _text(obj, "message_type")
        elements = _get(obj, "msg_elements")
        nested = isinstance(elements, (list, tuple)) and bool(elements)
        if depth:
            text = _text(obj, "content")[:_MAX_TEXT]
            if text.strip():
                rows.append({"type": "text", "text": text})
        elif nested or kind == "3":
            rows = [r for r in rows if r["type"] != "text" or r["text"].strip()]
        if kind == "3" or _get(obj, "ark_data"):
            _card(_get(obj, "ark_data"), rows)

        attachments = _get(obj, "attachments")
        if isinstance(attachments, (list, tuple)):
            items = attachments[: self.attachments]
            self.attachments -= len(items)
            rows = _overlay(
                rows, [_attachment(item) for item in items if item is not None]
            )

        children = []
        if nested and depth < _MAX_DEPTH:
            for element in elements:
                if not self.nodes:
                    break
                self.nodes -= 1
                if element is None:
                    continue
                if kind == "102":
                    author = _text(
                        _get(element, "author"), "member_nickname", "username"
                    )
                    if author:
                        children.append(
                            {
                                "type": "text",
                                "text": f"【{author[:80]}】",
                                "_heading": True,
                            }
                        )
                children.extend(self.expand(element, [], depth + 1))
                if len(children) >= _MAX_PARTS:
                    break
        if kind == "103" and (nested or not depth):
            return _quoted(children, rows)
        if children:
            rows = _combine(children, rows)
        if kind == "102":
            rows.insert(0, {"type": "text", "text": "[聊天记录]", "_heading": True})
        if not rows and (depth or kind not in ("", "0")):
            rows.append({"type": "text", "text": "[未知消息]"})
        return rows[:_MAX_PARTS]


def _finish(rows: list[dict]) -> list[dict]:
    result = []
    chars = _MAX_CHARS
    media = _MAX_MEDIA
    for row in rows:
        if len(result) >= _MAX_PARTS:
            break
        if row["type"] in _LABEL:
            if not media:
                continue
            media -= 1
        if "text" in row:
            if not chars:
                continue
            row["text"] = row["text"][: min(chars, _MAX_TEXT)]
            chars -= len(row["text"])
        row.pop("_heading", None)
        row.pop("_original", None)
        asr = row.pop("_asr", None)
        result.append(row)
        if asr and chars > len("[语音转写] ") and len(result) < _MAX_PARTS:
            text = ("[语音转写] " + asr)[:chars]
            result.append({"type": "text", "text": text})
            chars -= len(text)
    return result


def snapshot(parts: Any, raw: Any = None, *, outgoing: bool = False) -> list[dict]:
    """Extract a chain in order. Pass the incoming QQ message as raw, never the triggering event for sends."""
    payload = _get(raw, "raw_data") if not outgoing else None

    def qq(key):
        if not outgoing:
            return _get(payload, key) or _get(raw, key)
        return None

    private = not outgoing and not any(
        qq(key) for key in ("group_openid", "group_id", "guild_id")
    )
    rows = []
    remaining = _TOTAL
    for part in islice(parts or (), _MAX_PARTS):
        if type(part) is str:
            if part:
                rows.append({"type": "text", "text": part[:_MAX_TEXT]})
            continue
        tag = _tag(part)
        obj = part
        if isinstance(part, dict) and isinstance(part.get("data"), dict):
            obj = part["data"]
        if (
            tag == "at"
            and private
            and _text(obj, "qq", "user_id") == "qq_official"
            and not _text(obj, "name")
        ):
            private = False
            continue
        if tag in _MEDIA:
            row = _media(obj, _MEDIA[tag], min(_ITEM, remaining), outgoing)
            remaining -= len(row.get("blob", b""))
        else:
            row = _ordinary(tag, obj)
            if row["type"] == "text" and not row["text"]:
                continue
            row["text"] = row["text"][:_MAX_TEXT]
        rows.append(row)

    # Preserve the adapter's face and mention conversions. Restore whitespace
    # only when QQ's sole plain component matches the stripped original.
    content = qq("content")
    if type(content) is str:
        content = content[:_MAX_TEXT]
    body = [
        r for r in rows if r["type"] in ("at", "face", "markdown", "text", "unknown")
    ]
    if len(body) == 1 and body[0]["type"] == "text" and type(content) is str:
        if body[0]["text"] == content.strip():
            body[0]["text"] = content
    elif not body:
        md = qq("markdown")
        markdown = md if type(md) is str else _text(md, "content")
        if markdown or (type(content) is str and content):
            row = {
                "type": "markdown" if markdown else "text",
                "text": (markdown or content)[:_MAX_TEXT],
            }
            position = next(
                (i for i, r in enumerate(rows) if r["type"] != "quote"), len(rows)
            )
            rows.insert(position, row)
    if not outgoing:
        fields = ("message_type", "msg_elements", "ark_data", "attachments")
        rows = _QQ().expand({key: qq(key) for key in fields}, rows)
        if _text(qq("message_reference"), "message_id") and not any(
            r["type"] == "quote" for r in rows
        ):
            rows.insert(0, {"type": "quote", "text": "[引用]"})
    return _finish(rows)
