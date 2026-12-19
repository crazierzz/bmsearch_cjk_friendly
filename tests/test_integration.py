"""Integration tests against a live bitmagnet database.

They are skipped unless ``BMSEARCH_DSN`` is set::

    BMSEARCH_DSN=postgresql://postgres:postgres@host:5432/bitmagnet pytest tests/test_integration.py

They only run read-only statements and are designed to finish in seconds
(nothing here scans the big tables without an index).
"""

from __future__ import annotations

import asyncio
import os
import time

import asyncpg
import pytest

from bmsearch import db, mode_name

DSN = os.environ.get("BMSEARCH_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="BMSEARCH_DSN not set")


def run(coro):
    return asyncio.run(coro)


def test_application_name_and_read_only():
    async def main():
        conn = await db.connect(DSN, 5_000)
        try:
            name = await conn.fetchval("SHOW application_name")
            ro = await conn.fetchval("SHOW transaction_read_only")
            timeout = await conn.fetchval("SHOW statement_timeout")
            assert name == "bmsearch"
            assert ro == "on"
            assert timeout == "5s"
        finally:
            await conn.close()

    run(main())


def test_no_long_transaction():
    async def main():
        conn = await db.connect(DSN, 30_000)
        pid = conn.get_server_pid()
        probe = await db.control_connection(DSN)
        try:
            await conn.fetchval("SELECT count(*) FROM (SELECT 1) x")
            # the probe must ask about *another* backend: a connection asking
            # about itself always sees state='active'
            state = await probe.fetchval(
                "SELECT state FROM pg_stat_activity WHERE pid = $1", pid
            )
            assert state == "idle"  # never 'idle in transaction'
        finally:
            await probe.close()
            await conn.close()

    run(main())


def test_cancel_stops_server_query():
    """§6.5: cancel must stop the backend, not just the client."""

    async def main():
        conn = await db.connect(DSN, 60_000)
        pid = conn.get_server_pid()
        probe = await db.control_connection(DSN)
        task = asyncio.create_task(conn.fetchval("SELECT pg_sleep(30)"))
        await asyncio.sleep(0.5)
        active = await probe.fetchval(
            "SELECT state FROM pg_stat_activity WHERE pid = $1", pid
        )
        assert active == "active"
        ok = await db.cancel_and_verify(DSN, pid)
        assert ok is True
        with pytest.raises(asyncpg.PostgresError):
            await task
        state = await probe.fetchval(
            "SELECT state FROM pg_stat_activity WHERE pid = $1", pid
        )
        assert state in (None, "idle")
        await probe.close()
        await conn.close()

    run(main())


def test_self_check_name_uses_bitmap_index():
    async def main():
        conn = await db.connect(DSN, 5_000)
        try:
            warnings = await db.self_check(conn, "name")
            assert warnings == []
        finally:
            await conn.close()

    run(main())


def test_recall_name_is_fast_and_ordered():
    async def main():
        conn = await db.connect(DSN, 30_000)
        try:
            from bmsearch import parse

            started = time.perf_counter()
            result = await mode_name.recall(conn, parse.parse("国配"), 400)
            elapsed = time.perf_counter() - started
            assert result.recalled > 0
            assert elapsed < 20
            scores = [h.score for h in result.sorted_hits]
            assert scores == sorted(scores, reverse=True)
        finally:
            await conn.close()

    run(main())


def test_show_json_is_serialisable_for_real_rows():
    """Guard against Decimal (sum(size) is numeric) leaking into JSON."""

    async def main():
        import json

        from bmsearch import parse, show

        conn = await db.connect(DSN, 30_000)
        try:
            result = await mode_name.recall(conn, parse.parse("国配"), 5)
            if not result.sorted_hits:
                pytest.skip("no rows for 国配 in this database")
            hit = result.sorted_hits[0]
            data = await show.load(conn, hit.info_hash, 10, True, False)
            assert data is not None
            json.dumps(show.to_json(data, True, 10))
        finally:
            await conn.close()

    run(main())


def test_cjk_parse_and_cheap_name_recall():
    """A CJK word is detected and its name recall stays cheap (a few hundred pages)."""
    import json as _json

    from bmsearch import parse

    assert parse.parse("国配").has_cjk

    async def main():
        conn = await db.connect(DSN, 60_000)
        try:
            await conn.execute("SET max_parallel_workers_per_gather = 0")
            rows = await conn.fetch(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) "
                "SELECT info_hash, name FROM torrents "
                "WHERE lower(name) LIKE likequery($1) LIMIT 2001",
                "国配",
            )
            raw = rows[0][0]
            plan = _json.loads(raw) if isinstance(raw, str) else raw
            nodes, stack = [], [plan[0]["Plan"]]
            while stack:
                node = stack.pop()
                nodes.append(node)
                stack.extend(node.get("Plans") or [])
            blocks = sum(
                int(n.get("Shared Hit Blocks", 0)) + int(n.get("Shared Read Blocks", 0))
                for n in nodes
                if "Scan" in n.get("Node Type", "")
            )
            assert blocks < 600, blocks
        finally:
            await conn.close()

    run(main())
def test_name_mode_timeout_is_45s():
    """The session really gets 45 s, and a per-run override still wins."""

    async def main():
        conn = await db.connect(DSN, db.TIMEOUTS["name"])
        try:
            assert await conn.fetchval("SHOW statement_timeout") == "45s"
            await db.set_timeout(conn, 1_500)
            assert await conn.fetchval("SHOW statement_timeout") == "1500ms"
        finally:
            await conn.close()

    run(main())
