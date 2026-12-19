"""Detail fetching for the rows that will actually be rendered.

Both modes split "recall" from "details":

* ``name``: the recall row already carries the ``torrents`` columns (same heap
  page), so only the ``torrent_contents`` aggregate is fetched here;
* ``fts``: the recall is deliberately minimal (``info_hash`` + ``rank``) so the
  sort never has to carry wide columns, and the details for the visible rows are
  fetched afterwards.

Calling this for the whole pool instead of one page is what made `纪录片` take
40 s (docs §6.7.34): 2,000 hashes mean 2,000 random heap lookups.  The hash list
is sorted before the query for the same reason -- an unsorted ``ANY(array)``
sends the index scan bouncing across the table (2,001 hashes: 48 s -> 39 ms).
"""

from __future__ import annotations

import json

import asyncpg

from .models import Hit

TORRENTS_SQL = """\
SELECT info_hash, name, size, extension, files_count, files_status, private,
       created_at, updated_at
FROM torrents
WHERE info_hash = ANY($1::bytea[])
"""

CONTENT_META_SQL = """\
SELECT info_hash,
       array_agg(DISTINCT content_type) FILTER (WHERE content_type IS NOT NULL) AS types,
       max(seeders)          AS seeders,
       max(leechers)         AS leechers,
       max(video_resolution) AS video_resolution,
       max(video_source)     AS video_source,
       max(video_codec)      AS video_codec,
       max(video_modifier)   AS video_modifier,
       max(languages::text)  AS languages
FROM torrent_contents
WHERE info_hash = ANY($1::bytea[])
GROUP BY info_hash
"""


async def fetch_torrents(conn: asyncpg.Connection, hits: list[Hit]) -> None:
    """Fill the ``torrents`` columns (only needed by mode fts)."""
    if not hits:
        return
    # sorted, because an unsorted ANY(array) makes the pkey/index scans jump
    # around the table; measured on 2,001 hashes: 48 s -> 39 ms (§6.7.39)
    rows = await conn.fetch(TORRENTS_SQL, sorted(h.info_hash for h in hits))
    by_hash = {bytes(r["info_hash"]): r for r in rows}
    for h in hits:
        r = by_hash.get(h.info_hash)
        if r is None:
            continue
        h.name = r["name"]
        h.size = r["size"]
        h.extension = r["extension"]
        h.files_count = r["files_count"]
        h.files_status = None if r["files_status"] is None else str(r["files_status"])
        h.private = r["private"]
        h.created_at = r["created_at"]
        h.updated_at = r["updated_at"]


async def fetch_meta(conn: asyncpg.Connection, hits: list[Hit]) -> None:
    """Fill classification / seeders / video / languages from torrent_contents."""
    if not hits:
        return
    rows = await conn.fetch(CONTENT_META_SQL, sorted(h.info_hash for h in hits))
    meta = {bytes(r["info_hash"]): r for r in rows}
    for h in hits:
        m = meta.get(h.info_hash)
        if m is None:
            continue
        h.content_types = sorted(m["types"] or [])
        h.seeders = m["seeders"]
        h.leechers = m["leechers"]
        h.video_resolution = m["video_resolution"]
        h.video_source = m["video_source"]
        h.video_codec = m["video_codec"]
        h.video_modifier = m["video_modifier"]
        if m["languages"]:
            try:
                h.languages = json.loads(m["languages"])
            except ValueError:
                h.languages = m["languages"]


async def enrich(conn: asyncpg.Connection, hits: list[Hit], mode: str) -> None:
    """Everything the renderer needs that the recall did not already return."""
    if not hits:
        return
    if mode == "fts":
        # the fts recall only selects info_hash + rank
        await fetch_torrents(conn, hits)
    await fetch_meta(conn, hits)
