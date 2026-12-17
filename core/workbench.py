"""Local operator preferences. Only AstrBot's default LLM branch is gated."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from typing import TYPE_CHECKING

from quart import Response, jsonify, request

from . import store
from .parsers import field
from .sender import SUPPORTED_PLATFORMS

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

_DEFAULT_REPLIES = [
    "收到，谢谢。",
    "请稍等，我来核实一下。",
    "方便补充一下具体情况吗？",
]
_KEYS = {"bot", "kind", "chat"}


def _scope(params: dict) -> store.Scope:
    bot, kind, chat = (params.get(k) for k in ("bot", "kind", "chat"))
    if kind not in ("group", "private") or not all(
        isinstance(s, str)
        and 0 < len(s) <= 256
        and s.isprintable()
        and s.strip() == s
        and s != "*"
        for s in (bot, chat)
    ):
        raise ValueError("请明确选择机器人、会话类型和会话")
    return bot, kind, chat


def _event_scope(event: AstrMessageEvent) -> store.Scope | None:
    if (
        field(event, "event_kind", "message") != "message"
        or event.get_platform_name() not in SUPPORTED_PLATFORMS
    ):
        return None
    message = event.message_obj
    raw = field(message, "raw_message")
    if any(
        field(obj, key)
        for obj in (raw, field(raw, "raw_data"))
        for key in ("channel_id", "guild_id")
    ):
        return None
    group = field(raw, "group_openid")
    gid = field(message, "group_id")
    if group and gid and group != gid:
        return None
    group = group or gid
    msg_type = event.get_message_type()
    expected = "GroupMessage" if group else "FriendMessage"
    if getattr(msg_type, "value", msg_type) != expected:
        return None
    return _scope(
        {
            "bot": event.get_platform_id(),
            "kind": "group" if group else "private",
            "chat": group or event.get_sender_id(),
        }
    )


def _deadline(log: store.Journal, scope: store.Scope) -> int:
    with log.connection() as db:
        # A never-opened workbench needs no migration on incoming messages.
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_preferences'"
        ).fetchone():
            return 0
        row = db.execute(
            f"SELECT until_ts FROM wb_preferences WHERE {store.MATCH}", scope
        ).fetchone()
        return row[0] if row else 0


def _schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS wb_preferences(
            bot TEXT NOT NULL, kind TEXT NOT NULL, chat TEXT NOT NULL,
            until_ts INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '', replies TEXT,
            PRIMARY KEY(bot, kind, chat));
        CREATE TABLE IF NOT EXISTS wb_favorites(
            seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE);
        CREATE TRIGGER IF NOT EXISTS wb_unfavorite_recalled AFTER INSERT ON recalled
        BEGIN DELETE FROM wb_favorites WHERE seq=NEW.seq; END;
    """)


def _text(value: object, limit: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= limit
        and "\x00" not in value
        and all(not 0xD800 <= ord(c) <= 0xDFFF for c in value)
    )


def _change(db: sqlite3.Connection, scope: store.Scope, patch: dict, now: int) -> None:
    if patch.keys() == {"favorite", "seq"}:
        seq, add = patch["seq"], patch["favorite"]
        if type(seq) is not int or not 0 < seq < 2**53 or type(add) is not bool:
            raise ValueError("收藏参数无效")
        if not db.execute(
            f"""SELECT 1 FROM messages WHERE {store.MATCH} AND seq=?
            AND NOT EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq)""",
            (*scope, seq),
        ).fetchone():
            raise ValueError("消息不在当前会话中、已过期或已撤回")
        if add:
            db.execute("INSERT OR IGNORE INTO wb_favorites VALUES(?)", (seq,))
        else:
            db.execute("DELETE FROM wb_favorites WHERE seq=?", (seq,))
        return

    if len(patch) != 1:
        raise ValueError("每次只更新一项会话偏好")
    key, value = next(iter(patch.items()))
    if key == "takeover_minutes" and type(value) is int and 0 <= value <= 1440:
        column, value = "until_ts", now + 60 * value if value else 0
    elif key == "pinned" and type(value) is bool:
        column = "pinned"
    elif key == "note" and _text(value, 500):
        column = "note"
    elif (
        key == "replies"
        and isinstance(value, list)
        and len(value) <= 20
        and all(
            _text(s, 300) and s.strip() and "\n" not in s and "\r" not in s
            for s in value
        )
    ):
        column, value = "replies", json.dumps(value, ensure_ascii=False)
    else:
        raise ValueError("会话偏好参数无效或超出限制")
    db.execute(
        f"""INSERT INTO wb_preferences(bot, kind, chat, {column}) VALUES(?,?,?,?)
        ON CONFLICT(bot,kind,chat) DO UPDATE SET {column}=excluded.{column}""",
        (*scope, value),
    )


def _workbench(log: store.Journal, params: dict, write: bool) -> dict:
    pins = not write and params.get("view") == "pins"
    if not write and params.keys() != ({"bot", "kind", "view"} if pins else _KEYS):
        raise ValueError("工作台参数无效")
    scope = _scope({**params, "chat": "_"} if pins else params)
    with log.connection() as db:
        _schema(db)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if pins:
            rows = db.execute(
                """SELECT chat FROM wb_preferences p WHERE bot=? AND kind=? AND pinned=1
                AND EXISTS (SELECT 1 FROM messages m WHERE (m.bot,m.kind,m.chat)=(p.bot,p.kind,p.chat))""",
                scope[:2],
            )
            return {"bot": scope[0], "kind": scope[1], "pins": [r[0] for r in rows]}
        if not db.execute(
            f"SELECT 1 FROM messages WHERE {store.MATCH} LIMIT 1", scope
        ).fetchone():
            raise ValueError("当前会话没有本地记录")
        now = int(time.time())
        if write:
            _change(db, scope, {k: v for k, v in params.items() if k not in _KEYS}, now)
        prefs = db.execute(
            f"SELECT * FROM wb_preferences WHERE {store.MATCH}", scope
        ).fetchone()
        marks = db.execute(
            f"""SELECT seq,ts FROM messages JOIN wb_favorites USING(seq)
            WHERE {store.MATCH} ORDER BY seq DESC LIMIT 101""",
            scope,
        ).fetchall()
        if len(marks) > 100:
            raise ValueError("本会话最多收藏 100 条，请先取消部分收藏")
        return {
            "bot": scope[0],
            "kind": scope[1],
            "chat": scope[2],
            "now": now,
            "takeover_until": prefs["until_ts"]
            if prefs and prefs["until_ts"] > now
            else 0,
            "note": prefs["note"] if prefs else "",
            "pinned": bool(prefs and prefs["pinned"]),
            "replies": json.loads(prefs["replies"])
            if prefs and prefs["replies"]
            else _DEFAULT_REPLIES,
            "favorites": [dict(row) for row in marks],
        }


async def _api(log: store.Journal, write: bool) -> Response:
    try:
        if write:
            params = await request.get_json(silent=True)
            if request.method != "POST" or request.args or not isinstance(params, dict):
                raise ValueError("请使用 JSON 提交单个会话的偏好")
        else:
            if request.method != "GET" or any(
                len(v) != 1 for _, v in request.args.lists()
            ):
                raise ValueError("工作台请求无效")
            params = request.args.to_dict()
        data = await asyncio.to_thread(_workbench, log, params, write)
        # The page bridge may strip the outer response before app.js sees it.
        response = jsonify(success=True, data={"success": True, **data})
    except ValueError as exc:
        response = jsonify(success=False, error=str(exc))
    except sqlite3.Error:
        response = jsonify(success=False, error="本地工作台暂时不可用，请稍后重试")
    response.headers["Cache-Control"] = "no-store"
    return response


class WorkbenchMixin:
    log: store.Journal

    async def api_workbench(self) -> Response:
        return await _api(self.log, False)

    async def api_preferences(self) -> Response:
        return await _api(self.log, True)

    async def suppress_ai(self, event: AstrMessageEvent) -> bool:
        """Call from a normal message hook. Leave commands and plugin replies alone."""
        try:
            scope = _event_scope(event)
            if not scope:
                return False
            until = await asyncio.to_thread(_deadline, self.log, scope)
            if until <= time.time():
                return False
            # This AstrBot version enters the default LLM branch on `not event.call_llm`.
            event.should_call_llm(True)
            return True
        except (AttributeError, TypeError, ValueError, sqlite3.Error):
            return False
