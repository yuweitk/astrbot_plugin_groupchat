import asyncio
import io
import json

from astrbot_plugin_groupchat.core import rich, store
from astrbot_plugin_groupchat.main import GroupChatPlugin
from PIL import Image


def test_expiry(tmp_path):
    old = tmp_path / "old.json"
    old.write_text(
        json.dumps(
            [{"bot": "A", "kind": "group", "chat": "U", "text": "legacy", "ts": 1}]
        )
    )
    log = store.Journal(tmp_path, old)
    group = ("A", "group", "U")
    peer = ("A", "private", "U")
    other = ("B", "group", "U")
    for scope in [group, peer, other]:
        log.append(
            scope,
            source="incoming",
            ts=100,
            msg_id="A",
            parts=[{"type": "image", "mime": "image/png", "blob": b"example"}],
        )
    log.append(group, source="auto", ts=120)
    log.append(peer, source="manual", ts=130)
    log.append(other, source="incoming", ts=140)
    log = store.Journal(tmp_path, old)
    assert log.expire_idle(99 + store.IDLE_SECONDS) == 0
    assert log.expire_idle(100 + store.IDLE_SECONDS) == 1
    assert log.expire_idle(101 + store.IDLE_SECONDS) == 0
    assert log.history(group)[-1]["text"] == "legacy"
    assert log.history(peer)[-1]["parts"][0]["media"]
    assert log.history(other)[-1]["parts"][0]["media"]
    with log.connection() as db:
        for table in ("media", "rich_parts"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 2
    assert log.expire_idle(140 + store.IDLE_SECONDS) == 5
    assert log.stats()["total"] == 1


def test_recovery(tmp_path):
    out = io.BytesIO()
    Image.new("RGB", (100, 100)).save(out, format="PNG")
    scope = ("A", "private", "U")
    log = store.Journal(tmp_path, tmp_path / "missing")
    log.append(
        scope,
        source="incoming",
        msg_id="m",
        parts=[{"type": "image", "url": "https://gchat.qpic.cn/test"}],
    )
    log = store.Journal(tmp_path, tmp_path / "missing")
    job = log.media_jobs()[0]
    log.finish_media(job, rich.media_bytes(out.getvalue()))
    log = store.Journal(tmp_path, tmp_path / "missing")
    assert log.media_bytes(scope, 1, 0)["content"] == out.getvalue()
    assert log.media(("B", "private", "U"), 1, 0) is None
    assert log.media(("A", "group", "U"), 1, 0) is None
    assert log.history(scope)[0]["parts"] == [{"type": "image", "media": True}]
    assert log.media_jobs() == []
    assert not (tmp_path / "data_v4.db").exists()


def test_timer(tmp_path):
    async def run():
        obj = GroupChatPlugin.__new__(GroupChatPlugin)
        obj._tasks = set()
        obj.log = store.Journal(tmp_path, tmp_path / "missing")
        obj.log.append(("A", "group", "G"), source="incoming", ts=100)
        await obj.initialize()
        await obj.initialize()
        assert len(obj._tasks) == 1
        for _ in range(100):
            if not obj.log.stats()["total"]:
                break
            await asyncio.sleep(0.01)
        assert not obj.log.stats()["total"]
        await obj.terminate()
        assert obj._maintenance.cancelled()

    asyncio.run(run())


def test_capacity_and_eviction(tmp_path):
    log = store.Journal(tmp_path, tmp_path / "missing")
    assert store.KEEP_TOTAL == 100_000 and store.MAX_MEDIA == 10_737_418_240
    scope = ("A", "group", "G")
    log.append(scope, source="incoming", text="first")
    with log.connection() as db:
        db.execute("""WITH RECURSIVE nums(n) AS (VALUES(2) UNION ALL SELECT n+1 FROM nums WHERE n<100000)
            INSERT INTO messages SELECT n,bot,kind,chat,title,msg_id,ref_id,sender,name,text,image,self,ts,source,quote_id,quote_text,reply_to_me,unread,role
            FROM messages CROSS JOIN nums WHERE seq=1""")
    log.append(scope, source="incoming", text="last")
    with log.connection() as db:
        assert tuple(
            db.execute("SELECT min(seq),max(seq),count(*) FROM messages").fetchone()
        ) == (2, 100001, 100000)
        # Simulate a full cache with size metadata, without allocating 10 GiB.
        db.execute(
            "INSERT INTO media VALUES(2,0,'image/png',?,?)", (store.MAX_MEDIA - 1, b"x")
        )
        log._put_media(db, 3, 0, "image/png", b"y")
        assert (
            db.execute("SELECT sum(size) FROM media").fetchone()[0] == store.MAX_MEDIA
        )
        log._put_media(db, 4, 0, "image/png", b"z")
        assert [r[0] for r in db.execute("SELECT seq FROM media ORDER BY seq")] == [
            3,
            4,
        ]
