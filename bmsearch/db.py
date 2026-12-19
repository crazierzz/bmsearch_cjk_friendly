"""Connection handling, session settings, timing and cancellation.

Session rules (bmsearch-design.md §6.2 / §6.4 / §6.6.1):

* read-only session, ``statement_timeout`` per mode, ``application_name`` set;
* **no BEGIN, ever** -- every statement autocommits, so no long transaction can
  hold back autovacuum on the live bitmagnet database;
* exactly one query connection; an extra short-lived *control* connection is
  used only to cancel/verify or to read the plan, exactly as §6.5 prescribes.
"""

from __future__ import annotations

import asyncio
import sys
import time

import asyncpg

from .config import SHOW_TIMEOUT_MS
from .models import DbError

TIMEOUTS = {"fts": 240_000, "name": 45_000}
CANCEL_WAIT_S = 2.0

HINTS = {
    "fts": (
        "a cold page takes up to 130 s for a single word; try --timeout-fts 600000 once, "
        "or use a more specific word (e.g. example 1999)"
    ),
    "name": (
        "common tokens (and / the / s01 ...) make pg_bigm expand millions of postings "
        "even when only hundreds of rows match; drop them, or use --mode fts (better for Latin names)"
    ),
    "show": "show looks up a single row by info_hash; a timeout usually means the database is busy writing",
}


async def connect(dsn: str, timeout_ms: int | None = None, trace: bool = False):
    try:
        conn = await asyncpg.connect(dsn, server_settings={"application_name": "bmsearch"})
    except (OSError, asyncpg.PostgresError, asyncio.TimeoutError, ValueError) as exc:
        raise DbError(f"connection failed: {exc}", hint="check --dsn / BMSEARCH_DSN") from exc
    if timeout_ms is not None:
        await configure(conn, timeout_ms)
    return TracingConnection(conn) if trace else conn


async def configure(conn: asyncpg.Connection, timeout_ms: int) -> None:
    """Session settings.  ``set_config`` is used because ``SET x = $1`` is invalid SQL."""
    await conn.execute(
        "SELECT set_config('statement_timeout', $1, false),"
        "       set_config('default_transaction_read_only', 'on', false),"
        "       set_config('work_mem', '64MB', false),"
        "       set_config('application_name', 'bmsearch', false)",
        str(int(timeout_ms)),
    )


async def set_timeout(conn: asyncpg.Connection, timeout_ms: int) -> None:
    await conn.execute("SELECT set_config('statement_timeout', $1, false)", str(int(timeout_ms)))


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, asyncpg.exceptions.QueryCanceledError) and "statement timeout" in str(exc)


def as_db_error(exc: BaseException, mode: str, timeout_ms: int | None = None) -> DbError:
    if isinstance(exc, DbError):
        return exc
    if _is_timeout(exc):
        used = timeout_ms if timeout_ms is not None else TIMEOUTS.get(mode, SHOW_TIMEOUT_MS)
        return DbError(
            f"query canceled: statement_timeout exceeded ({used} ms)",
            hint=HINTS.get(mode),
            timed_out=True,
        )
    if isinstance(exc, asyncpg.exceptions.QueryCanceledError):
        return DbError("query canceled by server (pg_cancel_backend)", hint=HINTS.get(mode))
    if isinstance(exc, (OSError, asyncpg.PostgresError, asyncio.TimeoutError)):
        return DbError(f"database error: {exc}", hint=HINTS.get(mode))
    raise exc


async def fetch_timed(conn: asyncpg.Connection, sql: str, *args):
    """Run ``sql`` and return ``(rows, elapsed_seconds)``."""
    started = time.perf_counter()
    rows = await conn.fetch(sql, *args)
    return rows, time.perf_counter() - started


async def fetchval_timed(conn: asyncpg.Connection, sql: str, *args):
    started = time.perf_counter()
    value = await conn.fetchval(sql, *args)
    return value, time.perf_counter() - started


def brief_params(params) -> str:
    """Compact repr for --explain: a 356-element hash array must not be dumped."""
    out = []
    for p in params:
        if isinstance(p, (list, tuple)):
            out.append(f"<{len(p)} items>")
        elif isinstance(p, (bytes, bytearray)):
            out.append(f"<{len(p)} bytes>")
        else:
            out.append(repr(p))
    return "(" + ", ".join(out) + ")"


NOISE = ("EXPLAIN ", "SHOW ", "SET ")


class TracingConnection:
    """--explain: print every statement and its plan before running it.

    Wrapping the connection (instead of instrumenting call sites) means no
    statement can be forgotten -- the previous version only showed the ones we
    remembered to instrument, which is exactly how a 356-hash enrich stayed
    invisible behind a cheap-looking recall plan.  ``EXPLAIN`` runs without
    ``ANALYZE``, so nothing is executed twice.
    """

    def __init__(self, conn: asyncpg.Connection) -> None:
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    async def _trace(self, sql: str, args: tuple) -> None:
        head = sql.lstrip()
        if any(head.startswith(prefix) for prefix in NOISE) or "set_config(" in head[:40]:
            return
        print(f"SQL  {sql}", file=sys.stderr)
        print(f"args {brief_params(args)}", file=sys.stderr)
        try:
            lines = await explain_text(self._conn, sql, *args)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break the run
            print(f"PLAN (unavailable: {exc})", file=sys.stderr)
            return
        print("PLAN", file=sys.stderr)
        for line in lines:
            print("     " + line, file=sys.stderr)

    async def fetch(self, sql, *args, **kwargs):
        await self._trace(sql, args)
        return await self._conn.fetch(sql, *args, **kwargs)

    async def fetchrow(self, sql, *args, **kwargs):
        await self._trace(sql, args)
        return await self._conn.fetchrow(sql, *args, **kwargs)

    async def fetchval(self, sql, *args, **kwargs):
        await self._trace(sql, args)
        return await self._conn.fetchval(sql, *args, **kwargs)


async def explain_text(conn: asyncpg.Connection, sql: str, *args) -> list[str]:
    """``EXPLAIN (VERBOSE)`` as plain lines, for ``--explain``.

    Deliberately **without** ANALYZE: the statement is not executed, so even a
    130 s cold fts query returns its plan in milliseconds.  This is a plan dump,
    not a profiler -- it prints no timings and no buffer counts.
    """
    rows = await conn.fetch("EXPLAIN (VERBOSE) " + sql, *args)
    return [r[0] for r in rows]


def backend_pid(conn: asyncpg.Connection) -> int:
    """asyncpg >=0.30 exposes the backend pid synchronously."""
    return conn.get_server_pid()


async def control_connection(dsn: str) -> asyncpg.Connection:
    """Short-lived second connection to the same server (only for cancel/verify)."""
    return await asyncpg.connect(dsn, server_settings={"application_name": "bmsearch-control"})


async def cancel_and_verify(dsn: str, pid: int, *, terminate: bool = False) -> bool:
    """Cancel ``pid`` server-side and wait until it is no longer active (§6.5).

    Returns True when the backend is confirmed idle/absent.  ``terminate=True``
    escalates to ``pg_terminate_backend`` (second Ctrl+C, or cancel ignored).
    """
    control = await control_connection(dsn)
    try:
        fn = "pg_terminate_backend" if terminate else "pg_cancel_backend"
        try:
            await control.fetchval(f"SELECT {fn}($1)", pid)
        except asyncpg.PostgresError:
            pass
        deadline = time.monotonic() + CANCEL_WAIT_S
        while time.monotonic() < deadline:
            state = await control.fetchval(
                "SELECT state FROM pg_stat_activity WHERE pid = $1", pid
            )
            if state in (None, "idle"):
                return True
            await asyncio.sleep(0.1)
        await control.fetchval("SELECT pg_terminate_backend($1)", pid)
        return True
    finally:
        await control.close()


# ------------------------------------------------------------------ self check
EXTENSION_SQL = "SELECT count(*) FROM pg_extension WHERE extname = 'pg_bigm'"
NAME_INDEX_SQL = """SELECT indexdef FROM pg_indexes
WHERE schemaname = current_schema() AND tablename = 'torrents'
  AND indexdef ILIKE '%gin%' AND indexdef ILIKE '%lower(name)%'
"""
FTS_INDEX_SQL = """SELECT indexdef FROM pg_indexes
WHERE schemaname = current_schema() AND tablename = 'torrent_contents'
  AND indexdef ILIKE '%gin%' AND indexdef ILIKE '%tsv%'
"""
FTS_INDEX_NAME = "torrent_contents_content_type_tsv_idx"


async def self_check(conn: asyncpg.Connection, mode: str) -> list[str]:
    """§6.3: confirm the assumptions the design depends on. Catalog-only, no DDL.

    Deliberately *not* plan-based: the planner may pick a seq scan for a cheap
    ``LIMIT 1`` probe while still using the index for the real query, so a plan
    check would produce false alarms.  The catalog tells us what exists.

    * mode name: pg_bigm + ``gin (lower(name) ...)`` missing -> exit 3.
    * mode fts:  missing tsv index is only a speed warning (results stay right).
    """
    if mode == "name":
        if not await conn.fetchval(EXTENSION_SQL):
            raise DbError(
                "pg_bigm extension is not installed",
                hint="mode name needs pg_bigm: run CREATE EXTENSION pg_bigm in the database (this tool never runs DDL)",
            )
        if not await conn.fetch(NAME_INDEX_SQL):
            raise DbError(
                "no gin index on lower(name) found",
                hint="needs a gin (lower(name) gin_bigm_ops) index; this tool does not create indexes",
            )
        return []

    rows = await conn.fetch(FTS_INDEX_SQL)
    if not rows:
        return ["warning: no gin index on torrent_contents.tsv; mode fts will be slow"]
    if not any(FTS_INDEX_NAME in r["indexdef"] for r in rows):
        names = ", ".join(r["indexdef"].split(" USING ")[0].replace("CREATE INDEX ", "") for r in rows)
        return [f"warning: {FTS_INDEX_NAME} not found (found: {names}); mode fts may be slower"]
    return []
