"""Offline QQ materials API with a stubbed adapter and a separate fake COS session."""

import asyncio
import base64
import hashlib
import io
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock

import pytest
from astrbot_plugin_groupchat.core import materials
from PIL import Image
from quart import Quart

COS = "https://example-123.cos.ap-guangzhou.myqcloud.com/robot_upload/abc?sig=a%2Fb%2B"
TASK = {"upload_id": "task", "presigned_url": COS, "expires_in": 3600}
IMAGE = {
    "image_id": "123_ab",
    "url": "qqbot-media://image/v1/aB_-9",
    "preview_url": COS + "&preview=1",
    "file_name": "测试.png",
    "created_at": 1700000000,
    "expires_at": 1900000000,
}
PAGE = {"images": [IMAGE], "total": 2, "next_cursor": "a+/="}
DELETE = {"action": "delete", "confirm": True, "image_id": IMAGE["image_id"]}


def picture(fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (3, 2), "green").save(out, format=fmt)
    return out.getvalue()


RAW = picture()
MD5 = hashlib.md5(RAW, usedforsecurity=False).hexdigest()
UPLOAD = {
    "action": "upload",
    "file_name": IMAGE["file_name"],
    "content_type": "image/png",
    "base64": base64.b64encode(RAW).decode(),
}


@pytest.fixture
def panel(monkeypatch):
    qq, other = AsyncMock(), AsyncMock()

    def platform(bot, call):
        return Obj(
            meta=lambda: Obj(id=bot, name="qq_official"),
            client=Obj(api=Obj(_http=Obj(request=call))),
        )

    api = materials.MaterialsMixin()
    api.context = Obj(
        platform_manager=Obj(platform_insts=[platform("b", other), platform("a", qq)])
    )
    api.log = MagicMock()
    session = MagicMock()
    monkeypatch.setattr(materials.aiohttp, "ClientSession", session)
    put = session.return_value.__aenter__.return_value.put = MagicMock()
    cos = put.return_value.__aenter__.return_value = Obj(
        status=200, headers={"ETag": f'"{MD5.upper()}"'}
    )
    app = Quart(__name__)
    app.add_url_rule("/materials", view_func=api.api_materials)
    app.add_url_rule("/material", methods=["POST"], view_func=api.api_material)

    async def query(post, values):
        params = {"bot": "a", **values}
        client = app.test_client()
        if post:
            response = await client.post("/material", json=params)
        else:
            response = await client.get("/materials", query_string=params)
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
        return await response.get_json()

    yield Obj(
        qq=qq,
        session=session,
        put=put,
        cos=cos,
        get=lambda **kw: asyncio.run(query(False, kw)),
        post=lambda **kw: asyncio.run(query(True, kw)),
    )
    other.assert_not_called()
    assert not api.log.mock_calls
    for call in qq.await_args_list:
        assert call.args[0].url.startswith("https://api.bot.qq.com/v2/media-images")
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["retry_time"] == 2


def test_page_and_preview_filter(panel):
    unsafe = dict(
        IMAGE,
        preview_url="https://example.org/preview",
        url="qqbot-media://image/v1/a)![b](c",
    )
    panel.qq.side_effect = [{"data": PAGE}, {"images": [unsafe], "total": 2}]
    first = panel.get()["data"]
    assert first["bot"] == "a" and first["images"] == [IMAGE] and first["total"] == 2
    assert "params" not in panel.qq.await_args.kwargs
    second = panel.get(cursor=first["next_cursor"])["data"]
    assert panel.qq.await_args.kwargs["params"] == {"cursor": "a+/="}
    assert second["images"][0]["preview_url"] == second["images"][0]["url"] == ""
    assert second["next_cursor"] == ""


@pytest.mark.parametrize("bot", ["", " ", "missing"])
def test_no_platform_fallback(panel, bot):
    assert not panel.get(bot=bot)["success"]
    assert not panel.post(bot=bot, **UPLOAD)["success"]
    assert not panel.post(bot=bot, **DELETE)["success"]
    panel.qq.assert_not_called()
    panel.session.assert_not_called()


def test_upload_protocol(panel):
    panel.qq.side_effect = [TASK, {**IMAGE, "ttl": 7776000, "presigned_url": "private"}]
    result = panel.post(**UPLOAD)["data"]
    assert result["url"] == IMAGE["url"] and result["ttl"] == 7776000
    assert "presigned_url" not in result and "upload_id" not in result
    prepare, complete = panel.qq.await_args_list
    assert prepare.args[0].method == complete.args[0].method == "POST"
    assert prepare.args[0].path == "/v2/media-images/prepare"
    assert prepare.kwargs["json"] == {
        "file_name": IMAGE["file_name"],
        "file_size": len(RAW),
        "content_type": "image/png",
        "md5": MD5,
        "sha1": hashlib.sha1(RAW, usedforsecurity=False).hexdigest(),
    }
    panel.put.assert_called_once()
    assert str(panel.put.call_args.args[0]) == COS
    assert panel.put.call_args.kwargs == {
        "headers": {"Content-Type": "image/png"},
        "data": RAW,
        "allow_redirects": False,
    }
    assert complete.args[0].path == "/v2/media-images/complete"
    assert complete.kwargs["json"] == {"upload_id": "task", "md5": MD5}


@pytest.mark.parametrize(
    "fmt,ext", [("JPEG", "jpg"), ("JPEG", "JPEG"), ("WEBP", "webp"), ("GIF", "gif")]
)
def test_other_formats(fmt, ext):
    raw = picture(fmt)
    assert (
        materials._decode(
            {
                "file_name": "x." + ext,
                "content_type": "image/" + fmt.lower(),
                "base64": base64.b64encode(raw).decode(),
            }
        )[0]
        == raw
    )


@pytest.mark.parametrize(
    "change",
    [
        {"base64": "!"},
        {"base64": ""},
        {"base64": "YWJj"},
        {"content_type": "image/jpeg"},
        {"file_name": "x.jpg", "content_type": "image/jpeg"},
        {"file_name": "../x.png"},
        {"presigned_url": COS},
        {"url": "https://example.org/"},
        {"action": "put"},
    ],
)
def test_invalid_input_never_starts_upload(panel, change):
    assert not panel.post(**{**UPLOAD, **change})["success"]
    panel.qq.assert_not_called()
    panel.session.assert_not_called()


def test_oversize_even_when_encoded_length_is_same():
    with pytest.raises(materials._MaterialError, match="10 MB"):
        materials._decode(
            {**UPLOAD, "base64": base64.b64encode(bytes(10 * 1024 * 1024 + 1)).decode()}
        )


@pytest.mark.parametrize(
    "bad",
    [
        COS.replace("https:", "http:"),
        COS.replace(".com/", ".com.invalid/"),
        COS.replace(".com/", ".com:8443/"),
        COS.replace(".com/", ".com@example.org/"),
        COS.replace("example-123", "user@example-123"),
        COS.replace(".cos.", ".cdn."),
        "https://127.0.0.1/x",
        "https://myqcloud.com/x",
        COS + "#frag",
        COS + "\n",
        "",
    ],
)
def test_untrusted_prepare_never_reaches_put(panel, bad):
    panel.qq.return_value = {**TASK, "presigned_url": bad}
    answer = panel.post(**UPLOAD)
    assert not answer["success"] and "sig=" not in answer["error"]
    panel.session.assert_not_called()
    panel.qq.assert_awaited_once()


@pytest.mark.parametrize(
    "status,tag", [(307, MD5), (403, MD5), (200, ""), (200, "f" * 32)]
)
def test_failed_put_never_completes(panel, status, tag):
    panel.qq.return_value = TASK
    panel.cos.status = status
    panel.cos.headers = {"ETag": tag}
    assert not panel.post(**UPLOAD)["success"]
    panel.qq.assert_awaited_once()


def test_expiry_quota_and_redaction(panel):
    panel.qq.side_effect = [{**TASK, "expires_in": 0}, {"code": 40035007}, TASK]
    assert not panel.post(**UPLOAD)["success"]
    assert "100" in panel.post(**UPLOAD)["error"]
    panel.session.assert_not_called()
    panel.put.side_effect = TimeoutError(COS)
    answer = panel.post(**UPLOAD)
    assert not answer["success"] and "sig=" not in str(answer)


def test_delete_is_confirmed_and_scoped_to_page(panel):
    for override in (
        {"confirm": 1},
        {"confirm": False},
        {"confirm": "true"},
        {"image_id": "x/../../y"},
    ):
        assert not panel.post(**{**DELETE, **override})["success"]
    panel.qq.assert_not_called()
    panel.qq.side_effect = [{"images": []}, PAGE, "{}"]
    assert not panel.post(**DELETE)["success"]
    assert panel.post(**DELETE, cursor="page2")["data"]["image_id"] == IMAGE["image_id"]
    first, check, delete = panel.qq.await_args_list
    assert first.args[0].method == check.args[0].method == "GET"
    assert check.kwargs["params"] == {"cursor": "page2"}
    assert delete.args[0].method == "DELETE"
    assert delete.args[0].path == "/v2/media-images/123_ab/delete"


def test_delete_timeout_not_replayed(panel):
    panel.qq.side_effect = [PAGE, None]
    assert not panel.post(**DELETE)["success"]
    assert panel.qq.await_count == 2
