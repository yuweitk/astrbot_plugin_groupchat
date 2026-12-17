"""Validate only the supported subset of QQ KeyboardContent, without I/O."""

import re as _re
import unicodedata as _unicode

# Local limits shared with the editor. No address resolution or URL fetching.
_HOST = _re.compile(
    r"https://(?P<host>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z]{2,63})(?::443)?(?:[/?#].*)?",
    _re.ASCII | _re.I,
)
_BAD_URL = _re.compile(
    r"""[\s\\<>"`]|%(?![0-9a-f]{2})|%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)""", _re.I
)


def _fields(obj, required, optional=()):
    if type(obj) is not dict or not set(required) <= obj.keys() <= set(required).union(
        optional
    ):
        raise ValueError("按钮字段缺失或包含不支持的字段")


def _text(value, limit):
    if (
        type(value) is not str
        or not 1 <= len(value) <= limit
        or not value.strip()
        or value != value.strip()
        or any(_unicode.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value)
    ):
        raise ValueError(f"请填写 1–{limit} 字的单行文本，不含首尾空格或控制字符")
    return value


def _action(action):
    _fields(action, ("type", "data"), ("permission", "enter"))
    kind = action["type"]
    if type(kind) is not int or kind not in (0, 2):
        raise ValueError("仅支持 HTTPS 链接和指令插入")
    if "permission" in action:
        permission = action["permission"]
        _fields(permission, ("type",))
        if type(permission["type"]) is not int or permission["type"] != 2:
            raise ValueError("仅支持所有人可用的按钮")
    if "enter" in action and (kind != 2 or action["enter"] is not False):
        raise ValueError("指令只能插入输入框")
    data = _text(action["data"], 2048 if kind == 0 else 256)
    result = {"type": kind, "permission": {"type": 2}, "data": data}
    if kind == 0:
        match = _HOST.fullmatch(data)
        if (
            not match
            or _BAD_URL.search(data)
            or len(match["host"]) > 253
            or match["host"]
            .lower()
            .endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
        ):
            raise ValueError("请使用 HTTPS 域名链接，不含账号、IP 或非标准端口")
    else:
        if "<" in data or ">" in data:
            raise ValueError("指令不能包含标签")
        result["enter"] = False
    return result


def check_keyboard(data: dict) -> dict:
    """Accept keyboard_content itself. Return a fresh, allowlisted QQ content object."""
    _fields(data, ("rows",))
    if type(data["rows"]) is not list or not 1 <= len(data["rows"]) <= 5:
        raise ValueError("请设置 1–5 行按钮")
    rows = []
    seen = set()
    for i, row in enumerate(data["rows"], 1):
        _fields(row, ("buttons",))
        if type(row["buttons"]) is not list or not 1 <= len(row["buttons"]) <= 5:
            raise ValueError("每行请设置 1–5 个按钮")
        buttons = []
        for j, button in enumerate(row["buttons"], 1):
            _fields(button, ("render_data", "action"), ("id",))
            key = button.get("id", f"btn_{i}_{j}")
            if (
                type(key) is not str
                or not _re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key)
                or key in seen
            ):
                raise ValueError("按钮 ID 格式错误或重复")
            seen.add(key)
            render = button["render_data"]
            _fields(render, ("label",), ("style", "visited_label"))
            style = render.get("style", 0)
            if type(style) is not int or style not in (0, 1, 3, 4):
                raise ValueError("不支持的按钮样式")
            display = {"label": _text(render["label"], 10), "style": style}
            if "visited_label" in render:
                display["visited_label"] = _text(render["visited_label"], 10)
            buttons.append(
                {"id": key, "render_data": display, "action": _action(button["action"])}
            )
        rows.append({"buttons": buttons})
    return {"rows": rows}
