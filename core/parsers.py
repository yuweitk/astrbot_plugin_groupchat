"""Parse platform fields and AstrBot components without retaining raw event payloads."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import unquote


def field(obj: Any, key: str, default=None):
    return (
        obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)
    )


def message_time(value: Any) -> int:
    now = int(time.time())
    try:
        ts = (
            int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
            if isinstance(value, str) and not value.isdigit()
            else int(value)
        )
        if ts > 10**12:
            ts //= 1000
        if 0 < ts <= now + 60:
            return min(now, ts)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return now


def extract_ref_idx(raw: Any, *, quoted: bool = False) -> str:
    if not quoted:
        direct = field(field(raw, "ext_info"), "ref_idx")
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
    key = "ref_msg_idx" if quoted else "msg_idx"
    scene = field(field(raw, "raw_data") or raw, "message_scene") or field(
        raw, "message_scene"
    )
    ext = field(scene, "ext") or []
    for value in [ext] if isinstance(ext, str) else ext:
        if isinstance(value, str) and (
            match := re.search(rf"(?:^|[?&]){key}=([^&]+)", value)
        ):
            return unquote(match.group(1)).strip()
    return ""


def receipt(resp: dict) -> dict[str, str]:
    data = resp.get("data")
    body = data if isinstance(data, dict) else resp
    return {
        "msg_id": str(body.get("id") or body.get("message_id") or resp.get("id") or ""),
        "ref_id": extract_ref_idx(body) or extract_ref_idx(resp),
        **({"ts": message_time(body["timestamp"])} if body.get("timestamp") else {}),
    }


def describe(parts: list, raw=None, self_id: str = "") -> dict:
    chunks = []
    image = False
    qid = preview = author = ""
    labels = {
        "File": "文件",
        "Video": "视频",
        "Record": "语音",
        "Face": "表情",
        "Forward": "转发",
        "Nodes": "转发",
        "AtAll": "@全体成员",
    }
    for part in parts or []:
        cls = type(part).__name__
        if cls == "Plain":
            chunks.append(str(part.text or ""))
        elif cls == "Image":
            image = True
        elif cls == "At":
            chunks.append(
                "@" + str(field(part, "name") or field(part, "qq") or "") + " "
            )
        elif cls == "Reply":
            qid = str(field(part, "id") or "")
            preview = str(field(part, "message_str") or field(part, "text") or "")
            author = str(field(part, "sender_id") or "")
            if not preview and any(
                type(x).__name__ == "Image" for x in field(part, "chain") or []
            ):
                preview = "[图片]"
        elif cls in labels:
            chunks.append("[" + labels[cls] + "]")
    data = field(raw, "raw_data") or raw
    ref = field(data, "message_reference") or field(raw, "message_reference")
    qid = (
        extract_ref_idx(raw, quoted=True) or qid or str(field(ref, "message_id") or "")
    )
    elements = field(data, "msg_elements") or field(raw, "msg_elements")
    if (
        str(field(data, "message_type") or field(raw, "message_type")) == "103"
        and isinstance(elements, list)
        and elements
    ):
        elem = elements[0]
        qid = qid or str(
            field(elem, "msg_idx")
            or field(elem, "id")
            or field(elem, "message_id")
            or ""
        )
        preview = preview or str(
            field(elem, "content") or ("[附件]" if field(elem, "attachments") else "")
        )
        who = field(elem, "author")
        author = author or str(
            field(who, "id")
            or field(who, "member_openid")
            or field(who, "user_openid")
            or field(elem, "sender_id")
            or ""
        )
    mine = bool(
        author
        and author == self_id
        and self_id not in ("0", "unknown_selfid", "qq_official", "qq_official_webhook")
    )
    return {
        "text": "".join(chunks).strip(),
        "image": image,
        "quote_id": qid,
        "quote_text": preview,
        "reply_to_me": mine,
    }


def private_name(user: str, *candidates: Any) -> str:
    """Use only a real display name from this private conversation's sender."""
    for value in candidates:
        if isinstance(value, str):
            nick = value.strip()
            if nick and nick.casefold() not in (
                user.casefold(),
                "unknown",
                "none",
                "null",
            ):
                return nick[:150]
        elif value is not None:
            for key in (
                "username",
                "nickname",
                "nick_name",
                "display_name",
                "user_nickname",
            ):
                nick = field(value, key)
                if isinstance(nick, str) and (clean := private_name(user, nick)):
                    return clean
    return ""


_LEGACY_SELF = re.compile(r"(?<![\w@])@qq_official(?:_webhook)?(?![A-Za-z0-9_.-])")


def legacy_display(text: str, bot: str, kind: str) -> str:
    """Only apply to v0.2 incoming records, never rewrite stored plaintext."""
    if kind == "private":
        return re.sub(r"^@qq_official(?:_webhook)?(?:\s+|$)", "", text, count=1)
    return _LEGACY_SELF.sub(lambda _: "@" + bot, text)


def label_mentions(chain, items, bot: str, self_id: str, group: bool) -> None:
    if not group:
        return
    targets = {"qq_official", "qq_official_webhook"}
    if self_id and self_id not in ("0", "unknown_selfid", "all"):
        targets.add(self_id)
    ats = iter(item for item in items if item["type"] == "at")
    for component in chain:
        if type(component).__name__ not in ("At", "AtAll"):
            continue
        item = next(ats, None)
        if item is not None and str(field(component, "qq") or "") in targets:
            item["text"] = "@" + bot


def summary_text(items: list[dict]) -> str:
    labels = {"image": "[图片]", "video": "[视频]", "audio": "[语音]", "file": "[文件]"}
    return "".join(
        (item.get("text") or labels.get(item["type"], ""))
        + (" " if item["type"] == "at" else "")
        for item in items
        if item["type"] != "quote"
    ).strip()
