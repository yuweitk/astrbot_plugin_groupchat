import asyncio
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from astrbot_plugin_groupchat.core import media_cache, store
from astrbot_plugin_groupchat.core.pending import Pending
from astrbot_plugin_groupchat.main import GroupChatPlugin, StarTools


def journal(tmp):
    return store.Journal(tmp, tmp / "no-legacy-file")


@pytest.mark.parametrize("kind", ["group", "private"])
def test_locked_then_reopen(tmp_path, kind):
    log = journal(tmp_path)
    q = Pending(log)
    scope = ("A", kind, "U")
    with log.connection() as lock:
        lock.execute("BEGIN IMMEDIATE")
        q.enqueue(
            scope,
            [{"type": "text", "text": "hello"}],
            {
                "source": "incoming",
                "msg_id": "a",
                "text": "hello",
                "raw_data": {"auth_token": "omit"},
            },
        )
        q.enqueue(
            scope,
            [{"type": "image", "mime": "image/png", "blob": b"example"}],
            {"source": "auto", "msg_id": "b", "text": "reply", "quote_id": "a"},
        )
        assert q.drain() == [] and q.size() == 2
        with q.connection() as db:
            assert all(
                "auth_token" not in data
                for (data,) in db.execute("SELECT data FROM queue")
            )
    log = journal(tmp_path)
    q = Pending(log)
    assert len(q.drain()) == 2 and q.size() == 0
    rows = log.history(scope)
    assert [r["source"] for r in rows] == ["auto", "incoming"]
    assert (
        rows[0]["quote_seq"] == rows[1]["seq"]
        and log.media_bytes(scope, rows[0]["seq"], 0)["content"] == b"example"
    )
    assert log.history(("B", kind, "U")) == []
    assert log.stats()["by_kind"] == {kind: 2}
    with q.connection() as db:
        assert not db.execute("SELECT 1 FROM attachments").fetchone()


def test_crash_after_commit_without_message_id(tmp_path):
    scope = ("A", "private", "U")
    log = journal(tmp_path)
    q = Pending(log)
    fields = {"source": "auto", "text": "hello"}
    uid = q.enqueue(scope, [], fields)
    assert log.append(scope, delivery_key=uid, **fields)
    q = Pending(journal(tmp_path))
    assert not q.drain() and q.size() == 0
    assert len(log.history(scope)) == 1
    q.enqueue(scope, [], fields)
    q.drain()
    assert len(log.history(scope)) == 2
    assert log.expire_idle(int(time.time()) + store.IDLE_SECONDS + 2) == 2
    with log.connection() as db:
        assert not db.execute("SELECT 1 FROM delivered").fetchone()


def test_expired_queue_and_media(tmp_path):
    log = journal(tmp_path)
    q = Pending(log)
    scope = ("A", "private", "U")
    q.enqueue(
        scope,
        [{"type": "image", "mime": "image/png", "blob": b"payload"}],
        {"source": "manual"},
    )
    with q.connection() as db:
        db.execute("UPDATE queue SET created=1")
    assert not q.drain() and q.size() == 0
    with q.connection() as db:
        assert not db.execute("SELECT 1 FROM attachments").fetchone()
    log.append(
        scope,
        source="incoming",
        ts=2,
        parts=[{"type": "image", "url": "https://gchat.qpic.cn/image"}],
    )
    job = log.media_jobs()[0]
    assert log.expire_idle(2 + store.IDLE_SECONDS) == 1
    log.finish_media(job, {"mime": "image/png", "blob": b"late"})
    assert log.stats()["media_bytes"] == 0 and log.stats()["media_pending"] == 0


def test_restart_from_plugin_storage_only(tmp_path, monkeypatch):
    monkeypatch.setattr(StarTools, "get_data_dir", lambda name: tmp_path)
    # Isolate from the bundled data/messages.json: the plugin builds its own
    # Journal from the patched data dir, and would otherwise import real rows.
    monkeypatch.setattr(store, "LEGACY", tmp_path / "no-legacy-file")
    log = journal(tmp_path)
    q = Pending(log)
    for bot in ("A", "B"):
        for kind in ("group", "private"):
            q.enqueue(
                (bot, kind, "U"),
                [{"type": "image", "url": "https://gchat.qpic.cn/image"}],
                {"source": "incoming", "msg_id": "1", "text": bot + kind},
            )
    fetch = AsyncMock(return_value={"mime": "image/png", "blob": b"image"})
    monkeypatch.setattr(media_cache, "fetch", fetch)
    ctx = Obj(
        register_web_api=lambda *a: None, platform_manager=Obj(get_insts=lambda: [])
    )

    async def run():
        plugin = GroupChatPlugin(ctx)
        await plugin.initialize()
        try:
            for _ in range(150):
                if (
                    plugin.pending.size() == 0
                    and plugin.log.stats()["media_bytes"] == 20
                ):
                    break
                await asyncio.sleep(0.02)
            assert plugin.pending.size() == 0 and fetch.await_count == 4
            assert plugin.log.stats()["by_kind"] == {"group": 2, "private": 2}
            for bot in ("A", "B"):
                for kind in ("group", "private"):
                    assert plugin.log.history((bot, kind, "U"))[0]["text"] == bot + kind
        finally:
            await plugin.terminate()

    asyncio.run(run())
    assert not (tmp_path / "data_v4.db").exists()
