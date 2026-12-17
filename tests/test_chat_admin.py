"""会话级置顶与删除：只动本插件自己的库。"""

from __future__ import annotations

import asyncio

import pytest

from astrbot_plugin_groupchat.core import store


def _seed(log):
    a = ("A", "group", "G1")
    b = ("A", "group", "G2")
    log.append(
        a,
        source="incoming",
        msg_id="m1",
        text="hi",
        name="小雨",
        parts=[{"type": "image", "mime": "image/png", "blob": b"x" * 10}],
    )
    log.append(a, source="incoming", msg_id="m2", text="again")
    log.append(b, source="incoming", msg_id="m3", text="other")
    return a, b


def test_delete_chat_removes_only_that_conversation(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, b = _seed(log)
    result = log.delete_chat(a)
    assert result["messages"] == 2
    assert result["media_bytes"] == 10
    assert log.history(a) == []
    assert len(log.history(b)) == 1  # 另一个会话不受影响


def test_delete_chat_cascades_media_and_parts(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, _ = _seed(log)
    seq = log.history(a)[0]["seq"]
    log.delete_chat(a)
    with log.connection() as db:
        for table in ("media", "rich_parts"):
            assert (
                db.execute(
                    f"SELECT count(*) FROM {table} WHERE seq=?", (seq,)
                ).fetchone()[0]
                == 0
            )


def test_delete_chat_clears_preferences(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, _ = _seed(log)
    with log.connection() as db:
        db.execute(
            "INSERT INTO wb_preferences(bot,kind,chat,pinned,note) VALUES(?,?,?,1,'x')",
            a,
        )
    result = log.delete_chat(a)
    assert result["preferences"] == 1
    with log.connection() as db:
        assert db.execute("SELECT count(*) FROM wb_preferences").fetchone()[0] == 0


def test_delete_chat_is_idempotent(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, _ = _seed(log)
    log.delete_chat(a)
    again = log.delete_chat(a)
    assert again["messages"] == 0 and again["media_bytes"] == 0


def test_delete_chat_does_not_touch_other_bots(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    _seed(log)
    log.append(("B", "group", "G1"), source="incoming", msg_id="m9", text="bot b")
    log.delete_chat(("A", "group", "G1"))
    assert len(log.history(("B", "group", "G1"))) == 1


def test_pin_ordering_puts_pinned_first(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, b = _seed(log)
    with log.connection() as db:
        db.execute(
            "INSERT INTO wb_preferences(bot,kind,chat,pinned) VALUES(?,?,?,1)", a
        )
    rows = log.chats("group", "", 10)
    assert rows[0]["openid"] == "G1" and rows[0]["pinned"] == 1
    assert rows[1]["openid"] == "G2" and rows[1]["pinned"] == 0


# --- HTTP 层：删除必须回显会话名 ----------------------------------------


def test_delete_chat_api_requires_matching_name(tmp_path, monkeypatch):
    from quart import Quart

    from astrbot_plugin_groupchat import web_api

    log = store.Journal(tmp_path, tmp_path / "missing")
    a, _ = _seed(log)

    class Plugin(web_api.WebApiMixin):
        pass

    plugin = Plugin()
    plugin.log = log
    app = Quart(__name__)
    base = {"bot": "A", "kind": "group", "chat": "G1"}

    async def call(payload):
        async with app.test_request_context(
            "/delete_chat", method="POST", json=payload
        ):
            return await (await plugin.api_delete_chat()).get_json()

    assert asyncio.run(call({**base}))["success"] is False
    assert asyncio.run(call({**base, "confirm": "错的名字"}))["success"] is False
    assert len(log.history(a)) == 2  # 两次都被拒绝，数据仍在

    ok = asyncio.run(call({**base, "confirm": "G1"}))
    assert ok["success"] is True and ok["data"]["messages"] == 2
    assert log.history(a) == []


def test_pin_then_unpin_round_trip(tmp_path):
    """置顶与取消置顶必须可往返，且排序随之变化。"""
    log = store.Journal(tmp_path, tmp_path / "missing")
    a, b = _seed(log)

    def set_pin(scope, value):
        with log.connection() as db:
            db.execute(
                """INSERT INTO wb_preferences(bot,kind,chat,pinned) VALUES(?,?,?,?)
                ON CONFLICT(bot,kind,chat) DO UPDATE SET pinned=excluded.pinned""",
                (*scope, int(value)),
            )

    def order():
        return [(r["openid"], r["pinned"]) for r in log.chats("group", "", 10)]

    assert order() == [("G2", 0), ("G1", 0)] or order() == [("G1", 0), ("G2", 0)]

    set_pin(b, True)
    assert order()[0] == ("G2", 1)  # 置顶后排到最前

    set_pin(b, False)
    assert all(p == 0 for _, p in order())  # 取消后无置顶
