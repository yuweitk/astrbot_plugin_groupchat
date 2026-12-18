"""Scoped QQ directory and explicitly confirmed WebUI moderation."""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from quart import Response, g, jsonify, request

from . import sender, store
from .parsers import private_name

_OPENID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PAGE = 50
_MEMBER_HINT = "群成员列表和详情需 QQ 内邀白名单。请联系 QQ 开放平台运营为当前机器人申请对应权限，也可查看「最近发言」。"
_JOIN_HINT = "拉取入群申请需要机器人担任本群管理员。请群主设置管理员，并核对 QQ 开放平台的入群申请读取权限。"
_CONTACT_HINT = "查询联系人资料需要好友关系。请确认对方已添加当前机器人为好友，并核对用户基本信息读取权限。"
_LOCAL_HINT = "仅统计当前机器人在本群收到且仍有记录的消息，可能包含已退群成员。"


def _result(status: str, message: str, items=None, cursor="") -> dict:
    return {
        "status": status,
        "message": message,
        "items": items or [],
        "next_cursor": cursor,
    }


def _valid_member(value: str) -> bool:
    return (
        isinstance(value, str)
        and bool(_OPENID.fullmatch(value))
        and value.lower() not in {"all", "everyone", "0"}
    )


def _local(
    log: store.Journal, scope: store.Scope, tab: str, cursor: str
) -> dict | None:
    """None means the exact conversation has never been recorded or has expired."""
    with log.connection() as db:
        if not db.execute(
            f"SELECT 1 FROM messages WHERE {store.MATCH} LIMIT 1", scope
        ).fetchone():
            return None
        if tab == "contact":
            row = db.execute(
                f"""SELECT count(*) AS count, max(ts) AS last_ts FROM messages
                WHERE {store.MATCH} AND self=0""",
                scope,
            ).fetchone()
            names = db.execute(
                f"""SELECT title, name FROM messages WHERE {store.MATCH}
                AND self=0 AND (title<>'' OR name<>'') ORDER BY seq DESC""",
                scope,
            )
            name = next(
                (nick for r in names if (nick := private_name(scope[2], *r))), ""
            )
            return dict(row, user_openid=scope[2], username=name)
        if tab != "recent":
            return {}
        rows = db.execute(
            f"""WITH speakers AS (
            SELECT sender, count(*) AS count, max(seq) AS latest,
                max(CASE WHEN trim(name)<>'' AND name<>sender THEN seq END) AS named,
                max(CASE WHEN role<>'' THEN seq END) AS roled
            FROM messages WHERE {store.MATCH} AND self=0 AND trim(sender)<>''
            GROUP BY sender HAVING (?=0 OR max(seq)<?) ORDER BY latest DESC LIMIT ?)
            SELECT s.sender AS member_openid, coalesce(n.name,'') AS username,
                   coalesce(r.role,'') AS member_role,
                   s.count, m.ts AS last_ts, s.latest
            FROM speakers s JOIN messages m ON m.seq=s.latest
            LEFT JOIN messages n ON n.seq=s.named
            LEFT JOIN messages r ON r.seq=s.roled ORDER BY s.latest DESC""",
            (*scope, int(cursor or 0), int(cursor or 0), _PAGE + 1),
        ).fetchall()
        more = str(rows[_PAGE - 1]["latest"]) if len(rows) > _PAGE else ""
        items = [dict(row) for row in rows[:_PAGE]]
        for item in items:
            del item["latest"]
        return _result("ok" if items else "empty", _LOCAL_HINT, items, more)


def _failure(tab: str, code: object = "", exc: Exception | None = None) -> dict:
    # botpy can discard the numeric code, retaining just an exception class and message.
    kind = type(exc).__name__
    text = str(exc) if exc else ""
    code = str(code or getattr(exc, "code", "") or getattr(exc, "status", ""))
    hint = {
        "contact": _CONTACT_HINT,
        "requests": _JOIN_HINT,
        "members": _MEMBER_HINT,
        "member": _MEMBER_HINT,
        "blacklist": "群黑名单查询需 QQ 内邀白名单。",
        "mutes": "查询禁言规则需要本群管理员身份。",
        "moderate": "请核对本群管理员身份及该操作的接口权限。",
    }.get(tab, "请核对 QQ 开放平台对应接口白名单。")
    if code == "11253" or re.search(
        r"11253|ErrorCheckAppPrivilegeNotPass|应用无接口访问权限", text
    ):
        return _result(
            "unauthorized",
            "11253 · 当前机器人没有此接口的访问权限，请联系 QQ 开放平台运营申请接口白名单。仍可查看本地历史。",
        )
    if kind == "AuthenticationFailedError" or code in {
        "401",
        "11241",
        "11243",
        "11251",
        "11261",
        "11275",
    }:
        return _result(
            "unauthorized",
            "机器人身份认证失败。请管理员检查当前 QQ 适配器的应用配置并重新连接。",
        )
    if kind == "SequenceNumberError" or code == "429":
        return _result("failed", "QQ 请求过于频繁，请稍后重试。")
    if code == "11282" or "ErrorCheckAdminNotPass" in text:
        return _result(
            "unauthorized",
            "当前机器人缺少本群管理员授权，请群主将它设为管理员并检查群权限。",
        )
    if code in {"404", "405", "11254"} or kind in {
        "MethodNotAllowedError",
        "NotFoundError",
    }:
        return _result(
            "unavailable", "当前 QQ 接口已停用或不可用，请在开放平台核对接口开放状态。"
        )
    if (
        kind == "ForbiddenError"
        or code in {"403", "11264", "40184001"}
        or re.search(
            r"11264|11282|40184001|无好友关系|权限|未授权|管理员|白名单|forbidden|permission|not authorized|access denied",
            text,
            re.I,
        )
    ):
        return _result("unauthorized", hint)
    if isinstance(exc, TimeoutError):
        return _result("failed", "QQ 请求超时，请稍后重试。")
    if code == "40011028":
        return _result(
            "failed", "QQ 未找到该资源，请检查会话、成员是否仍在群内及接口是否可用。"
        )
    return _result("failed", "QQ 请求失败或响应格式异常，请检查连接后重试。" + hint)


def _fields(data: dict, *keys: str) -> dict:
    return {key: data[key][:2048] for key in keys if isinstance(data.get(key), str)}


def _entry(value: dict, tab: str) -> dict:
    if not isinstance(value, dict) or not _valid_member(value.get("member_openid")):
        raise ValueError("invalid member")
    item = _fields(value, "member_openid", "username")
    if isinstance(value.get("bot"), bool):
        item["bot"] = value["bot"]
    if tab == "blacklist":
        item.update(_fields(value, "banned_at"))
        return item
    if tab == "mutes":
        item.update(_fields(value, "mute_expire_at"))
        return item
    if tab != "requests":
        item.update(_fields(value, "member_role", "joined_at"))
        return item
    item.update(_fields(value, "apply_at", "apply_source", "invited_by", "risk_tips"))
    # Keep the opaque ID intact until the server binds it to a scoped action.
    rid = value.get("join_request_id")
    if isinstance(rid, str) and rid.strip() and rid.isprintable() and len(rid) <= 4096:
        item["join_request_id"] = rid
    verify = value.get("verify_info")
    if isinstance(verify, dict):
        item.update(_fields(verify, "verify_message"))
        qa = verify.get("review_qa_list")
        if isinstance(qa, list):
            item["questions"] = [
                _fields(pair, "question", "answer")
                for pair in qa
                if isinstance(pair, dict)
            ]
    return item


def _strings(value: Any) -> list[str]:
    return [s for s in value if isinstance(s, str)] if isinstance(value, list) else []


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _bot_state(data: dict) -> dict:
    item = _fields(
        data, "member_openid", "joined_at", "member_role", "recv_msg_setting"
    )
    item["allow_proactive_msg"] = _flag(data.get("allow_proactive_msg"))
    permissions = dict.fromkeys(
        ("remove_member", "recall_others_message", "at_all_members")
    )
    rows = data.get("admin_permissions")
    if isinstance(rows, list):
        for key in permissions:
            matches = [
                r for r in rows if isinstance(r, dict) and r.get("permission") == key
            ]
            if len(matches) == 1:
                permissions[key] = _flag(matches[0].get("group_authorized"))
    item["admin_permissions"] = permissions
    return item


def _announcements(rows: list, cursor: str) -> list[dict]:
    items = []
    instruction = None
    for row in rows:
        if not isinstance(row, dict) or row.get("type") not in (
            "instruction",
            "announcement",
        ):
            raise ValueError("invalid announcement")
        item = _fields(
            row, "type", "publish_time", "publisher_openid", "publisher_name"
        )
        item["content"] = (
            row.get("content") if isinstance(row.get("content"), str) else ""
        )
        item["images"] = [
            url for url in _strings(row.get("images")) if url.startswith("https://")
        ]
        if item["type"] == "instruction":
            if not cursor and instruction is None:
                instruction = item
        else:
            item.update(
                pinned=_flag(row.get("pinned")),
                read_count=_count(row.get("read_count")),
            )
            items.append(item)
    if instruction:
        items.insert(0, instruction)
    return items


def _mute_rule(raw: dict) -> dict:
    rule = _fields(raw, "mode")
    for key in ("schedule_rules", "recurring_rules"):
        entries = rule[key] = []
        for row in raw.get(key, []):
            if key == "schedule_rules":
                item = _fields(row, "start_at", "end_at")
            else:
                item = _fields(row, "start_time", "end_time")
                item["weekdays"] = [
                    n for n in row.get("weekdays", []) if type(n) is int and 1 <= n <= 7
                ]
            item["enabled"] = _flag(row.get("enabled"))
            entries.append(item)
    return rule


def _parse(data: dict, tab: str, member: str, cursor: str, local: dict) -> dict:
    if tab == "contact":
        if not any(
            k in data
            for k in ("username", "avatar", "allow_proactive_msg", "union_openid")
        ):
            return _failure(tab)
        local["username"] = private_name(local["user_openid"], data, local["username"])
        if isinstance(data.get("allow_proactive_msg"), bool):
            local["allow_proactive_msg"] = data["allow_proactive_msg"]
        return _result("ok", "QQ 联系人资料，消息统计来自当前私聊记录。", [local])
    if tab == "member":
        if data.get("member_openid") != member:
            return _failure(tab)
        return _result("ok", "QQ 群成员资料", [_entry(data, tab)])
    if tab == "info":
        item = _fields(
            data,
            "group_openid",
            "group_name",
            "group_finger_memo",
            "group_class_text",
            "owner_openid",
        )
        item["group_tags"] = _strings(data.get("group_tags"))
        item["group_member_num"] = _count(data.get("group_member_num"))
        return _result("ok", "QQ 群基本信息", [item])
    if tab == "bot_state":
        return _result("ok", "机器人群内状态", [_bot_state(data)])
    if tab == "mutes":
        if not isinstance(data.get("global_rule"), dict) or not isinstance(
            data.get("members"), list
        ):
            return _failure(tab)
        items = [_entry(row, tab) for row in data["members"]]
        return dict(
            _result(
                "ok",
                "全员禁言规则与成员禁言分开设置。查询成功不代表拥有写入权限。",
                items,
            ),
            global_rule=_mute_rule(data["global_rule"]),
        )
    key, hint = {
        "requests": ("list", "含主动申请及受邀入群的申请人。仅群管理员可读取。"),
        "members": ("members", "QQ 群成员列表 · 需内邀白名单"),
        "announces": ("announces", "群公告与入群须知 · 仅查询"),
        "blacklist": ("users", "群黑名单 · 仅查询，需内邀白名单"),
    }[tab]
    raw = data.get(key)
    more = data.get("next_cursor", "")
    if (
        not isinstance(raw, list)
        or not isinstance(more, str)
        or len(more) > 1024
        or (more and not more.isprintable())
        or (more and more == cursor)
    ):
        return _failure(tab)
    items = (
        _announcements(raw, cursor)
        if tab == "announces"
        else [_entry(row, tab) for row in raw]
    )
    return _result("ok" if items or more else "empty", hint, items, more)


async def _fetch(
    platform: Any,
    chat: str,
    tab: str,
    member: str = "",
    cursor: str = "",
    local: dict | None = None,
    *,
    limit: int = 10,
    payload: dict | None = None,
) -> dict:
    try:
        from botpy.http import Route
    except ImportError:
        return _result(
            "unavailable", "缺少 QQ 官方适配器依赖 botpy，请检查 AstrBot 安装。"
        )
    http = sender._http_of(platform)
    if http is None:
        return _result("failed", "当前机器人的 QQ 客户端未就绪，请检查适配器连接。")

    # As in AstrBot's C2C adapter, override the legacy SDK domain locally only.
    class DirectoryRoute(Route):
        DOMAIN = "api.bot.qq.com"

    paths = {
        "contact": f"/v2/users/{chat}/info",
        "members": f"/v2/groups/{chat}/members",
        "member": f"/v2/groups/{chat}/members/{member}",
        "requests": f"/v2/groups/{chat}/join_request_list",
        "info": f"/v2/groups/{chat}/info",
        "bot_state": f"/v2/groups/{chat}/bot_state",
        "announces": f"/v2/groups/{chat}/announces",
        "blacklist": f"/v2/groups/{chat}/member_blacklist",
        "mutes": f"/v2/groups/{chat}/restrict_chat_setting",
        "approval": f"/v2/groups/{chat}/approval_join_request/{member}",
    }
    writing = payload is not None
    route = DirectoryRoute("POST" if writing else "GET", paths[tab])
    params = {"cursor": cursor} if cursor else {}
    if tab == "announces":
        params = {"cursor": cursor, "limit": limit}
    options = {"params": params} if params else {}
    if tab == "bot_state":
        options["retry_time"] = 2  # Count every attempt against the 30 QPM budget.
    if writing:
        # botpy retries connection resets until retry_time exceeds 2, then returns
        # None. Start on the last attempt. None can also mean a swallowed timeout.
        options = {"json": payload, "retry_time": 2, "allow_redirects": False}
        tab = "moderate"
    unknown = _result("failed", "操作结果未知，请刷新列表核实，勿重复提交。")
    try:
        data = await asyncio.wait_for(http.request(route, **options), timeout=5)
        if writing and data in (b"", ""):
            data = {}
        if isinstance(data, (bytes, str)):
            data = json.loads(data)
        for _ in range(2):
            if not isinstance(data, dict):
                return unknown if writing else _failure(tab)
            for key in ("err_code", "code"):
                if data.get(key) not in (0, "0", None):
                    return _failure(tab, data[key])
            if "group_openid" in data and data["group_openid"] != chat:
                return unknown if writing else _failure(tab)
            if "data" not in data:
                break
            nested = data["data"]
            if not isinstance(nested, dict) or "data" in nested:
                return unknown if writing else _failure(tab)
            data = nested
        if writing:
            if (
                not isinstance(data, dict)
                or set(data) - {"code", "err_code", "message"}
                or (
                    data
                    and not any(data.get(k) in (0, "0") for k in ("code", "err_code"))
                )
            ):
                return unknown
            return _result("ok", "QQ 已受理，请核实刷新后的列表。")
        if not data:
            return _failure(tab)
        return _parse(data, tab, member, cursor, local or {})
    except Exception as exc:
        failure = _failure(tab, exc=exc)
        return unknown if writing and failure["status"] == "failed" else failure


@dataclass(frozen=True)
class _Target:
    scope: store.Scope
    account: tuple
    actor: str
    member: str
    tab: str
    cursor: str
    request_id: str
    expires: float


def _account(platform: Any) -> tuple:
    return (
        id(platform),
        sender.platform_brief(platform)["appid"],
        id(sender._http_of(platform)),
    )


def _ordinary(item: dict) -> bool:
    return item.get("member_role") == "member" and item.get("bot") is False


class DirectoryMixin:
    log: store.Journal
    context: Any

    def _remember_members(self, scope: store.Scope, items: list[dict]) -> dict:
        # Only successful member list/detail calls can populate this per-plugin cache.
        if not hasattr(self, "_directory_verified"):
            self._directory_verified = OrderedDict()
        cache = self._directory_verified
        roles = {}
        for row in items:
            key = (*scope, row["member_openid"])
            cache[key] = (time.monotonic() + 300, row.get("username") or key[-1])
            cache.move_to_end(key)
            if len(cache) > 2048:
                cache.popitem(last=False)
            if row.get("member_role") in ("owner", "admin", "member"):
                roles[row["member_openid"]] = row["member_role"]
        return roles

    async def directory_mention_names(
        self, scope: store.Scope, peers: list[str]
    ) -> dict[str, str]:
        """Send-side check. Require all requested IDs to be present in the result."""
        if (
            scope[1] != "group"
            or not all(scope)
            or not peers
            or len(peers) > 50
            or not all(_valid_member(peer) for peer in peers)
        ):
            return {}
        names = await asyncio.to_thread(self.log.mention_names, scope, peers)
        if (
            len(names) != len(peers)
            and await asyncio.to_thread(_local, self.log, scope, "check", "")
            is not None
        ):
            cache = getattr(self, "_directory_verified", {})
            for peer in peers:
                expires, name = cache.get((*scope, peer), (0, ""))
                if expires > time.monotonic():
                    names.setdefault(peer, name)
        return {peer: names[peer] for peer in peers if peer in names}

    async def directory_member_allowed(self, scope: store.Scope, member: str) -> bool:
        return bool(await self.directory_mention_names(scope, [member]))

    async def _profile(
        self, platform: Any, scope: store.Scope, tab: str, *, fresh: bool = False
    ) -> dict:
        # Single flight per account/group/endpoint. Always recheck before writes.
        if not hasattr(self, "_directory_cache"):
            self._directory_cache = OrderedDict()
            self._directory_locks = WeakValueDictionary()
            self._state_calls = {}
        account = _account(platform)
        key = (scope, account, tab)
        lock = self._directory_locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            expires, data = self._directory_cache.get(key, (0, None))
            if not fresh and expires > now:
                return dict(data, cached=True)
            self._directory_cache.pop(key, None)
            if tab == "bot_state":
                calls = self._state_calls.setdefault(account[1] or scope[0], deque())
                while calls and calls[0] <= now - 60:
                    calls.popleft()
                if len(calls) >= 30:
                    return _result(
                        "failed", "机器人群内状态查询已达每分钟 30 次，请稍后刷新。"
                    )
                calls.append(now)
            result = await _fetch(platform, scope[2], tab)
            self._directory_cache[key] = (
                time.monotonic() + (15 if result["status"] == "ok" else 3),
                result,
            )
            if len(self._directory_cache) > 512:
                self._directory_cache.popitem(last=False)
            return result

    def _web_admin(self) -> str:
        # The dashboard passes its authenticated principal through the Quart bridge.
        actor = getattr(g, "username", None)
        if (
            not isinstance(actor, str)
            or not actor.strip()
            or actor.startswith("api_key:")
        ):
            return ""
        get_config = getattr(self.context, "get_config", None)
        if not callable(get_config):
            return ""
        config = get_config().get("dashboard")
        return (
            actor
            if isinstance(config, dict) and config.get("username") == actor
            else ""
        )

    def _bind_targets(
        self,
        platform: Any,
        scope: store.Scope,
        tab: str,
        cursor: str,
        items: list[dict],
    ) -> None:
        actor = self._web_admin()
        if not hasattr(self, "_directory_targets"):
            self._directory_targets = OrderedDict()
        targets = self._directory_targets
        now = time.monotonic()
        while targets and next(iter(targets.values())).expires <= now:
            targets.popitem(last=False)
        for row in items:
            rid = row.pop("join_request_id", "")
            if rid:
                row["request_ref"] = "…" + rid[-10:]
            if not actor or (tab == "requests" and not rid):
                continue
            if tab == "members" and not _ordinary(row):
                continue
            token = secrets.token_urlsafe(24)
            targets[token] = _Target(
                scope,
                _account(platform),
                actor,
                row["member_openid"],
                tab,
                cursor,
                rid,
                now + 180,
            )
            row["moderation_token"] = token
            if len(targets) > 1024:
                targets.popitem(last=False)

    async def api_moderate(self) -> Response:
        """POST only. Accept exactly one short-lived selection from the WebUI."""
        actor = self._web_admin()
        if request.method != "POST" or not actor or not request.is_json:
            return jsonify(success=False, error="仅限 WebUI 管理员手动操作。")
        body = await request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("confirmed") is not True:
            return jsonify(success=False, error="需要二次确认。")
        action = body.get("action")
        token = body.get("moderation_token")
        if not isinstance(token, str) or action not in (
            "approve",
            "decline",
            "mute",
            "unmute",
        ):
            return jsonify(success=False, error="无效的操作或目标。")
        fields = {
            "bot",
            "kind",
            "chat",
            "member",
            "action",
            "confirmed",
            "moderation_token",
        }
        if action == "decline":
            fields.add("reject_reason")
        if action == "mute":
            fields.add("seconds")
        reason = body.get("reject_reason", "")
        seconds = body.get("seconds", 0)
        if (
            set(body) - fields
            or not isinstance(reason, str)
            or len(reason) > 200
            or (
                action == "mute"
                and (type(seconds) is not int or not 1 <= seconds <= 30 * 86400)
            )
        ):
            return jsonify(
                success=False,
                error="参数无效。禁言时长须为 1 秒至 30 天，拒绝理由最多 200 字。",
            )
        scope = (body.get("bot"), body.get("kind"), body.get("chat"))
        expected = (
            "requests"
            if action in ("approve", "decline")
            else "members"
            if action == "mute"
            else "mutes"
        )
        targets = getattr(self, "_directory_targets", {})
        target = targets.get(token)
        if (
            not target
            or target.actor != actor
            or target.tab != expected
            or target.scope != scope
            or target.member != body.get("member")
            or target.expires <= time.monotonic()
        ):
            return jsonify(
                success=False, error="目标不匹配或已过期，请刷新后重新选择。"
            )
        # Consume before yielding so two simultaneous clicks cannot reuse a selection.
        del targets[token]
        bot, _, chat = scope
        platform = sender.pick_platform(self.context, bot)
        if (
            platform is None
            or _account(platform) != target.account
            or await asyncio.to_thread(_local, self.log, scope, "check", "") is None
        ):
            return jsonify(success=False, error="当前机器人或群聊已失效。")
        state = await self._profile(platform, scope, "bot_state", fresh=True)
        if state["status"] != "ok":
            return jsonify(success=False, error=state["message"])
        identity = state["items"][0]
        member = target.member
        if (
            identity.get("member_role") not in ("admin", "owner")
            or not _valid_member(identity.get("member_openid"))
            or identity["member_openid"] == member
        ):
            return jsonify(
                success=False, error="未核实当前机器人管理员身份，或目标是机器人自身。"
            )
        if expected == "requests":
            page = await _fetch(platform, chat, "requests", cursor=target.cursor)
            if page["status"] not in ("ok", "empty"):
                return jsonify(success=False, error=page["message"])
            if not any(
                row["member_openid"] == member
                and row.get("join_request_id") == target.request_id
                for row in page["items"]
            ):
                return jsonify(success=False, error="申请已变化或过期，请刷新列表。")
            endpoint = "approval"
            payload = {"op": action, "join_request_id": target.request_id}
            if reason.strip():
                payload["reject_reason"] = reason.strip()
        else:
            profile = await _fetch(platform, chat, "member", member)
            if profile["status"] != "ok":
                return jsonify(success=False, error=profile["message"])
            if not _ordinary(profile["items"][0]):
                return jsonify(success=False, error="只能操作已核实的普通群成员。")
            endpoint = "mutes"
            entry = {
                "op": "add" if action == "mute" else "del",
                "member_openid": member,
            }
            if action == "mute":
                expiry = datetime.now(UTC) + timedelta(seconds=seconds)
                entry["mute_expire_at"] = expiry.isoformat(timespec="seconds")
            payload = {"members": [entry]}
        if (
            target.expires <= time.monotonic()
            or sender.pick_platform(self.context, bot) is not platform
            or _account(platform) != target.account
            or self._web_admin() != actor
        ):
            return jsonify(success=False, error="操作已失效，请重新确认。")
        result = await _fetch(platform, chat, endpoint, member, payload=payload)
        if result["status"] != "ok":
            return jsonify(success=False, error=result["message"])
        return jsonify(success=True, message=result["message"])

    async def api_directory(self) -> Response:
        args = request.args
        bot, kind, chat = (args.get(k, "") for k in ("bot", "kind", "chat"))
        scope = (bot, kind, chat)
        cursor, member = args.get("cursor", ""), args.get("member", "")
        tab = args.get("tab") or (
            "contact" if kind == "private" else "member" if member else "recent"
        )
        tabs = (
            {"contact"}
            if kind == "private"
            else {
                "members",
                "member",
                "recent",
                "requests",
                "invites",
                "check",
                "info",
                "bot_state",
                "announces",
                "mutes",
                "blacklist",
            }
        )
        limit = args.get("limit", "10")
        if (
            (
                "limit" in args
                and (
                    tab != "announces"
                    or not re.fullmatch(r"[1-9]|[1-4][0-9]|50", limit)
                )
            )
            or request.method != "GET"
            or not bot.strip()
            or kind not in ("group", "private")
            or not _OPENID.fullmatch(chat)
            or tab not in tabs
            or (tab in {"member", "check"} and not _valid_member(member))
            or (member and tab not in {"member", "check"})
            or len(cursor) > 1024
            or (
                cursor
                and (
                    not cursor.isprintable()
                    or tab
                    not in {"members", "requests", "recent", "announces", "blacklist"}
                )
            )
            or (
                tab == "recent"
                and cursor
                and not re.fullmatch("[1-9][0-9]{0,17}", cursor)
            )
        ):
            return jsonify(success=False, error="会话、成员或分页参数无效")
        local = await asyncio.to_thread(_local, self.log, scope, tab, cursor)
        if local is None:
            return jsonify(success=False, error="当前机器人没有该会话记录，请刷新。")
        if tab == "recent":
            result = local
        elif tab == "invites":
            result = _result(
                "unavailable",
                "QQ 官方未提供机器人待入群邀请列表。GROUP_ADD_ROBOT 仅通知机器人已经加入群聊。成员受邀入群的申请请查看「入群申请」。",
            )
        elif tab == "check":
            allowed = await self.directory_member_allowed(scope, member)
            result = dict(
                _result(
                    "ok" if allowed else "unverified",
                    ""
                    if allowed
                    else "未核实为本群成员，请刷新群成员列表或重新查看资料。",
                ),
                allowed=allowed,
            )
        else:
            platform = sender.pick_platform(self.context, bot)
            if platform is None:
                result = _result(
                    "failed",
                    "当前机器人未连接，请在 AstrBot 中检查此账号的 QQ 官方适配器。",
                )
            elif tab in ("info", "bot_state"):
                result = await self._profile(platform, scope, tab)
            else:
                result = await _fetch(
                    platform, chat, tab, member, cursor, local, limit=int(limit)
                )
            if result["status"] == "ok" and tab in ("requests", "members", "mutes"):
                self._bind_targets(platform, scope, tab, cursor, result["items"])
            if result["status"] == "ok" and tab in ("members", "member"):
                roles = self._remember_members(scope, result["items"])
                if roles:
                    await asyncio.to_thread(self.log.set_roles, scope, roles)
            if tab == "contact" and result["status"] != "ok":
                result["items"] = [local]
                result["message"] += " 以下仅显示当前私聊的本地记录。"
        if hasattr(self, "note_directory"):
            await self.note_directory(scope, tab, result)
        response = jsonify(success=True, data=result)
        response.headers["Cache-Control"] = "no-store"
        return response
