"""Mode B: file-name matching over ``torrents`` (§4.2 - §4.4).

Pipeline::

    recall (SQL, ordered, deterministic subset)
      -> verify (drop non-contiguous matches)
      -> rerank (score, total order)
      -> slice page

Every positive term goes into the index recall; nothing is dropped silently.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import asyncpg

from . import enrich as enrich_mod
from . import rerank, verify
from .lang import normalize
from .models import Hit, ParsedQuery

RECALL_SQL = """\
SELECT info_hash, name, size, extension, created_at,
       files_count, files_status, private, updated_at
FROM torrents
WHERE {predicate}
LIMIT ${limit_idx}
"""

@dataclass(slots=True)
class NameResult:
    sorted_hits: list[Hit]
    recalled: int
    dropped: int
    excluded: int
    truncated: bool
    extra: dict = field(default_factory=dict)


def recall_sql(words: list[str]) -> str:
    predicate = "\n  AND ".join(
        f"lower(name) LIKE likequery(${i + 1})" for i in range(len(words))
    )
    return RECALL_SQL.format(predicate=predicate, limit_idx=len(words) + 1)


def dedupe_words(words: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


async def recall(
    conn: asyncpg.Connection,
    parsed: ParsedQuery,
    pool: int,
) -> NameResult:
    """One unordered ``LIMIT pool+1`` query.

    No ``ORDER BY created_at``: sorting by a column without an index forced the
    bitmap scan to read *every* matching row, while the result is truncated to
    ``pool`` anyway (measured 13x slower for common words, see §3.3.6).  The
    displayed order comes from the rerank, which is a total order, so the recall
    order never leaks into the output.  When the intersection is <= pool the set
    is complete (the extra +1 row proves it), so nothing is lost.
    """
    words = dedupe_words(parsed.words)
    sql = recall_sql(words)
    rows = await conn.fetch(sql, *words, pool + 1)
    truncated = len(rows) > pool
    rows = rows[:pool]

    hits = [
        Hit(
            info_hash=r["info_hash"],
            name=r["name"],
            size=r["size"],
            extension=r["extension"],
            created_at=r["created_at"],
            # free: these columns live in the same heap row as the recall
            files_count=r["files_count"],
            files_status=None if r["files_status"] is None else str(r["files_status"]),
            private=r["private"],
            updated_at=r["updated_at"],
        )
        for r in rows
    ]
    kept, dropped, excluded = verify.verify(hits, parsed)

    first_word = parsed.positive_words[0] if parsed.positive_words else ""
    for h in kept:
        normalized = normalize(h.name)
        feats = rerank.features(h.name, normalized, first_word)
        h.feats = feats.as_dict()
        h.score = feats.score

    kept.sort(key=rerank.sort_key)
    return NameResult(
        sorted_hits=kept,
        recalled=len(rows),
        dropped=dropped,
        excluded=excluded,
        truncated=truncated,
    )


async def enrich(conn: asyncpg.Connection, hits: list[Hit]) -> None:
    """Classification + seeders/video/languages for these rows (see enrich.py)."""
    await enrich_mod.fetch_meta(conn, hits)
