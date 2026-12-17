"""Local Quart search against a temporary journal. No platform or legacy data."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from astrbot_plugin_groupchat.core.search import SearchMixin
from astrbot_plugin_groupchat.core.store import Journal
from quart import Quart

GROUP = ("a", "group", "g")


@pytest.fixture
def panel(tmp_path):
    plugin = SearchMixin()
    plugin.log = Journal(tmp_path, tmp_path / "absent.json")
    app = Quart(__name__)
    app.add_url_rule("/search", view_func=plugin.api_search, methods=["GET"])

    async def fetch(**filters):
        args = {"bot": "a", "kind": "group", "chat": "g"}
        args.update(filters)
        result = await app.test_client().get("/search", query_string=args)
        assert result.status_code == 200
        assert "no-store" in result.headers["Cache-Control"]
        body = await result.get_json()
        return body["data"] if body["success"] else body

    return SimpleNamespace(
        log=plugin.log, get=lambda **args: asyncio.run(fetch(**args))
    )


def test_scope_is_exact_and_read_only(panel):
    for scope in (
        GROUP,
        ("b", "group", "g"),
        ("a", "private", "g"),
        ("a", "group", "other"),
    ):
        panel.log.append(
            scope, source="incoming", msg_id="same", text="正文" + "/".join(scope)
        )
    before = panel.log.stats()
    for filters, expected in [
        ({}, "a/group/g"),
        ({"kind": "private"}, "a/private/g"),
        ({"bot": "b"}, "b/group/g"),
    ]:
        rows = panel.get(q="正文", **filters)["items"]
        assert [row["text"] for row in rows] == ["正文" + expected]
    assert not panel.get(bot="missing")["items"]
    assert panel.log.stats() == before


def test_recalled_rows_and_quote_snapshots_never_returned(panel):
    panel.log.append(
        GROUP, source="manual", msg_id="origin", text="隐藏内容", image=True
    )
    panel.log.append(
        GROUP,
        source="incoming",
        quote_id="origin",
        text="仍可见",
        parts=[
            {"type": "quote", "text": "隐藏内容"},
            {"type": "file", "url": "private-url", "name": "private-name"},
        ],
    )
    # Leave the stored original and cached quote intact to exercise the SQL exclusion.
    with panel.log.connection() as db:
        db.execute("INSERT INTO recalled(seq,ts) VALUES(1,1)")
    assert not panel.get(q="隐藏内容")["items"]
    assert not panel.get(media="image")["items"]
    result = panel.get()
    assert [row["seq"] for row in result["items"]] == [2]
    assert result["items"][0]["media"] == ["file"]
    assert set(result["items"][0]) == {
        "seq",
        "ts",
        "self",
        "sender",
        "name",
        "media",
        "text",
    }
    payload = json.dumps(result, ensure_ascii=False)
    assert "隐藏内容" not in payload and "private-" not in payload


def test_unavailable_recall_table_fails_closed(panel):
    panel.log.append(GROUP, source="incoming", text="private")
    with panel.log.connection() as db:
        db.execute("DROP TABLE recalled")
    result = panel.get()
    assert (
        not result["success"] and "items" not in result and "private" not in str(result)
    )


def test_literal_long_message_and_combined_filters(panel):
    for ts in (99, 100, 199, 200):
        panel.log.append(
            GROUP,
            source="incoming",
            sender="user1",
            name="小明",
            ts=ts,
            text="长" * 7000 + "<b>Test_%中文</b>",
            parts=[{"type": "audio"}, {"type": "video"}, {"type": "audio"}],
        )
    for member in ("user1", "明"):
        hits = panel.get(
            member=member, q="test_%中", media="audio", start=100, end=200
        )["items"]
        assert [row["ts"] for row in hits] == [199, 100]
        assert all(
            row["media"] == ["audio", "video"]
            and len(row["text"]) <= 242
            and "<b>Test_%中文</b>" in row["text"]
            for row in hits
        )
    assert not panel.get(member="user")["items"]
    assert not panel.get(q="Test__")["items"]
    assert not panel.get(media="file")["items"]
    assert len(panel.get(media="video")["items"]) == 4


def test_media_legacy_and_structure(panel):
    panel.log.append(GROUP, source="incoming", image=True)
    panel.log.append(
        GROUP, source="incoming", parts=[{"type": "image"}, {"type": "file"}]
    )
    panel.log.append(
        GROUP, source="incoming", parts=[{"type": "text", "text": "[图片]"}]
    )
    panel.log.append(GROUP, source="incoming", parts=[{"type": "audio"}])
    with panel.log.connection() as db:
        db.execute("UPDATE rich_parts SET segments='broken' WHERE seq=4")
    for key in ("any", "image"):
        assert [row["seq"] for row in panel.get(media=key)["items"]] == [2, 1]
    assert [row["seq"] for row in panel.get(media="file")["items"]] == [2]


def test_keyset_ignores_new_rows_and_rechecks_recall(panel):
    for i in range(8):
        panel.log.append(
            GROUP, source="manual", text="match" if i % 2 else "miss", ts=100
        )
    first = panel.get(q="match", limit=2)
    assert [r["seq"] for r in first["items"]] == [8, 6]
    panel.log.append(GROUP, source="incoming", text="match", ts=1)
    with panel.log.connection() as db:
        db.execute("INSERT INTO recalled VALUES(4,1)")
    last = panel.get(q="match", cursor=first["next_cursor"], limit=2)
    assert [r["seq"] for r in last["items"]] == [2]
    assert not last["next_cursor"]
    target = last["items"][0]["seq"]
    assert target in {row["seq"] for row in panel.log.history(GROUP, around=target)}


def test_validation(panel):
    for params in (
        {"bot": " "},
        {"chat": ""},
        {"kind": "all"},
        {"media": "other"},
        {"cursor": "-1"},
        {"cursor": str(2**63)},
        {"cursor": "0"},
        {"limit": "many"},
        {"limit": 0},
        {"limit": 101},
        {"start": 200, "end": 100},
        {"start": "bad"},
        {"q": "a" * 129},
        {"member": "m" * 151},
    ):
        assert panel.get(**params)["success"] is False, params


def test_100k_oldest_hit_and_deep_page(panel):
    with panel.log.connection() as db:
        db.execute("""WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<100000)
            INSERT INTO messages(bot,kind,chat,title,msg_id,ref_id,sender,name,text,image,self,ts,source,quote_id,quote_text,reply_to_me,unread)
            SELECT 'a','group','g','','','','u','n',CASE WHEN i=1 THEN '第一条' ELSE '普通消息' END,0,0,i,'incoming','','',0,1 FROM n""")
    assert [r["seq"] for r in panel.get(q="第一条")["items"]] == [1]
    page = panel.get(limit=3, cursor="4")
    assert [r["seq"] for r in page["items"]] == [3, 2, 1]
    assert not page["next_cursor"]
