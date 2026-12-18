"""QQ 群聊与私聊控制台，仅使用已有平台实例和插件事件。"""

from __future__ import annotations

import asyncio
import sqlite3
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, StarTools

from .core import media_cache, rich, sender, store
from .core.observe import Outbox
from .core.parsers import (
    describe,
    extract_ref_idx,
    field,
    label_mentions,
    message_time,
    private_name,
    summary_text,
)
from .core.pending import Pending
from .web_api import PLUGIN_NAME, WebApiMixin


class GroupChatPlugin(WebApiMixin, Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self.log = store.Journal(StarTools.get_data_dir(PLUGIN_NAME))
        self.pending = Pending(self.log)
        self._writer = asyncio.Lock()
        self._register_web_apis()
        self._downloads = asyncio.Semaphore(2)
        self._media_worker = None
        self._closed = False
        self.outbox = Outbox(self)
        self.outbox.watch_platforms()

    @filter.on_platform_loaded()
    async def watch_platforms(self) -> None:
        self.outbox.watch_platforms()

    async def terminate(self) -> None:
        self._closed = True
        if hasattr(self, "outbox"):
            self.outbox.close()
        await super().terminate()

    async def initialize(self) -> None:
        if hasattr(self, "outbox"):
            self.outbox.watch_platforms()
        if getattr(self, "_maintenance", None) is None:
            self._maintenance = asyncio.create_task(self._maintenance_loop())
            self._tasks.add(self._maintenance)
            self._maintenance.add_done_callback(self._tasks.discard)

    async def _maintenance_loop(self) -> None:
        next_clean = 0.0
        while True:
            try:
                if hasattr(self, "pending"):
                    if await asyncio.to_thread(self.pending.size):
                        await self._flush_pending()
                    self._schedule_media()
            except Exception:
                logger.exception("[群聊控制台] 本地补记暂不可用")
            if time.monotonic() < next_clean:
                await asyncio.sleep(15)
                continue
            next_clean = time.monotonic() + 900
            try:
                if hasattr(self, "outbox"):
                    self.outbox.watch_platforms()
                if hasattr(self, "_uploads"):
                    self._expire_uploads()
                deleted = await asyncio.to_thread(self.log.expire_idle)
                if deleted:
                    logger.info("[群聊控制台] 已清理 %s 条到期记录", deleted)
            except Exception:
                logger.exception("[群聊控制台] 到期检查失败")
            await asyncio.sleep(15)

    def _schedule_media(self) -> None:
        if self._closed or (self._media_worker and not self._media_worker.done()):
            return
        self._media_worker = asyncio.create_task(self._drain_media())
        self._tasks.add(self._media_worker)
        self._media_worker.add_done_callback(self._tasks.discard)

    async def _drain_media(self) -> None:
        try:
            while not self._closed:
                jobs = await asyncio.to_thread(self.log.media_jobs, 2)
                if not jobs:
                    return
                await asyncio.gather(*(self._cache_one(job) for job in jobs))
        except Exception as exc:
            logger.warning("[群聊控制台] 媒体任务稍后重试 (%s)", type(exc).__name__)

    async def _cache_one(self, job: dict) -> None:
        media = None
        try:
            async with self._downloads:
                media = await media_cache.fetch(job["url"], job["kind"])
        except Exception:
            pass
        await asyncio.to_thread(self.log.finish_media, job, media)

    async def _flush_pending(self) -> None:
        async with self._writer:
            batch = await asyncio.to_thread(self.pending.drain)
        for scope, parts, fields in batch:
            if hasattr(self, "outbox"):
                self.outbox.counts[fields["source"]] += 1
            if any(part.get("url") for part in parts):
                self._schedule_media()

    async def _record(self, scope, *, parts, **fields) -> bool:
        try:
            await asyncio.to_thread(self.pending.enqueue, scope, parts, fields)
        except (sqlite3.Error, OSError, OverflowError):
            logger.warning("[群聊控制台] 待写入队列不可用，尝试直接写入历史")
            if await asyncio.to_thread(self.log.append, scope, parts=parts, **fields):
                if any(part.get("url") for part in parts):
                    self._schedule_media()
            return True
        # Once staged, never send or enqueue a second copy on a transient failure.
        try:
            await self._flush_pending()
        except Exception as exc:
            logger.warning(
                "[群聊控制台] 本地记录已暂存，等待自动补记 (%s)", type(exc).__name__
            )
        return True

    async def _sent(self, scope, chain, **metadata) -> bool:
        parts = describe(chain)
        items = await asyncio.to_thread(rich.snapshot, chain, outgoing=True)
        if not items and not parts["text"] and not parts["image"]:
            return False
        return await self._record(
            scope,
            source="auto",
            name="机器人",
            parts=items,
            **parts,
            **metadata,
        )

    @filter.event_message_type(
        EventMessageType.GROUP_MESSAGE | EventMessageType.PRIVATE_MESSAGE, priority=1000
    )
    async def on_message(self, event: AstrMessageEvent) -> None:
        await self._capture(event)
        await self.suppress_ai(event)

    @filter.after_message_sent(priority=1000)
    async def after_send(self, event: AstrMessageEvent) -> None:
        result = event.get_result()
        if result is not None and getattr(event, "_gc_result", None) is result:
            event._gc_result = None
            return
        if result and field(field(result, "result_content_type"), "name") not in (
            "STREAMING_RESULT",
            "STREAMING_FINISH",
        ):
            await self._capture(event, result)

    @filter.on_decorating_result(priority=1000)
    async def stream_finish(self, event: AstrMessageEvent) -> None:
        # 流式完成事件已有最终内容，当前响应管线不会再触发 after_message_sent。
        result = event.get_result()
        if field(field(result, "result_content_type"), "name") == "STREAMING_FINISH":
            if getattr(event, "_gc_stream_sent", False):
                event._gc_stream_sent = False
                return
            await self._capture(event, result)

    async def _capture(self, event: AstrMessageEvent, result=None) -> None:
        try:
            if (
                field(event, "event_kind", "message") != "message"
                or event.get_platform_name() not in sender.SUPPORTED_PLATFORMS
            ):
                return
            mo = event.message_obj
            raw = field(mo, "raw_message")
            if field(raw, "channel_id") or field(raw, "guild_id"):
                return
            group = str(field(raw, "group_openid") or field(mo, "group_id") or "")
            user = str(event.get_sender_id() or "")
            bot = str(event.get_platform_id() or "")
            scope = (bot, "group" if group else "private", group or user)
            if not all(scope):
                return
            nickname = str(event.get_sender_name() or "")
            if not group:
                nickname = private_name(
                    user,
                    nickname,
                    field(raw, "author"),
                    field(field(raw, "raw_data"), "author"),
                )
            title = (
                str(
                    field(field(mo, "group"), "group_name")
                    or field(raw, "group_name")
                    or ""
                )
                if group
                else nickname
            )
            if result is None:
                try:
                    self.outbox.watch_event(event, scope, title)
                except Exception:
                    logger.debug("[群聊控制台] 使用标准回复钩子")
                chain = list(event.get_messages())
                parts = describe(chain, raw, str(event.get_self_id() or ""))
                items = await asyncio.to_thread(rich.snapshot, chain, raw)
                label_mentions(
                    chain, items, bot, str(event.get_self_id() or ""), bool(group)
                )
                parts["text"] = summary_text(items) or (
                    "[引用]" if parts["quote_id"] else "[消息]"
                )
                await self._record(
                    scope,
                    source="incoming",
                    parts=items,
                    title=title,
                    msg_id=str(field(mo, "message_id") or field(raw, "id") or ""),
                    ref_id=extract_ref_idx(raw),
                    ts=message_time(
                        field(field(raw, "raw_data") or raw, "timestamp")
                        or field(mo, "timestamp")
                    ),
                    sender=user,
                    private_peer=str(
                        field(
                            field(field(raw, "raw_data") or raw, "author"),
                            "user_openid",
                        )
                        or ""
                    )
                    if group
                    else "",
                    name=nickname,
                    **parts,
                )
            else:
                await self._sent(scope, result.chain, title=title)
        except Exception:
            logger.exception("[群聊控制台] 记录消息失败")
