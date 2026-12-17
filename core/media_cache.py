"""Bounded cache for expiring, validated QQ media only."""

from __future__ import annotations

import asyncio

import aiohttp

from . import rich


async def fetch(url: str, kind: str) -> dict | None:
    if not url or rich._url(url) != url or kind not in ("image", "audio", "video"):
        return None
    limit = 8 * 1024 * 1024
    timeout = aiohttp.ClientTimeout(total=12, connect=4)
    async with aiohttp.ClientSession(
        timeout=timeout, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()
    ) as session:
        async with session.get(
            url, allow_redirects=False, headers={"Accept-Encoding": "identity"}
        ) as response:
            if response.status != 200 or (response.content_length or 0) > limit:
                return None
            buf = bytearray()
            async for piece in response.content.iter_chunked(65536):
                if len(buf) + len(piece) > limit:
                    return None
                buf.extend(piece)
    return await asyncio.to_thread(rich.media_bytes, bytes(buf), kind)
