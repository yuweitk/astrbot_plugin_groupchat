"""Bounded, cancellable media delivery for the plugin page.

Only locally cached payloads or whitelisted QQ media URLs are served. Range
requests are honoured for cached bytes so audio and video can seek.
"""
from __future__ import annotations

import re
from typing import Any, Iterator

_RANGE = re.compile(r"^bytes=(\d{0,15})-(\d{0,15})$")
CHUNK = 64 * 1024


def parse_range(header: str | None, total: int) -> tuple[int, int] | None:
    """Return an inclusive (start, end) pair, or None when the whole file is requested.

    Raises ValueError for a syntactically valid but unsatisfiable range.
    """
    if not header:
        return None
    match = _RANGE.fullmatch(header.strip())
    if not match:
        return None  # Multi-range or other units: fall back to the full body.
    raw_start, raw_end = match.group(1), match.group(2)
    if not raw_start and not raw_end:
        return None
    if not raw_start:  # suffix range: last N bytes
        length = int(raw_end)
        if length <= 0 or total <= 0:
            raise ValueError("range")
        return max(0, total - length), total - 1
    start = int(raw_start)
    end = int(raw_end) if raw_end else total - 1
    if start >= total or end < start:
        raise ValueError("range")
    return start, min(end, total - 1)


def chunks(data: bytes, start: int, end: int) -> Iterator[bytes]:
    view = memoryview(data)[start : end + 1]
    for offset in range(0, len(view), CHUNK):
        yield bytes(view[offset : offset + CHUNK])


def content_disposition(name: str) -> str:
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", name or "media")[:120] or "media"
    ascii_name = safe.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{_quote(safe)}"


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")
