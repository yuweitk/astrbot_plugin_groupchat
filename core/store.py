"""SQLite journal. All lookups are scoped to the platform instance, scene and peer."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

KEEP_PER_CHAT = 200  # maximum page size
KEEP_TOTAL = 100_000
IDLE_SECONDS = 72 * 3600
MAX_MEDIA = 10 * 1024**3
LEGACY = Path(__file__).resolve().parents[1] / "data" / "messages.json"
Scope = tuple[str, str, str]  # bot, kind, chat
MATCH = "bot=? AND kind=? AND chat=?"


class Journal:
    def __init__(self, directory: Path, legacy: Path | None = None):
        # Resolve the bundled legacy file at call time, not at import time, so
        # tests can point store.LEGACY elsewhere without touching real history.
        if legacy is None:
            legacy = LEGACY
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "messages.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS messages(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    bot TEXT NOT NULL, kind TEXT NOT NULL, chat TEXT NOT NULL,
                    title TEXT NOT NULL, msg_id TEXT NOT NULL, ref_id TEXT NOT NULL,
                    sender TEXT NOT NULL, name TEXT NOT NULL, text TEXT NOT NULL,
                    image INTEGER NOT NULL, self INTEGER NOT NULL, ts INTEGER NOT NULL,
                    source TEXT NOT NULL, quote_id TEXT NOT NULL, quote_text TEXT NOT NULL,
                    reply_to_me INTEGER NOT NULL, unread INTEGER NOT NULL,
                    role TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS scope_seq ON messages(bot,kind,chat,seq);
                CREATE UNIQUE INDEX IF NOT EXISTS scope_msg ON messages(bot,kind,chat,msg_id) WHERE msg_id<>'';
                CREATE INDEX IF NOT EXISTS scope_ref ON messages(bot,kind,chat,ref_id);
                CREATE TABLE IF NOT EXISTS private_targets(seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE,peer TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS recalled(seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE,ts INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS wb_preferences(bot TEXT NOT NULL, kind TEXT NOT NULL, chat TEXT NOT NULL,until_ts INTEGER NOT NULL DEFAULT 0,pinned INTEGER NOT NULL DEFAULT 0,note TEXT NOT NULL DEFAULT '',replies TEXT,PRIMARY KEY(bot,kind,chat));
                CREATE TABLE IF NOT EXISTS originals(seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE, text TEXT, segments TEXT, image INTEGER,quote_text TEXT);
                CREATE INDEX IF NOT EXISTS message_quotes ON messages(bot,kind,chat,quote_id) WHERE quote_id<>'';
                CREATE TABLE IF NOT EXISTS rich_parts(
                    seq INTEGER PRIMARY KEY REFERENCES messages(seq) ON DELETE CASCADE, segments TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS media(
                    seq INTEGER REFERENCES messages(seq) ON DELETE CASCADE, idx INTEGER, mime TEXT NOT NULL,
                    size INTEGER NOT NULL, content BLOB NOT NULL, PRIMARY KEY(seq,idx));
                CREATE INDEX IF NOT EXISTS media_usage ON media(seq,idx,size);
                CREATE TABLE IF NOT EXISTS media_jobs(
                    seq INTEGER NOT NULL REFERENCES messages(seq) ON DELETE CASCADE,
                    idx INTEGER NOT NULL, kind TEXT NOT NULL, url TEXT NOT NULL,
                    retry_at INTEGER NOT NULL, attempts INTEGER DEFAULT 0, PRIMARY KEY(seq,idx));
                CREATE INDEX IF NOT EXISTS media_jobs_due ON media_jobs(retry_at,seq);
                CREATE TABLE IF NOT EXISTS delivered(uid TEXT PRIMARY KEY,seq INTEGER UNIQUE REFERENCES messages(seq) ON DELETE CASCADE);
                CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY);
            """)
            # role: 群内身份（owner/admin/member）。旧库自动补列，历史消息无法回溯，
            # 保持空字符串表示未知。补列必须在旧库导入前完成，否则 _insert 会缺列。
            columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
            if "role" not in columns:
                db.execute(
                    "ALTER TABLE messages ADD COLUMN role TEXT NOT NULL DEFAULT ''"
                )
            if legacy.is_file():
                db.execute("BEGIN IMMEDIATE")
                if db.execute(
                    "INSERT OR IGNORE INTO migrations VALUES('json-v1')"
                ).rowcount:
                    rows = json.loads(legacy.read_text(encoding="utf-8"))
                    if not isinstance(rows, list):
                        raise ValueError("旧日志格式异常，保留原文件")
                    for row in rows[-KEEP_TOTAL:]:
                        if not isinstance(row, dict) or not row.get("chat"):
                            continue
                        scope = (
                            str(row.get("bot") or ""),
                            str(row.get("kind") or "group"),
                            str(row["chat"]),
                        )
                        mine = bool(row.get("self"))
                        name = str(row.get("name") or "")
                        self._insert(
                            db,
                            scope,
                            source="manual" if mine else "incoming",
                            title=name if scope[1] == "private" and not mine else "",
                            msg_id=str(row.get("msg_id") or ""),
                            ref_id=str(row.get("ref_id") or ""),
                            sender=str(row.get("sender") or ""),
                            name=name,
                            text=str(row.get("text") or ""),
                            image=bool(row.get("image")),
                            ts=int(row.get("ts") or 0),
                            unread=False,
                        )

            # Snapshot the boundary once after legacy imports. Reload must not extend it.
            db.execute(
                "CREATE TABLE IF NOT EXISTS retention_policy(id INTEGER PRIMARY KEY, protected_seq INTEGER NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO retention_policy SELECT 1,coalesce(max(seq),0) FROM messages"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS message_age ON messages(ts)"
            )

    def expire_idle(self, now: int | None = None) -> int:
        """Expire only eligible rows in idle scopes. Recent auto sends get their own full 72 h."""
        cutoff = (int(time.time()) if now is None else now) - IDLE_SECONDS
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            boundary = db.execute(
                "SELECT protected_seq FROM retention_policy WHERE id=1"
            ).fetchone()[0]
            cursor = db.execute(
                """DELETE FROM messages WHERE seq>? AND ts<=?
                AND (bot,kind,chat) NOT IN (SELECT bot,kind,chat FROM messages
                WHERE ts>? AND source IN ('incoming','manual'))""",
                (boundary, cutoff, cutoff),
            )
            for table in ("notices", "notice_snapshots"):
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone():
                    db.execute(f"DELETE FROM {table} WHERE ts<=?", (cutoff,))
            return cursor.rowcount

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    @staticmethod
    def _match(db, scope: Scope, key: str):
        if not key:
            return None
        return db.execute(
            f"""SELECT * FROM messages WHERE {MATCH}
            AND (msg_id=? OR ref_id=?) AND NOT EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq) ORDER BY seq DESC LIMIT 1""",
            (*scope, key, key),
        ).fetchone()

    def action_row(self, scope: Scope, seq: int) -> dict | None:
        with self.connection() as db:
            row = db.execute(
                f"SELECT seq, self, sender, msg_id,ref_id,ts,(SELECT peer FROM private_targets WHERE seq=messages.seq) private_peer FROM messages WHERE {MATCH} AND seq=? AND NOT EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq)",
                (*scope, seq),
            ).fetchone()
            return dict(row) if row else None

    def mark_recalled(self, scope: Scope, seq: int) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                f"SELECT msg_id,ref_id FROM messages WHERE {MATCH} AND seq=?",
                (*scope, seq),
            ).fetchone()
            if not row:
                return False
            db.execute(
                """INSERT OR IGNORE INTO originals SELECT seq,text,segments,image,quote_text
                    FROM messages LEFT JOIN rich_parts USING(seq) WHERE seq=?""",
                (seq,),
            )
            keys = [key for key in row if key]
            for key in keys:
                related = db.execute(
                    f"SELECT seq,segments FROM messages LEFT JOIN rich_parts USING(seq) WHERE {MATCH} AND quote_id=?",
                    (*scope, key),
                ).fetchall()
                for quoted in related:
                    if quoted["segments"]:
                        parts = json.loads(quoted["segments"])
                        for i, part in enumerate(parts):
                            if part.get("type") == "quote":
                                parts[i] = {"type": "quote", "text": "[原消息已撤回]"}
                        db.execute(
                            "UPDATE rich_parts SET segments=? WHERE seq=?",
                            (json.dumps(parts, ensure_ascii=False), quoted["seq"]),
                        )
                db.execute(
                    f"UPDATE messages SET quote_text='[原消息已撤回]' WHERE {MATCH} AND quote_id=?",
                    (*scope, key),
                )
            db.execute(
                "INSERT OR IGNORE INTO recalled VALUES(?,?)", (seq, int(time.time()))
            )
            db.execute(
                "UPDATE messages SET text='[消息已撤回]',image=0,ref_id='',quote_id='',quote_text='',unread=0,reply_to_me=0 WHERE seq=?",
                (seq,),
            )
            db.execute("DELETE FROM rich_parts WHERE seq=?", (seq,))

            return True

    def reference(self, scope: Scope, key: str) -> str:
        with self.connection() as db:
            row = self._match(db, scope, key)
            return row["ref_id"] if row else ""

    @staticmethod
    def _insert(
        db,
        scope: Scope,
        *,
        source: str,
        title="",
        msg_id="",
        ref_id="",
        sender="",
        name="",
        text="",
        image=False,
        quote_id="",
        quote_text="",
        reply_to_me=False,
        ts=None,
        unread=True,
        role="",
    ) -> bool:
        mine = source != "incoming"
        return bool(
            db.execute(
                """INSERT INTO messages
            (bot,kind,chat,title,msg_id,ref_id,sender,name,text,image,self,ts,source,quote_id,quote_text,reply_to_me,unread,role)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING""",
                (
                    *scope,
                    title[:150],
                    msg_id,
                    ref_id,
                    sender,
                    name[:150],
                    text[:8000],
                    bool(image),
                    mine,
                    int(time.time()) if ts is None else ts,
                    source,
                    quote_id,
                    quote_text[:320],
                    bool(reply_to_me and not mine),
                    bool(unread and not mine),
                    str(role or "")[:16],
                ),
            ).rowcount
        )

    def append(
        self,
        scope: Scope,
        *,
        source: str,
        quote_id="",
        quote_text="",
        reply_to_me=False,
        parts=None,
        private_peer="",
        delivery_key="",
        **fields,
    ) -> bool:
        if not all(scope) or scope[1] not in ("group", "private"):
            raise ValueError("无效的会话")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                delivery_key
                and db.execute(
                    "SELECT 1 FROM delivered WHERE uid=?", (delivery_key,)
                ).fetchone()
            ):
                return False
            target = self._match(db, scope, quote_id)
            if target:
                reply_to_me = bool(target["self"])
                quote_text = (
                    quote_text
                    or target["text"]
                    or ("[图片]" if target["image"] else "[消息]")
                )
            wrote = self._insert(
                db,
                scope,
                source=source,
                quote_id=quote_id,
                quote_text=quote_text,
                reply_to_me=reply_to_me,
                **fields,
            )
            if wrote:
                seq = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                if delivery_key:
                    db.execute("INSERT INTO delivered VALUES(?,?)", (delivery_key, seq))
                if private_peer and source == "incoming" and scope[1] == "group":
                    db.execute(
                        "INSERT INTO private_targets VALUES(?,?)", (seq, private_peer)
                    )
                if parts:
                    content = []
                    for i, part in enumerate(parts):
                        obj = {
                            key: part[key]
                            for key in ("type", "name", "text", "url")
                            if key in part
                        }
                        content.append(obj)
                        if part.get("blob") and part.get("mime"):
                            self._put_media(db, seq, i, part["mime"], part["blob"])
                        elif obj.get("url") and obj.get("type") in (
                            "image",
                            "audio",
                            "video",
                        ):
                            db.execute(
                                "INSERT INTO media_jobs(seq,idx,kind,url,retry_at) VALUES(?,?,?,?,?)",
                                (seq, i, obj["type"], obj["url"], int(time.time())),
                            )
                    db.execute(
                        "INSERT INTO rich_parts VALUES(?,?)",
                        (seq, json.dumps(content, ensure_ascii=False)),
                    )
                db.execute(
                    """DELETE FROM messages WHERE seq <=
                    (SELECT seq FROM messages ORDER BY seq DESC LIMIT 1 OFFSET ?)""",
                    (KEEP_TOTAL,),
                )
            return wrote

    @staticmethod
    def _put_media(db, seq, index, mime, blob):
        if not blob or len(blob) > 8 * 1024 * 1024:
            return
        db.execute(
            "INSERT OR IGNORE INTO media VALUES(?,?,?,?,?)",
            (seq, index, mime, len(blob), blob),
        )
        used = (
            db.execute("SELECT sum(size) FROM media INDEXED BY media_usage").fetchone()[
                0
            ]
            or 0
        )
        if used > MAX_MEDIA:
            for row in db.execute(
                "SELECT seq,idx,size FROM media INDEXED BY media_usage ORDER BY seq,idx"
            ).fetchall():
                db.execute("DELETE FROM media WHERE seq=? AND idx=?", (row[0], row[1]))
                used -= row[2]
                if used <= MAX_MEDIA:
                    break

    def original(self, scope: Scope, seq: int) -> dict | None:
        with self.connection() as db:
            raw = db.execute(
                f"""SELECT o.seq,o.text,o.segments,o.image,o.quote_text,r.ts AS recalled_at FROM originals o JOIN messages USING(seq) JOIN recalled r USING(seq) WHERE {MATCH} AND o.seq=?""",
                (*scope, seq),
            ).fetchone()
            if not raw:
                return None
            result = dict(raw)
            result["parts"] = json.loads(result.pop("segments") or "[]")
            for (idx,) in db.execute("SELECT idx FROM media WHERE seq=?", (seq,)):
                if idx < len(result["parts"]):
                    item = result["parts"][idx]
                    item["media"] = True
                    item["archive"] = True
                    item.pop("url", None)
            return result

    def media(self, scope: Scope, seq: int, index: int, archived: bool = False):
        """Return cached metadata only; bytes are read lazily by ``media_bytes``.

        ``archived`` selects the recalled-message store. It is not an
        authorization check; callers must verify the operator separately.
        """
        with self.connection() as db:
            return db.execute(
                f"""SELECT mime,size FROM media JOIN messages USING(seq)
                WHERE {MATCH} AND seq=? AND idx=?
                AND EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq)=?""",
                (*scope, seq, index, int(archived)),
            ).fetchone()

    def media_bytes(self, scope: Scope, seq: int, index: int, archived: bool = False):
        """Load one cached payload after the caller has already authorized the scope.

        Same contract as :meth:`media`: scope isolation only, no admin check.
        """
        with self.connection() as db:
            return db.execute(
                f"""SELECT content FROM media JOIN messages USING(seq)
                WHERE {MATCH} AND seq=? AND idx=?
                AND EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq)=?""",
                (*scope, seq, index, int(archived)),
            ).fetchone()

    def media_jobs(self, limit: int = 8) -> list[dict]:
        with self.connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT seq,idx,kind,url,attempts FROM media_jobs WHERE retry_at<=? ORDER BY retry_at,seq,idx LIMIT ?",
                    (int(time.time()), limit),
                )
            ]

    def finish_media(self, job: dict, media: dict | None) -> None:
        # A late download must never revive a deleted message or overwrite a newer task.
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            key = (job["seq"], job["idx"], job["attempts"])
            if not db.execute(
                "SELECT 1 FROM media_jobs WHERE seq=? AND idx=? AND attempts=?", key
            ).fetchone():
                return
            if not media and job["attempts"] < 3:
                delay = (15, 60, 300)[job["attempts"]]
                db.execute(
                    "UPDATE media_jobs SET retry_at=?,attempts=attempts+1 WHERE seq=? AND idx=? AND attempts=?",
                    (int(time.time()) + delay, *key),
                )
                return
            if media:
                self._put_media(
                    db, job["seq"], job["idx"], media["mime"], media["blob"]
                )
                # Do not keep a temporary CDN address after the payload is cached.
                for table in ("rich_parts", "originals"):
                    row = db.execute(
                        f"SELECT segments FROM {table} WHERE seq=?", (job["seq"],)
                    ).fetchone()
                    if row and row[0]:
                        items = json.loads(row[0])
                        idx = job["idx"]
                        if idx < len(items) and items[idx].get("url") == job["url"]:
                            items[idx].pop("url", None)
                            db.execute(
                                f"UPDATE {table} SET segments=? WHERE seq=?",
                                (json.dumps(items, ensure_ascii=False), job["seq"]),
                            )
            db.execute(
                "DELETE FROM media_jobs WHERE seq=? AND idx=? AND attempts=?", key
            )

    def set_roles(self, scope: Scope, roles: dict[str, str]) -> int:
        """回填已核实的群内身份。只接受 owner/admin/member，其余一律忽略。"""
        valid = {
            member: role
            for member, role in roles.items()
            if role in ("owner", "admin", "member") and isinstance(member, str) and member
        }
        if not valid:
            return 0
        changed = 0
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            for member, role in valid.items():
                changed += db.execute(
                    f"""UPDATE messages SET role=? WHERE {MATCH} AND sender=?
                    AND self=0 AND role<>?""",
                    (*scope, member, role),
                ).rowcount
            return changed

    def mention_names(self, scope: Scope, peers: list[str]) -> dict:
        with self.connection() as db:
            result = {}
            for peer in peers:
                row = db.execute(
                    f"SELECT name FROM messages WHERE {MATCH} AND sender=? AND self=0 ORDER BY seq DESC LIMIT 1",
                    (*scope, peer),
                ).fetchone()
                if row:
                    result[peer] = row[0] or peer
            return result

    def last_incoming(self, scope: Scope) -> str:
        with self.connection() as db:
            row = db.execute(
                f"SELECT msg_id FROM messages WHERE {MATCH} AND self=0 AND msg_id<>'' ORDER BY seq DESC LIMIT 1",
                scope,
            ).fetchone()
            return row[0] if row else ""

    def mark_read(self, scope: Scope, seq: int) -> bool:
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                f"SELECT 1 FROM messages WHERE {MATCH} AND seq=?", (*scope, seq)
            ).fetchone():
                return False
            db.execute(
                f"UPDATE messages SET unread=0 WHERE {MATCH} AND seq<=? AND unread=1",
                (*scope, seq),
            )
            return True

    def history(
        self, scope: Scope, limit: int = 50, replies: bool = False, around: int = 0
    ) -> list[dict]:
        extra = " AND reply_to_me=1" if replies else ""
        with self.connection() as db:
            bind = list(scope)
            if around:
                if not db.execute(
                    f"SELECT 1 FROM messages WHERE {MATCH} AND seq=?", (*scope, around)
                ).fetchone():
                    return []
                upper = db.execute(
                    f"SELECT max(seq) FROM (SELECT seq FROM messages WHERE {MATCH} AND seq>=? ORDER BY seq LIMIT ?)",
                    (*scope, around, max(1, min(KEEP_PER_CHAT, limit) // 2)),
                ).fetchone()[0]
                extra += " AND messages.seq<=?"
                bind.append(upper)
            items = [
                dict(row)
                for row in db.execute(
                    f"""SELECT messages.*, segments, EXISTS(SELECT 1 FROM private_targets WHERE seq=messages.seq) can_private,
                        EXISTS(SELECT 1 FROM recalled WHERE seq=messages.seq) recalled,
                        CASE WHEN quote_id<>'' THEN (SELECT max(q.seq) FROM messages q WHERE q.bot=messages.bot AND q.kind=messages.kind AND q.chat=messages.chat AND (q.msg_id=messages.quote_id OR q.ref_id=messages.quote_id) AND q.seq<messages.seq) END quote_seq,
                        (SELECT group_concat(idx) FROM media WHERE seq=messages.seq) cached
                        FROM messages LEFT JOIN rich_parts USING(seq)
                        WHERE {MATCH}{extra} ORDER BY seq DESC LIMIT ?""",
                    (*bind, max(1, min(limit, KEEP_PER_CHAT))),
                )
            ]
        for item in items:
            for key in ("image", "self", "unread", "reply_to_me", "recalled"):
                item[key] = bool(item[key])
            item["quotable"] = bool(item["ref_id"])
            item["parts"] = json.loads(item.pop("segments") or "[]")
            cached = set((item.pop("cached") or "").split(","))
            for idx, part in enumerate(item["parts"]):
                if str(idx) in cached:
                    part["media"] = True
                    part.pop("url", None)
        return items

    def chats(self, kind: str, bot: str, limit: int) -> list[dict]:
        with self.connection() as db:
            # wb_preferences 由 workbench 按需创建；列也可能尚未迁移。
            # 这里按实际表结构拼表达式，避免在未启用工作台时直接报错。
            has_prefs = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wb_preferences'"
                ).fetchone()
            )
            cols = (
                {row[1] for row in db.execute("PRAGMA table_info(wb_preferences)")}
                if has_prefs
                else set()
            )
            takeover = (
                "coalesce(w.takeover,0) AS takeover"
                if "takeover" in cols
                else "0 AS takeover"
            )
            until = (
                "coalesce(w.until_ts,0) AS takeover_until"
                if "until_ts" in cols
                else "0 AS takeover_until"
            )
            pinned = (
                "coalesce(w.pinned,0) AS pinned" if "pinned" in cols else "0 AS pinned"
            )
            note = "coalesce(w.note,'') AS note" if "note" in cols else "'' AS note"
            prefs_join = (
                "LEFT JOIN wb_preferences w USING(bot,kind,chat)" if has_prefs else ""
            )
            return [
                dict(r)
                for r in db.execute(
                    f"""WITH grouped AS (
                SELECT bot,kind,chat,max(seq) latest, max(CASE WHEN title<>'' AND (kind<>'private' OR (trim(title)<>'' AND lower(trim(title)) NOT IN (lower(chat),'unknown','null','none'))) THEN seq END) named,
                    max(CASE WHEN reply_to_me THEN seq END) replied,
                    count(*) msg_count, sum(unread) unread, sum(unread*reply_to_me) replies,
                    max(ref_id<>'') has_ref FROM messages
                WHERE (?='all' OR kind=?) AND (?='' OR bot=?) GROUP BY bot,kind,chat
                ), ranked AS (SELECT grouped.*, {pinned},{note},{until},{takeover} FROM grouped {prefs_join} ORDER BY pinned DESC,latest DESC LIMIT ?)
                SELECT m.bot,m.chat openid,m.kind,coalesce(n.title,'') name,m.ts last_ts,
                    m.self AS last_self,
                    EXISTS(SELECT 1 FROM rich_parts WHERE seq=m.seq) AS has_parts,
                    EXISTS(SELECT 1 FROM rich_parts WHERE seq=r.seq) AS reply_has_parts,
                    m.name last_name,substr(coalesce(nullif(m.text,''),CASE WHEN m.image THEN '[图片]' ELSE '[消息]' END),1,120) last_text,
                    CASE WHEN r.seq IS NULL THEN '' ELSE substr(coalesce(nullif(r.text,''),'[回复]'),1,120) END last_reply,
                    g.pinned,g.note,g.takeover_until,g.takeover,g.unread,g.replies,g.has_ref,g.msg_count FROM ranked g
                JOIN messages m ON m.seq=g.latest LEFT JOIN messages n ON n.seq=g.named
                LEFT JOIN messages r ON r.seq=g.replied ORDER BY g.pinned DESC,g.latest DESC""",
                    (kind, kind, bot, bot, limit),
                )
            ]

    def delete_chat(self, scope: Scope) -> dict:
        """Remove one conversation's local records.

        Messages cascade to rich_parts / media / media_jobs / recalled /
        originals / private_targets / delivered / wb_favorites. Session
        preferences (pin, note, takeover) are dropped too, so a deleted chat
        never reappears as a ghost entry. Only this plugin's own database is
        touched; the AstrBot history and the QQ side are left alone.
        """
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            media = db.execute(
                f"""SELECT coalesce(sum(size),0) FROM media JOIN messages USING(seq)
                WHERE {MATCH}""",
                (*scope,),
            ).fetchone()[0]
            rows = db.execute(
                f"DELETE FROM messages WHERE {MATCH}", (*scope,)
            ).rowcount
            prefs = db.execute(
                "DELETE FROM wb_preferences WHERE bot=? AND kind=? AND chat=?",
                (*scope,),
            ).rowcount
            return {"messages": rows, "media_bytes": int(media or 0), "preferences": prefs}

    def stats(self) -> dict:
        with self.connection() as db:
            result = dict(
                db.execute("""SELECT count(*) total,coalesce(min(ts),0) first_ts,coalesce(max(ts),0) last_ts,
                (SELECT count(*) FROM (SELECT DISTINCT bot,chat FROM messages WHERE kind='group')) groups_count FROM messages""").fetchone()
            )
            from .archive import storage_totals

            result.update(storage_totals(self))
            result["message_limit"] = KEEP_TOTAL
            result["media_limit"] = MAX_MEDIA
            result["idle_hours"] = IDLE_SECONDS // 3600
            result["groups"] = result.pop("groups_count")
            result["bots"] = [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT bot FROM messages WHERE bot<>'' ORDER BY bot"
                )
            ]
            return result
