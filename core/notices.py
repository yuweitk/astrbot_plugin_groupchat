"""Local observations from manual directory reads. No QQ polling or event subscription."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
import time

from quart import Response, has_request_context, jsonify, request

from . import store

_TTL = 72 * 3600
_ROLES = {"member": "普通成员", "admin": "管理员", "owner": "群主"}
_SCOPES = {
    "all": "全部消息",
    "only_mention": "仅 @ 机器人",
    "mention_and_context": "@ 机器人及上下文",
}
_GRANTS = {
    "remove_member": "移除成员",
    "recall_others_message": "撤回他人消息",
    "at_all_members": "@全体",
}


def _valid(scope: store.Scope) -> bool:
    bot, kind, chat = scope
    return bool(
        bot.strip() and kind == "group" and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", chat)
    )


def _state(row: dict) -> dict[str, str]:
    # Project only recognized values. Missing/ambiguous flags cannot revoke a grant.
    fields = {}
    for key, label, choices in (
        ("member_role", "机器人角色", _ROLES),
        ("recv_msg_setting", "接收范围", _SCOPES),
    ):
        value = row.get(key)
        if isinstance(value, str) and value in choices:
            fields[label] = choices[value]
    proactive = row.get("allow_proactive_msg")
    if isinstance(proactive, bool):
        fields["主动消息"] = "开启" if proactive else "关闭"
    grants = row.get("admin_permissions")
    if isinstance(grants, dict):
        for key, label in _GRANTS.items():
            if isinstance(grants.get(key), bool):
                fields["权限 · " + label] = "已授权" if grants[key] else "未授权"
    return fields


def _applications(scope: store.Scope, rows: list[dict]) -> str:
    # A single order-independent digest for the complete list, never one per person.
    # _bind_targets replaces a request ID with its abbreviated reference.
    keys = []
    for row in rows:
        rid = row.get("join_request_id")
        ref = rid[-10:] if isinstance(rid, str) and rid else row.get("request_ref")
        member = row.get("member_openid")
        if not isinstance(member, str) or not member:
            return ""
        applied = row.get("apply_at")
        keys.append(
            (
                member,
                ref[-10:] if isinstance(ref, str) else "",
                applied if isinstance(applied, str) else "",
            )
        )
    digest = hashlib.sha256(json.dumps([scope, sorted(keys)]).encode()).hexdigest()
    return f"{len(rows)}:{digest}"


def _snapshot(scope: store.Scope, tab: str, result: dict) -> dict[str, str]:
    rows = result.get("items")
    if (
        result.get("cached")
        or not isinstance(rows, list)
        or not all(isinstance(r, dict) for r in rows)
    ):
        return {}
    status = result.get("status")
    if tab == "bot_state" and status == "ok" and len(rows) == 1:
        return _state(rows[0])
    if (
        tab != "requests"
        or status not in ("ok", "empty")
        or (status == "empty" and rows)
    ):
        return {}
    # next_cursor alone cannot distinguish a last page from a complete list.
    if (
        result.get("cursor")
        or result.get("next_cursor", "") != ""
        or (has_request_context() and request.args.get("cursor"))
    ):
        return {}
    value = _applications(scope, rows)
    return {"入群申请": value} if value else {}


def _change(label: str, before: str, after: str) -> str:
    if label == "入群申请":
        old, new = before.split(":", 1)[0], after.split(":", 1)[0]
        if old == new:
            return f"列表有变化，仍为 {new} 条"
        return f"列表数量 {old} → {new} 条"
    return f"{before} → {after}"


def _journal(
    log: store.Journal, scope: store.Scope, fields: dict[str, str] | None = None
) -> list[dict] | None:
    with log.connection() as db:
        # Serialize read/diff/write, including across concurrent panel requests.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS notice_snapshots(
            bot TEXT, kind TEXT, chat TEXT, label TEXT, value TEXT, ts INTEGER,
            PRIMARY KEY(bot,kind,chat,label))""")
        db.execute("""CREATE TABLE IF NOT EXISTS notices(
            seq INTEGER PRIMARY KEY, bot TEXT, kind TEXT, chat TEXT,
            label TEXT, message TEXT, ts INTEGER)""")
        db.execute(
            "CREATE INDEX IF NOT EXISTS notice_scope ON notices(bot,kind,chat,seq)"
        )
        db.execute("CREATE INDEX IF NOT EXISTS notice_age ON notices(ts)")
        db.execute("CREATE INDEX IF NOT EXISTS snapshot_age ON notice_snapshots(ts)")
        now = int(time.time())
        db.execute("DELETE FROM notices WHERE ts<=?", (now - _TTL,))
        db.execute("DELETE FROM notice_snapshots WHERE ts<=?", (now - _TTL,))
        if not db.execute(
            f"SELECT 1 FROM messages WHERE {store.MATCH} LIMIT 1", scope
        ).fetchone():
            return None
        if fields is None:
            rows = db.execute(
                f"""SELECT label,message,ts FROM notices WHERE {store.MATCH}
                               ORDER BY seq DESC LIMIT 100""",
                scope,
            )
            return [dict(row) for row in rows]
        previous = dict(
            db.execute(
                f"SELECT label,value FROM notice_snapshots WHERE {store.MATCH}", scope
            )
        )
        for label, value in fields.items():
            if label in previous and previous[label] != value:
                db.execute(
                    "INSERT INTO notices(bot,kind,chat,label,message,ts) VALUES(?,?,?,?,?,?)",
                    (*scope, label, _change(label, previous[label], value), now),
                )
            db.execute(
                "INSERT OR REPLACE INTO notice_snapshots VALUES(?,?,?,?,?,?)",
                (*scope, label, value, now),
            )
        return []


class NoticeMixin:
    log: store.Journal

    async def note_directory(self, scope: store.Scope, tab: str, result: dict) -> None:
        """Call inside api_directory so the incoming cursor is available."""
        if not _valid(scope) or tab not in ("bot_state", "requests"):
            return
        fields = _snapshot(scope, tab, result)
        if fields:
            try:
                await asyncio.to_thread(_journal, self.log, scope, fields)
            except sqlite3.Error:
                # A busy local journal must not interrupt the directory response.
                return

    async def api_notices(self) -> Response:
        args = request.args
        scope = (args.get("bot", ""), args.get("kind", ""), args.get("chat", ""))
        if request.method != "GET" or not _valid(scope):
            return jsonify(success=False, error="请选择有效的机器人和群聊。")
        rows = await asyncio.to_thread(_journal, self.log, scope)
        if rows is None:
            return jsonify(success=False, error="当前机器人没有该会话记录，请刷新。")
        response = jsonify(success=True, data=rows)
        response.headers["Cache-Control"] = "no-store"
        return response
