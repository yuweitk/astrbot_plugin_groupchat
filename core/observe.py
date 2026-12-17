"""Instance-local, reversible observers for QQ sends missing the normal result hook."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from contextvars import ContextVar
from functools import wraps
from weakref import ref

from astrbot.api import logger

from . import rich, sdk_outbox, sender
from .parsers import extract_ref_idx, field, receipt, summary_text


def ids(value) -> dict:
    if isinstance(value, (str, bytes)):
        return sdk_outbox.metadata(value)
    if isinstance(value, dict):
        return receipt(value)
    return {"msg_id": str(field(value, "id") or ""), "ref_id": extract_ref_idx(value)}


class Outbox:
    def __init__(self, plugin):
        self.owner = ref(plugin)
        self.active = True
        self.restore = []
        self.counts = Counter()
        self.in_event = ContextVar("gc_event_sender", default=None)
        self.receipts = ContextVar("groupchat_delivery", default=None)

    def close(self) -> None:
        self.active = False
        for target, key, wrapper, previous, was_local in reversed(self.restore):
            if getattr(target, key, None) is wrapper:
                if was_local:
                    setattr(target, key, previous)
                else:
                    delattr(target, key)
        self.restore.clear()

    def bind(self, target, key, wrapper) -> None:
        was_local = key in vars(target)
        old = getattr(target, key)
        setattr(target, key, wrapper)
        self.restore.append((target, key, wrapper, old, was_local))

    def watch_platforms(self) -> None:
        if not self.active or self.owner() is None:
            return
        for platform in sender.qq_platforms(self.owner().context):
            http = sender._http_of(platform)
            if (
                http is not None
                and callable(getattr(http, "request", None))
                and not any(target is http for target, *_ in self.restore)
            ):
                try:
                    self._watch_direct(platform, http)
                except Exception:
                    logger.warning("[群聊控制台] 当前实例不支持 SDK 直发记录")
            if any(target is platform for target, *_ in self.restore):
                continue
            if callable(getattr(platform, "create_event", None)):
                try:
                    self._watch_factory(platform)
                except Exception:
                    logger.warning("[群聊控制台] 使用消息钩子注册发送观察")
            if callable(getattr(platform, "send_by_session", None)) and callable(
                getattr(platform, "remember_session_message_id", None)
            ):
                try:
                    self._watch_platform(platform)
                except Exception:
                    logger.warning("[群聊控制台] 主动发送回执观察不可用")

    def _watch_direct(self, platform, http):
        # Bind only to this instance's transport. Copying BotAPI must keep the copy's own dispatch.
        original = http.request
        bot = sender.platform_brief(platform)["id"]

        @wraps(original)
        async def capture(route, *args, **kwargs):
            response = await original(route, *args, **kwargs)
            if not self.active or self.owner() is None or not bot:
                return response
            try:
                if field(route, "method") != "POST" or not isinstance(
                    kwargs.get("json"), dict
                ):
                    return response
                path = field(route, "path", "")
                if not path.startswith(
                    ("/v2/groups/", "/v2/users/")
                ) or not path.endswith(("/messages", "/files")):
                    return response
                match = re.fullmatch(
                    r"/v2/(groups|users)/([a-zA-Z0-9_-]{1,128})/(messages|files)",
                    path.format_map(field(route, "parameters") or {}),
                )
                if not match:
                    return response
                scope = (bot, "group" if match[1] == "groups" else "private", match[2])
                fields = kwargs["json"]
                if match[3] == "files" and fields.get("srv_send_msg") is not True:
                    return response
                if str(fields.get("msg_type")) == "6" or fields.get("stream"):
                    return response
                current = asyncio.current_task()
                if sender.console_task.get() is current or self.in_event.get() == (
                    current,
                    scope,
                ):
                    return response
                info = sdk_outbox.metadata(response)
                if not info:
                    self.counts["unconfirmed"] += 1
                    return response
                job = self.receipts.get()
                if job and job[0] is platform and job[2] is current:
                    job[3][info["msg_id"]] = (scope, info)
                    return response
                if match[3] == "files":
                    content = {1: "image", 2: "video", 3: "audio", 4: "file"}.get(
                        fields.get("file_type"), "file"
                    )
                    items = rich.snapshot(
                        [{"type": content, "url": fields.get("url", "")}]
                    )
                else:
                    items = sdk_outbox.visible_parts(fields)
                if items:
                    await self.owner()._record(
                        scope,
                        source="sdk",
                        name="机器人",
                        parts=items,
                        text=summary_text(items),
                        image=any(p["type"] == "image" for p in items),
                        quote_id=str(
                            field(fields.get("message_reference"), "message_id") or ""
                        ),
                        **info,
                    )
            except Exception as exc:
                self.counts["capture_errors"] += 1
                logger.warning(
                    "[群聊控制台] SDK 发送已完成，记录异常 %s", type(exc).__name__
                )
            return response

        self.bind(http, "request", capture)

    def _watch_factory(self, platform):
        create = platform.create_event
        bot = sender.platform_brief(platform)["id"]

        @wraps(create)
        def factory(*args, **kwargs):
            event = create(*args, **kwargs)
            try:
                mo = event.message_obj
                raw = field(mo, "raw_message")
                group = str(field(raw, "group_openid") or field(mo, "group_id") or "")
                peer = group or str(event.get_sender_id() or "")
                if (
                    self.active
                    and bot
                    and peer
                    and not field(raw, "guild_id")
                    and not field(raw, "channel_id")
                ):
                    self.watch_event(
                        event, (bot, "group" if group else "private", peer), ""
                    )
            except Exception:
                logger.debug("[群聊控制台] 事件创建阶段无法确定会话")
            return event

        self.bind(platform, "create_event", factory)

    def _watch_platform(self, platform):
        send = platform.send_by_session
        remember = platform.remember_session_message_id
        bot = sender.platform_brief(platform)["id"]

        @wraps(remember)
        def track(session_id, message_id):
            result = remember(session_id, message_id)
            context = self.receipts.get()
            if (
                self.active
                and context is not None
                and context[0] is platform
                and context[2] is asyncio.current_task()
                and session_id
                and message_id
            ):
                context[1].append((str(session_id), str(message_id)))
            return result

        @wraps(send)
        async def deliver(session, message_chain):
            if not self.active:
                return await send(session, message_chain)
            sent = []
            details = {}
            token = self.receipts.set((platform, sent, asyncio.current_task(), details))
            try:
                return await send(session, message_chain)
            finally:
                self.receipts.reset(token)
                if self.active and details:
                    for mid, (scope, _) in details.items():
                        if (scope[2], mid) not in sent:
                            sent.append((scope[2], mid))
                if self.active and sent:
                    try:
                        kind = {
                            "GROUP_MESSAGE": "group",
                            "FRIEND_MESSAGE": "private",
                        }.get(field(session.message_type, "name"))
                        # Corresponding adapter chunks contain at most one media component.
                        chunks = [[]]
                        media = False
                        for part in message_chain.chain:
                            if type(part).__name__ in (
                                "Image",
                                "Video",
                                "File",
                                "Record",
                            ):
                                if media:
                                    chunks.append([])
                                media = True
                            chunks[-1].append(part)
                        for (peer, mid), parts in zip(sent, chunks, strict=False):
                            if kind and getattr(platform, "_session_scene", {}).get(
                                peer
                            ) not in ("channel", "guild", "direct"):
                                await self.owner()._sent(
                                    (bot, kind, peer),
                                    parts,
                                    **details.get(mid, (None, {"msg_id": mid}))[1],
                                )
                    except Exception:
                        logger.exception("[群聊控制台] 主动推送记录失败")

        self.bind(platform, "remember_session_message_id", track)
        self.bind(platform, "send_by_session", deliver)

    def watch_event(self, event, scope, title) -> None:
        original = getattr(event, "_post_send_one", None)
        if not callable(original) or self.watching(event):
            return
        buffered = []

        @wraps(original)
        async def observe(message_to_send, stream=None):
            token = self.in_event.set((asyncio.current_task(), scope))
            try:
                response = await original(message_to_send, stream)
            finally:
                self.in_event.reset(token)
            if not self.active or self.owner() is None:
                return response
            try:
                if isinstance(response, dict) and (
                    response.get("code") or response.get("err_code")
                ) not in (
                    None,
                    0,
                    "0",
                ):
                    return response
                chain = list(message_to_send.chain)
                if not chain or (
                    response is None and not getattr(event, "_has_send_oper", False)
                ):
                    return response
                identity = ids(response)
                if stream and not any(
                    type(c).__name__ in ("Image", "Record", "Video", "File")
                    for c in chain
                ):
                    if not (
                        stream.get("state") == 10
                        and len(chain) == 1
                        and field(chain[0], "text") == "\n"
                        and buffered
                    ):
                        buffered.extend(chain)
                    if stream.get("state") != 10:
                        return response
                    chain = buffered.copy()
                    buffered.clear()
                    identity["msg_id"] = str(
                        stream.get("id") or identity.get("msg_id") or ""
                    )
                if await self.owner()._sent(scope, chain, title=title, **identity):
                    result = (
                        event.get_result()
                        if callable(getattr(event, "get_result", None))
                        else None
                    )
                    if result is not None:
                        event._gc_result = result
                    if (
                        stream
                        or field(field(result, "result_content_type"), "name")
                        == "STREAMING_RESULT"
                    ):
                        event._gc_stream_sent = True
            except Exception:
                logger.exception("[群聊控制台] 回复记录失败")
            return response

        observe._groupchat_observer = self
        event._post_send_one = observe

    def watching(self, event) -> bool:
        return (
            getattr(getattr(event, "_post_send_one", None), "_groupchat_observer", None)
            is self
        )
