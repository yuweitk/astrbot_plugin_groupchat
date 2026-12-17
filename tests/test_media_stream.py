"""Range parsing and streamed delivery, exercised without touching QQ."""

import asyncio
import base64
from types import SimpleNamespace as Obj

import pytest

from astrbot_plugin_groupchat.core import media_stream, store


@pytest.mark.parametrize(
    ("header", "total", "expected"),
    [
        (None, 100, None),
        ("", 100, None),
        ("bytes=0-9", 100, (0, 9)),
        ("bytes=90-", 100, (90, 99)),
        ("bytes=-10", 100, (90, 99)),
        ("bytes=0-999", 100, (0, 99)),
        ("bytes=-999", 100, (0, 99)),
        ("bytes=50-50", 100, (50, 50)),
        ("bytes=0-0", 1, (0, 0)),
        # Unsupported forms fall back to the whole body rather than guessing.
        ("bytes=0-1,5-6", 100, None),
        ("items=0-9", 100, None),
        ("bytes=", 100, None),
    ],
)
def test_parse_range(header, total, expected):
    assert media_stream.parse_range(header, total) == expected


@pytest.mark.parametrize(
    "header", ["bytes=100-", "bytes=200-300", "bytes=5-1", "bytes=-0"]
)
def test_unsatisfiable_range(header):
    with pytest.raises(ValueError):
        media_stream.parse_range(header, 100)


def test_chunks_are_bounded_and_exact():
    body = bytes(range(256)) * 700  # 179200 bytes, spans several 64 KiB reads
    span = media_stream.parse_range("bytes=1000-150000", len(body))
    out = b"".join(media_stream.chunks(body, *span))
    assert out == body[1000:150001]
    assert all(
        len(piece) <= media_stream.CHUNK
        for piece in media_stream.chunks(body, 0, len(body) - 1)
    )


def test_content_disposition_is_ascii_safe():
    value = media_stream.content_disposition('视频 "1".mp4')
    assert value.startswith("inline;")
    assert all(ord(c) < 128 for c in value.split("filename*=UTF-8''")[0])
    assert "\n" not in value and "\r" not in value
    assert "filename*=UTF-8''" in value


def test_store_media_metadata_and_bytes(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    scope = ("A", "group", "G")
    log.append(
        scope,
        source="incoming",
        msg_id="m",
        parts=[{"type": "image", "mime": "image/png", "blob": b"abc"}],
    )
    meta = log.media(scope, 1, 0)
    assert meta["mime"] == "image/png" and meta["size"] == 3
    assert log.media_bytes(scope, 1, 0)["content"] == b"abc"
    # Scope and recall state are still enforced on both reads.
    assert log.media(("B", "group", "G"), 1, 0) is None
    assert log.media_bytes(("A", "group", "G"), 1, 0, archived=True) is None


def test_api_media_serves_ranges(tmp_path, monkeypatch):
    """The view must return a Starlette stream; the dashboard passes it through untouched."""
    from quart import Quart
    from starlette.responses import StreamingResponse

    from astrbot.dashboard.asgi_runtime import _coerce_view_result
    from astrbot_plugin_groupchat import web_api

    log = store.Journal(tmp_path, tmp_path / "missing")
    scope = ("A", "group", "G")
    body = b"0123456789" * 10
    log.append(
        scope,
        source="incoming",
        msg_id="m",
        parts=[{"type": "image", "mime": "image/png", "blob": body}],
    )

    class Plugin(web_api.WebApiMixin):
        pass

    plugin = Plugin()
    plugin.log = log
    app = Quart(__name__)
    base = {"bot": "A", "kind": "group", "chat": "G", "seq": "1", "index": "0"}

    def call(params, headers=None):
        async def run():
            async with app.test_request_context(
                "/media", query_string=params, headers=headers or {}
            ):
                return await plugin.api_media()

        return asyncio.run(run())

    full = call(base)
    assert isinstance(full, StreamingResponse)
    assert full.status_code == 200
    assert full.headers["Accept-Ranges"] == "bytes"
    assert full.headers["Content-Length"] == str(len(body))
    assert full.headers["X-Content-Type-Options"] == "nosniff"
    # The host adapter must keep the stream instead of buffering it into a JSON body.
    assert asyncio.run(_coerce_view_result(full)) is full

    part = call(base, {"Range": "bytes=10-19"})
    assert part.status_code == 206
    assert part.headers["Content-Range"] == f"bytes 10-19/{len(body)}"
    assert part.headers["Content-Length"] == "10"

    tail = call(base, {"Range": "bytes=-5"})
    assert tail.status_code == 206

    over = call(base, {"Range": "bytes=999-"})
    assert over.status_code == 416
    assert over.headers["Content-Range"] == f"bytes */{len(body)}"

    unknown = call({**base, "bot": "B"})
    assert not isinstance(unknown, StreamingResponse)


def test_stream_body_matches_range():
    body = b"abcdefghij" * 20
    response_span = media_stream.parse_range("bytes=100-199", len(body))
    assert b"".join(media_stream.chunks(body, *response_span)) == body[100:200]


def test_media_data_legacy_payload(tmp_path):
    """The fallback endpoint must still return a data URL for image display."""
    from quart import Quart

    from astrbot_plugin_groupchat import web_api

    log = store.Journal(tmp_path, tmp_path / "missing")
    scope = ("A", "group", "G")
    body = b"legacy-bytes"
    log.append(
        scope,
        source="incoming",
        msg_id="m",
        parts=[{"type": "image", "mime": "image/png", "blob": body}],
    )

    class Plugin(web_api.WebApiMixin):
        pass

    plugin = Plugin()
    plugin.log = log
    app = Quart(__name__)
    base = {"bot": "A", "kind": "group", "chat": "G", "seq": "1", "index": "0"}

    async def run():
        async with app.test_request_context("/media_data", query_string=base):
            resp = await plugin.api_media_data()
        payload = await resp.get_json()
        assert payload["success"] is True
        assert payload["data"].startswith("data:image/png;base64,")
        assert base64.b64decode(payload["data"].split(",", 1)[1]) == body

        async with app.test_request_context(
            "/media_data", query_string={**base, "bot": "B"}
        ):
            missing = await plugin.api_media_data()
        assert (await missing.get_json())["success"] is False

    asyncio.run(run())
