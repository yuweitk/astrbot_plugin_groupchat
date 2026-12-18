"""人工接管：全局总开关 + 每个会话独立小开关。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace as Obj

import pytest

from astrbot_plugin_groupchat.core import store, workbench
from astrbot_plugin_groupchat.core.workbench import _deadline, _workbench


@pytest.fixture
def log(tmp_path):
    return store.Journal(tmp_path, tmp_path / "missing")


def write(log, scope, patch):
    params = dict(zip(("bot", "kind", "chat"), scope))
    params.update(patch)
    return _workbench(log, params, True)


def read(log, scope):
    """读取会话偏好；接管开关对无记录会话也可读，其余情况仍会抛错。"""
    return _workbench(log, dict(zip(("bot", "kind", "chat"), scope)), False)


def seed_all(log, *scopes):
    for scope in scopes:
        seed(log, scope)


def seed(log, scope):
    log.append(scope, source="incoming", msg_id="m1", text="hi", sender="U")


GROUP = ("botA", "group", "G1")
PRIVATE = ("botA", "private", "U1")
OTHER = ("botA", "group", "G2")


def test_session_switch_is_independent(log):
    """每个会话各自一个开关，互不影响。"""
    for scope in (GROUP, PRIVATE, OTHER):
        seed(log, scope)

    write(log, GROUP, {"takeover": True})

    assert read(log, GROUP)["takeover"] is True
    assert read(log, PRIVATE)["takeover"] is False
    assert read(log, OTHER)["takeover"] is False

    # 群聊和私聊可以同时各自开启
    write(log, PRIVATE, {"takeover": True})
    assert read(log, PRIVATE)["takeover"] is True
    assert read(log, GROUP)["takeover"] is True


def test_toggle_off_restores_ai(log):
    seed(log, GROUP)
    write(log, GROUP, {"takeover": True})
    assert _deadline(log, GROUP) > 0

    write(log, GROUP, {"takeover": False})
    assert read(log, GROUP)["takeover"] is False
    assert _deadline(log, GROUP) == 0, "关闭后应恢复 AI 回复"


def test_permanent_takeover_never_expires(log):
    seed(log, GROUP)
    write(log, GROUP, {"takeover": True})
    # 常驻接管返回极大值，语义上永不过期
    assert _deadline(log, GROUP) > 2**60


def test_turning_off_clears_scheduled(log):
    """关掉常驻开关时，同时清掉定时接管，避免行为难以理解。"""
    seed(log, GROUP)
    write(log, GROUP, {"takeover_minutes": 30})
    assert read(log, GROUP)["takeover_until"] > 0

    write(log, GROUP, {"takeover": True})
    write(log, GROUP, {"takeover": False})
    assert _deadline(log, GROUP) == 0


def test_chats_exposes_takeover_flag(log):
    seed(log, GROUP)
    seed(log, PRIVATE)
    write(log, GROUP, {"takeover": True})

    rows = {c["openid"]: c for c in log.chats("all", "", 50)}
    assert rows["G1"]["takeover"] == 1, "列表应能显示接管标记"
    assert rows["U1"]["takeover"] == 0


def test_chats_works_without_workbench(log):
    """从未打开工作台时，列表查询也不能报错。"""
    seed(log, GROUP)
    rows = log.chats("all", "", 50)
    assert rows and rows[0]["takeover"] == 0


class FakePlugin(workbench.WorkbenchMixin):
    def __init__(self, log, config=None):
        self.log = log
        self.config = config or {}


def event_for(scope):
    """构造一个最小事件，让 _event_scope 能解析出给定会话。"""
    bot, kind, chat = scope
    group = chat if kind == "group" else ""
    raw = Obj(
        group_openid=group,
        raw_data={},
        channel_id="",
        guild_id="",
    )
    message = Obj(
        raw_message=raw,
        group_id=group,
        message_id="m1",
    )
    event = Obj(
        event_kind="message",
        message_obj=message,
        get_platform_name=lambda: "qq_official",
        get_message_type=lambda: Obj(value="GroupMessage" if group else "FriendMessage"),
        get_platform_id=lambda: bot,
        get_sender_id=lambda: chat if not group else "U1",
        call_llm=False,
    )
    event.should_call_llm = lambda v: setattr(event, "call_llm", v)
    return event


def test_global_switch_off_disables_all(log):
    """全局总开关关闭时，即使会话开了接管也不生效。"""
    seed(log, GROUP)
    write(log, GROUP, {"takeover": True})

    plugin = FakePlugin(log, {"enabled": False})
    event = event_for(GROUP)
    assert asyncio.run(plugin.suppress_ai(event)) is False
    assert event.call_llm is False, "总开关关闭时不应抑制 AI"


def test_global_switch_on_honors_session_switch(log):
    seed(log, GROUP)
    write(log, GROUP, {"takeover": True})

    plugin = FakePlugin(log, {"enabled": True})
    event = event_for(GROUP)
    assert asyncio.run(plugin.suppress_ai(event)) is True
    assert event.call_llm is True, "应抑制默认 LLM 分支"


def test_auto_takeover_on_manual_send(log):
    seed(log, GROUP)
    seed(log, PRIVATE)
    plugin = FakePlugin(log, {"enabled": True, "auto_takeover_on_manual": True})
    asyncio.run(plugin._auto_takeover(GROUP))
    assert read(log, GROUP)["takeover"] is True
    assert read(log, PRIVATE)["takeover"] is False, "只影响本次会话"


def test_auto_takeover_can_be_disabled(log):
    seed(log, GROUP)
    plugin = FakePlugin(log, {"enabled": True, "auto_takeover_on_manual": False})
    asyncio.run(plugin._auto_takeover(GROUP))
    assert read(log, GROUP)["takeover"] is False


def test_takeover_works_without_any_message(log):
    """会话还没有任何消息记录时，接管开关也必须能读写。"""
    scope = ("botA", "group", "NEW")
    write(log, scope, {"takeover": True})
    assert read(log, scope)["takeover"] is True
    assert _deadline(log, scope) > 0

    write(log, scope, {"takeover": False})
    assert read(log, scope)["takeover"] is False
    assert _deadline(log, scope) == 0


def test_other_prefs_still_need_messages(log):
    """除接管外的偏好仍要求会话有本地记录，避免误建空会话。"""
    scope = ("botA", "group", "EMPTY")
    with pytest.raises(ValueError):
        write(log, scope, {"pinned": True})
