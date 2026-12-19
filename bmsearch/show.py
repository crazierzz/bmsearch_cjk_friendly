"""``show`` subcommand: one torrent in as much detail as requested (§5.6).

Two levels:

* default  -- everything that helps identify / search the entry again
              (metadata, video tags, collections, sources, top files, magnet);
* --verbose -- adds raw columns, tsvector, attributes, tags/hints/pieces,
              per-extension statistics and a longer file list.

Hard rules from §5.6.4: never ``count(*)`` on ``torrent_files``, always LIMIT
file lists, and treat the three currently-empty tables as empty rather than
broken.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import asyncpg

from . import magnet as magnet_mod
from .format import human_size, seed_line, size_line, wrap_value
from .models import UsageError

HEX40 = re.compile(r"^[0-9a-fA-F]{40}$")

TORRENT_SQL = """\
SELECT info_hash, name, size, private, created_at, updated_at,
       files_status, extension, files_count
FROM torrents WHERE info_hash = $1
"""

CONTENTS_SQL = """\
SELECT tc.id, tc.content_type, tc.content_source, tc.content_id,
       tc.languages, tc.episodes,
       tc.video_resolution, tc.video_source, tc.video_codec, tc.video_modifier,
       tc.video_3d, tc.release_group,
       tc.seeders, tc.leechers, tc.published_at,
       tc.size, tc.files_count, tc.created_at, tc.updated_at, tc.tsv,
       c.title, c.original_title, c.release_year, c.release_date, c.runtime,
       c.vote_average, c.vote_count, c.popularity, c.original_language,
       c.adult, c.overview, c.tsv AS content_tsv,
       c.created_at AS content_created_at, c.updated_at AS content_updated_at
FROM torrent_contents tc
LEFT JOIN content c
       ON c.type = tc.content_type AND c.source = tc.content_source
      AND c.id = tc.content_id
WHERE tc.info_hash = $1
ORDER BY tc.content_type, tc.content_source, tc.content_id
"""

SOURCES_SQL = """\
SELECT source, import_id, seeders, leechers, published_at, created_at, updated_at
FROM torrents_torrent_sources WHERE info_hash = $1 ORDER BY source
"""

COLLECTIONS_SQL = """\
SELECT cc.type, cc.source, cc.id, cc.name, cc.created_at, cc.updated_at
FROM content_collections_content x
JOIN content_collections cc
  ON cc.type = x.content_collection_type
 AND cc.source = x.content_collection_source
 AND cc.id = x.content_collection_id
WHERE x.content_type = $1 AND x.content_source = $2 AND x.content_id = $3
ORDER BY cc.type, cc.name
"""

ATTRIBUTES_SQL = """\
SELECT source, key, value
FROM content_attributes
WHERE content_type = $1 AND content_source = $2 AND content_id = $3
ORDER BY source, key
"""

FILES_SQL = """\
SELECT index, path, extension, size, created_at
FROM torrent_files WHERE info_hash = $1 ORDER BY size DESC LIMIT $2
"""

FILES_STATS_SQL = """\
SELECT extension, count(*) AS n, sum(size)::bigint AS total
FROM torrent_files WHERE info_hash = $1 GROUP BY extension ORDER BY n DESC
"""

FILES_VERIFY_SQL = (
    "SELECT count(*) AS n, coalesce(sum(size), 0)::bigint AS total "
    "FROM torrent_files WHERE info_hash = $1"
)

TAGS_SQL = "SELECT name FROM torrent_tags WHERE info_hash = $1 ORDER BY name"

HINTS_SQL = """\
SELECT content_type, content_source, content_id, title, release_year,
       languages, episodes, video_resolution, video_source, video_codec,
       video_3d, video_modifier, release_group, created_at, updated_at
FROM torrent_hints WHERE info_hash = $1
"""

PIECES_SQL = """\
SELECT piece_length, octet_length(pieces) AS bytes
FROM torrent_pieces WHERE info_hash = $1
"""


def parse_target(target: str) -> bytes:
    """Accept a 40-character hex info_hash (the line printed by every result).

    Magnet links are deliberately *not* accepted: searching prints the hash, so
    the hash is the handle, and a magnet link hides it behind a URL that would
    have to be parsed (~and the dn parameter is not what we look up by).
    """
    text = (target or "").strip()
    if not HEX40.match(text):
        raise UsageError(
            f"not a torrent hash: {target!r}\n"
            f"hint  show needs a 40-character hex info_hash (copy the info_hash line from a search result)"
        )
    return bytes.fromhex(text)


@dataclass(slots=True)
class ShowData:
    info_hash: bytes
    torrent: dict[str, Any]
    contents: list[dict[str, Any]] = field(default_factory=list)
    collections: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    sources: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    verbose: dict[str, Any] = field(default_factory=dict)


async def load(
    conn: asyncpg.Connection,
    info_hash: bytes,
    files_limit: int,
    verbose: bool,
    verify: bool,
) -> ShowData | None:
    row = await conn.fetchrow(TORRENT_SQL, info_hash)
    if row is None:
        return None
    data = ShowData(info_hash=info_hash, torrent=dict(row))

    for r in await conn.fetch(CONTENTS_SQL, info_hash):
        item = dict(r)
        item["collections"] = (
            [
                dict(c)
                for c in await conn.fetch(
                    COLLECTIONS_SQL, r["content_type"], r["content_source"], r["content_id"]
                )
            ]
            if r["content_type"]
            else []
        )
        data.contents.append(item)

    data.sources = [dict(r) for r in await conn.fetch(SOURCES_SQL, info_hash)]
    data.files = [dict(r) for r in await conn.fetch(FILES_SQL, info_hash, files_limit)]

    if verbose:
        v: dict[str, Any] = {}
        v["contents_raw"] = data.contents
        v["sources_raw"] = data.sources
        v["files_full"] = [dict(r) for r in await conn.fetch(FILES_SQL, info_hash, files_limit)]
        v["file_extension_stats"] = [
            {"extension": r["extension"], "count": r["n"], "size": r["total"]}
            for r in await conn.fetch(FILES_STATS_SQL, info_hash)
        ]
        v["content_attributes"] = [
            {"content_type": c["content_type"], "content_source": c["content_source"],
             "content_id": c["content_id"], **dict(a)}
            for c in data.contents
            if c["content_type"]
            for a in await conn.fetch(ATTRIBUTES_SQL, c["content_type"], c["content_source"], c["content_id"])
        ]
        v["tags"] = [r["name"] for r in await conn.fetch(TAGS_SQL, info_hash)]
        v["hints"] = [dict(r) for r in await conn.fetch(HINTS_SQL, info_hash)]
        pieces = await conn.fetchrow(PIECES_SQL, info_hash)
        v["pieces"] = (
            None
            if pieces is None
            else {
                "piece_length": pieces["piece_length"],
                "bytes": pieces["bytes"],
                "piece_count": pieces["bytes"] // 20 if pieces["bytes"] else 0,
            }
        )
        if verify:
            v["verify"] = dict(await conn.fetchrow(FILES_VERIFY_SQL, info_hash))
        data.verbose = v
    elif verify:
        data.verbose = {"verify": dict(await conn.fetchrow(FILES_VERIFY_SQL, info_hash))}
    return data


# --------------------------------------------------------------------- render
def _size_and_private(t: dict) -> str:
    """`size` row for show: same columns as the search blocks, plus `private`."""
    view = SimpleNamespace(
        size=t["size"], extension=t["extension"], files_count=t["files_count"]
    )
    return size_line(view, f"private {'yes' if t['private'] else 'no'}")


def _seed_view(seeders, leechers) -> SimpleNamespace:
    return SimpleNamespace(seeders=seeders, leechers=leechers)


def _iso(value):
    """Timestamps -> RFC 3339 UTC; plain dates (release_date) -> ISO date."""
    from datetime import datetime as _datetime

    from .format import fmt_iso

    if value is None:
        return None
    if isinstance(value, _datetime):
        return fmt_iso(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def render_text(data: ShowData, width: int, files_limit: int, verbose: bool) -> list[str]:
    t = data.torrent
    out: list[str] = []
    out += wrap_value("name", t["name"], width)
    out.append(_size_and_private(data.torrent))
    out.append(f" status       {t['files_status']}")
    out.append(f" added        {t['created_at']:%Y-%m-%d %H:%M}   updated {t['updated_at']:%Y-%m-%d %H:%M}")

    for i, c in enumerate(data.contents, 1):
        out.append("")
        if not c.get("content_type") and not c.get("title"):
            out.append(" content      - (no matched metadata)")
            out.append(
                f" seed/leech   {'-' if c.get('seeders') is None else c['seeders']}"
                f" / {'-' if c.get('leechers') is None else c['leechers']}"
            )
            continue
        out.append(f" content {i}    {c['content_type'] or '-'} / {c['content_source'] or '-'} / {c['content_id'] or '-'}")
        if c.get("title"):
            out.append(f" title        {c['title']}")
        if c.get("original_title") and c.get("original_title") != c.get("title"):
            out.append(f" orig.title   {c['original_title']}")
        meta = []
        if c.get("release_year"):
            meta.append(str(c["release_year"]))
        if c.get("release_date"):
            meta.append(f"({c['release_date']})")
        if c.get("runtime"):
            meta.append(f"{c['runtime']} min")
        if meta:
            out.append(f" release      {' '.join(meta)}")
        score = []
        if c.get("vote_average") is not None:
            votes = c.get("vote_count")
            score.append(f"{c['vote_average']:.1f}" + (f" ({votes} votes)" if votes else ""))
        if c.get("popularity") is not None:
            score.append(f"popularity {c['popularity']:.1f}")
        if c.get("original_language"):
            score.append(f"lang {c['original_language']}")
        if c.get("adult") is not None:
            score.append(f"adult {'yes' if c['adult'] else 'no'}")
        if score:
            out.append(f" votes        {'   '.join(score)}")
        video = " · ".join(
            p for p in (c.get("video_resolution"), c.get("video_source"), c.get("video_codec"), c.get("video_modifier"), c.get("video_3d")) if p
        )
        if video:
            out.append(f" video        {video}")
        if c.get("release_group"):
            out.append(f" group        {c['release_group']}")
        langs = _plain_json(c.get("languages"))
        if langs:
            out.append(f" languages    {langs}")
        episodes = _plain_json(c.get("episodes"))
        if episodes:
            out.append(f" episodes     {episodes}")
        if c.get("overview"):
            out += wrap_value("overview", " ".join(str(c["overview"]).split()), width)
        for col in c.get("collections", []):
            out.append(f" collection   {col['type']} / {col['name']}")
        out.append(
            seed_line(
                _seed_view(c.get("seeders"), c.get("leechers")),
                f"published {c['published_at']:%Y-%m-%d}" if c.get("published_at") else None,
            )
        )
        if verbose:
            out.append(f" tc.id        {c['id']}")
            out.append(f" tc.size      {human_size(c.get('size'))}   files {c.get('files_count') if c.get('files_count') is not None else '-'}")
            out.append(f" tc.tsv       {c['tsv'] or '-'}")
            if c.get("content_tsv") is not None:
                out.append(f" c.tsv        {c['content_tsv'] or '-'}")

    if data.sources:
        out.append("")
        out.append(" sources")
        for s in data.sources:
            bits = [
                f" {s['source']:<12}",
                f"{'-' if s['seeders'] is None else s['seeders']} / {'-' if s['leechers'] is None else s['leechers']}",
            ]
            if s.get("published_at"):
                bits.append(f"published {s['published_at']:%Y-%m-%d}")
            if verbose:
                bits.append(f"import_id {s['import_id'] or '-'}")
                bits.append(f"updated {s['updated_at']:%Y-%m-%d %H:%M}")
            out.append("   ".join(bits))

    out.append("")
    total = t["files_count"] if t["files_count"] is not None else len(data.files)
    if data.files:
        out.append(f" files        total {total} · showing {len(data.files)} by size desc")
        for f in data.files:
            out.append(f"   [{f['index']:>4}] {human_size(f['size']):>10}  {f['path']}")
    else:
        out.append(" files        -")

    if verbose:
        v = data.verbose
        out.append("")
        out.append(" verbose")
        attrs = v.get("content_attributes") or []
        out.append(f" attributes   {len(attrs)}")
        for a in attrs:
            out.append(f"   {a['source']} / {a['key']} = {a['value']}")
        out.append(f" tags         {', '.join(v.get('tags') or []) or '-'}")
        hints = v.get("hints") or []
        out.append(f" hints        {len(hints)}" if hints else " hints        -")
        pieces = v.get("pieces")
        if pieces:
            out.append(
                f" pieces       piece_length {pieces['piece_length']}   "
                f"count {pieces['piece_count']}   bytes {pieces['bytes']}"
            )
        else:
            out.append(" pieces       -")
        stats = v.get("file_extension_stats") or []
        if stats:
            out.append(" ext stats    " + "   ".join(
                f"{s['extension'] or '-'}: {s['count']} ({human_size(s['size'])})" for s in stats
            ))
        else:
            out.append(" ext stats    -")
        if v.get("verify"):
            out.append(
                f" verify       files {v['verify']['n']} (files_count {t['files_count']})   "
                f"sum {human_size(v['verify']['total'])} (size {human_size(t['size'])})"
            )

    out.append("")
    mag = magnet_mod.build_magnet(data.info_hash, t["name"], t["size"])
    out.append(" magnet       " + mag)   # never wrapped: must stay pasteable
    return out


def _plain_json(value):
    import json

    if value is None:
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, list):
        return ", ".join(str(x) for x in value)
    return json.dumps(value, ensure_ascii=False)


def to_json(data: ShowData, verbose: bool, files_limit: int, trackers: list[str] | None = None) -> dict:
    t = data.torrent
    payload: dict[str, Any] = {
        "torrent": {
            "info_hash": data.info_hash.hex(),
            "name": t["name"],
            "size": t["size"],
            "size_human": human_size(t["size"]),
            "files_status": None if t["files_status"] is None else str(t["files_status"]),
            "files_count": t["files_count"],
            "extension": t["extension"],
            "private": t["private"],
            "created_at": _iso(t["created_at"]),
            "updated_at": _iso(t["updated_at"]),
        },
        "contents": [
            {
                "content_type": c["content_type"],
                "content_source": c["content_source"],
                "content_id": c["content_id"],
                "seeders": c["seeders"],
                "leechers": c["leechers"],
                "published_at": _iso(c["published_at"]),
                "video": {
                    "resolution": c["video_resolution"],
                    "source": c["video_source"],
                    "codec": c["video_codec"],
                    "modifier": c["video_modifier"],
                    "3d": c["video_3d"],
                },
                "release_group": c["release_group"],
                "languages": _as_json(c["languages"]),
                "episodes": _as_json(c["episodes"]),
                "content": {
                    "title": c["title"],
                    "original_title": c["original_title"],
                    "release_year": c["release_year"],
                    "release_date": None if c["release_date"] is None else c["release_date"].isoformat(),
                    "runtime": c["runtime"],
                    "vote_average": c["vote_average"],
                    "vote_count": c["vote_count"],
                    "popularity": c["popularity"],
                    "original_language": c["original_language"],
                    "adult": c["adult"],
                    "overview": c["overview"],
                },
                "collections": [
                    {"type": x["type"], "source": x["source"], "id": x["id"], "name": x["name"]}
                    for x in c.get("collections", [])
                ],
            }
            for c in data.contents
        ],
        "sources": [
            {
                "source": s["source"],
                "seeders": s["seeders"],
                "leechers": s["leechers"],
                "published_at": _iso(s["published_at"]),
                "updated_at": _iso(s["updated_at"]),
            }
            for s in data.sources
        ],
        "files": {
            "total": t["files_count"] if t["files_count"] is not None else len(data.files),
            "listed": len(data.files),
            "items": [
                {
                    "index": f["index"],
                    "path": f["path"],
                    "extension": f["extension"],
                    "size": f["size"],
                }
                for f in data.files
            ],
        },
        "magnet": magnet_mod.build_magnet(data.info_hash, t["name"], t["size"], trackers),
    }
    if verbose:
        v = data.verbose
        payload["verbose"] = {
            "torrent_raw": {
                "info_hash": data.info_hash.hex(),
                **{k: _iso(val) if hasattr(val, "isoformat") else val for k, val in t.items() if k != "info_hash"},
            },
            "contents_raw": [
                {k: (_iso(val) if hasattr(val, "isoformat") else val) for k, val in c.items() if k != "collections"}
                for c in (v.get("contents_raw") or [])
            ],
            "content_raw": [
                {
                    "content_type": c["content_type"], "content_source": c["content_source"],
                    "content_id": c["content_id"], "title": c["title"],
                    "original_title": c["original_title"], "release_year": c["release_year"],
                    "release_date": None if c["release_date"] is None else c["release_date"].isoformat(),
                    "runtime": c["runtime"], "popularity": c["popularity"],
                    "vote_average": c["vote_average"], "vote_count": c["vote_count"],
                    "adult": c["adult"], "original_language": c["original_language"],
                    "overview": c["overview"],
                    "created_at": _iso(c["content_created_at"]),
                    "updated_at": _iso(c["content_updated_at"]),
                    "tsv": c["content_tsv"],
                }
                for c in (v.get("contents_raw") or [])
            ],
            "content_attributes": v.get("content_attributes") or [],
            "collections_raw": [
                {
                    "type": x["type"], "source": x["source"], "id": x["id"], "name": x["name"],
                    "created_at": _iso(x["created_at"]), "updated_at": _iso(x["updated_at"]),
                }
                for c in (v.get("contents_raw") or [])
                for x in c.get("collections", [])
            ],
            "sources_raw": [
                {
                    "source": s["source"], "import_id": s["import_id"],
                    "seeders": s["seeders"], "leechers": s["leechers"],
                    "published_at": _iso(s["published_at"]),
                    "created_at": _iso(s["created_at"]), "updated_at": _iso(s["updated_at"]),
                }
                for s in (v.get("sources_raw") or [])
            ],
            "tags": v.get("tags") or [],
            "hints": [
                {k: (_iso(val) if hasattr(val, "isoformat") else val) for k, val in h.items()}
                for h in (v.get("hints") or [])
            ],
            "pieces": v.get("pieces"),
            "file_extension_stats": v.get("file_extension_stats") or [],
            "files_full": [
                {
                    "index": f["index"], "path": f["path"], "extension": f["extension"],
                    "size": f["size"], "created_at": _iso(f["created_at"]),
                }
                for f in (v.get("files_full") or [])
            ],
        }
        if v.get("verify"):
            payload["verbose"]["verify"] = v["verify"]
    return payload


def _as_json(value):
    import json

    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value
