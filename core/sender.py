"""QQ 官方群聊与私聊发送。仅使用当前选定的已连接平台。"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import re
from contextvars import ContextVar
from typing import Any
from urllib.parse import quote

from . import silk
from .parsers import receipt

console_task = ContextVar("groupchat_console_task", default=None)
SUPPORTED_PLATFORMS = {"qq_official", "qq_official_webhook"}

FILE_TYPES = {"image": 1, "video": 2, "audio": 3, "file": 4}
CHUNK_THRESHOLD = 5 * 1024 * 1024

ERROR_HINTS = {
    "11253": "缺少接口权限，请在 QQ 开放平台为当前机器人申请对应权限",
    "11254": "接口已停用，请在 QQ 开放平台查看机器人权限状态",
    "11264": "没有当前会话的操作权限，请联系管理员核对授权",
    "850018": "群或机器人被禁言，请联系群管理员",
    "850019": "文件格式不受支持，请检查附件类型",
    "850031": "附件超出 QQ 大小限制，请压缩文件",
    "850027": "上传超时，请稍后再试",
    "40034004": "富媒体转存失败，请检查图片或附件",
    "40034005": "被动回复已过期，请重新选择消息",
    "40034006": "QQ 拒绝了该消息内容，请修改后再发送",
    "40034011": "Markdown 内容无效，请检查语法",
    "40034025": "事件编号无效",
    "40034026": "事件已过期",
    "40034029": "消息按钮行列超出平台限制",
    "40034100": "主动消息频率或额度已达上限，请稍后再试",
    "40034101": "机器人不在该群",
    "40034105": "主动发送无权限，请核对该会话的主动消息开关",
    "40034124": "Markdown 参数错误",
    "40034127": "没有对应的 Markdown 模板权限",
    "40034128": "被动回复时间或次数已超限，请另选消息",
    "40054002": "机器人已被禁言",
    "40054003": "机器人不是群成员",
    "40054007": "消息过长，请缩短后再发",
    "40054010": "该消息不允许携带链接",
    "40054016": "机器人已下线，请检查平台连接",
    "40061001": "撤回参数无效",
    "40061002": "撤回消息 ID 无效",
    "40062003": "没有撤回权限，请核对群管理授权",
    "40064004": "已超出两分钟撤回时限",
    "40064009": "消息已被其他人撤回",
    "40064010": "该机器人已撤回此消息",
    "40184001": "对方未添加当前机器人为好友",
    "40103012": "请群主为机器人开启移除成员权限",
    "40103011": "请在机器人管理端开启移除成员权限",
    "22009": "发送频率超限，稍后再试",
    "40025": "群不存在或机器人已退群",
    "304003": "需要先在开放平台开通主动消息权限",
    "304023": "主动消息额度已用尽",
    "40034024": "消息标识无效或越权",
    "40034027": "该事件不支持回复消息",
    "40093013": "语音时长超出限制，请缩短后再试",
    "40054005": "消息被 QQ 去重，请先核对历史记录",
    "11293": "内容含敏感信息",
}


def qq_platforms(context: Any) -> list[Any]:
    try:
        insts = context.platform_manager.get_insts()
    except Exception:
        try:
            insts = context.platform_manager.platform_insts
        except Exception:
            return []
    out = []
    for p in insts:
        try:
            if p.meta().name in SUPPORTED_PLATFORMS:
                out.append(p)
        except Exception:
            continue
    return out


def platform_brief(p: Any) -> dict[str, str]:
    try:
        meta = p.meta()
        return {
            "id": str(meta.id),
            "name": str(meta.name),
            "appid": str(getattr(p, "appid", "") or ""),
        }
    except Exception:
        return {"id": "", "name": "", "appid": ""}


def pick_platform(context: Any, platform_id: str = "") -> Any:
    platforms = qq_platforms(context)
    if not platforms:
        return None
    if platform_id:
        for p in platforms:
            if platform_brief(p)["id"] == platform_id:
                return p
    return None


def _http_of(platform: Any) -> Any:
    """拿 botpy 的 http 客户端。伊蕾娜也是直接用它的 post。"""
    api = getattr(getattr(platform, "client", None), "api", None)
    return getattr(api, "_http", None)


def route(method: str, path: str):
    from botpy.http import Route

    class OfficialRoute(Route):
        DOMAIN = "api.bot.qq.com"

    return OfficialRoute(method, path)


async def recall(context: Any, scope: tuple[str, str, str], mid: str) -> dict:
    bot, kind, target = scope
    http = _http_of(pick_platform(context, bot))
    if http is None:
        return {"ok": False, "detail": "所选机器人不可用"}
    path = _endpoints(target, kind)[1] + "/" + quote(mid, safe="")
    try:
        result = await http.request(
            route("DELETE", path), retry_time=2, allow_redirects=False
        )
        if result in ("", b""):
            return {"ok": True}
        if isinstance(result, (str, bytes)):
            result = json.loads(result)
        if isinstance(result, dict):
            code = result.get("code") or result.get("err_code")
            if code in (None, 0, "0"):
                return {"ok": True}
            if str(code) in ("40064009", "40064010"):
                return {"ok": True, "detail": _hint(str(code))}
            return failure(result, "撤回")
    except Exception as exc:
        return failure({"message": str(exc), "error_type": type(exc).__name__}, "撤回")
    return {"ok": False, "detail": "QQ 未返回明确的撤回结果，请先在 QQ 中确认"}


async def _post(
    platform: Any, path: str, payload: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    """POST JSON 到 QQ 官方 API。返回 (ok, resp)。"""
    http = _http_of(platform)
    if http is None:
        return False, {"message": "机器人 HTTP 客户端未就绪"}
    try:
        token = console_task.set(asyncio.current_task())
        try:
            resp = await http.request(
                route("POST", path), json=payload, retry_time=2, allow_redirects=False
            )
        finally:
            console_task.reset(token)
        if isinstance(resp, (bytes, str)):
            resp = json.loads(resp)
        if isinstance(resp, dict):
            # 官方接口出错时返回 code/message
            if (resp.get("code") or resp.get("err_code")) not in (None, 0, "0"):
                return False, resp
            return True, resp
        return False, {"message": "响应不完整，请核对是否已送达"}
    except Exception as exc:
        status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        return False, {
            "message": str(exc),
            "status": status,
            "error_type": type(exc).__name__,
        }


def _endpoints(target: str, kind: str) -> tuple[str, str]:
    """返回 (上传端点, 发送端点)。

    对齐伊蕾娜 web/tools/_message/media.py:_media_endpoints：
    群聊走 /v2/groups/{openid}，私聊走 /v2/users/{openid}。
    """
    seg = "groups" if kind == "group" else "users"
    return f"/v2/{seg}/{target}/files", f"/v2/{seg}/{target}/messages"


def _hint(text: str) -> str:
    for code in sorted(ERROR_HINTS, key=len, reverse=True):
        if re.search(rf"(?<![0-9]){code}(?![0-9])", text):
            return ERROR_HINTS[code]
    return ""


def _msg_seq() -> int:
    return random.randint(10000, 999999)


def failure(resp: dict, operation="发送") -> dict:
    code = resp.get("code") or resp.get("err_code") or resp.get("status")
    text = f"{code or ''} {resp.get('error_type', '')} {resp.get('message', '')}"
    hint = _hint(text)
    if not hint and re.search(
        r"\b403\b|forbidden|permission|privilege|未授权|无权限|没有权限|权限不足",
        text,
        re.I,
    ):
        hint = f"缺少{operation}权限，请检查当前机器人在开放平台的授权和群内权限"
    if not hint and re.search(
        r"\b401\b|unauthorized|AuthenticationFailedError", text, re.I
    ):
        hint = "机器人连接授权失效，请在 AstrBot 检查当前平台连接"
    if not hint and re.search(r"\b429\b|SequenceNumberError|限频|频率", text):
        hint = "请求过于频繁，请稍后再试"
    if not hint and str(code).isdigit():
        hint = f"QQ 拒绝了{operation}请求，请核对参数或权限"
    if not hint:
        hint = f"{operation}未确认，请先核对 QQ 中的结果，避免重复发送"
    return {
        "ok": False,
        "detail": hint + (f"（QQ {code}）" if str(code).isdigit() else ""),
    }


async def send(
    context: Any,
    target: str,
    content: str = "",
    *,
    kind: str = "group",
    platform_id: str = "",
    markdown: bool = True,
    quote_ref_id: str = "",
    image_data: bytes | None = None,
    image_url: str = "",
    media_type: str = "image",
    file_name: str = "",
    card: dict | None = None,
    keyboard_id: str = "",
    typing_id: str = "",
    reply_id: str = "",
    inline_keyboard: dict | None = None,
    uploaded_info: str = "",
    has_mentions: bool = False,
    verify_images: bool = False,
) -> dict:
    platform = pick_platform(context, platform_id)
    if platform is None:
        return {"ok": False, "detail": "所选机器人不可用，请检查平台连接并刷新"}
    upload_ep, send_ep = _endpoints(target, kind)
    payload = {"msg_seq": _msg_seq()}
    if has_mentions and (
        kind != "group"
        or not markdown
        or image_data
        or image_url
        or uploaded_info
        or card
    ):
        return {
            "ok": False,
            "detail": "@ 成员需使用群聊 Markdown，请将附件或卡片分开发送",
        }
    if reply_id:
        payload["msg_id"] = reply_id
    if len(content) > 4000:
        return {"ok": False, "detail": "内容过长（上限约 4000 字）"}
    if typing_id and kind == "private":
        payload.update(
            msg_type=6,
            msg_id=typing_id,
            input_notify={"input_type": 1, "input_second": 10},
        )
    elif card:
        payload.update(msg_type=8, card={"type": "tuwen", "content": card})
    elif uploaded_info:
        payload.update(msg_type=7, media={"file_info": uploaded_info})
        if content:
            payload["content"] = content
    elif image_data or image_url:
        if media_type not in FILE_TYPES or len(image_data or b"") > CHUNK_THRESHOLD:
            return {"ok": False, "detail": "请选择 5 MiB 以内的图片、视频、语音或文件"}
        if media_type == "audio" and image_data and not silk.is_silk(image_data):
            # 参考伊蕾娜框架：MP3 / WAV / 其他音频统一转为 Tencent SILK 后再按语音上传。
            converted = await silk.convert_to_silk(image_data)
            if not isinstance(converted, bytes):
                return {
                    "ok": False,
                    "detail": "语音转换失败，请确认音频格式或稍后再试",
                }
            if len(converted) > CHUNK_THRESHOLD:
                return {
                    "ok": False,
                    "detail": "语音转换后超过 5 MiB，请缩短后再试",
                }
            image_data = converted
            if file_name:
                file_name = re.sub(r"\.[^.]+$", "", file_name) + ".silk"
        data = {"srv_send_msg": False, "file_type": FILE_TYPES[media_type]}
        if image_data:
            data["file_data"] = base64.b64encode(image_data).decode("ascii")
        else:
            data["url"] = image_url
        if file_name:
            data["file_name"] = file_name
        ok, response = await _post(platform, upload_ep, data)
        if not ok or not response.get("file_info"):
            return failure(response, "附件上传")
        payload.update(msg_type=7, media={"file_info": response["file_info"]})
        if content:
            payload["content"] = content
    elif not content.strip():
        return {"ok": False, "detail": "请先输入内容或选择附件"}
    elif markdown:
        payload.update(msg_type=2, markdown={"content": content})
    else:
        payload.update(msg_type=0, content=content)
    if verify_images and payload["msg_type"] == 2:
        payload["markdown"]["force_verify_image_resource"] = True
    if inline_keyboard:
        payload["keyboard"] = {"content": inline_keyboard}
    elif keyboard_id:
        payload["keyboard"] = {"id": keyboard_id}
    if quote_ref_id:
        payload["message_reference"] = {
            "message_id": quote_ref_id,
            "ignore_get_message_error": False,
        }
    ok, resp = await _post(platform, send_ep, payload)
    fallback = False
    if (
        not ok
        and payload["msg_type"] == 2
        and not keyboard_id
        and not inline_keyboard
        and not has_mentions
        and not verify_images
        and (
            "不允许发送原生 markdown" in str(resp)
            or str(resp.get("code")) == "30400"
            or str(resp.get("message")) == "30400"
        )
    ):
        payload.pop("markdown")
        payload.update(msg_type=0, content=content)
        fallback = True
        ok, resp = await _post(platform, send_ep, payload)
    if not ok:
        return failure(resp, "输入状态" if typing_id else "发送")
    if not typing_id and not receipt(resp)["msg_id"]:
        return {
            "ok": False,
            "detail": "QQ 未返回消息 ID，结果未知，请先核对 QQ 以免重复发送",
        }
    return {
        "ok": True,
        **receipt(resp),
        "quoted": bool(quote_ref_id),
        "msg_type": payload["msg_type"],
        "detail": "QQ 已受理（Markdown 不可用，已改用纯文本）"
        if fallback
        else "QQ 已受理",
    }
