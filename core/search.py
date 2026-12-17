"""Read-only search of the current conversation's local journal."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Mapping

from quart import Response, jsonify, request

from . import store

_MEDIA = ("image", "audio", "video", "file")
# Inspect only top-level segment types. Quoted text, attachment URLs and blobs
# must never be part of either the search corpus or the response.
_TYPES = """
    SELECT json_extract(part.value, '$.type') AS media_type
    FROM json_each(CASE WHEN json_valid(p.segments) THEN p.segments ELSE '[]' END) part
    WHERE CASE WHEN part.type='object' THEN json_extract(part.value, '$.type') END
          IN ('image','audio','video','file')
"""


def _number(args: Mapping[str, str], key: str, default: int, maximum: int) -> int:
    if key not in args:
        return default
    value = args[key]
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > maximum:
        raise ValueError("分页或时间参数无效")
    return int(value)


def _search(log: store.Journal, args: Mapping[str, str]) -> dict:
    """GET search: start inclusive, end exclusive (Unix seconds), cursor exclusive."""
    bot, kind, chat = (args.get(key, "") for key in ("bot", "kind", "chat"))
    if kind not in ("group", "private") or not bot.strip() or not chat.strip():
        raise ValueError("请选择机器人和会话")
    q = args.get("q", "").strip()
    member = args.get("member", "").strip()
    media = args.get("media", "")
    if len(q) > 128 or len(member) > 150 or media not in ("", "any", *_MEDIA):
        raise ValueError("关键词、成员或媒体类型无效")
    limit = _number(args, "limit", 30, 100)
    cursor = _number(args, "cursor", 0, 2**63 - 1)
    start = _number(args, "start", 0, 253402300800)
    end = _number(args, "end", 0, 253402300800)
    if not limit or ("cursor" in args and not cursor):
        raise ValueError("分页参数无效")
    if "end" in args and end <= start:
        raise ValueError("结束日期不能早于开始日期")

    # scope_seq supports a backwards range scan. Stop after one extra hit,
    # including for deep pages. Do not count matches or load the whole history.
    where = [store.MATCH, "NOT EXISTS (SELECT 1 FROM recalled r WHERE r.seq=m.seq)"]
    bind = [bot, kind, chat]
    if cursor:
        where.append("m.seq < ?")
        bind.append(cursor)
    if "start" in args:
        where.append("m.ts >= ?")
        bind.append(start)
    if end:
        where.append("m.ts < ?")
        bind.append(end)
    if member:
        where.append("(m.sender=? OR instr(lower(m.name),lower(?))>0)")
        bind.extend((member, member))
    if q:
        where.append("instr(lower(m.text),lower(?))>0")
        bind.append(q)
    if media:
        condition = f"EXISTS ({_TYPES})"
        if media != "any":
            condition = f"? IN ({_TYPES})"
            bind.append(media)
        if media in ("any", "image"):
            condition = f"(m.image=1 OR {condition})"
        where.append(condition)

    sql = f"""SELECT m.seq, m.ts, m.sender, m.name, m.self, m.text, m.image,
                     instr(lower(m.text),lower(?)) AS hit,
                     (SELECT group_concat(media_type) FROM ({_TYPES})) AS types
              FROM messages m LEFT JOIN rich_parts p ON p.seq=m.seq
              WHERE {" AND ".join(where)} ORDER BY m.seq DESC LIMIT ?"""
    with log.connection() as db:
        rows = db.execute(sql, (q, *bind, limit + 1)).fetchall()
    items = []
    for row in rows[:limit]:
        text = row["text"]
        # SQLite instr() is one-based. Keep 60 characters before the match.
        left = max(0, row["hit"] - 1 - 60)
        right = left + 240
        preview = ("…" if left else "") + text[left:right]
        types = set((row["types"] or "").split(","))
        if row["image"]:
            types.add("image")
        items.append(
            {
                "seq": row["seq"],
                "ts": row["ts"],
                "sender": row["sender"],
                "name": row["name"],
                "self": bool(row["self"]),
                "text": preview + ("…" if right < len(text) else ""),
                "media": [key for key in _MEDIA if key in types],
            }
        )
    return {
        "items": items,
        "next_cursor": str(items[-1]["seq"]) if len(rows) > limit else "",
    }


class SearchMixin:
    log: store.Journal

    async def api_search(self) -> Response:
        try:
            if request.method != "GET" or any(
                len(v) != 1 for _, v in request.args.lists()
            ):
                raise ValueError("搜索请求无效")
            data = await asyncio.to_thread(_search, self.log, request.args.to_dict())
            # The page bridge may unwrap data before app.js checks success.
            response = jsonify(success=True, data={"success": True, **data})
        except ValueError as exc:
            response = jsonify(success=False, error=str(exc))
        except sqlite3.Error:
            # Never retry without the recall exclusion when the schema is unavailable.
            response = jsonify(success=False, error="本地历史暂时无法查询，请稍后重试")
        response.headers["Cache-Control"] = "no-store"
        return response
