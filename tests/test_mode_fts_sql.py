from bmsearch import mode_fts, parse


def test_mode_fts_sql_shape():
    sql = mode_fts.SQL
    upper = sql.upper()
    # ranking happens on torrent_contents and the sort stays: that is what makes
    # the order global relevance (docs §3.2)
    assert "TS_RANK_CD(TC.TSV" in upper
    assert "ORDER BY RANK DESC, TC.INFO_HASH" in upper
    # minimal projection: wide columns would travel through the sort
    assert "LANGUAGES" not in upper and "VIDEO_RESOLUTION" not in upper
    # torrents is joined afterwards, for the visible rows only (enrich.py)
    assert "JOIN TORRENTS" not in upper
    # no window function, no count(*)
    assert "OVER (" not in upper
    assert "COUNT(" not in upper


def test_mode_fts_recall_returns_ids_and_rank_only():
    import asyncio

    class C:
        async def fetch(self, sql, *args):
            return [
                {"info_hash": b"" * 20, "rank": 0.1},
                {"info_hash": b"" * 20, "rank": 0.9},
            ]

    hits, truncated = asyncio.run(mode_fts.recall(C(), parse.parse("example"), 10))
    assert [h.rank for h in hits] == [0.1, 0.9]      # order comes from SQL
    assert all(h.name == "" and h.size == 0 for h in hits)
    assert truncated is False


def test_mode_fts_tsquery_is_quoted_and_and_only():
    parsed = parse.parse("The Example 1999")
    text = mode_fts.tsquery_text(parsed)
    assert text == '"the" "example" "1999"'
    assert " OR " not in text
    assert " -" not in text


def test_mode_fts_tsquery_ignores_quotes():
    parsed = parse.parse('"The Example" 1999')
    # quotes are punctuation (§2.1), so this is just three AND words
    assert mode_fts.tsquery_text(parsed) == '"the" "example" "1999"'


def test_mode_fts_tsquery_dedupes():
    parsed = parse.parse("example example 1999")
    assert mode_fts.tsquery_text(parsed) == '"example" "1999"'


def test_mode_fts_tsquery_negation():
    parsed = parse.parse("example 1999 -cam -ts")
    assert mode_fts.tsquery_text(parsed) == '"example" "1999" -"cam" -"ts"'


def test_mode_fts_tsquery_negation_words():
    parsed = parse.parse("example -sample -trailer")
    assert mode_fts.tsquery_text(parsed) == '"example" -"sample" -"trailer"'


def test_mode_fts_negation_not_a_duplicate_of_positive():
    parsed = parse.parse("example -example 1999")
    assert mode_fts.tsquery_text(parsed) == '"example" "1999"'


def test_mode_fts_sql_has_no_ddl():
    upper = mode_fts.SQL.upper()
    for stmt in ("CREATE TABLE", "CREATE INDEX", "ALTER TABLE", "DROP TABLE", "DROP INDEX", "BEGIN;"):
        assert stmt not in upper
