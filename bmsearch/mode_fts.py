"""Mode A: full-text search over ``torrent_contents.tsv`` (§3.2).

The SQL shape is mandatory and asserted by tests:

* ranking happens on ``torrent_contents`` only, and the sort stays in SQL: that
  is what makes the order *global* relevance, not "best of the first N rows";
* only ``info_hash`` + ``rank`` are selected -- wide columns would have to travel
  through the sort and force a heap fetch per candidate (see §3.3.6);
* ``torrents`` is joined **not here** but afterwards, for the visible rows only;
* no window function (it would defeat the LIMIT);
* ``info_hash`` is the second sort key so the order is total.
"""

from __future__ import annotations

import asyncpg

from .models import Hit, ParsedQuery

# LIMIT/OFFSET are $1/$2; pool+1 is passed so the extra row proves truncation.
SQL = """WITH q AS (SELECT websearch_to_tsquery('simple', $3) AS tsq),
top AS (
    SELECT tc.info_hash, ts_rank_cd(tc.tsv, q.tsq) AS rank
    FROM torrent_contents tc CROSS JOIN q
    WHERE tc.tsv @@ q.tsq
    ORDER BY rank DESC, tc.info_hash      -- 相关性顺序必须由 SQL 定（§3.2）
    LIMIT $1
    OFFSET $2
)
SELECT info_hash, rank FROM top ORDER BY rank DESC, info_hash;
"""


def tsquery_text(parsed: ParsedQuery) -> str:
    """Build an AND-only tsquery: ``"a" "b" -"c"``.

    Every word is quoted, so nothing can turn into an operator: without the
    quotes ``websearch_to_tsquery`` would read ``or`` as OR and ``-word`` as
    NOT (§3.1).  The one operator we do emit is the ``-`` prefix for negated
    terms, which comes from parsing, not from the user's punctuation.
    """
    positives = _dedupe(parsed.positive_words)
    seen = set(positives)
    negatives = [w for w in _dedupe(parsed.negative_words) if w not in seen]
    return " ".join([f'"{w}"' for w in positives] + [f'-"{w}"' for w in negatives])


def _dedupe(words: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


# ``--json`` returns the whole pool, and building it from 2,001 random
# lookups (enrich) costs ~70 s cold; the single wide statement walks the same
# heap pages in bitmap (physical) order instead.  Two shapes, picked by need.
WIDE_SQL = """WITH q AS (SELECT websearch_to_tsquery('simple', $3) AS tsq),
top AS (
    SELECT tc.info_hash, tc.content_type, tc.content_source, tc.content_id,
           tc.seeders, tc.leechers, tc.published_at, tc.languages,
           tc.video_resolution, tc.video_source, tc.video_codec, tc.video_modifier,
           ts_rank_cd(tc.tsv, q.tsq) AS rank
    FROM torrent_contents tc CROSS JOIN q
    WHERE tc.tsv @@ q.tsq
    ORDER BY rank DESC, tc.info_hash
    LIMIT $1
    OFFSET $2
)
SELECT t.info_hash, t.name, t.size, t.extension, t.files_count, t.files_status,
       t.private, t.created_at, t.updated_at,
       top.content_type, top.content_source, top.content_id,
       top.seeders, top.leechers, top.published_at, top.languages,
       top.video_resolution, top.video_source, top.video_codec, top.video_modifier,
       top.rank
FROM top JOIN torrents t USING (info_hash)
ORDER BY top.rank DESC, top.info_hash;
"""


async def recall(
    conn: asyncpg.Connection,
    parsed: ParsedQuery,
    pool: int,
    wide: bool = False,
) -> tuple[list[Hit], bool]:
    """Fetch up to ``pool`` ids in relevance order; details are fetched later.

    Only ``info_hash`` + ``rank`` are selected.  Carrying the wide columns
    (``languages`` jsonb, ``video_*``, ``seeders``, ...) through the sort forced
    a heap fetch for *every* candidate; joining ``torrents`` in the same
    statement cost ~10,000 pages for 2,001 rows (docs §3.3.6).  The sort itself
    stays -- that is what makes the order *global* relevance (docs §3.2).
    """
    rows = await conn.fetch(WIDE_SQL if wide else SQL, pool + 1, 0, tsquery_text(parsed))
    truncated = len(rows) > pool
    if wide:
        return [_row_to_hit(r) for r in rows[:pool]], truncated
    hits = [Hit(info_hash=r["info_hash"], name="", size=0, rank=r["rank"]) for r in rows[:pool]]
    return hits, truncated


def _row_to_hit(r) -> Hit:
    return Hit(
        info_hash=r["info_hash"],
        name=r["name"],
        size=r["size"],
        extension=r["extension"],
        files_count=r["files_count"],
        files_status=None if r["files_status"] is None else str(r["files_status"]),
        private=r["private"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
        rank=r["rank"],
        content_type=r["content_type"],
        content_source=r["content_source"],
        content_id=r["content_id"],
        seeders=r["seeders"],
        leechers=r["leechers"],
        published_at=r["published_at"],
        languages=r["languages"],
        video_resolution=r["video_resolution"],
        video_source=r["video_source"],
        video_codec=r["video_codec"],
        video_modifier=r["video_modifier"],
        content_types=[r["content_type"]] if r["content_type"] else [],
    )
