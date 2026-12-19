"""Translate composer controls to QQ message fields and a human-readable local copy."""

from __future__ import annotations

import base64
import re
from urllib.parse import urlsplit

from . import rich, sender


def avatar_url(url) -> str:
    if (
        isinstance(url, str)
        and len(url) < 2048
        and re.fullmatch(
            r"https?://(?:[\w-]+\.)*(?:qlogo|qpic)\.cn/[^\s\\]*", url, re.I
        )
    ):
        return "https://" + url.split("://", 1)[1]
    return ""


def avatar(platform, peer="", mine=False) -> str:
    if platform is None:
        return ""
    if mine:
        try:
            return avatar_url(platform.client.robot.avatar)
        except Exception:
            return ""
    appid = sender.platform_brief(platform)["appid"]
    if re.fullmatch(r"\d+", appid) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", peer):
        return f"https://q.qlogo.cn/qqapp/{appid}/{peer}/0"
    return ""


def checked_card(card: dict) -> dict:
    if not isinstance(card, dict):
        raise ValueError("图文卡片格式错误")
    data = {
        k: str(card.get(k) or "").strip()
        for k in ("title", "description", "url", "pic_url")
    }
    if not data["title"] or len(data["title"]) > 128 or len(data["description"]) > 1024:
        raise ValueError("请填入卡片标题和简短描述")
    for field in ("url", "pic_url"):
        if field == "pic_url" and not data[field]:
            continue
        try:
            url = urlsplit(data[field])
            if not (
                url.scheme == "https"
                and url.hostname
                and not url.username
                and not url.password
                and len(data[field]) <= 2048
            ):
                raise ValueError
        except ValueError:
            raise ValueError("卡片链接和图片均需有效的 HTTPS 地址") from None
    return data


def prepare(body: dict, kind: str, members: dict) -> tuple[dict, list[dict], str]:
    encoded = body.get("media_b64") or body.get("image_b64")
    url = str(body.get("image_url") or "")
    content = str(body.get("content") or "")
    fmt = str(body.get("media_type") or "image")
    keyboard = str(body.get("keyboard_id") or "").strip()
    if keyboard and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", keyboard):
        raise ValueError("按钮模板 ID 格式错误")
    kwargs = {"markdown": bool(body.get("markdown", True)), "keyboard_id": keyboard}
    if body.get("card") is not None:
        if encoded or url or content.strip() or members:
            raise ValueError("请单独发送图文卡片，先清空附件、正文和 @")
        card = checked_card(body["card"])
        kwargs["card"] = card
        title = "[图文卡片] " + card["title"]
        return (
            kwargs,
            [
                {
                    "type": "text",
                    "text": "\n".join(
                        [title, card["description"], card["url"], card["pic_url"]]
                    ),
                }
            ],
            title,
        )
    if re.search(r"<\s*(?:qqbot-at-(?:user|everyone)\b|@!?[\w-]+\s*>)", content, re.I):
        raise ValueError("请通过 @ 选择成员，不能手动填写 QQ 提及标签")
    if members:
        if kind != "group" or encoded or url or body.get("upload_key"):
            raise ValueError("请把 @ 成员和附件分开发送")
        kwargs.update(markdown=True, has_mentions=True)
    positions = body.get("mention_positions", [0] * len(members))
    if (
        not isinstance(positions, list)
        or len(positions) != len(members)
        or any(type(i) is not int or i < 0 or i > len(content) for i in positions)
    ):
        raise ValueError("提及位置失效，请重新选择成员")
    items = []
    chunks = []
    offset = 0
    for pos, (peer, name) in sorted(
        zip(positions, members.items(), strict=True), key=lambda x: x[0]
    ):
        if pos > offset:
            items.append({"type": "text", "text": content[offset:pos]})
            chunks.append(content[offset:pos])
        chunks.append(f'<qqbot-at-user id="{peer}" /> ')
        items.append({"type": "at", "text": "@" + (name or peer) + " "})
        offset = pos
    if content[offset:]:
        items.append({"type": "text", "text": content[offset:]})
        chunks.append(content[offset:])
    kwargs["content"] = "".join(chunks)
    if kwargs["markdown"] and "![" in content:
        kwargs["verify_images"] = True
    summary = "".join(i["text"] for i in items)
    if encoded:
        if (
            fmt not in sender.FILE_TYPES
            or not isinstance(encoded, str)
            or len(encoded) > 7 * 1024 * 1024
        ):
            raise ValueError("请选择 5 MiB 以内的有效附件")
        try:
            data = base64.b64decode(encoded.split(",", 1)[-1], validate=True)
        except ValueError:
            raise ValueError("附件解析失败，请重新选择") from None
        if not data or len(data) > sender.CHUNK_THRESHOLD:
            raise ValueError("请选择非空且不超过 5 MiB 的附件")
        if fmt == "file":
            part = {
                "type": "file",
                "name": "附件",
                "blob": data,
                "mime": "application/octet-stream",
            }
        else:
            try:
                part = rich.media_bytes(data, fmt)
            except ValueError:
                raise ValueError(
                    "附件无法识别，请检查文件格式，或选择作为普通文件发送"
                ) from None
            allowed = {
                "video": ("video/mp4",),
                # 发送前统一转成 SILK，常见音频格式群聊 / 私聊均可选。
                "audio": (
                    "audio/silk",
                    "audio/wav",
                    "audio/mpeg",
                    "audio/ogg",
                    "audio/flac",
                    "audio/amr",
                    "audio/mp4",
                ),
                "image": ("image/png", "image/jpeg"),
            }
            if part["mime"] not in allowed[fmt]:
                raise ValueError("当前会话不支持此格式，请按普通文件发送或转换格式")
        filename = re.sub(
            r'[\\/:*?"<>|\x00-\x1f]', "_", str(body.get("file_name") or part["name"])
        )[:150]
        part["name"] = filename
        items.append(part)
        kwargs.update(image_data=data, media_type=fmt, file_name=filename)
        if not summary:
            summary = {
                "image": "[图片]",
                "video": "[视频]",
                "audio": "[语音]",
                "file": "[文件] " + filename,
            }[fmt]
    elif url:
        kwargs["image_url"] = url
        items.extend(rich.snapshot([{"type": "image", "url": url}]))
    return kwargs, items, summary
