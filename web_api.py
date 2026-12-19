"""Plugin-page API. Never switch platform instances on failed lookups."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time

from quart import jsonify, request
from starlette.responses import StreamingResponse

from astrbot.api import logger

from .core import audio_playback, composer, media_stream, sdk_outbox, sender, store
from .core.directory import DirectoryMixin
from .core.keyboards import check_keyboard
from .core.materials import MaterialsMixin
from .core.notices import NoticeMixin
from .core.parsers import legacy_display, private_name
from .core.search import SearchMixin
from .core.uploads import UploadMixin
from .core.workbench import WorkbenchMixin

PLUGIN_NAME = "astrbot_plugin_groupchat"


def scope_for(params) -> store.Scope | None:
    bot, kind, chat = (params.get(k) for k in ("bot", "kind", "chat"))
    if not all(
        isinstance(x, str) and x.strip() for x in (bot, kind, chat)
    ) or kind not in ("group", "private"):
        return None
    return bot, kind, chat


async def json_body() -> dict:
    data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def error(reason: str):
    return jsonify(success=False, error=reason)


class WebApiMixin(
    DirectoryMixin,
    SearchMixin,
    WorkbenchMixin,
    MaterialsMixin,
    UploadMixin,
    NoticeMixin,
):
    log: store.Journal

    def _register_web_apis(self) -> None:
        self._uploads = {}
        self._names = {}
        self._recalling = set()
        self._avatars = {}
        self._pending = set()
        self._tasks = set()
        self._slots = asyncio.Semaphore(3)
        for path, desc, method in [
            ("upload", "大文件分片暂存", "POST"),
            ("materials", "素材库", "GET"),
            ("material", "更新素材库", "POST"),
            ("chats", "聊天列表", "GET"),
            ("notices", "群资料变化", "GET"),
            ("directory", "会话资料与申请列表", "GET"),
            ("typing", "发送私聊输入状态", "POST"),
            ("media", "读取本会话的媒体流", "GET"),
            ("media_data", "读取本会话的媒体（base64 兼容）", "GET"),
            ("media_chunk", "分片读取本会话媒体（bridge 兜底）", "GET"),
            ("search", "本地消息搜索", "GET"),
            ("workbench", "会话偏好", "GET"),
            ("preferences", "更新单会话偏好", "POST"),
            ("delete_chat", "删除本会话的本地记录", "POST"),
            ("history", "会话历史", "GET"),
            ("original", "管理员查看撤回留档", "GET"),
            ("moderate", "群管理员操作", "POST"),
            ("recall", "撤回本机器人消息", "POST"),
            ("send", "发送消息", "POST"),
            ("read", "标为已读", "POST"),
            ("bots", "机器人列表", "GET"),
            ("runtime", "插件运行版本", "GET"),
            ("stats", "日志统计", "GET"),
        ]:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/{path}", getattr(self, "api_" + path), [method], desc
            )

    def _bots(self):
        return [
            {
                **meta,
                "bot_name": meta["id"],
                "name": meta["id"],
                "adapter": meta["name"],
            }
            for p in sender.qq_platforms(self.context)
            if (meta := sender.platform_brief(p))["id"]
        ]

    async def api_bots(self):
        return jsonify(success=True, data=self._bots())

    async def api_runtime(self):
        return jsonify(
            success=True,
            data={
                "version": "0.9.12",
                "pending": await asyncio.to_thread(self.pending.size)
                if hasattr(self, "pending")
                else 0,
            },
        )

    async def api_stats(self):
        data = await asyncio.to_thread(self.log.stats)
        if hasattr(self, "pending"):
            data["pending"] = await asyncio.to_thread(self.pending.size)
        if hasattr(self, "outbox"):
            data["capture_since_load"] = dict(self.outbox.counts)
        data.update(note="只展示已记录的消息，无法补拉 QQ 历史", platforms=self._bots())
        response = jsonify(success=True, data=data)
        response.headers["Cache-Control"] = "no-store"
        return response

    async def api_chats(self):
        kind = request.args.get("kind", "group")
        if kind not in ("group", "private", "all"):
            return error("会话类型错误")
        limit = max(1, min(200, request.args.get("limit", 100, type=int)))
        rows = await asyncio.to_thread(
            self.log.chats, kind, request.args.get("bot", ""), limit
        )
        platforms = {
            sender.platform_brief(p)["id"]: p for p in sender.qq_platforms(self.context)
        }
        for row in rows:
            bot = row["bot"]
            row["bot_name"] = bot
            if not row["last_self"] and not row["has_parts"]:
                row["last_text"] = legacy_display(row["last_text"], bot, row["kind"])
            if not row["reply_has_parts"]:
                row["last_reply"] = legacy_display(row["last_reply"], bot, row["kind"])
            key = (bot, row["kind"], row["openid"])
            row["name"] = self._display_name(key, row["name"], platforms.get(bot))
            row["avatar"] = self._avatars.get(key, "") or (
                composer.avatar(platforms.get(bot), key[2])
                if key[1] == "private"
                else ""
            )
        return jsonify(success=True, data=rows, count=len(rows), version="0.9.12")

    def _display_name(self, key: store.Scope, known: str, platform) -> str:
        _, kind, peer = key
        if kind == "private":
            known = private_name(peer, known)
        if known:
            return known
        expires, name = self._names.get(key, (0, ""))
        if (
            platform is not None
            and expires <= time.monotonic()
            and key not in self._pending
            and len(self._pending) < 6
            and re.fullmatch(r"[\w-]+", peer)
        ):
            self._pending.add(key)
            task = asyncio.create_task(self._query_name(platform, key))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return name

    async def _query_name(self, platform, key: store.Scope) -> None:
        _, kind, peer = key
        name = ""
        try:
            from botpy.http import Route

            # Match the C2C profile endpoint used by QQOfficialMessageEvent.get_user_info.
            class UserInfoRoute(Route):
                DOMAIN = "api.bot.qq.com"

            route = (
                UserInfoRoute("GET", f"/v2/users/{peer}/info")
                if kind == "private"
                else Route("GET", f"/v2/groups/{peer}/info")
            )
            async with self._slots:
                http = sender._http_of(platform)
                if http is not None:
                    data = await asyncio.wait_for(http.request(route), 3)
                    if isinstance(data, (bytes, str)):
                        data = json.loads(data)
                    if isinstance(data, dict) and data.get("code") in (0, "0", None):
                        if isinstance(data.get("data"), dict):
                            data = data["data"]
                        icon = composer.avatar_url(
                            data.get("avatar") or data.get("group_avatar")
                        )
                        if icon:
                            self._avatars[key] = icon
                        if kind == "private":
                            name = private_name(peer, data)
                        else:
                            name = str(
                                data.get("group_name")
                                or data.get("name")
                                or data.get("groupName")
                                or ""
                            )
        except Exception:
            logger.debug("[群聊控制台] 会话名称暂不可用")
        finally:
            self._pending.discard(key)
            if len(self._names) >= 8000:
                self._names.pop(next(iter(self._names)))
            previous = self._names.get(key, (0, ""))[1]
            self._names[key] = (
                time.monotonic() + (3600 if name else 300),
                name or previous,
            )

    async def terminate(self) -> None:
        if hasattr(self, "_uploads"):
            self._expire_uploads(force=True)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def api_history(self):
        scope = scope_for(request.args)
        if not scope:
            return error("需要明确机器人、会话类型及会话标识")
        around = request.args.get("around", 0, type=int)
        if not 0 <= around < 2**63:
            return error("消息位置无效")
        rows = await asyncio.to_thread(
            self.log.history,
            scope,
            request.args.get("limit", 50, type=int),
            request.args.get("replies") == "1",
            around,
        )
        if rows and scope[1] == "private":
            known = next(
                (
                    nick
                    for row in rows
                    if not row["self"] and (nick := private_name(scope[2], row["name"]))
                ),
                "",
            )
            nickname = self._display_name(
                scope, known, sender.pick_platform(self.context, scope[0])
            )
            for row in rows:
                if not row["self"]:
                    row["name"] = private_name(scope[2], row["name"]) or nickname
        platform = sender.pick_platform(self.context, scope[0])
        for row in rows:
            if not row["self"] and not row["parts"]:
                row["text"] = legacy_display(row["text"], scope[0], scope[1])
            if not row["parts"]:
                row["quote_text"] = legacy_display(
                    row["quote_text"], scope[0], scope[1]
                )
            row["avatar"] = composer.avatar(
                platform, row["sender"] or scope[2], row["self"]
            )
            if not row["self"] and scope[1] == "private":
                row["avatar"] = self._avatars.get(scope) or row["avatar"]
        return jsonify(success=True, data=rows)

    async def api_typing(self):
        scope = scope_for(await json_body())
        if not scope or scope[1] != "private" or not re.fullmatch(r"[\w-]+", scope[2]):
            return error("输入状态仅限已记录的私聊")
        mid = await asyncio.to_thread(self.log.last_incoming, scope)
        if not mid:
            return error("没有可回复的私聊消息，暂时无法发送输入状态")
        result = await sender.send(
            self.context, scope[2], kind="private", platform_id=scope[0], typing_id=mid
        )
        if not result["ok"]:
            return error(result["detail"])
        return jsonify(success=True, detail="已通知对方正在输入")

    async def api_original(self):
        scope = scope_for(request.args)
        seq = request.args.get("seq", 0, type=int)
        if not scope or not 0 < seq < 2**63 or not self._web_admin():
            return error("仅后台管理员可以查看当前会话的撤回留档")
        row = await asyncio.to_thread(self.log.original, scope, seq)
        if not row:
            return error("未找到本地留档，可能已过期")
        resp = jsonify(success=True, data=row)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    async def _media_payload(self):
        """Validate scope and load cached bytes. Returns (error, meta, body).

        ``meta`` carries the validated seq/index so callers never re-read the
        request and never trust an unchecked value.
        """
        scope = scope_for(request.args)
        seq = request.args.get("seq", 0, type=int)
        index = request.args.get("index", -1, type=int)
        if not scope or not 0 < seq < 2**63 or not 0 <= index < 2**31:
            return error("媒体参数错误"), None, None
        archived = request.args.get("archive") == "1"
        if archived and not self._web_admin():
            return error("仅后台管理员可查看撤回附件"), None, None
        meta = await asyncio.to_thread(self.log.media, scope, seq, index, archived)
        if not meta:
            return error("媒体未缓存或已经过期"), None, None
        data = await asyncio.to_thread(self.log.media_bytes, scope, seq, index, archived)
        if not data:
            return error("媒体内容不可用"), None, None
        body = data["content"]
        mime = str(meta["mime"] or "application/octet-stream")
        # 浏览器无法解码 SILK / AMR，读取时按需转成 PCM WAV；转换结果有缓存。
        if mime.lower().startswith("audio/"):
            body, mime = await audio_playback.convert_for_browser_async(body, mime)
        return None, {"mime": mime, "seq": seq, "index": index}, body

    async def api_media_data(self):
        """Legacy JSON shape kept for the image fallback path only."""
        failure, meta, body = await self._media_payload()
        if failure is not None:
            return failure
        payload = await asyncio.to_thread(base64.b64encode, body)
        resp = jsonify(
            success=True, data=f"data:{meta['mime']};base64,{payload.decode('ascii')}"
        )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    async def api_media_chunk(self):
        """按分片返回媒体字节，避免 bridge 一次传超大 base64 导致移动端失败。"""
        failure, meta, body = await self._media_payload()
        if failure is not None:
            return failure
        try:
            offset = int(request.args.get("offset", 0))
            length = int(request.args.get("length", 512 * 1024))
        except (TypeError, ValueError):
            return error("分片参数错误")
        if offset < 0 or length <= 0 or length > 2 * 1024 * 1024:
            return error("分片参数错误")
        total = len(body)
        if offset > total:
            offset = total
        chunk = body[offset : offset + length]
        resp = jsonify(
            success=True,
            data={
                "mime": meta["mime"],
                "total": total,
                "offset": offset,
                "eof": offset + len(chunk) >= total,
                "base64": base64.b64encode(chunk).decode("ascii"),
            },
        )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    async def api_media(self):
        """Serve cached bytes with Range support instead of a base64 JSON blob."""
        failure, meta, body = await self._media_payload()
        if failure is not None:
            return failure
        mime = str(meta["mime"] or "application/octet-stream")
        total = len(body)
        try:
            span = media_stream.parse_range(request.headers.get("Range"), total)
        except ValueError:
            resp = error("请求的字节区间超出范围")
            resp.headers["Content-Range"] = f"bytes */{total}"
            resp.status_code = 416
            return resp
        start, end = span if span else (0, total - 1)
        length = end - start + 1
        status = 206 if span else 200
        headers = {
            "Content-Type": mime,
            "Content-Length": str(length),
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": media_stream.content_disposition(
                f"media-{meta['seq']}-{meta['index']}"
            ),
        }
        if span:
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        return StreamingResponse(
            media_stream.chunks(body, start, end), status_code=status, headers=headers
        )

    async def api_delete_chat(self):
        """Delete one conversation's local records after explicit confirmation.

        The client must echo the conversation name, so an accidental click can
        never wipe a chat. Only this plugin's own database is touched.
        """
        body = await json_body()
        scope = scope_for(body)
        if not scope:
            return error("需要明确机器人、会话类型及会话标识")
        expect = str(body.get("confirm") or "").strip()
        if not expect:
            return error("请确认要删除的会话名称")
        name = await asyncio.to_thread(self._chat_name, scope)
        if expect not in (name, scope[2]):
            return error("会话名称不匹配，未执行删除")
        result = await asyncio.to_thread(self.log.delete_chat, scope)
        return jsonify(success=True, data={"success": True, **result})

    def _chat_name(self, scope) -> str:
        """Best-effort display name for a conversation, used as delete confirmation."""
        with self.log.connection() as db:
            row = db.execute(
                """SELECT title FROM messages WHERE bot=? AND kind=? AND chat=?
                AND title<>'' ORDER BY seq DESC LIMIT 1""",
                scope,
            ).fetchone()
        return str(row["title"] if row else "") or scope[2]

    async def api_read(self):
        body = await json_body()
        scope = scope_for(body)
        seq = body.get("seq")
        if not scope or type(seq) is not int or not 0 < seq < 2**63:
            return error("会话或已读位置错误")
        if not await asyncio.to_thread(self.log.mark_read, scope, seq):
            return error("已读位置已失效，请刷新")
        return jsonify(success=True)

    async def api_recall(self):
        body = await json_body()
        scope = scope_for(body)
        seq = body.get("seq")
        if (
            not scope
            or not re.fullmatch(r"[\w-]+", scope[2])
            or type(seq) is not int
            or not 0 < seq < 2**63
        ):
            return error("请选择本会话的有效消息")
        if seq in self._recalling:
            return error("正在撤回，请勿重复操作")
        self._recalling.add(seq)
        try:
            row = await asyncio.to_thread(self.log.action_row, scope, seq)
            if not row or not row["self"] or not row["msg_id"]:
                return error("仅可撤回本机器人有回执且未撤回的消息")
            if not 0 <= time.time() - row["ts"] < 120:
                return error("已超过两分钟撤回时限")
            result = await sender.recall(self.context, scope, row["msg_id"])
            if not result.get("ok"):
                return error(result["detail"])
            try:
                await asyncio.to_thread(self.log.mark_recalled, scope, seq)
            except Exception:
                logger.exception("[群聊控制台] 撤回后更新本地状态失败")
                return error("QQ 已撤回，本地更新失败，请勿重复撤回")
            return jsonify(success=True, detail=result.get("detail", "消息已撤回"))
        finally:
            self._recalling.discard(seq)

    async def api_send(self):
        body = await json_body()
        scope = scope_for(body)
        if not scope or not re.fullmatch(r"[\w-]+", scope[2]):
            return error("需要明确机器人、会话类型及会话标识")
        bot, kind, chat = scope
        if not await asyncio.to_thread(self.log.history, scope, 1):
            return error("当前机器人没有该会话，请刷新")
        if "private_reply" in body and (
            body["private_reply"] is not True
            or set(body)
            - {
                "bot",
                "kind",
                "chat",
                "reply_seq",
                "private_reply",
                "content",
                "markdown",
            }
        ):
            return error("请单独提交私聊回复")
        reply_id = ""
        if "reply_seq" in body:
            seq = body["reply_seq"]
            if type(seq) is not int or not 0 < seq < 2**63:
                return error("请重新选择被动回复的原消息")
            row = await asyncio.to_thread(self.log.action_row, scope, seq)
            if not row or row["self"] or not row["msg_id"]:
                return error("被动回复仅可选当前会话收到的有效消息")
            if not 0 <= time.time() - row["ts"] < 3600:
                return error("被动回复已超过 60 分钟，未改用主动发送")
            reply_id = row["msg_id"]
        key = str(body.get("ref_id") or body.get("quote_msg_id") or "").strip()
        ref_id = await asyncio.to_thread(self.log.reference, scope, key) if key else ""
        if key and not ref_id:
            return error("引用不属于该会话或已失效，请重新选择")
        peers = body.get("mentions") or []
        if (
            not isinstance(peers, list)
            or (peers and kind != "group")
            or len(peers) > 50
            or not all(
                isinstance(peer, str)
                and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", peer)
                and peer != "all"
                for peer in peers
            )
        ):
            return error("只能 @ 当前群里的成员")
        members = await self.directory_mention_names(scope, peers)
        if set(peers) != set(members):
            return error("找不到对应的群成员，请从当前群消息重新选择")
        try:
            fields, items, summary = await asyncio.to_thread(
                composer.prepare, body, kind, members
            )
        except ValueError as exc:
            return error(str(exc))
        if "keyboard_content" in body:
            if (
                set(body)
                - {"bot", "kind", "chat", "markdown", "keyboard_content", "content"}
                or body.get("markdown") is not True
                or not summary.strip()
                or re.search(r"<\s*(?:qqbot-|@)", summary, re.I)
            ):
                return error("自定义按钮仅支持单独的 Markdown 正文")
            try:
                keyboard = check_keyboard(body["keyboard_content"])
            except ValueError as exc:
                return error(str(exc))
            fields["inline_keyboard"] = keyboard
            labels = sdk_outbox.buttons({"content": keyboard})
            items.append({"type": "text", "text": "\n[按钮] " + labels})
            summary += "\n[按钮] " + labels
        if "upload_key" in body:
            if set(body) - {"bot", "kind", "chat", "upload_key"}:
                return error("请单独发送大附件")
            try:
                info, name = await self.send_large(scope, body["upload_key"])
            except ValueError as exc:
                return error(str(exc))
            fields["uploaded_info"] = info
            items = [{"type": "file", "name": name}]
            summary = "[文件] " + name
        if body.get("private_reply"):
            if (
                kind != "group"
                or not reply_id
                or ref_id
                or members
                or body.get("private_reply") is not True
            ):
                return error("请选择一条群成员消息单独私聊回复")
            chat = row["private_peer"]
            if not chat or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", chat):
                return error("QQ 未提供可验证的私聊身份")
            kind = "private"
            scope = (bot, kind, chat)
        result = await sender.send(
            self.context,
            chat,
            kind=kind,
            platform_id=bot,
            quote_ref_id=ref_id,
            reply_id=reply_id,
            **fields,
        )
        if not result.get("ok"):
            return error(result.get("detail") or "发送失败")
        detail = result.get("detail", "已发送")
        try:
            if result.get("msg_type") == 2:
                for part in items:
                    if part["type"] == "text":
                        part["type"] = "markdown"
            await self._record(
                scope,
                source="manual",
                name="机器人",
                parts=items,
                text=summary,
                msg_id=result.get("msg_id", ""),
                ts=result.get("ts"),
                ref_id=result.get("ref_id", ""),
                image=any(i["type"] == "image" for i in items),
                quote_id=ref_id,
            )
            # 手动发送成功后，按配置自动把该会话切到人工接管，
            # 避免「我回了一句，AI 又接着插话」。
            await self._auto_takeover(scope)
        except Exception:
            logger.exception("[群聊控制台] 发送成功但记录失败")
            detail = "已发送，写入历史失败，请勿重发"
        return jsonify(success=True, detail=detail, quoted=bool(ref_id))
