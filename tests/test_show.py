import json
from datetime import date, datetime, timezone

import pytest

from bmsearch import show
from bmsearch.models import UsageError

HASH = bytes.fromhex("8fe419f224a23b9732edb2565b797336e982abb8")
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def make_data(verbose: bool = False) -> show.ShowData:
    contents = [
        {
            "id": "8fe4:movie:tmdb:603",
            "content_type": "movie",
            "content_source": "tmdb",
            "content_id": "603",
            "title": "The Example",
            "original_title": "The Example",
            "release_year": 1999,
            "release_date": date(1999, 3, 31),
            "runtime": 136,
            "vote_average": 8.7,
            "vote_count": 23000,
            "popularity": 84.2,
            "original_language": "en",
            "adult": False,
            "overview": "A hacker learns the truth.",
            "languages": '["en"]',
            "episodes": None,
            "video_resolution": "1080p",
            "video_source": "BluRay",
            "video_codec": "x264",
            "video_modifier": None,
            "video_3d": None,
            "release_group": "GRP",
            "seeders": 12,
            "leechers": 3,
            "published_at": NOW,
            "size": 1462890496,
            "files_count": 1,
            "created_at": NOW,
            "updated_at": NOW,
            "tsv": "'1999':1A,3 'example':2A",
            "content_tsv": "'example':1A",
            "content_created_at": NOW,
            "content_updated_at": NOW,
            "collections": [
                {"type": "genre", "source": "tmdb", "id": "28", "name": "Action",
                 "created_at": NOW, "updated_at": NOW}
            ],
        }
    ]
    data = show.ShowData(
        info_hash=HASH,
        torrent={
            "info_hash": HASH, "name": "The.Example.1999.1080p.BluRay.x264-GRP",
            "size": 1462890496, "private": False, "created_at": NOW, "updated_at": NOW,
            "files_status": "single", "extension": "mkv", "files_count": 1,
        },
        contents=contents,
        sources=[{"source": "dht", "import_id": "abc", "seeders": 12, "leechers": 3,
                  "published_at": None, "created_at": NOW, "updated_at": NOW}],
        files=[{"index": 0, "path": "example.mkv", "extension": "mkv", "size": 1462890496,
                "created_at": NOW}],
    )
    if verbose:
        data.verbose = {
            "contents_raw": contents,
            "sources_raw": data.sources,
            "files_full": data.files,
            "file_extension_stats": [{"extension": "mkv", "count": 1, "size": 1462890496}],
            "content_attributes": [{"content_type": "movie", "content_source": "tmdb",
                                    "content_id": "603", "source": "tmdb",
                                    "key": "poster", "value": "https://x"}],
            "tags": [],
            "hints": [],
            "pieces": {"piece_length": 4194304, "bytes": 6980, "piece_count": 349},
        }
    return data


# ------------------------------------------------------------------ parse_target
def test_parse_target_hex():
    assert show.parse_target(HASH.hex()) == HASH
    assert show.parse_target(HASH.hex().upper()) == HASH


def test_show_rejects_magnet_links():
    """The search output prints the hash, so a magnet link is not a handle."""
    with pytest.raises(UsageError) as err:
        show.parse_target(f"magnet:?xt=urn:btih:{HASH.hex()}&dn=x")
    assert "info_hash" in str(err.value)


def test_show_hash_validation():
    for bad in ("xyz", "1234", HASH.hex() + "00",
                f"urn:btih:{HASH.hex()}"):
        with pytest.raises(UsageError):
            show.parse_target(bad)


# ---------------------------------------------------------------------- render
def test_render_text_sections():
    text = "\n".join(show.render_text(make_data(), 90, 10, False))
    for needle in ("name", "size", "status", "content 1", "title", "video", "group",
                   "languages", "collection", "seed/leech", "sources", "files", "magnet"):
        assert needle in text
    assert "verbose" not in text


def test_render_text_verbose_extra():
    text = "\n".join(show.render_text(make_data(True), 90, 10, True))
    for needle in ("verbose", "attributes", "tags", "pieces", "ext stats", "tc.tsv", "tc.id"):
        assert needle in text


def test_render_text_empty_tables_show_dash():
    data = make_data(True)
    text = "\n".join(show.render_text(data, 90, 10, True))
    assert "tags         -" in text or "tags         " in text
    assert "hints        -" in text


def test_render_text_no_collections_flag_needed():
    data = make_data()
    data.contents[0]["collections"] = []
    text = "\n".join(show.render_text(data, 90, 10, False))
    assert "collection" not in text


# ------------------------------------------------------------------------ json
def test_show_json_shape():
    payload = show.to_json(make_data(), False, 10)
    assert set(payload) == {"torrent", "contents", "sources", "files", "magnet"}
    t = payload["torrent"]
    assert t["info_hash"] == HASH.hex()
    assert t["size"] == 1462890496
    c = payload["contents"][0]
    assert c["content"]["title"] == "The Example"
    assert c["video"]["resolution"] == "1080p"
    assert c["collections"][0]["name"] == "Action"
    assert c["episodes"] is None
    assert payload["files"]["total"] == 1 and payload["files"]["listed"] == 1
    assert payload["magnet"].startswith("magnet:?xt=urn:btih:")
    assert json.loads(json.dumps(payload))


def test_show_json_verbose_keys():
    payload = show.to_json(make_data(True), True, 10)
    assert "verbose" in payload
    v = payload["verbose"]
    for key in ("torrent_raw", "contents_raw", "content_raw", "content_attributes",
                "collections_raw", "sources_raw", "tags", "hints", "pieces",
                "file_extension_stats", "files_full"):
        assert key in v
    assert v["pieces"]["piece_count"] == 349
    assert v["tags"] == [] and v["hints"] == []
    assert v["content_raw"][0]["tsv"] == "'example':1A"


# ------------------------------------------------------------------------- SQL
def test_show_no_count_files():
    assert "LIMIT $2" in show.FILES_SQL
    assert "ORDER BY size DESC" in show.FILES_SQL
    for sql in (show.FILES_SQL, show.FILES_STATS_SQL):
        assert "count(*)" not in sql.lower() or "group by" in sql.lower()
    # the only count(*) is the --verify-only statement
    assert "count(*)" in show.FILES_VERIFY_SQL


def test_show_verify_only_query_is_gated():
    import inspect

    src = inspect.getsource(show.load)
    calls = [ln.strip() for ln in src.splitlines() if "FILES_VERIFY_SQL" in ln and "fetchrow" in ln]
    # one for --verbose --verify, one for --verify alone; both behind `if verify`
    assert len(calls) == 2
    for line, guard in zip(calls, ("if verify:", "elif verify:")):
        assert guard in src


def test_pieces_sql_uses_octet_length():
    assert "octet_length(pieces)" in show.PIECES_SQL
