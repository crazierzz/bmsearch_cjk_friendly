from bmsearch import mode_name


def test_recall_sql_one_like_per_word():
    sql = mode_name.recall_sql(["国配", "第四季"])
    assert sql.count("lower(name) LIKE likequery(") == 2
    assert "$1" in sql and "$2" in sql and "$3" in sql  # limit is $3
    assert "ORDER BY" not in sql.upper()   # unordered: see docs §3.3.6


def test_recall_sql_phrase_is_recalled_by_word():
    # §4.3: "国配 第四季" must NOT become one LIKE '%国配 第四季%'
    sql = mode_name.recall_sql(["国配", "第四季"])
    assert "likequery($1)\n  AND lower(name) LIKE likequery($2)" in sql


def test_recall_sql_single_word():
    sql = mode_name.recall_sql(["国配"])
    assert sql.count("LIKE likequery(") == 1
    assert "LIMIT $2" in sql


def test_recall_sql_no_window_no_ddl():
    sql = mode_name.recall_sql(["a1", "b2"]).upper()
    for bad in ("OVER (", "CREATE TABLE", "ALTER TABLE", "DROP TABLE", "BEGIN;"):
        assert bad not in sql


def test_dedupe_words():
    assert mode_name.dedupe_words(["a1", "b2", "a1"]) == ["a1", "b2"]


def test_negation_name_recall_only_uses_positive_terms():
    from bmsearch import parse

    parsed = parse.parse("国配 -4K -预告")
    words = mode_name.dedupe_words(parsed.positive_words)
    sql = mode_name.recall_sql(words)
    assert sql.count("LIKE likequery(") == 1
    assert "$2" in sql  # limit
    assert "NOT LIKE" not in sql.upper()


def test_content_meta_sql_is_index_friendly():
    from bmsearch import enrich

    sql = enrich.CONTENT_META_SQL
    assert "info_hash = ANY($1::bytea[])" in sql
    assert "GROUP BY info_hash" in sql
    # same row set as the fts block: classification, seeders, video, languages
    for col in ("content_type", "seeders", "leechers", "video_resolution", "languages"):
        assert col in sql
    assert "ORDER BY" not in sql.upper()


class _FakeConn:
    def __init__(self):
        self.queries = []

    async def fetch(self, sql, args):
        self.queries.append((sql, args))
        return []


def test_enrich_is_one_query_not_n_plus_one():
    """torrents columns ride along with the recall; content meta is one query."""
    import asyncio

    from bmsearch import mode_name
    from bmsearch.models import Hit

    from bmsearch import enrich

    hits = [Hit(info_hash=bytes([i]) * 20, name=f"国配{i}", size=1) for i in range(10)]
    conn = _FakeConn()
    asyncio.run(enrich.fetch_meta(conn, hits))
    assert len(conn.queries) == 1
    sql, args = conn.queries[0]
    assert "ANY($1::bytea[])" in sql and "torrent_contents" in sql
    assert len(args) == 10          # one array argument, not ten round trips


def test_recall_selects_the_torrents_columns_it_needs():
    sql = mode_name.recall_sql(["国配"])
    for col in ("files_count", "files_status", "private", "updated_at"):
        assert col in sql
    # ... so enrich() no longer has to look torrents up again
    assert not hasattr(mode_name, "DETAIL_SQL")


def test_brief_params():
    from bmsearch import db

    assert db.brief_params(("国配", 2001)) == "('国配', 2001)"
    assert db.brief_params(([b"x" * 20] * 5,)) == "(<5 items>)"
    assert db.brief_params((b"x" * 20,)) == "(<20 bytes>)"
