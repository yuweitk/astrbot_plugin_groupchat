"""QQ official SDK direct sends. Only project fields visible to the recipient."""

from __future__ import annotations

import json
import re
from typing import Any

from .parsers import field, receipt


def metadata(response: Any) -> dict:
    if isinstance(response, (str, bytes)):
        try:
            response = json.loads(response)
        except (ValueError, TypeError):
            return {}
    if not isinstance(response, dict):
        return {}
    if any(response.get(k) not in (None, 0, "0") for k in ("code", "err_code")):
        return {}
    info = receipt(response)
    return info if info["msg_id"] else {}


def buttons(keyboard: Any) -> str:
    labels = []
    for row in (field(field(keyboard, "content"), "rows") or [])[:5]:
        for button in (field(row, "buttons") or [])[:5]:
            label = field(field(button, "render_data"), "label")
            if isinstance(label, str) and label.strip():
                labels.append(label[:40])
    return " · ".join(labels) or ("[按钮模板]" if keyboard else "")


def visible_parts(payload: dict) -> list[dict]:
    if str(payload.get("msg_type")) == "6":
        return []
    md = payload.get("markdown")
    text = field(md, "content") or payload.get("content")
    parts = []
    if isinstance(text, str) and text.strip():
        text = re.sub(r"qqbot-media://[^\s)]+", "[图片素材]", text[:32000])
        parts.append({"type": "markdown" if md else "text", "text": text})
    elif md:
        parts.append({"type": "text", "text": "[Markdown 模板]"})
    if payload.get("media") or str(payload.get("msg_type")) == "7":
        parts.append({"type": "text", "text": "[媒体附件 · 仅收到发送回执]"})
    if payload.get("ark") or payload.get("embed"):
        parts.append({"type": "text", "text": "[分享卡片]"})
    labels = buttons(payload.get("keyboard"))
    if labels:
        parts.append(
            {"type": "text", "text": ("\n" if parts else "") + "[按钮] " + labels}
        )
    return parts
