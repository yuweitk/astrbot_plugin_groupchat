"""Summaries derived exclusively from the local console journal."""

from __future__ import annotations

from .store import Journal


def storage_totals(log: Journal) -> dict:
    with log.connection() as db:
        sources = {
            r[0]: r[1]
            for r in db.execute("SELECT source,count(*) FROM messages GROUP BY source")
        }
        return {
            "by_kind": {
                r[0]: r[1]
                for r in db.execute("SELECT kind,count(*) FROM messages GROUP BY kind")
            },
            "by_source": sources,
            "media_bytes": db.execute(
                "SELECT coalesce(sum(size),0) FROM media INDEXED BY media_usage"
            ).fetchone()[0],
            "media_pending": db.execute("SELECT count(*) FROM media_jobs").fetchone()[
                0
            ],
        }
