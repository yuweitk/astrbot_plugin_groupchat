"""A short-lived SQLite inbox for normalized history. Never calls any QQ API."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock

from .store import IDLE_SECONDS, Journal, Scope

MAX_QUEUE_BYTES = 128 * 1024 * 1024
MAX_QUEUE_ROWS = 5000
FIELDS = frozenset(
    "source title msg_id ref_id sender name text image quote_id quote_text reply_to_me ts private_peer role".split()
)


class Pending:
    def __init__(self, log: Journal):
        self.log = log
        self.path = Path(log.path).with_name("pending.sqlite3")
        self.path.touch(mode=0o600, exist_ok=True)
        self.lock = Lock()
        with self.connection() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS queue (
                n INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT UNIQUE, created INTEGER,
                size INTEGER, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS attachments (
                uid TEXT REFERENCES queue(uid) ON DELETE CASCADE,
                idx INTEGER, content BLOB NOT NULL, PRIMARY KEY(uid,idx));
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")
            with db:
                yield db

    def size(self) -> int:
        with self.connection() as db:
            return db.execute("SELECT count(*) FROM queue").fetchone()[0]

    def enqueue(self, scope: Scope, parts: list, fields: dict) -> str:
        if (
            not all(scope)
            or scope[1] not in ("group", "private")
            or fields.get("source") not in ("sdk", "manual", "auto", "incoming")
        ):
            raise ValueError("无效的消息记录")
        now = int(time.time())
        uid = uuid.uuid4().hex
        meta = {k: v for k, v in fields.items() if k in FIELDS}
        if meta.get("ts") is None:
            meta["ts"] = now
        fragments = []
        blobs = []
        for i, p in enumerate(parts or []):
            fragments.append(
                {k: p[k] for k in ("type", "name", "text", "url", "mime") if k in p}
            )
            if p.get("blob") and p.get("mime"):
                blobs.append((uid, i, p["blob"]))
        data = json.dumps(
            [scope, fragments, meta], ensure_ascii=False, separators=(",", ":")
        )
        size = len(data.encode()) + sum(len(blob) for _, _, blob in blobs)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM queue WHERE created<=?", (now - IDLE_SECONDS,))
            n, used = db.execute(
                "SELECT count(*),coalesce(sum(size),0) FROM queue"
            ).fetchone()
            if n >= MAX_QUEUE_ROWS or used + size > MAX_QUEUE_BYTES:
                raise OverflowError("待写入队列已满")
            db.execute(
                "INSERT INTO queue(uid,created,size,data) VALUES(?,?,?,?)",
                (uid, now, size, data),
            )
            db.executemany("INSERT INTO attachments VALUES(?,?,?)", blobs)
        return uid

    def drain(self, limit: int = 32) -> list:
        completed = []
        with self.lock:
            with self.connection() as db:
                db.execute(
                    "DELETE FROM queue WHERE created<=?",
                    (int(time.time()) - IDLE_SECONDS,),
                )
            for _ in range(limit):
                with self.connection() as db:
                    first = db.execute(
                        "SELECT uid,data FROM queue ORDER BY n LIMIT 1"
                    ).fetchone()
                    if first is None:
                        break
                    uid, data = first
                    scope, parts, fields = json.loads(data)
                    for idx, blob in db.execute(
                        "SELECT idx,content FROM attachments WHERE uid=?", (uid,)
                    ):
                        parts[idx]["blob"] = blob
                try:
                    wrote = self.log.append(
                        tuple(scope), parts=parts, delivery_key=uid, **fields
                    )
                except (sqlite3.OperationalError, OSError):
                    break
                with self.connection() as db:
                    db.execute("DELETE FROM queue WHERE uid=?", (uid,))
                if wrote:
                    # Do not keep large attachments in memory after the archive transaction.
                    for part in parts:
                        if part.pop("blob", None) is not None:
                            part["cached"] = True
                    completed.append((tuple(scope), parts, fields))
        return completed
