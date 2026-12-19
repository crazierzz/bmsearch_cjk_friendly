import pytest

from bmsearch import cli


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """Any accidental connection in these tests is a failure, not a hang."""

    async def boom(*args, **kwargs):
        raise AssertionError("these paths must not touch the database")

    monkeypatch.setattr(cli.db, "connect", boom)
    monkeypatch.setenv("BMSEARCH_DSN", "postgresql://nobody@127.0.0.1:1/none")


def test_mode_required():
    assert cli.main([]) == 2


def test_help_exits_zero():
    assert cli.main(["--help"]) == 0


def test_missing_mode_exits_2():
    assert cli.main(["example"]) == 2


def test_empty_query_exits_2():
    assert cli.main(["--mode", "name"]) == 2


def test_fts_rejects_cjk_before_connecting():
    assert cli.main(["--mode", "fts", "国配"]) == 2


def test_min_length_exits_2():
    assert cli.main(["--mode", "name", "红"]) == 2


def test_plus_prefix_exits_2():
    assert cli.main(["--mode", "name", "example", "+1999"]) == 2


def test_only_negative_exits_2():
    assert cli.main(["--mode", "name", "-sample"]) == 2


def test_show_bad_hash_exits_2():
    assert cli.main(["show", "not-a-hash"]) == 2


def test_show_rejects_magnet_exits_2():
    magnet = "magnet:?xt=urn:btih:" + "ab" * 20
    assert cli.main(["show", magnet]) == 2


def test_unknown_mode_exits_2():
    with pytest.raises(SystemExit) as err:
        cli.main(["--mode", "bogus", "x"])
    assert err.value.code == 2


def test_work_interactive_returns_the_whole_list():
    """Regression: the pager must slice the full list, not the first page.

    Previously _work handed back only page 1, so the footer said "page 1/33"
    while pressing `n` answered "已是最后一页".
    """
    import asyncio

    from bmsearch import config, mode_name, parse
    from bmsearch.models import Hit

    hits = [Hit(info_hash=bytes([i]) * 20, name=f"国配{i}", size=i, score=1.0) for i in range(25)]
    result = mode_name.NameResult(
        sorted_hits=hits, recalled=25, dropped=0, excluded=0, truncated=False
    )

    async def fake_recall(conn, parsed, pool):
        return result

    async def fake_enrich(conn, rows, mode):
        return None

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(cli.mode_name, "recall", fake_recall)
    monkeypatch.setattr(cli.enrich, "enrich", fake_enrich)
    try:
        cfg = config.Config()
        rows, info = asyncio.run(
            cli._work(None, "name", parse.parse("国配"), cfg, 10, True, "SQL", ())
        )
        assert len(rows) == 25        # the whole pool, for the pager and --json
        assert info.total == 25
        assert info.shown == 10       # a non-interactive run prints ten
    finally:
        monkeypatch.undo()


def test_show_timeout_is_15s():
    """Single source of truth: show uses 15 s per statement."""
    from bmsearch import config, db

    assert config.SHOW_TIMEOUT_MS == 15_000
    assert db.SHOW_TIMEOUT_MS == config.SHOW_TIMEOUT_MS


def test_mode_timeout_defaults():
    """fts allows a cold page (~130 s); name gets 45 s."""
    from bmsearch import config, db

    assert db.TIMEOUTS["fts"] == 240_000
    assert db.TIMEOUTS["name"] == 45_000
    assert config.DEFAULT_TIMEOUT_NAME_MS == 45_000
    assert config.DEFAULT_TIMEOUT_FTS_MS == 240_000
    cfg = config.Config()
    assert cfg.timeout_ms("name") == 45_000
    assert cfg.timeout_ms("fts") == 240_000


def test_tracer_prints_every_statement_with_its_plan(capsys):
    """--explain wraps the connection so no statement can be forgotten."""
    import asyncio

    from bmsearch import db

    class Raw:
        def __init__(self):
            self.calls = []

        async def fetch(self, sql, *args):
            self.calls.append(sql)
            if sql.lstrip().startswith("EXPLAIN"):
                return [("Seq Scan on torrents  (cost=0.00..1.00 rows=1 width=4)",)]
            return [{"a": 1}]

        async def fetchval(self, sql, *args):
            self.calls.append(sql)
            return 1

    raw = Raw()
    conn = db.TracingConnection(raw)
    asyncio.run(conn.fetch("SELECT info_hash FROM torrents WHERE name = $1", "x"))
    err = capsys.readouterr().err

    assert "SQL  SELECT info_hash FROM torrents WHERE name = $1" in err
    assert "args ('x')" in err
    assert "PLAN" in err and "Seq Scan on torrents" in err
    # the plan came from EXPLAIN (VERBOSE), never ANALYZE (no second execution)
    explain_calls = [c for c in raw.calls if c.lstrip().startswith("EXPLAIN")]
    assert explain_calls == ["EXPLAIN (VERBOSE) SELECT info_hash FROM torrents WHERE name = $1"]


def test_tracer_skips_its_own_session_statements(capsys):
    import asyncio

    from bmsearch import db

    class Raw:
        async def fetchval(self, sql, *args):
            return "1"

    conn = db.TracingConnection(Raw())
    asyncio.run(conn.fetchval("SELECT set_config('statement_timeout', $1, false)", "30000"))
    assert capsys.readouterr().err == ""


def test_tracer_reports_a_failing_plan_and_still_runs(capsys):
    import asyncio

    from bmsearch import db

    class Raw:
        async def fetch(self, sql, *args):
            if sql.lstrip().startswith("EXPLAIN"):
                raise RuntimeError("boom")
            return [{"ok": 1}]

    conn = db.TracingConnection(Raw())
    rows = asyncio.run(conn.fetch("SELECT 1"))
    assert rows == [{"ok": 1}]
    assert "PLAN (unavailable: boom)" in capsys.readouterr().err


def test_explain_takes_no_ranking_counters():
    """The old '--explain' (candidates/elapsed/buffers/feats) is gone."""
    from bmsearch import cli, config, format as fmt, models

    assert not hasattr(models, "Explain")
    assert not hasattr(fmt, "render_explain")
    assert not hasattr(cli.db, "explain_buffers")
    assert hasattr(config.Config(), "explain")
    assert not hasattr(config.Config(), "debug_sql")

    parser = cli.search_parser()
    args = parser.parse_args(["--mode", "name", "--explain", "x"])
    assert args.explain is True
    with pytest.raises(SystemExit):
        parser.parse_args(["--mode", "name", "--debug-sql", "x"])   # renamed


def test_single_dash_words_are_not_swallowed_by_help():
    """`-hevc` used to be parsed as `-h` (help) + value: help screen, exit 0."""
    parser = cli.search_parser()

    # simulate main()'s pre-scan: single-dash tokens are query terms
    argv = ["--mode", "name", "国配", "-hevc", "-hdr", "-h265"]
    negations = [a for a in argv if a.startswith("-") and not a.startswith("--") and a != "-h"]
    assert negations == ["-hevc", "-hdr", "-h265"]
    args = parser.parse_args([a for a in argv if a not in negations])
    assert args.query == ["国配"]

    from bmsearch import parse

    q = parse.parse(" ".join(args.query + negations))
    assert q.negative_words == ["hevc", "hdr", "h265"]
    assert q.positive_words == ["国配"]


def test_fts_truncation_is_not_flagged():
    """fts is relevance-ordered: the cut at --pool needs no warning."""
    import asyncio

    from bmsearch import config, mode_fts, parse
    from bmsearch.models import Hit

    hits = [Hit(info_hash=bytes([i]) * 20, name=f"x{i}", size=1, rank=1.0) for i in range(3)]

    async def fake_recall(conn, parsed, pool, wide=False):
        return hits, True          # "there was more"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(cli.mode_fts, "recall", fake_recall)

    async def fake_enrich(conn, rows, mode):
        return None

    monkeypatch.setattr(cli.enrich, "enrich", fake_enrich)
    try:
        cfg = config.Config()
        _rows, info = asyncio.run(
            cli._work(None, "fts", parse.parse("example"), cfg, 10, False, "SQL", ())
        )
        assert info.page_exhausted is False
    finally:
        monkeypatch.undo()
