"""QQ Markdown image library. QQ owns the inventory and the sliding expiry."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
from typing import Any

import aiohttp
from PIL import Image
from quart import Response, jsonify, request
from yarl import URL

from . import sender, store

_ROOT = "/v2/media-images"
_MAX = 10 * 1024 * 1024
_FORMATS = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "gif": "GIF", "webp": "WEBP"}
_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
_REF = re.compile(r"qqbot-media://image/v1/[A-Za-z0-9._~-]{1,4096}={0,2}")
# Match the entire authority, including the dotted boundaries. No credentials or port.
_COS = re.compile(
    r"https://[a-z0-9-]{1,63}\.cos\.[a-z0-9-]{1,63}\.myqcloud\.com/[^\s\\#\x00-\x1f\x7f]+"
)
_ERRORS = {
    "40035001": "请核对图片格式、扩展名和 MIME 类型",
    "40035002": "单张素材不能超过 10 MB",
    "40035003": "上传任务无效、已过期或校验失败，请重新上传",
    "40035006": "QQ 素材服务暂不可用，请稍后刷新",
    "40035007": "当前机器人已达 100 张上限，请先删除不用的素材",
    "40035008": "图片不存在或已删除，请刷新",
    "40035009": "引用已过期或已删除，请刷新",
    "40035010": "引用无效或不属于当前机器人",
}


class _MaterialError(Exception):
    """Only local, safe messages may reach the dashboard."""


def _reply(data: dict | None = None, error: str = "") -> Response:
    # The page bridge may remove the outer envelope before app.js sees it.
    if error:
        response = jsonify(success=False, error=error)
    else:
        response = jsonify(success=True, data={"success": True, **data})
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _cos_url(value: Any) -> str:
    return (
        value
        if isinstance(value, str) and len(value) <= 16384 and _COS.fullmatch(value)
        else ""
    )


def _image(row: dict) -> dict:
    ident = row.get("image_id")
    if not isinstance(ident, str) or not _ID.fullmatch(ident):
        raise _MaterialError("QQ 返回的图片 ID 无效，请刷新")
    ref = row.get("url")
    result = {
        "image_id": ident,
        "url": ref if isinstance(ref, str) and _REF.fullmatch(ref) else "",
        "preview_url": _cos_url(row.get("preview_url")),
        "file_name": str(row.get("file_name") or ident)[:255],
    }
    for key in ("created_at", "expires_at", "ttl"):
        if type(row.get(key)) is int:
            result[key] = row[key]
    return result


def _decode(body: dict) -> tuple[bytes, dict]:
    name, mime, encoded = (body.get(k) for k in ("file_name", "content_type", "base64"))
    if not isinstance(name, str) or not re.fullmatch(
        r"[^/\\\x00-\x1f\x7f]{1,250}\.[a-zA-Z]{3,4}", name
    ):
        raise _MaterialError("请提供带扩展名的图片文件名")
    fmt = _FORMATS.get(name.rsplit(".", 1)[1].lower())
    if not fmt or mime != f"image/{fmt.lower()}":
        raise _MaterialError(_ERRORS["40035001"])
    if (
        not isinstance(encoded, str)
        or not encoded
        or len(encoded) > 4 * ((_MAX + 2) // 3)
    ):
        raise _MaterialError("请选择非空且不超过 10 MB 的图片")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise _MaterialError("图片编码无效") from None
    if len(raw) > _MAX:
        raise _MaterialError(_ERRORS["40035002"])
    try:
        with Image.open(io.BytesIO(raw), formats=[fmt]) as image:
            image.verify()
        with Image.open(io.BytesIO(raw), formats=[fmt]) as image:
            image.load()
    except Exception:
        raise _MaterialError("无法读取图片，请确认文件完整且格式与扩展名一致") from None
    return raw, {
        "file_name": name,
        "content_type": mime,
        "file_size": len(raw),
        "md5": hashlib.md5(raw, usedforsecurity=False).hexdigest(),
        "sha1": hashlib.sha1(raw, usedforsecurity=False).hexdigest(),
    }


async def _qq(http: Any, method: str, suffix: str = "", **options: Any) -> dict:
    # Start at botpy's last attempt to avoid replaying writes on a connection reset.
    try:
        result = await asyncio.wait_for(
            http.request(
                sender.route(method, _ROOT + suffix),
                retry_time=2,
                allow_redirects=False,
                **options,
            ),
            timeout=15,
        )
    except Exception as exc:
        code = str(getattr(exc, "code", ""))
        if code in _ERRORS:
            raise _MaterialError(_ERRORS[code]) from None
        raise
    if isinstance(result, (bytes, str)):
        result = json.loads(result)
    for _ in range(2):
        if not isinstance(result, dict):
            break
        for key in ("code", "err_code"):
            code = str(result.get(key, 0))
            if code != "0":
                raise _MaterialError(
                    _ERRORS.get(
                        code,
                        sender.ERROR_HINTS.get(code, "QQ 素材请求失败，请刷新核对"),
                    )
                )
        if "data" not in result:
            return result
        result = result["data"]
    raise _MaterialError("QQ 未返回明确结果，请刷新素材库核对")


async def _page(http: Any, cursor: str) -> dict:
    if not isinstance(cursor, str) or len(cursor) > 2048:
        raise _MaterialError("翻页参数无效")
    opts = {"params": {"cursor": cursor}} if cursor else {}
    page = await _qq(http, "GET", **opts)
    rows = page.get("images")
    next_cursor = page.get("next_cursor", "")
    if not isinstance(rows, list) or not isinstance(next_cursor, str):
        raise _MaterialError("QQ 素材列表格式异常，请刷新")
    return {
        "images": [_image(row) for row in rows],
        "total": int(page.get("total", len(rows))),
        "next_cursor": next_cursor,
    }


async def _upload(http: Any, body: dict) -> dict:
    if set(body) - {"bot", "action", "file_name", "content_type", "base64"}:
        raise _MaterialError("请仅提交本地图片，上传地址由 QQ 临时分配")
    raw, info = await asyncio.to_thread(_decode, body)
    task = await _qq(http, "POST", "/prepare", json=info)
    url = _cos_url(task.get("presigned_url"))
    upload_id = task.get("upload_id")
    expires = task.get("expires_in")
    if (
        not url
        or not isinstance(upload_id, str)
        or not upload_id
        or type(expires) is not int
        or expires <= 0
    ):
        raise _MaterialError("QQ 临时上传地址无效或已过期，请重新申请")
    # Preserve the exact signed query. Never attach botpy headers or follow redirects.
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=min(90, expires)), trust_env=False
    ) as session:
        async with session.put(
            URL(url, encoded=True),
            data=raw,
            headers={"Content-Type": info["content_type"]},
            allow_redirects=False,
        ) as response:
            if not 200 <= response.status < 300:
                raise _MaterialError("图片直传失败，请重新上传")
            etag = response.headers.get("ETag", "").strip().strip('"').lower()
            if etag != info["md5"]:
                raise _MaterialError("图片直传校验失败，未完成上传")
    result = await _qq(
        http, "POST", "/complete", json={"upload_id": upload_id, "md5": etag}
    )
    image = _image({**result, "file_name": info["file_name"]})
    if not image["url"]:
        raise _MaterialError("QQ 未返回有效素材引用，请刷新核对")
    return image


async def _delete(http: Any, body: dict) -> dict:
    ident = body.get("image_id")
    if (
        body.get("confirm") is not True
        or not isinstance(ident, str)
        or not _ID.fullmatch(ident)
    ):
        raise _MaterialError("请选择素材并明确确认删除")
    page = await _page(http, body.get("cursor", ""))
    if not any(row["image_id"] == ident for row in page["images"]):
        raise _MaterialError("当前机器人的该页未找到此图片，请刷新后重新确认")
    await _qq(http, "DELETE", f"/{ident}/delete")
    return {"image_id": ident}


class MaterialsMixin:
    context: Any
    log: store.Journal  # No temporary URLs or image data belong in chat history.

    async def api_materials(self) -> Response:
        return await self._materials_request(request.args, listing=True)

    async def api_material(self) -> Response:
        body = await request.get_json(silent=True)
        if not isinstance(body, dict):
            return _reply(error="请提交 JSON 对象")
        return await self._materials_request(body, listing=False)

    async def _materials_request(self, params: Any, *, listing: bool) -> Response:
        bot = params.get("bot")
        if not isinstance(bot, str) or not bot.strip():
            return _reply(error="请选择机器人")
        http = sender._http_of(sender.pick_platform(self.context, bot))
        if http is None:
            return _reply(error="所选机器人不可用")
        try:
            if listing:
                result = await _page(http, params.get("cursor", ""))
            elif params.get("action") == "upload":
                result = await _upload(http, params)
            elif params.get("action") == "delete":
                result = await _delete(http, params)
            else:
                return _reply(error="未知素材操作")
            return _reply({"bot": bot, **result})
        except _MaterialError as exc:
            return _reply(error=str(exc))
        except Exception:
            # Network exceptions may contain signed URLs. Do not log or echo them.
            return _reply(error="素材请求未确认，请刷新列表核对后再操作")
