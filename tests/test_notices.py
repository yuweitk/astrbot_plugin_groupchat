"""Offline notice tests with a temporary journal and Quart request contexts."""

import asyncio
from types import SimpleNamespace

import pytest
from astrbot_plugin_groupchat.core import notices, store
from quart import Quart

GROUP = ("bot-a", "group", "group1")
OTHER = ("bot-b", "group", "group1")
SECOND = ("bot-a", "group", "group2")
PRIVATE = ("bot-a", "private", "group1")


@pytest.fixture
def panel(tmp_path):
    plugin = notices.NoticeMixin()
    plugin.log = store.Journal(tmp_path, tmp_path / "absent")
    for scope in [GROUP, OTHER, SECOND, PRIVATE]:
        plugin.log.append(scope, source="incoming", sender="one", text="聊天原文")
    app = Quart(__name__)
    app.add_url_rule("/notices", view_func=plugin.api_notices, methods=["GET", "POST"])

    async def read(scope, method):
        params = dict(zip(("bot", "kind", "chat"), scope))
        response = await app.test_client().open(
            "/notices", method=method, query_string=params
        )
        body = await response.get_json()
        if body["success"]:
            assert response.headers["Cache-Control"] == "no-store"
        return body

    def get(scope=GROUP, method="GET"):
        return asyncio.run(read(scope, method))

    def note(result, tab="bot_state", scope=GROUP):
        asyncio.run(plugin.note_directory(scope, tab, result))

    return SimpleNamespace(plugin=plugin, app=app, get=get, note=note)


def state(role, **fields):
    return {
        "status": "ok",
        "items": [dict(member_role=role, **fields)],
        "next_cursor": "",
    }


def test_known_changes_only(panel):
    first = state(
        "member",
        recv_msg_setting="only_mention",
        allow_proactive_msg=False,
        admin_permissions={"remove_member": False, "at_all_members": None},
    )
    panel.note(first)
    panel.note(first)
    panel.note(state("unknown", admin_permissions={"remove_member": None}))
    panel.note(dict(state("admin"), cached=True))
    panel.note(dict(state("admin"), status="unauthorized"))
    panel.note(state("owner"), "members")
    assert panel.get()["data"] == []
    second = state(
        "admin",
        recv_msg_setting="all",
        allow_proactive_msg=True,
        admin_permissions={"remove_member": True, "at_all_members": False},
    )
    panel.note(second)
    panel.note(second)
    rows = panel.get()["data"]
    assert {r["label"] for r in rows} == {
        "机器人角色",
        "接收范围",
        "主动消息",
        "权限 · 移除成员",
    }
    assert "普通成员 → 管理员" in {r["message"] for r in rows}


def test_exact_scope_and_get_only(panel):
    panel.note(state("member"))
    panel.note(state("admin"), scope=OTHER)
    panel.note(state("admin"), scope=SECOND)
    panel.note(state("owner"), scope=PRIVATE)
    panel.note(state("admin"))
    assert len(panel.get()["data"]) == 1
    assert panel.get(OTHER)["data"] == panel.get(SECOND)["data"] == []
    for scope in [PRIVATE, ("bot-a", "group", "missing"), ("", "group", "group1")]:
        assert not panel.get(scope)["success"]
    assert not panel.get(method="POST")["success"]


def test_only_complete_application_snapshots(panel):
    a = {"member_openid": "person-a", "request_ref": "…abcdefghij"}
    b = {"member_openid": "person-b"}
    full = {"status": "ok", "items": [a, b], "next_cursor": ""}
    empty = {"status": "empty", "items": [], "next_cursor": ""}
    panel.note(full, "requests")
    panel.note(dict(full, items=[b, a]), "requests")
    panel.note(dict(full, items=[a], next_cursor="page2"), "requests")
    panel.note(dict(empty, status="failed"), "requests")

    async def last_page():
        async with panel.app.test_request_context("/directory?cursor=page2"):
            await panel.plugin.note_directory(GROUP, "requests", empty)

    asyncio.run(last_page())
    assert panel.get()["data"] == []
    panel.note(dict(full, items=[b, dict(a, request_ref="…zyxwvutsrq")]), "requests")
    panel.note(empty, "requests")
    rows = panel.get()["data"]
    assert len(rows) == 2 and "2 → 0" in rows[0]["message"]
    assert "仍为 2" in rows[1]["message"]


def test_no_raw_data(panel):
    secret = "sensitive-123456"
    entry = {
        "member_openid": secret,
        "username": secret,
        "moderation_token": secret,
        "join_request_id": secret,
        "verify_message": secret,
        "questions": [{"answer": secret}],
        "risk_tips": secret,
    }
    panel.note({"status": "empty", "items": []}, "requests")
    panel.note({"status": "ok", "items": [entry], "message": secret}, "requests")
    panel.note(
        state(
            secret, recv_msg_setting=secret, admin_permissions={secret: True}, **entry
        )
    )
    with panel.plugin.log.connection() as db:
        values = [
            tuple(row)
            for table in ("notices", "notice_snapshots")
            for row in db.execute(f"SELECT * FROM {table}")
        ]
    assert values
    for forbidden in [
        secret,
        "聊天原文",
        "moderation_token",
        "verify_message",
        "join_request_id",
    ]:
        assert forbidden not in str(values) + str(panel.get())


def test_expire_both_snapshots_and_history(panel, monkeypatch):
    now = 1234567
    monkeypatch.setattr(notices, "time", SimpleNamespace(time=lambda: now))
    panel.note(state("member"))
    panel.note(state("admin"))
    now += 72 * 3600 - 1
    assert len(panel.get()["data"]) == 1
    now += 1
    assert panel.get()["data"] == []
    panel.note(state("owner"))
    assert panel.get()["data"] == []


def test_concurrent_refresh(panel):
    panel.note(state("member"))

    async def refresh():
        await asyncio.gather(
            *(
                panel.plugin.note_directory(GROUP, "bot_state", state("admin"))
                for _ in range(6)
            )
        )

    asyncio.run(refresh())
    assert len(panel.get()["data"]) == 1
