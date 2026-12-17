"""Offline Quart client, isolated SQLite journal, real botpy routes, no QQ connection."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_groupchat.core import store
from astrbot_plugin_groupchat.core.directory import DirectoryMixin
from botpy.errors import ForbiddenError
from quart import Quart, g

GROUP = ("a", "group", "g")
PRIVATE = ("a", "private", "g")
OTHER = ("b", "group", "g")


@pytest.fixture
def panel(tmp_path):
    mixin = DirectoryMixin()
    log = mixin.log = store.Journal(tmp_path, tmp_path / "missing")
    log.append(
        GROUP, source="incoming", sender="one", name="本群", ts=1, text="不返回正文"
    )
    log.append(OTHER, source="incoming", sender="foreign", name="另一账号")
    log.append(PRIVATE, source="incoming", sender="g", title="联系人", ts=12)
    log.append(
        ("a", "group", "other"), source="incoming", sender="foreign", name="另一个群"
    )
    log.append(GROUP, source="manual", sender="mine", name="机器人")
    http = AsyncMock()
    wrong = AsyncMock()

    def platform(bot, transport):
        return Obj(
            meta=lambda: Obj(id=bot, name="qq_official_webhook"),
            client=Obj(api=Obj(_http=Obj(request=transport))),
        )

    mixin.context = Obj(
        get_config=lambda: {"dashboard": {"username": "operator"}},
        platform_manager=Obj(
            platform_insts=[platform("b", wrong), platform("a", http)]
        ),
    )
    app = Quart(__name__)
    app.add_url_rule("/directory", view_func=mixin.api_directory, methods=["GET"])

    app.add_url_rule("/moderate", view_func=mixin.api_moderate, methods=["POST"])
    state = Obj(actor="operator", writes=0)

    @app.before_request
    async def auth():
        g.username = state.actor

    async def post(**params):
        body = {"bot": "a", "kind": "group", "chat": "g", "member": "one", **params}
        response = await app.test_client().post("/moderate", json=body)
        assert response.status_code == 200
        return await response.get_json()

    async def get(**params):
        args = {"bot": "a", "kind": "group", "chat": "g", **params}
        response = await app.test_client().get("/directory", query_string=args)
        assert response.status_code == 200
        body = await response.get_json()
        if body["success"]:
            assert "no-store" in response.headers["Cache-Control"]
            return body["data"]
        return body

    yield Obj(
        plugin=mixin,
        log=log,
        get=lambda **kw: asyncio.run(get(**kw)),
        http=http,
        state=state,
        post=lambda **kw: asyncio.run(post(**kw)),
    )
    wrong.assert_not_called()
    assert sum(c.args[0].method == "POST" for c in http.await_args_list) == state.writes
    for call in http.await_args_list:
        assert call.args[0].method in ("GET", "POST")
        assert call.args[0].url.startswith("https://api.bot.qq.com/v2/")


def test_recent_scoped_pagination_and_read_only(panel):
    for i in range(51):
        panel.log.append(GROUP, source="incoming", sender=f"u{i}", ts=10 + i)
    panel.log.append(GROUP, source="incoming", sender="one", ts=80)
    before = panel.log.stats()
    first = panel.get()
    second = panel.get(tab="recent", cursor=first["next_cursor"])
    assert (
        len(first["items"]) == 50
        and len(second["items"]) == 2
        and not second["next_cursor"]
    )
    rows = first["items"] + second["items"]
    assert [m["member_openid"] for m in rows] == [
        "one",
        *[f"u{i}" for i in reversed(range(51))],
    ]
    assert rows[0] == {
        "member_openid": "one",
        "username": "本群",
        "count": 2,
        "last_ts": 80,
    }
    assert panel.log.stats() == before
    assert panel.get(tab="check", member="one")["allowed"]
    for member in ("foreign", "mine", "g"):
        assert not panel.get(tab="check", member=member)["allowed"]
    panel.http.assert_not_called()


def test_scope_required_and_never_fall_back(panel):
    for params in (
        {"bot": ""},
        {"bot": "missing"},
        {"chat": "unrecorded"},
        {"chat": "../g"},
        {"kind": "private"},
        {"tab": "member", "member": "../one"},
        {"member": "all"},
        {"tab": "recent", "cursor": "-1"},
        {"cursor": "x" * 1025},
        {"tab": "unknown"},
    ):
        assert not panel.get(**{"tab": "members", **params})["success"]
    panel.plugin.context.platform_manager.platform_insts.pop()
    assert panel.get(tab="members")["status"] == "failed"
    assert panel.get()["items"][0]["username"] == "本群"
    panel.http.assert_not_called()


def test_member_routes_mention_cache_and_priority(panel, monkeypatch):
    members = [
        {
            "member_openid": "quiet",
            "username": "潜水",
            "member_role": "admin",
            "union_openid": "not needed",
        },
        {"member_openid": "one", "username": "线上"},
    ]
    panel.http.return_value = json.dumps(
        {"data": {"members": members, "next_cursor": "ab+&="}}
    )
    data = panel.get(tab="members")
    assert panel.http.await_args.args[0].path == "/v2/groups/g/members"
    assert "union_openid" not in data["items"][0]
    panel.http.return_value = {"members": []}
    assert panel.get(tab="members", cursor=data["next_cursor"])["status"] == "empty"
    assert panel.http.await_args.kwargs == {"params": {"cursor": "ab+&="}}
    assert panel.get(tab="check", member="quiet")["allowed"]
    assert not panel.get(tab="check", member="quiet", bot="b")["allowed"]
    assert not panel.get(tab="check", member="quiet", chat="other")["allowed"]
    assert asyncio.run(
        panel.plugin.directory_mention_names(GROUP, ["quiet", "one"])
    ) == {"one": "本群", "quiet": "潜水"}
    assert not asyncio.run(panel.plugin.directory_member_allowed(PRIVATE, "quiet"))
    panel.http.return_value = {"member_openid": "third", "member_role": "owner"}
    assert panel.get(member="imposter")["status"] == "failed"
    assert not panel.get(tab="check", member="third")["allowed"]
    assert panel.get(member="third")["items"][0]["member_role"] == "owner"
    assert panel.http.await_args.args[0].path == "/v2/groups/g/members/third"
    assert panel.get(tab="check", member="third")["allowed"]
    monkeypatch.setattr(
        "astrbot_plugin_groupchat.core.directory.time",
        Obj(monotonic=lambda: float("inf")),
    )
    assert not panel.get(tab="check", member="third")["allowed"]


def test_requests_are_not_members_or_bot_invites(panel):
    assert panel.get(tab="invites")["status"] == "unavailable"
    panel.http.assert_not_called()
    panel.http.return_value = {
        "list": [
            {
                "member_openid": "new",
                "apply_source": "invited",
                "invited_by": "one",
                "join_request_id": "must not expose",
                "risk_tips": "注意",
                "verify_info": {
                    "verify_message": "你好",
                    "review_qa_list": [{"question": "q", "answer": "a"}],
                },
            },
            {"member_openid": "another", "apply_source": "self_apply"},
        ],
        "next_cursor": "2",
    }
    data = panel.get(tab="requests")
    assert panel.http.await_args.args[0].path == "/v2/groups/g/join_request_list"
    row = data["items"][0]
    assert row["invited_by"] == "one" and row["questions"][0]["answer"] == "a"
    assert row["risk_tips"] == "注意" and row["verify_message"] == "你好"
    assert "join_request_id" not in row
    assert not panel.get(tab="check", member="new")["allowed"]
    panel.http.return_value = {"list": []}
    assert panel.get(tab="requests", cursor=data["next_cursor"])["status"] == "empty"
    assert panel.http.await_args.kwargs["params"] == {"cursor": "2"}


@pytest.mark.parametrize(
    ("tab", "value", "status", "hint"),
    [
        ("requests", {"err_code": 11282, "list": []}, "unauthorized", "管理员"),
        ("members", {"err_code": 11253, "members": []}, "unauthorized", "白名单"),
        ("members", {"err_code": 404}, "unavailable", "不可用"),
        ("members", {"code": 11253}, "unauthorized", "白名单"),
        ("requests", ForbiddenError("private details"), "unauthorized", "群主"),
        ("requests", {"code": "11264"}, "unauthorized", "管理员"),
        ("members", {"code": 11254}, "unavailable", "停用"),
        ("members", TimeoutError(), "failed", "超时"),
        ("requests", RuntimeError("private details"), "failed", "重试"),
        ("members", {"members": {}}, "failed", "重试"),
        ("requests", {}, "failed", "重试"),
    ],
)
def test_failure_is_never_empty(panel, tab, value, status, hint):
    if isinstance(value, Exception):
        panel.http.side_effect = value
    else:
        panel.http.return_value = value
    data = panel.get(tab=tab)
    assert data["status"] == status and hint in data["message"]
    assert "private details" not in str(data)


def test_contact_and_scoped_fallback(panel):
    panel.http.return_value = b'{"username":"Contact", "allow_proactive_msg":false}'
    data = panel.get(kind="private")
    assert panel.http.await_args.args[0].url == "https://api.bot.qq.com/v2/users/g/info"
    assert data["items"] == [
        {
            "user_openid": "g",
            "username": "Contact",
            "count": 1,
            "last_ts": 12,
            "allow_proactive_msg": False,
        }
    ]
    panel.http.return_value = {"code": 40184001}
    data = panel.get(kind="private")
    assert data["status"] == "unauthorized" and "好友" in data["message"]
    assert data["items"][0]["username"] == "联系人"


ADMIN = {"member_openid": "robot", "member_role": "admin"}
HUMAN = {"member_openid": "one", "member_role": "member", "bot": False}
PENDING = {
    "list": [
        {"member_openid": "one", "join_request_id": "opaque/application+1234567890"}
    ]
}
MUTED = {
    "global_rule": {"mode": "none"},
    "members": [
        {"member_openid": "one", "mute_expire_at": "2026-08-05T11:23:04+08:00"}
    ],
}


def test_profile_cache_and_unknown_permissions(panel):
    panel.http.return_value = {
        "group_openid": "g",
        "group_name": "读书会",
        "group_member_num": 0,
        "group_finger_memo": "简介",
        "group_class_text": "文化",
        "group_tags": ["阅读"],
        "owner_openid": "one",
        "owner_union_openid": "hidden",
    }
    info = panel.get(tab="info")["items"][0]
    assert info["group_member_num"] == 0 and info["group_tags"] == ["阅读"]
    assert "hidden" not in str(info)
    assert panel.http.await_args.args[0].path.endswith("/g/info")
    assert panel.get(tab="info")["cached"]
    panel.http.return_value = {
        **ADMIN,
        "allow_proactive_msg": False,
        "admin_permissions": [
            {"permission": "remove_member", "group_authorized": True},
            {"permission": "at_all_members", "group_authorized": False},
            {"permission": "recall_others_message", "group_authorized": "false"},
        ],
    }
    item = panel.get(tab="bot_state")["items"][0]
    assert item["allow_proactive_msg"] is False and "recv_msg_setting" not in item
    assert item["admin_permissions"] == {
        "remove_member": True,
        "at_all_members": False,
        "recall_others_message": None,
    }
    assert panel.get(tab="bot_state")["cached"] and panel.http.await_count == 2
    panel.http.return_value = {"member_role": "member"}
    other = panel.get(tab="bot_state", chat="other")["items"][0]
    assert other["allow_proactive_msg"] is None and all(
        x is None for x in other["admin_permissions"].values()
    )
    assert panel.http.await_count == 3
    second = panel.plugin.context.platform_manager.platform_insts[0].client.api._http
    second.request = AsyncMock(return_value={"member_role": "member"})
    assert panel.get(tab="bot_state", bot="b")["items"][0]["member_role"] == "member"
    second.request.assert_awaited_once()


def test_state_rate_limit_and_single_flight(panel):
    platform = panel.plugin.context.platform_manager.platform_insts[1]
    panel.http.return_value = ADMIN

    async def run():
        async def read(fresh=False):
            return await panel.plugin._profile(
                platform, GROUP, "bot_state", fresh=fresh
            )

        await asyncio.gather(read(), read(), read())
        assert panel.http.await_count == 1
        for _ in range(29):
            assert (await read(True))["status"] == "ok"
        assert (await read(True))["status"] == "failed"
        assert panel.http.await_count == 30

    asyncio.run(run())


@pytest.mark.parametrize(
    "tab", ["info", "bot_state", "announces", "mutes", "blacklist", "requests"]
)
def test_whitelist_does_not_block_history(panel, tab):
    panel.http.return_value = {"data": {"code": "11253"}}
    result = panel.get(tab=tab)
    assert (
        result["status"] == "unauthorized"
        and "11253" in result["message"]
        and "白名单" in result["message"]
    )
    assert panel.get()["items"][0]["username"] == "本群"
    assert not panel.get(tab=tab, kind="private")["success"]


def test_announcements(panel):
    notice = {
        "type": "instruction",
        "read_count": 0,
        "pinned": False,
        "content": "须知",
    }
    item = {
        "type": "announcement",
        "read_count": 0,
        "pinned": True,
        "images": ["https://gdynamic.qpic.cn/image", "javascript:x"],
        "publisher_name": "发布者",
    }
    panel.http.return_value = {
        "announces": [item, notice, notice],
        "next_cursor": "ab+&=",
    }
    data = panel.get(tab="announces")
    assert panel.http.await_args.kwargs["params"] == {"cursor": "", "limit": 10}
    assert panel.http.await_args.args[0].path.endswith("/g/announces")
    first, second = data["items"]
    assert first["type"] == "instruction" and "read_count" not in first
    assert second["pinned"] and second["read_count"] == 0 and len(second["images"]) == 1
    panel.http.return_value = {"announces": [notice, item]}
    assert panel.get(tab="announces", cursor=data["next_cursor"], limit=50)[
        "items"
    ] == [second]
    assert panel.http.await_args.kwargs["params"] == {"cursor": "ab+&=", "limit": 50}
    for invalid in (0, 51, "foo"):
        assert not panel.get(tab="announces", limit=invalid)["success"]


def test_rules_and_blacklist(panel):
    panel.http.return_value = {
        **MUTED,
        "global_rule": {
            "mode": "schedule",
            "schedule_rules": [{"enabled": False, "start_at": "s", "end_at": "e"}],
            "recurring_rules": [
                {
                    "weekdays": [1, 7, 8],
                    "start_time": "23:00",
                    "end_time": "06:00",
                    "enabled": True,
                }
            ],
        },
    }
    data = panel.get(tab="mutes")
    assert panel.http.await_args.args[0].path.endswith("/g/restrict_chat_setting")
    assert data["items"][0]["mute_expire_at"] == MUTED["members"][0]["mute_expire_at"]
    assert data["global_rule"]["schedule_rules"][0]["enabled"] is False
    assert data["global_rule"]["recurring_rules"][0]["weekdays"] == [1, 7]
    panel.http.return_value = {
        "users": [
            {"member_openid": "outside", "banned_at": "then", "union_openid": "hidden"}
        ],
        "next_cursor": "more",
    }
    result = panel.get(tab="blacklist")
    assert panel.http.await_args.args[0].path.endswith("/g/member_blacklist")
    assert result["items"] == [{"member_openid": "outside", "banned_at": "then"}]
    assert not panel.get(tab="check", member="outside")["allowed"]
    panel.http.return_value = {"users": []}
    assert panel.get(tab="blacklist", cursor=result["next_cursor"])["status"] == "empty"
    assert panel.http.await_args.kwargs["params"] == {"cursor": "more"}


def selection(panel, tab="requests", action="approve", **kw):
    panel.http.return_value = {
        "requests": PENDING,
        "members": {"members": [HUMAN]},
        "mutes": MUTED,
    }[tab]
    row = panel.get(tab=tab, **kw)["items"][0]
    assert "join_request_id" not in row
    return {
        "moderation_token": row["moderation_token"],
        "action": action,
        "confirmed": True,
    }


def test_admin_confirmation_scope_and_single_use(panel):
    params = selection(panel)
    for fields in (
        {"confirmed": 1},
        {"confirmed": False},
        {"chat": "other"},
        {"bot": "b"},
        {"kind": "private"},
        {"member": "other"},
        {"join_request_id": "forged"},
        {"action": "unmute"},
        {"add_to_member_blacklist": True},
    ):
        assert not panel.post(**{**params, **fields})["success"]
    for actor in (None, "api_key:1", "other"):
        panel.state.actor = actor
        assert not panel.post(**params)["success"]
    assert panel.http.await_count == 1
    panel.state.actor = "operator"
    panel.http.return_value = ADMIN
    assert panel.get(tab="bot_state")["status"] == "ok"
    panel.http.return_value = {**ADMIN, "member_role": "member"}
    assert not panel.post(**params)["success"]
    assert not panel.post(**params)["success"] and panel.http.await_count == 3


@pytest.mark.parametrize(
    "state",
    [
        {"code": 11253},
        {"member_openid": "robot"},
        {"member_role": "admin"},
        {**ADMIN, "member_openid": "one"},
    ],
)
def test_unknown_or_self_never_posts(panel, state):
    params = selection(panel)
    panel.http.return_value = state
    assert not panel.post(**params)["success"]


def test_changed_application(panel):
    params = selection(panel)
    panel.http.side_effect = [
        ADMIN,
        {"list": [{"member_openid": "one", "join_request_id": "new"}]},
    ]
    assert "过期" in panel.post(**params)["error"]


@pytest.mark.parametrize("action", ["approve", "decline"])
def test_approval_mock_only(panel, action):
    params = selection(panel, action=action, cursor="page2")
    expected = {"op": action, "join_request_id": PENDING["list"][0]["join_request_id"]}
    if action == "decline":
        expected["reject_reason"] = params["reject_reason"] = "缺少验证"
    panel.http.side_effect = [ADMIN, PENDING, {}]
    panel.state.writes = 1
    assert panel.post(**params)["success"]
    assert panel.http.await_args_list[-2].kwargs["params"] == {"cursor": "page2"}
    call = panel.http.await_args
    assert (
        call.args[0].path == "/v2/groups/g/approval_join_request/one"
        and call.kwargs["json"] == expected
    )
    assert not panel.post(**params)["success"]


@pytest.mark.parametrize(
    "member",
    [
        {**HUMAN, "member_role": "owner"},
        {**HUMAN, "member_role": "admin"},
        {**HUMAN, "bot": True},
        {"member_openid": "one", "member_role": "member"},
        {**HUMAN, "member_openid": "two"},
    ],
)
def test_mute_rechecks_member(panel, member):
    params = selection(panel, "members", "mute")
    for seconds in (0, True, 2592001, 1.5, "100"):
        assert not panel.post(**params, seconds=seconds)["success"]
    panel.http.side_effect = [ADMIN, member]
    assert not panel.post(**params, seconds=60)["success"]


@pytest.mark.parametrize("action", ["mute", "unmute"])
def test_single_member_mock_only(panel, action):
    params = selection(panel, "members" if action == "mute" else "mutes", action)
    if action == "mute":
        params["seconds"] = 2592000
    panel.http.side_effect = [ADMIN, HUMAN, {}]
    panel.state.writes = 1
    assert panel.post(**params)["success"]
    call = panel.http.await_args
    assert call.args[0].path == "/v2/groups/g/restrict_chat_setting"
    (entry,) = call.kwargs["json"]["members"]
    assert entry["member_openid"] == "one"
    if action == "mute":
        assert entry["op"] == "add"
        remaining = datetime.fromisoformat(entry["mute_expire_at"]) - datetime.now(UTC)
        assert 2591995 < remaining.total_seconds() <= 2592000
    else:
        assert entry == {"op": "del", "member_openid": "one"}


def test_uncertain_write_never_retried(panel):
    params = selection(panel)
    panel.state.writes = 1
    panel.http.side_effect = [ADMIN, PENDING, None]
    assert "结果未知" in panel.post(**params)["error"]
    assert panel.http.await_args.kwargs["retry_time"] == 2
    assert not panel.post(**params)["success"]


def test_expired_selection(panel, monkeypatch):
    params = selection(panel)
    monkeypatch.setattr(
        "astrbot_plugin_groupchat.core.directory.time",
        Obj(monotonic=lambda: float("inf")),
    )
    assert "过期" in panel.post(**params)["error"]
    assert panel.http.await_count == 1


def test_reconnect_invalidates_selection_and_cache(panel):
    params = selection(panel)
    panel.http.return_value = ADMIN
    assert panel.get(tab="bot_state")["status"] == "ok"
    platform = panel.plugin.context.platform_manager.platform_insts[1]
    updated = AsyncMock(return_value={"member_role": "member"})
    platform.client.api._http = Obj(request=updated)
    assert not panel.post(**params)["success"]
    updated.assert_not_called()
    assert panel.get(tab="bot_state")["items"][0]["member_role"] == "member"
    updated.assert_awaited_once()


def test_no_web_identity_keeps_directory_read_only(panel):
    panel.state.actor = None
    panel.http.return_value = PENDING
    row = panel.get(tab="requests")["items"][0]
    assert "moderation_token" not in row and "join_request_id" not in row
    assert row["request_ref"] == "…1234567890"
    panel.http.return_value = {"members": [HUMAN]}
    assert "moderation_token" not in panel.get(tab="members")["items"][0]


def test_failed_state_refresh_drops_old_grants(panel):
    params = selection(panel)
    panel.http.return_value = ADMIN
    assert panel.get(tab="bot_state")["status"] == "ok"
    panel.http.side_effect = ForbiddenError("ErrorCheckAppPrivilegeNotPass")
    assert "白名单" in panel.post(**params)["error"]
    state = panel.get(tab="bot_state")
    assert state["status"] == "unauthorized" and not state["items"]
