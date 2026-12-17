"""Bounded uploads from the plugin page. Only a final explicit send submits to QQ."""

from __future__ import annotations

import asyncio
import base64
import re
import secrets
import tempfile
import time
from pathlib import Path

from quart import jsonify, request

from . import sender

MAX = 200 * 1024 * 1024
CHUNK = 512 * 1024


class UploadMixin:
    def _expire_uploads(self, force=False):
        for key, item in list(self._uploads.items()):
            if not item["busy"] and (force or time.monotonic() > item["until"]):
                self._uploads.pop(key, None)
                item["temp"].cleanup()

    async def api_upload(self):
        actor = self._web_admin()

        def fail(msg):
            return jsonify(success=False, error=msg)

        if not actor:
            return fail("请用后台管理员账号上传")
        body = await request.get_json(silent=True)
        if not isinstance(body, dict):
            return fail("附件请求格式错误")
        scope = tuple(body.get(k) for k in ("bot", "kind", "chat"))
        if (
            not all(isinstance(k, str) and k for k in scope)
            or scope[1] not in ("group", "private")
            or not re.fullmatch("[A-Za-z0-9_-]{1,128}", scope[2])
        ):
            return fail("请选择会话")
        self._expire_uploads()
        op = body.get("op")
        if op == "start":
            if not await asyncio.to_thread(self.log.history, scope, 1):
                return fail("会话不存在")
            if len(self._uploads) >= 4:
                return fail("上传任务已满，请稍后重试")
            size = body.get("size")
            name = body.get("name")
            if type(size) is not int or not sender.CHUNK_THRESHOLD < size <= MAX:
                return fail("大附件需大于5 MiB且不超过200 MiB")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[^\\/\x00-\x1f]{1,150}", name)
                or name in (".", "..")
            ):
                return fail("文件名无效")
            key = secrets.token_urlsafe(24)
            temp = tempfile.TemporaryDirectory(prefix="gc-")
            self._uploads[key] = {
                "scope": scope,
                "actor": actor,
                "name": name,
                "size": size,
                "offset": 0,
                "temp": temp,
                "busy": False,
                "until": time.monotonic() + 600,
            }
            return jsonify(success=True, key=key)
        key = body.get("key")
        item = self._uploads.get(key) if isinstance(key, str) else None
        if not item or item["scope"] != scope or item["actor"] != actor:
            return fail("上传已失效，请重新选择")
        if item["busy"]:
            return fail("任务正在处理")
        if op == "cancel":
            self._uploads.pop(key)
            item["temp"].cleanup()
            return jsonify(success=True)
        if (
            op != "chunk"
            or type(body.get("offset")) is not int
            or item["offset"] != body.get("offset")
        ):
            return fail("附件分片顺序错误")
        data = body.get("chunk")
        if not isinstance(data, str) or len(data) > 700000:
            return fail("附件分片过大")
        try:
            blob = base64.b64decode(data, validate=True)
        except ValueError:
            return fail("分片编码异常")
        if not blob or len(blob) > CHUNK or len(blob) + item["offset"] > item["size"]:
            return fail("分片长度异常")
        item["busy"] = True

        def write_piece():
            with (Path(item["temp"].name) / "upload").open("ab") as f:
                f.write(blob)

        try:
            await asyncio.to_thread(write_piece)
            item["offset"] += len(blob)
            item["until"] = time.monotonic() + 600
            return jsonify(success=True, offset=item["offset"])
        except OSError:
            self._uploads.pop(key, None)
            item["temp"].cleanup()
            return fail("无法暂存，请检查磁盘空间")
        finally:
            item["busy"] = False

    async def send_large(self, scope, key):
        self._expire_uploads()
        item = self._uploads.get(key) if isinstance(key, str) else None
        if (
            not item
            or item["scope"] != scope
            or item["actor"] != self._web_admin()
            or item["busy"]
            or item["size"] != item["offset"]
        ):
            raise ValueError("附件不完整或上传已失效")
        platform = sender.pick_platform(self.context, scope[0])
        http = sender._http_of(platform)
        if not http:
            raise ValueError("所选机器人不可用")
        self._uploads.pop(key)
        try:
            from astrbot.core.platform.sources.qqofficial.qqofficial_chunked_upload import (
                QQOfficialChunkedUploader,
            )

            upload = QQOfficialChunkedUploader(http)
            fn = upload.upload_group if scope[1] == "group" else upload.upload_c2c
            media = await fn(
                Path(item["temp"].name) / "upload",
                4,
                item["name"],
                scope[2],
                srv_send_msg=False,
            )
            if not media.get("file_info"):
                raise RuntimeError
            if sender.pick_platform(self.context, scope[0]) is not platform:
                raise RuntimeError
            return media["file_info"], item["name"]
        except Exception:
            raise ValueError(
                "QQ 分片上传未完成，请检查文件与上传权限，重新选择附件"
            ) from None
        finally:
            item["temp"].cleanup()
