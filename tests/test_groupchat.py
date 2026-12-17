"""Offline tests with real AstrBot components, a Quart test client and mock transport."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from astrbot.api.message_components import Plain, Reply
from quart import Quart

from astrbot_plugin_groupchat.core import sender, store
from astrbot_plugin_groupchat.core.parsers import describe, receipt
from astrbot_plugin_groupchat.main import GroupChatPlugin, StarTools

S = ("A", "group", "U")
P = ("A", "private", "U")
B = ("B", "group", "U")


@pytest.fixture
def log(tmp_path):
    return store.Journal(tmp_path, tmp_path / "missing")


def test_migration(tmp_path):
    old = tmp_path / "old.json"
    old.write_text(
        json.dumps([{"bot": "A", "kind": "group", "chat": "U", "text": "old"}])
    )
    store.Journal(tmp_path, old)
    rows = store.Journal(tmp_path, old).history(S)
    assert len(rows) == 1 and not rows[0]["unread"] and old.exists()


def test_scope_and_reads(log):
    for scope in (S, P, B):
        assert log.append(scope, source="incoming", msg_id="id", text="hello")
        assert not log.append(scope, source="incoming", msg_id="id")
    seq = log.history(S)[0]["seq"]
    assert not log.mark_read(P, seq)
    log.append(S, source="incoming", msg_id="next")
    assert log.mark_read(S, seq)
    assert [m["unread"] for m in log.history(S)] == [True, False]
    assert all(c["unread"] == 1 for c in log.chats("all", "", 200))
    assert len(log.chats("group", "A", 200)) == 1


def test_replies(log):
    log.append(S, source="manual", msg_id="mid", ref_id="ref", text="yes")
    for scope in (S, P, B):
        log.append(scope, source="incoming", quote_id="mid", text="reply")
        assert bool(log.history(scope, replies=True)) == (scope == S)
    assert log.reference(P, "ref") == ""
    assert log.history(S)[0]["quote_text"] == "yes"
    assert log.chats("group", "A", 1)[0]["replies"] == 1
    log.mark_read(S, log.history(S)[0]["seq"])
    row = log.chats("group", "A", 1)[0]
    assert row["last_reply"] == "reply" and row["replies"] == 0
    log.append(S, source="incoming", quote_text="yes", text="same text only")
    assert not log.history(S)[0]["reply_to_me"]


def test_concurrent(log):
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert all(
            pool.map(lambda i: log.append(S, source="auto", text="yes"), range(30))
        )
    assert len(log.history(S)) == 30
    assert log.chats("all", "", 1)[0]["unread"] == 0


def test_raw():
    raw = {
        "message_type": 103,
        "msg_elements": [{"author": {"id": "bot"}, "content": "hello", "id": "r"}],
    }
    obj = describe([Plain("answer")], raw, "bot")
    assert (
        obj["reply_to_me"] and obj["quote_id"] == "r" and obj["quote_text"] == "hello"
    )
    assert not describe([], raw, "unknown_selfid")["reply_to_me"]
    assert receipt(
        {"data": {"id": "123", "message_scene": {"ext": ["x=1&msg_idx=REFIDX_%2B"]}}}
    ) == {"msg_id": "123", "ref_id": "REFIDX_+"}


def test_hooks_and_web(tmp_path, monkeypatch):
    monkeypatch.setattr(StarTools, "get_data_dir", lambda name: tmp_path)
    # Never open the installation's real legacy log in tests.
    log = store.Journal(tmp_path, tmp_path / "missing")
    monkeypatch.setattr(store, "Journal", lambda path: log)
    app = Quart(__name__)

    def register(path, handler, methods, description):
        app.add_url_rule("/" + path.split("/")[-1], view_func=handler, methods=methods)

    platform = Obj(meta=lambda: Obj(name="qq_official", id="A"))
    ctx = Obj(
        register_web_api=register, platform_manager=Obj(get_insts=lambda: [platform])
    )
    plugin = GroupChatPlugin(ctx)
    post = AsyncMock(return_value=(True, {"id": "bot-response"}))
    monkeypatch.setattr(sender, "_post", post)
    raw = Obj(
        raw_data={"message_scene": {"ext": ["msg_idx=REFIDX_U"]}}, group_openid="U"
    )
    msg = Obj(raw_message=raw, group=Obj(group_name="群聊"), message_id="in")
    ev = Obj(
        message_obj=msg,
        get_platform_id=lambda: "A",
        get_platform_name=lambda: "qq_official",
        get_sender_id=lambda: "U",
        get_sender_name=lambda: "sender",
        get_self_id=lambda: "me",
        get_messages=lambda: [Plain("hello")],
    )
    scope = {"bot": "A", "kind": "group", "chat": "U"}

    async def run():
        client = app.test_client()

        async def call(path, **params):
            response = await (
                client.post("/" + path, json=params)
                if path in ("send", "read")
                else client.get("/" + path, query_string=params)
            )
            assert response.status_code == 200
            return await response.get_json()

        await plugin.on_message(ev)
        assert (await call("chats", kind="all"))["data"][0]["name"] == "群聊"
        assert (await call("stats"))["data"]["groups"] == 1
        assert (await call("bots"))["data"][0]["id"] == "A"
        assert not (await call("history", chat="U"))["success"]
        assert not (await call("send", **scope, content="yo", ref_id="invalid"))[
            "success"
        ]
        assert (await call("send", **scope, content="hello", ref_id="REFIDX_U"))[
            "success"
        ]
        assert (
            post.await_count == 1
            and post.await_args.args[2]["message_reference"]["message_id"] == "REFIDX_U"
        )
        assert log.history(S)[0]["msg_id"] == "bot-response"
        msg.message_id = "in2"
        ev.get_messages = lambda: [Reply(id="bot-response"), Plain("ok")]
        await plugin.on_message(ev)
        reply = (await call("history", **scope, replies="1"))["data"][0]
        assert reply["quote_text"] == "hello" and reply["reply_to_me"]
        assert (await call("read", **scope, seq=reply["seq"]))["success"]
        ev.get_result = lambda: Obj(
            chain=[Plain("auto")], result_content_type=Obj(name="LLM_RESULT")
        )
        await plugin.after_send(ev)
        ev.get_result = lambda: Obj(
            chain=[Plain("stream")], result_content_type=Obj(name="STREAMING_FINISH")
        )
        await plugin.stream_finish(ev)
        await plugin.after_send(ev)
        assert [m["text"] for m in log.history(S)[:2]] == ["stream", "auto"]
        assert log.chats("all", "A", 1)[0]["unread"] == 0
        raw.group_openid = ""
        await plugin.on_message(ev)
        assert log.history(P)[0]["reply_to_me"] is False
        assert (
            await call("send", bot="A", kind="private", chat="U", content="private")
        )["success"]
        assert post.await_args.args[1] == "/v2/users/U/messages"
        log.append(B, source="incoming")
        assert not (
            await call("send", bot="B", kind="group", chat="U", content="wrong bot")
        )["success"]
        assert post.await_count == 2
        await plugin.terminate()

    asyncio.run(run())


def test_send_fallback_and_image(monkeypatch):
    platform = Obj(meta=lambda: Obj(name="qq_official_webhook", id="A"))
    ctx = Obj(platform_manager=Obj(get_insts=lambda: [platform]))
    post = AsyncMock(
        side_effect=[
            (False, {"message": "30400"}),
            (True, {"data": {"message_id": "md"}}),
            (True, {"file_info": "image"}),
            (True, {"id": "image-id"}),
        ]
    )
    monkeypatch.setattr(sender, "_post", post)

    async def run():
        response = await sender.send(
            ctx, "U", "abc", platform_id="A", quote_ref_id="REFIDX_X"
        )
        assert response["msg_id"] == "md"
        assert post.await_args.args[2]["message_reference"]["message_id"] == "REFIDX_X"
        response = await sender.send(ctx, "U", "", platform_id="A", image_data=b"fake")
        assert response["msg_id"] == "image-id"
        assert post.await_args.args[2]["msg_type"] == 7
        assert "越权" in sender._hint("40034024")

    asyncio.run(run())


def test_retention(log, monkeypatch):
    monkeypatch.setattr(store, "KEEP_TOTAL", 2)
    for i in range(5):
        log.append(S, source="incoming", msg_id=str(i))
    assert [r["msg_id"] for r in log.history(S)] == ["4", "3"]


def test_private_profiles(log):
    from astrbot_plugin_groupchat.core.parsers import private_name

    assert private_name("U", "U", Obj(username="昵称")) == "昵称"
    assert private_name("U", "", {"nickname": " 小雨 "}) == "小雨"
    log.append(P, source="incoming", sender="U", title="U", name="U")
    log.append(P, source="manual", name="机器人")
    log.append(S, source="incoming", sender="U")
    assert log.chats("private", "A", 1)[0]["name"] == ""
    response = AsyncMock(return_value=json.dumps({"username": "小雨"}))
    platform = Obj(
        meta=lambda: Obj(name="qq_official", id="A"),
        client=Obj(api=Obj(_http=Obj(request=response))),
    )
    plugin = GroupChatPlugin.__new__(GroupChatPlugin)
    plugin.context = Obj(
        register_web_api=lambda *a: None,
        platform_manager=Obj(get_insts=lambda: [platform]),
    )
    plugin.log = log
    plugin._register_web_apis()
    app = Quart(__name__)

    async def run():
        async with app.test_request_context("/?kind=private&bot=A&chat=U"):
            await plugin.api_chats()
            await plugin.api_history()
            await asyncio.gather(*plugin._tasks)
            assert response.await_count == 1
            assert (
                response.await_args.args[0].url
                == "https://api.bot.qq.com/v2/users/U/info"
            )
            assert (await (await plugin.api_chats()).get_json())["data"][0][
                "name"
            ] == "小雨"
            rows = (await (await plugin.api_history()).get_json())["data"]
            assert [r["name"] for r in rows] == ["机器人", "小雨"]
            assert plugin._display_name(S, "", None) == ""
            assert plugin._display_name(("B", "private", "U"), "", None) == ""
            assert plugin._display_name(P, "新昵称", platform) == "新昵称"
            response.return_value = {"code": 403, "username": "错误"}
            other = ("A", "private", "V")
            assert plugin._display_name(other, "", platform) == ""
            await asyncio.gather(*plugin._tasks)
            assert (
                plugin._display_name(other, "", platform) == "" and not plugin._pending
            )
            assert response.await_count == 2
        await plugin.terminate()

    asyncio.run(run())
