"""Offline snapshots without importing or initializing AstrBot's runtime."""

import base64
import io
import os
import stat
import wave
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest
from astrbot_plugin_groupchat.core import rich
from astrbot_plugin_groupchat.core.rich import media_bytes, snapshot
from PIL import Image

URL = "https://multimedia.nt.qq.com.cn/download?appid=1407&x=a%2Bb"


class ComponentType(str, Enum):
    Plain = "Plain"


class File:
    name = r"C:\private\paper.pdf"
    file_ = URL

    @property
    def file(self):
        pytest.fail("AstrBot File.file can download synchronously")


class Raw:
    __slots__ = ("raw_data", "attachments")


class Opaque:
    def __str__(self):
        pytest.fail("must not stringify raw objects")

    __repr__ = __str__


def image(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (3, 2)).save(buf, format=fmt)
    return buf.getvalue()


def audio():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 1, 8000, 1, "NONE", "not compressed"))
        f.writeframes(b"\x80" * 128)
    return buf.getvalue()


def test_order_raw_text_and_real_repeats():
    text = "   你好\r\n  \t<hello>& "
    parts = [
        Obj(type="reply", message_str=" 引用 "),
        Obj(type="At", qq="qq_official"),
        Obj(type=ComponentType.Plain, text=text),
        {"type": "at", "data": {"qq": "U", "name": "小乙"}},
        {"type": "face", "id": 0},
        {"type": "markdown", "content": "**原文**\n"},
        {"type": "at", "qq": "all"},
        Obj(type="plain", text=text),
        Opaque(),
    ]
    with ThreadPoolExecutor(1) as pool:
        rows = pool.submit(
            snapshot,
            parts,
            {
                "content": text,
                "message_type": 103,
                "msg_elements": [{"content": "引用"}],
            },
        ).result()
    assert [r["type"] for r in rows] == [
        "quote",
        "text",
        "at",
        "face",
        "markdown",
        "at",
        "text",
        "unknown",
    ]
    assert [r["text"] for r in rows] == [
        " 引用 ",
        text,
        "@小乙",
        "[惊讶]",
        "**原文**\n",
        "@全体成员",
        text,
        "[未知消息]",
    ]
    # Face rows may also carry a numeric asset id and a display name.
    assert all(set(row) <= {"type", "text", "id", "name"} for row in rows)
    assert all(row["type"] == "face" for row in rows if set(row) != {"type", "text"})


def test_at_scopes_and_outgoing_does_not_echo_input():
    at = Obj(type="At", qq="qq_official")
    assert snapshot([at]) == []
    assert snapshot([at], Obj(raw_data={"group_openid": "G"}))[0]["type"] == "at"
    assert snapshot(
        [at], {"content": "question", "attachments": [{"url": URL}]}, outgoing=True
    ) == [{"type": "at", "text": "@qq_official"}]
    assert (
        snapshot([Obj(type="At", qq="qq_official", name="nick")])[0]["text"] == "@nick"
    )


def test_raw_fallback_and_quoted_media_are_separate():
    raw = Raw()
    raw.raw_data = {
        "msg_elements": [{"attachments": [{"url": URL}]}],
        "message_type": "103",
        "content": " body \n",
    }
    rows = snapshot([], raw)
    assert rows[0] == {"type": "quote", "text": "[附件]"}
    assert rows[1]["url"] == URL and rows[1]["type"] in ("image", "file")
    assert rows[2:] == [{"type": "text", "text": " body \n"}]
    assert snapshot([Obj(type="Reply", chain=[Obj(type="Image", file=URL)])]) == [
        {"type": "quote", "text": "[图片]"}
    ]
    assert snapshot(None, {"markdown": {"content": "**标题**"}}) == [
        {"type": "markdown", "text": "**标题**"}
    ]


def test_qq_attachments_merge_once_in_chain_position(monkeypatch):
    monkeypatch.setattr(
        rich, "_read_local", lambda *_: pytest.fail("incoming file read")
    )
    raw = Raw()
    raw.attachments = [
        Obj(url=URL[8:], filename="照片.jpg", content_type="image/jpeg"),
        {"url": URL + "2", "contentType": "voice", "filename": "voice.silk"},
        {"url": URL + "3", "content_type": "video/mp4"},
        {"url": URL + "4", "filename": "../private/notes.pdf"},
    ]
    raw.raw_data = {"attachments": raw.attachments}
    parts = [
        Obj(type="Image", file=URL),
        "中间",
        Obj(type="Record", file="/private/temp.wav"),
        Obj(type="Video", url=URL + "3"),
    ]
    rows = snapshot(parts, raw)
    assert [r["type"] for r in rows] == ["image", "text", "audio", "video", "file"]
    assert [r.get("url") for r in rows] == [URL, None, URL + "2", URL + "3", URL + "4"]
    assert rows[0]["name"] == "照片.jpg" and rows[-1]["name"] == "notes.pdf"
    assert "private" not in repr(rows)
    assert len(snapshot(parts[:1] * 2, {"attachments": raw.attachments[:1] * 2})) == 2


def test_file_no_properties_or_object_serialization():
    assert snapshot([File()]) == [{"type": "file", "name": "paper.pdf", "url": URL}]
    opaque = Opaque()
    rows = snapshot(
        [
            Obj(type="file", file="/secret/a.log", name=opaque),
            Obj(type="Unknown", text=opaque),
            Obj(type="plain", text=opaque),
        ]
    )
    assert all(type(v) is str for row in rows for v in row.values())
    assert "secret" not in repr(rows)


@pytest.mark.parametrize(
    "url",
    [
        "http://gchat.qpic.cn/x",
        "https://evil.qq.com/x",
        "https://gchat.qpic.cn.other/x",
        "https://gchat.qpic.cn@other/x",
        "https://other@gchat.qpic.cn/x",
        "https://gchat.qpic.cn:443/x",
        "https://gchat.qpic.cn\\@other/x",
        "https://gchat.qpic.cn/x\n",
        "https://[oops",
        "file:///data/temp/a.jpg",
        "data:text/html,hi",
        "https://127.0.0.1/x",
    ],
)
def test_rejected_urls(url):
    assert snapshot(
        [{"type": "image", "url": url}],
        {"attachments": [{"content_type": "image/png", "url": url}]},
    ) == [{"type": "image", "name": "图片"}]


def test_bare_and_https_urls():
    for url in ("//gchat.qpic.cn/a", "gchat.qpic.cn/a", "HTTPS://GCHAT.QPIC.CN/a"):
        assert (
            snapshot([Obj(type="image", file=url)])[0]["url"]
            == "https://gchat.qpic.cn/a"
        )


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP", "BMP"])
def test_manual_and_encoded_images(fmt):
    data = image(fmt)
    result = media_bytes(data)
    assert result["blob"] == data and result["mime"] == "image/" + fmt.lower()
    encoded = base64.b64encode(data).decode()
    for source in (data, "base64://" + encoded, "data:image/png;base64," + encoded):
        assert snapshot([Obj(type="image", file=source)]) == [result]


def test_invalid_bytes_and_kinds():
    for data, kind in [
        (b"", "image"),
        (b"\x89PNG\r\n\x1a\ninvalid", "image"),
        (image(), "audio"),
        (audio(), "video"),
        (image(), "file"),
        (b"ID3" + bytes(80), "audio"),
        (b"\0" * (8 * 1024**2 + 1), "image"),
    ]:
        with pytest.raises(ValueError):
            media_bytes(data, kind)
    assert snapshot([Obj(type="image", file="base64://!!!!")]) == [
        {"type": "image", "name": "图片"}
    ]
    assert media_bytes(audio(), "audio")["mime"] == "audio/wav"


def test_individual_and_total_budget():
    mib = 1024**2
    png = image()
    parts = [
        Obj(type="Image", file=png.ljust(n, b"\0"))
        for n in (8 * mib + 1, 8 * mib, 4 * mib + 1, 4 * mib, 100)
    ]
    assert [len(row.get("blob", b"")) for row in snapshot(parts)] == [
        0,
        8 * mib,
        0,
        4 * mib,
        0,
    ]


@pytest.fixture
def local(monkeypatch):
    # Model descriptor-relative opens in memory, including failed no-follow opens.
    roots = (
        Path("/data/temp"),
        Path("/data/plugin_data/astrbot_plugin_groupchat/media"),
    )
    monkeypatch.setattr(rich, "_roots", lambda: roots)
    data = image()

    def open_fd(name, flags, *, dir_fd=None):
        assert flags & os.O_NOFOLLOW
        if name == "link":
            raise OSError("symlink")
        return (dir_fd or 0) + 1

    opener = Mock(side_effect=open_fd)
    info = Obj(st_mode=stat.S_IFREG, st_size=len(data), st_nlink=1)

    class Reader(io.BytesIO):
        def fileno(self):
            return 9

    fake_os = Obj(
        open=opener,
        close=Mock(),
        fdopen=lambda *_: Reader(data),
        fstat=lambda _: info,
        supports_dir_fd={opener},
        O_RDONLY=os.O_RDONLY,
        O_NOFOLLOW=os.O_NOFOLLOW,
        O_DIRECTORY=os.O_DIRECTORY,
        O_NONBLOCK=os.O_NONBLOCK,
    )
    monkeypatch.setattr(rich, "os", fake_os)
    return roots, opener, info, data


def test_trusted_outbound_only(local):
    roots, opener, info, data = local
    for root in roots:
        path = root / "sub" / "private photo.png"
        part = Obj(type="image", file=path.as_uri())
        assert snapshot([part]) == [{"type": "image", "name": "图片"}]
        assert snapshot([part], outgoing=True) == [media_bytes(data)]
        assert opener.call_args.args[0] == "private photo.png"
        assert snapshot([Obj(type="image", path=str(path))], outgoing=True) == [
            media_bytes(data)
        ]
    info.st_nlink = 2
    assert "blob" not in snapshot([part], outgoing=True)[0]
    info.st_nlink = 1
    info.st_size = 9 * 1024**2
    assert "blob" not in snapshot([part], outgoing=True)[0]


def test_directory_scope_and_format(local):
    _, opener, _, _ = local
    for name in (
        "/data/temp2/a.png",
        "/data/temp/../b.png",
        "../temp/a.png",
        "/tmp/a.png",
        "/data/temp/a.txt",
        "file://host/data/temp/a.png",
        "file:///data/temp/%2e%2e/b.png",
        "/data/plugin_data/other/media/a.png",
    ):
        assert snapshot([Obj(type="image", file=name)], outgoing=True) == [
            {"type": "image", "name": "图片"}
        ]
    assert snapshot([Obj(type="file", file="/data/temp/a.png")], outgoing=True) == [
        {"type": "file", "name": "文件"}
    ]
    opener.assert_not_called()
    assert (
        "blob"
        not in snapshot(
            [Obj(type="image", file="/data/temp/link/a.png")], outgoing=True
        )[0]
    )
    assert (
        "blob"
        not in snapshot([Obj(type="video", file="/data/temp/a.mp4")], outgoing=True)[0]
    )


def test_restore_trimmed_private_text_without_overwriting_conversions():
    raw = {"content": " \n hi  "}
    assert snapshot([Obj(type="plain", text="hi")], raw) == [
        {"type": "text", "text": raw["content"]}
    ]
    assert snapshot(["[微笑]"], {"content": "<emoji:1>"}) == [
        {"type": "text", "text": "[微笑]"}
    ]
    assert snapshot([Obj(type="plain", text="")], raw) == [
        {"type": "text", "text": raw["content"]}
    ]


def test_partial_attachments_preserve_raw_order():
    raw = {
        "attachments": [
            {"content_type": "audio/wav", "url": URL + "a"},
            {"content_type": "image/png", "url": URL},
        ]
    }
    rows = snapshot(["text", Obj(type="image", file=URL)], raw)
    assert [row["type"] for row in rows] == ["text", "audio", "image"]


def test_host_roots_when_running(monkeypatch):
    monkeypatch.setitem(
        rich.sys.modules,
        "astrbot.core.utils.astrbot_path",
        Obj(get_astrbot_root=lambda: "/astrbot"),
    )
    assert rich._roots() == (
        Path("/astrbot/data/temp"),
        Path("/astrbot/data/plugin_data/astrbot_plugin_groupchat/media"),
    )


def test_face_labels_and_asset_ids():
    # Adapter text wins; a bare numeric id is the only thing that may address a bundled file.
    row = snapshot([{"type": "face", "id": 14}])[0]
    assert row["type"] == "face" and row["id"] == "14" and row["name"] == "微笑"
    assert row["text"] == "[微笑]"
    named = snapshot([{"type": "face", "id": 999, "name": "自定义"}])[0]
    assert named["name"] == "自定义" and named["text"] == "[自定义]"
    # Unknown id stays textual and carries no asset reference.
    unknown = snapshot([{"type": "face", "id": 99999}])[0]
    assert unknown == {"type": "face", "text": "[表情]"}
    # A non-numeric id must never become a path fragment.
    injected = snapshot([{"type": "face", "id": "../x", "name": "坏"}])[0]
    assert "id" not in injected and injected["text"] == "[坏]"
