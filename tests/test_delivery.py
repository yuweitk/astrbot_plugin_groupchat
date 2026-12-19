"""Exercise real QQ event methods with offline delivery doubles only."""

import asyncio
import base64
import io
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
import pytest
from PIL import Image as PILImage
from quart import Quart
from astrbot.api.message_components import Plain, Image
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    PatchedGroupMessage,
    PatchedC2CMessage,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot_plugin_groupchat.main import GroupChatPlugin, StarTools
from astrbot_plugin_groupchat.core import sender, store, composer


class FakeAdapter:
    appid = "123"

    def __init__(self, name):
        self.name = name

    def meta(self):
        return PlatformMetadata("qq_official", "QQ", self.name)

    async def send_by_session(self, session, message_chain):
        if not message_chain.chain:
            return
        self.remember_session_message_id(session.session_id, "push")

    def remember_session_message_id(self, session_id, message_id):
        pass


@pytest.fixture
def setup(tmp_path, monkeypatch):
    app = Quart(__name__)
    log = store.Journal(tmp_path, tmp_path / "missing")
    monkeypatch.setattr(store, "Journal", lambda path: log)
    monkeypatch.setattr(StarTools, "get_data_dir", lambda name: tmp_path)

    def register(path, handler, methods, description):
        app.add_url_rule("/" + path.split("/")[-1], view_func=handler, methods=methods)

    platforms = [FakeAdapter("提亚马特"), FakeAdapter("万心")]
    plugin = GroupChatPlugin(
        Obj(
            platform_manager=Obj(get_insts=lambda: platforms), register_web_api=register
        )
    )
    return plugin, platforms, app


def png():
    stream = io.BytesIO()
    PILImage.new("RGB", (2, 2), "blue").save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.parametrize("kind", ["group", "private"])
def test_real_event(setup, monkeypatch, kind):
    plugin, platforms, app = setup
    monkeypatch.setattr(AstrMessageEvent, "send", AsyncMock())
    group = kind == "group"
    target = "G" if group else "U"
    scope = ("万心", kind, target)
    raw = {
        "author": {"member_openid": "U", "user_openid": "U"},
        "id": "incoming",
        "content": "hi",
    }
    if group:
        raw["group_openid"] = "G"
    mo = AstrBotMessage()
    mo.raw_message = (PatchedGroupMessage if group else PatchedC2CMessage)(
        None, None, raw
    )
    mo.type = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
    mo.sender = MessageMember("U", "Nick")
    mo.message_id = "incoming"
    mo.group_id = "G" if group else ""
    mo.self_id = "bot"
    mo.message = [Plain("hi")]
    mo.message_str = "hi"
    mo.session_id = target
    post = AsyncMock(return_value={"id": "outgoing"})
    event = QQOfficialMessageEvent(
        "hi", mo, platforms[1].meta(), target, Obj(api=Obj(post_group_message=post))
    )
    event.post_c2c_message = post

    async def run():
        await plugin.on_message(event)
        assert plugin.outbox.watching(event)
        await event.send(MessageChain([Plain("sent")]))
        await plugin.after_send(event)
        rows = plugin.log.history(scope)
        assert len(rows) == 2 and rows[0]["self"] and rows[0]["msg_id"] == "outgoing"
        assert rows[0]["parts"][0]["text"] == "sent"
        post.side_effect = RuntimeError("mock failure")
        with pytest.raises(RuntimeError):
            await event.send(MessageChain([Plain("drop")]))
        assert len(plugin.log.history(scope)) == 2
        if not group:
            post.side_effect = None
            post.return_value = {"id": "stream1"}
            await event._post_send_one(
                MessageChain([Plain("first ")]), {"state": 1, "id": None}
            )
            await event._post_send_one(
                MessageChain([Plain("last")]), {"state": 10, "id": "stream1"}
            )
            assert plugin.log.history(scope)[0]["text"] == "first last"
        session = Obj(session_id=target, message_type=mo.type)
        await platforms[1].send_by_session(session, MessageChain([Plain("push")]))
        assert plugin.log.history(scope)[0]["msg_id"] == "push"
        assert not plugin.log.history(("提亚马特", kind, target))
        await plugin.terminate()
        assert "send_by_session" not in vars(platforms[1])

    asyncio.run(run())


def test_api_operations(setup, monkeypatch):
    plugin, platforms, app = setup
    scope = ("提亚马特", "group", "G")
    plugin.log.append(
        scope, source="incoming", name="甲", sender="U", title="群", text="hello"
    )
    plugin.log.append(
        ("提亚马特", "private", "U"),
        source="incoming",
        name="甲",
        sender="U",
        msg_id="pm",
    )
    target = dict(bot="提亚马特", chat="G", kind="group")
    post = AsyncMock(
        side_effect=[
            (True, {"file_info": "ok"}),
            (True, {"id": "img"}),
            (False, {"code": 11253}),
            (True, {"id": "card"}),
            (True, {}),
        ]
    )
    monkeypatch.setattr(sender, "_post", post)

    async def run():
        client = app.test_client()

        async def call(path, **params):
            res = await (
                client.post("/" + path, json=params)
                if path in ("send", "typing")
                else client.get("/" + path, query_string=params)
            )
            assert res.status_code == 200
            return await res.get_json()

        bots = (await call("bots"))["data"]
        assert [b["bot_name"] for b in bots] == ["提亚马特", "万心"]
        assert (await call("chats", bot="万心"))["data"] == []
        assert not (await call("send", **target, mentions=["other"]))["success"]
        data = base64.b64encode(png()).decode()
        assert not (
            await call(
                "send",
                **target,
                mentions=["U"],
                content="yo",
                media_type="image",
                media_b64=data,
            )
        )["success"]
        post.assert_not_called()
        assert (
            await call(
                "send", **target, content="yo", media_type="image", media_b64=data
            )
        )["success"]
        assert post.await_args.args[2]["content"] == "yo"
        rows = (await call("history", **target))["data"]
        assert rows[1]["avatar"] == "https://q.qlogo.cn/qqapp/123/U/0"
        row = rows[0]
        assert row["parts"][1]["media"] and "blob" not in row["parts"][1]
        # Bytes are streamed, not JSON-encoded; verify them through the store.
        assert plugin.log.media_bytes(scope, row["seq"], 1)[
            "content"
        ] == base64.b64decode(data)
        assert plugin.log.media_bytes(("万心", "group", "G"), row["seq"], 1) is None
        assert "权限" in (await call("send", **target, content="denied"))["error"]
        assert len(plugin.log.history(scope)) == 2
        assert (
            await call(
                "send",
                **target,
                keyboard_id="template",
                card={
                    "title": "Title",
                    "url": "https://example.org",
                    "pic_url": "https://example.org/p",
                },
            )
        )["success"]
        assert post.await_args.args[2]["msg_type"] == 8
        assert (await call("typing", bot="提亚马特", kind="private", chat="U"))[
            "success"
        ]
        assert post.await_args.args[2]["msg_id"] == "pm"
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("fmt", "value", "code"),
    [
        ("video", b"\0\0\0\x10ftypisom0000mdatmoovvide", 2),
        ("audio", b"#!SILK_V3" + bytes(30), 3),
        ("file", b"hello", 4),
    ],
)
def test_attachments(setup, monkeypatch, fmt, value, code):
    plugin, platforms, app = setup
    post = AsyncMock(side_effect=[(True, {"file_info": "ref"}), (True, {"id": "ok"})])
    monkeypatch.setattr(sender, "_post", post)
    fields, parts, _ = composer.prepare(
        {
            "media_b64": base64.b64encode(value).decode(),
            "media_type": fmt,
            "file_name": "name",
        },
        "private",
        {},
    )
    assert parts[0]["blob"] == value
    assert asyncio.run(
        sender.send(plugin.context, "U", kind="private", platform_id="万心", **fields)
    )["ok"]
    assert post.await_args_list[0].args[2]["file_type"] == code
    assert post.await_args.args[2]["msg_type"] == 7
    asyncio.run(plugin.terminate())


@pytest.mark.parametrize("bot", ["提亚马特", "万心"])
def test_at_names(setup, bot):
    from astrbot.api.message_components import At

    plugin, platforms, app = setup

    async def run():
        scope = (bot, "group", "G")
        plugin.log.append(scope, source="incoming", text="@qq_official 早")
        ev = Obj(
            message_obj=Obj(raw_message=Obj(group_openid="G"), message_id="at"),
            get_platform_id=lambda: bot,
            get_self_id=lambda: "ME",
            get_sender_name=lambda: "User",
            get_platform_name=lambda: "qq_official",
            get_sender_id=lambda: "U",
            get_messages=lambda: [
                At(qq="qq_official"),
                Plain(" 看看 "),
                At(qq="X", name="星星"),
                Plain(" email@qq_official.com"),
            ],
        )
        await plugin.on_message(ev)
        client = app.test_client()
        target = {"bot": bot, "kind": "group", "chat": "G"}
        rows = (await (await client.get("/history", query_string=target)).get_json())[
            "data"
        ]
        assert rows[0]["parts"][0]["text"] == "@" + bot
        assert rows[0]["parts"][2]["text"] == "@星星"
        assert rows[0]["parts"][3]["text"] == " email@qq_official.com"
        assert rows[1]["text"] == "@" + bot + " 早"
        assert (await (await client.get("/chats", query_string=target)).get_json())[
            "data"
        ][0]["last_text"].startswith("@" + bot)
        ev.get_messages = lambda: [At(qq="ME"), Plain("Hi")]
        ev.message_obj.message_id = "named"
        await plugin.on_message(ev)
        assert plugin.log.history(scope)[0]["parts"][0]["text"] == "@" + bot
        ev.message_obj.raw_message.group_openid = ""
        ev.get_messages = lambda: [At(qq="qq_official"), Plain("Hi")]
        await plugin.on_message(ev)
        assert plugin.log.history((bot, "private", "U"))[0]["text"] == "Hi"
        await plugin.terminate()

    asyncio.run(run())


def test_recall_and_originals(setup, monkeypatch):
    from quart import g

    plugin, platforms, app = setup
    plugin.context.get_config = lambda: {"dashboard": {"username": "admin"}}

    @app.before_request
    async def identity():
        from quart import request

        g.username = request.headers.get("X-Test-Role", "viewer")

    adapter = platforms[0]
    request_mock = AsyncMock(side_effect=[None, {"code": 40062003}, ""])
    adapter.client = Obj(api=Obj(_http=Obj(request=request_mock)))
    scope = ("提亚马特", "group", "G")
    target = {"bot": "提亚马特", "kind": "group", "chat": "G", "seq": 1}
    log = plugin.log
    log.append(
        scope,
        source="manual",
        text="test message",
        msg_id="sent",
        ref_id="REFIDX_1",
        parts=[
            {"type": "text", "text": "test message"},
            {"type": "image", "mime": "image/png", "blob": png()},
        ],
    )
    log.append(scope, source="incoming", text="reply", quote_id="REFIDX_1", msg_id="in")

    async def run():
        client = app.test_client()

        async def recall(**opts):
            return await (
                await client.post("/recall", json={**target, **opts})
            ).get_json()

        assert not (await recall(bot="万心"))["success"]
        assert not (await recall(seq=2))["success"]
        assert request_mock.await_count == 0
        assert not (await recall())["success"]
        assert not (await recall())["success"]
        assert not log.history(scope)[1]["recalled"]
        assert (await recall())["success"]
        assert request_mock.await_args.args[0].url.endswith("/groups/G/messages/sent")
        assert not (await recall())["success"]
        assert request_mock.await_count == 3
        assert log.history(scope)[0]["quote_text"] == "[原消息已撤回]"
        assert log.history(scope)[1]["recalled"] and not log.history(scope)[1]["parts"]
        assert log.reference(scope, "sent") == ""
        assert not log.media(scope, 1, 1)
        for admin in (False, True):
            headers = {"X-Test-Role": "admin"} if admin else {}
            original = await (
                await client.get("/original", query_string=target, headers=headers)
            ).get_json()
            assert original["success"] == admin
            # Archived media is a stream and the Quart test client cannot host it,
            # so only the refusal path is asserted over HTTP here.
            if not admin:
                blocked = await (
                    await client.get(
                        "/media",
                        query_string={**target, "index": 1, "archive": "1"},
                        headers=headers,
                    )
                ).get_json()
                assert blocked["success"] is False
                assert "管理员" in blocked["error"]
            for path, params in [
                ("/original", target),
            ]:
                response = await (
                    await client.get(path, query_string=params, headers=headers)
                ).get_json()
                assert response["success"] == admin
                if admin and path == "/original":
                    assert response["data"]["parts"][1]["archive"]
        assert not log.original(("万心", "group", "G"), 1)
        assert log.expire_idle(9999999999) == 2
        assert not log.original(scope, 1) and not log.media(scope, 1, 1, True)
        await plugin.terminate()

    asyncio.run(run())


def test_passive_and_reference(setup, monkeypatch):
    from astrbot_plugin_groupchat.core.parsers import describe

    plugin, platforms, app = setup
    scope = ("万心", "group", "G")
    log = plugin.log
    log.append(
        scope, source="incoming", msg_id="m1", ref_id="idx1", sender="U", name="Viewer"
    )
    log.append(scope, source="incoming", msg_id="expired", ts=10)
    post = AsyncMock(
        side_effect=[
            (True, {"id": "bot1", "ext_info": {"ref_idx": "REFIDX_A=="}}),
            (False, {"code": 30400}),
            (False, {"code": 40034128}),
        ]
    )
    monkeypatch.setattr(sender, "_post", post)

    async def run():
        client = app.test_client()

        async def send(**opts):
            return await (
                await client.post(
                    "/send",
                    json={
                        **dict(bot="万心", kind="group", chat="G", content="text"),
                        **opts,
                    },
                )
            ).get_json()

        assert not (await send(reply_seq=2))["success"]
        assert not (await send(reply_seq=None))["success"]
        assert (await send(reply_seq=1, ref_id="idx1", mentions=["U"], markdown=False))[
            "success"
        ]
        payload = post.await_args.args[2]
        assert (
            payload["msg_id"] == "m1"
            and payload["message_reference"]["message_id"] == "idx1"
        )
        assert payload["msg_type"] == 2
        assert log.reference(scope, "bot1") == "REFIDX_A=="
        desc = describe(
            [Plain("ok")],
            {"message_scene": {"ext": ["msg_idx=new", "ref_msg_idx=REFIDX_A%3D%3D"]}},
        )
        log.append(scope, source="incoming", **desc)
        x = log.history(scope)[0]
        assert x["reply_to_me"] and x["quote_seq"] == 3
        assert not (await send(reply_seq=3))["success"]
        assert not (await send(mentions=["U"]))["success"]
        assert not (await send(reply_seq=1))["success"]
        assert post.await_count == 3
        assert post.await_args.args[2]["msg_id"] == "m1"
        assert "去重" in sender.failure({"code": 40054005})["detail"]
        assert "事件" in sender.failure({"code": 40034027})["detail"]
        assert "权限" in sender.failure({"code": 40034105})["detail"]
        await plugin.terminate()

    asyncio.run(run())


def test_takeover_and_private_route(setup, monkeypatch):
    plugin, platforms, app = setup
    scope = ("万心", "group", "G")
    target = {"bot": "万心", "kind": "group", "chat": "G"}
    plugin.log.append(
        scope,
        source="incoming",
        sender="member",
        private_peer="verified",
        msg_id="group_msg",
    )
    plugin.log.append(scope, source="incoming", sender="member", msg_id="not_mapped")
    post = AsyncMock(return_value=(True, {"id": "reply"}))
    monkeypatch.setattr(sender, "_post", post)

    async def run():
        client = app.test_client()

        async def change(**opts):
            return await (
                await client.post("/preferences", json={**target, **opts})
            ).get_json()

        assert (await change(takeover_minutes=5))["success"]
        calls = []
        ev = Obj(
            get_platform_name=lambda: "qq_official",
            get_platform_id=lambda: "万心",
            message_obj=Obj(group_id="G", raw_message=None),
            get_message_type=lambda: MessageType.GROUP_MESSAGE,
            should_call_llm=calls.append,
        )
        assert await plugin.suppress_ai(ev) and calls == [True]
        ev.get_platform_id = lambda: "提亚马特"
        assert not await plugin.suppress_ai(ev)
        assert (await change(takeover_minutes=0))["success"]
        ev.get_platform_id = lambda: "万心"
        assert not await plugin.suppress_ai(ev)
        assert (await change(pinned=True))["success"] and plugin.log.chats(
            "all", "", 1
        )[0]["pinned"]
        assert (await change(favorite=True, seq=1))["success"]

        async def direct(seq):
            return await (
                await client.post(
                    "/send",
                    json={
                        **target,
                        "private_reply": True,
                        "reply_seq": seq,
                        "content": "ok",
                    },
                )
            ).get_json()

        assert not (await direct(2))["success"]
        assert (await direct(1))["success"] and post.await_count == 1
        assert (
            post.await_args.args[1] == "/v2/users/verified/messages"
            and post.await_args.args[2]["msg_id"] == "group_msg"
        )
        await plugin.terminate()

    asyncio.run(run())


def test_large_file_scope(setup, monkeypatch):
    from astrbot.core.platform.sources.qqofficial.qqofficial_chunked_upload import (
        QQOfficialChunkedUploader,
    )

    plugin, platforms, app = setup
    plugin._web_admin = lambda: "operator"
    scope = ("万心", "group", "G")
    target = {"bot": "万心", "kind": "group", "chat": "G"}
    plugin.log.append(scope, source="incoming", sender="member", msg_id="group_msg")
    platforms[1].client = Obj(api=Obj(_http=Obj()))
    post = AsyncMock(return_value=(True, {"id": "upload"}))
    monkeypatch.setattr(sender, "_post", post)
    upload = AsyncMock(return_value={"file_info": "test-info"})
    monkeypatch.setattr(QQOfficialChunkedUploader, "upload_group", upload)

    async def run():
        client = app.test_client()

        async def step(action, **params):
            return await (
                await client.post("/upload", json={**target, "op": action, **params})
            ).get_json()

        size = 11 * 524288
        start = await step("start", size=size, name="example.txt")
        key = start["key"]
        chunk = base64.b64encode(b"x" * 524288).decode()
        assert not (
            await step("chunk", key=key, chunk=chunk, offset=0, bot="提亚马特")
        )["success"]
        for off in range(0, size, 524288):
            assert (await step("chunk", key=key, chunk=chunk, offset=off))["success"]
        payload = {**target, "upload_key": key}
        assert (await (await client.post("/send", json=payload)).get_json())["success"]
        assert not (await (await client.post("/send", json=payload)).get_json())[
            "success"
        ]
        assert upload.await_count == post.await_count == 1 and not plugin._uploads
        assert not upload.await_args.args[0].exists()
        await plugin.terminate()

    asyncio.run(run())


def test_pre_dispatch_capture_and_fallback(setup):
    plugin, platforms, app = setup
    scope = ("提亚马特", "group", "G")

    async def run():
        result = Obj(chain=[Plain("early")], result_content_type=Obj(name="LLM_RESULT"))
        event = Obj(
            message_obj=Obj(raw_message=Obj(group_openid="G"), group_id="G"),
            get_result=lambda: result,
            get_sender_id=lambda: "U",
            get_sender_name=lambda: "User",
            get_platform_id=lambda: scope[0],
            get_platform_name=lambda: "qq_official",
            _post_send_one=AsyncMock(return_value={"id": "receipt"}),
        )
        platform = platforms[0]
        platform.create_event = lambda message: event
        plugin.outbox._watch_factory(platform)
        created = platform.create_event(None)
        await created._post_send_one(MessageChain(result.chain))
        await plugin.after_send(created)
        assert len(plugin.log.history(scope)) == 1
        result = Obj(
            chain=[Plain("fallback")], result_content_type=Obj(name="LLM_RESULT")
        )
        await plugin.after_send(created)
        assert [r["text"] for r in plugin.log.history(scope)] == ["fallback", "early"]
        await plugin.terminate()

    asyncio.run(run())


def test_audio_converted_to_silk(setup, monkeypatch):
    """上传 WAV 语音时应先转成 Tencent SILK 再按 file_type=3 上传。"""
    import io
    import math
    import struct
    import wave

    plugin, platforms, app = setup
    post = AsyncMock(side_effect=[(True, {"file_info": "ref"}), (True, {"id": "ok"})])
    monkeypatch.setattr(sender, "_post", post)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(
            b"".join(
                struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 16000)))
                for i in range(1600)
            )
        )
    wav = buf.getvalue()

    fields, parts, _ = composer.prepare(
        {
            "media_b64": base64.b64encode(wav).decode(),
            "media_type": "audio",
            "file_name": "voice.wav",
        },
        "private",
        {},
    )
    assert parts[0]["mime"] == "audio/wav"
    assert asyncio.run(
        sender.send(plugin.context, "U", kind="private", platform_id="万心", **fields)
    )["ok"]
    upload = post.await_args_list[0].args[2]
    assert upload["file_type"] == 3
    assert upload["file_name"] == "voice.silk"
    assert base64.b64decode(upload["file_data"]).startswith(
        (b"#!SILK_V3", b"\x02#!SILK_V3")
    )
    asyncio.run(plugin.terminate())
