"""Command line entry point (§5.1 - §5.9).

Exit codes: 0 results found, 1 no results, 2 usage error, 3 database error,
130 interrupted by the user.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Sequence

import asyncpg

from . import config as config_mod
from . import db, enrich, format as fmt, interrupt, mode_fts, mode_name, page, parse, show
from .config import SHOW_TIMEOUT_MS
from .models import DbError, PageInfo, UsageError
from .pager import Pager
from .progress import Progress

PROG_FTS = "fts"
PROG_NAME = "name"


# --------------------------------------------------------------------- parsers
def _common(parser: argparse.ArgumentParser, progress: bool = True) -> None:
    parser.add_argument("--dsn", default=None, help="PostgreSQL DSN (default: $BMSEARCH_DSN)")
    parser.add_argument("--width", type=int, default=None, help="render width (min 60)")
    parser.add_argument("--config", default=None, help="explicit config TOML path")
    parser.add_argument("--explain", action="store_true",
                        help="print each statement and its plan to stderr (no re-execution)")
    if progress:
        parser.add_argument("--no-progress", action="store_true", help="disable the progress indicator")


def search_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bmsearch",
        allow_abbrev=False,
        description="Read-only search over a bitmagnet PostgreSQL database.",
    )
    p.add_argument("--mode", choices=[PROG_FTS, PROG_NAME], required=False, help="recall mode (required)")
    p.add_argument("query", nargs="*", help="search terms (AND)")
    p.add_argument("--page-size", type=int, default=None, help="rows per page")
    p.add_argument("--pool", type=int, default=None, help="mode name recall cap (default 2000)")
    p.add_argument("--timeout-fts", type=int, default=None, metavar="MS", help="statement_timeout for mode fts (default 240000)")
    p.add_argument("--timeout-name", type=int, default=None, metavar="MS", help="statement_timeout for mode name (default 45000)")
    p.add_argument("--json", action="store_true", help="structured output")
    p.add_argument("--no-pager", action="store_true", help="print one page and exit")
    _common(p)
    return p


def show_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bmsearch show",
        allow_abbrev=False,
        description="Show everything known about one torrent (40-hex info_hash).",
    )
    p.add_argument("target", help="40-hex info_hash, as printed by a search")
    p.add_argument("--files", type=int, default=None, help="file rows to list (default 10, 50 with --verbose)")
    p.add_argument("--verify", action="store_true", help="check files_count / size against torrent_files")
    p.add_argument("--verbose", action="store_true", help="also print raw rows, tsv, attributes, pieces")
    p.add_argument("--json", action="store_true", help="structured output")
    _common(p, progress=False)   # show prints in milliseconds; a progress bar is noise
    return p


# ------------------------------------------------------------------------ main
def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        if argv and argv[0] == "show":
            return asyncio.run(_run_show(show_parser().parse_args(argv[1:])))
        if not argv or argv[0] in ("-h", "--help"):
            search_parser().print_help()
            return 0 if argv else 2
        parser = search_parser()
        # `-word` is a negated query term, not a flag.  argparse cannot be
        # trusted with those: a single-dash token is first tried as a short
        # option, so `-hevc` / `-hdr` / `-h265` are parsed as `-h` (help) plus a
        # value and print the help screen instead of running the query.  Pull
        # every `-x...` token out before parsing; only `-h` really is an option.
        negations = [
            a for a in argv if a.startswith("-") and not a.startswith("--") and a not in ("-h",)
        ]
        plain = [a for a in argv if a not in negations]
        args, extras = parser.parse_known_args(plain)
        if extras:
            if all(e.startswith("-") and not e.startswith("--") and len(e) > 1 for e in extras):
                negations.extend(extras)
            else:
                parser.error(f"unrecognized arguments: {' '.join(extras)}")
        args.query.extend(negations)
        if not args.mode:
            raise UsageError(
                "missing --mode\n"
                "hint  --mode fts   full-text index (Latin words only, ranked)\n"
                "      --mode name  file name 2-gram (any language, incl. CJK)"
            )
        if not args.query:
            raise UsageError("empty query")
        return asyncio.run(_run_search(args))
    except UsageError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2
    except DbError as exc:
        _print_db_error(exc)
        return 3
    except KeyboardInterrupt:
        print("canceling …\ncanceled", file=sys.stderr)
        return 130


def _print_db_error(exc: DbError) -> None:
    print(f"ERROR {exc.message}", file=sys.stderr)
    if exc.hint:
        print(f"hint  {exc.hint}", file=sys.stderr)


def _load_config(args) -> config_mod.Config:
    cfg = config_mod.load(args.config)
    if args.dsn:
        cfg.dsn = args.dsn
    if getattr(args, "page_size", None) is not None:
        cfg.page_size = max(1, args.page_size)
    if getattr(args, "pool", None) is not None:
        cfg.pool = max(1, args.pool)
    if getattr(args, "timeout_fts", None) is not None:
        cfg.timeout_fts_ms = max(1, args.timeout_fts)
    if getattr(args, "timeout_name", None) is not None:
        cfg.timeout_name_ms = max(1, args.timeout_name)
    cfg.width = fmt.terminal_width(args.width)
    cfg.explain = bool(args.explain)
    return cfg


# ---------------------------------------------------------------------- search
async def _run_search(args) -> int:
    cfg = _load_config(args)
    mode = args.mode
    parsed = parse.parse(" ".join(args.query), mode)

    if mode == PROG_FTS and parsed.has_cjk:
        raise UsageError(
            "mode fts cannot search CJK: torrent_contents.tsv contains no Han characters\n"
            "hint  use --mode name for CJK"
        )

    timeout_ms = cfg.timeout_ms(mode)
    interactive = sys.stdout.isatty() and not args.no_pager and not args.json
    page_size = _page_size(args, cfg, mode, interactive)
    loop = asyncio.get_running_loop()
    conn = await db.connect(cfg.dsn, timeout_ms, trace=cfg.explain)
    pid = conn.get_server_pid()

    sql, params = _query_plan(mode, parsed, cfg)

    try:
        for warning in await db.self_check(conn, mode):
            print(warning, file=sys.stderr)
        if mode == PROG_FTS:
            await _reject_empty_tsquery(conn, parsed)

        with Progress(timeout_ms / 1000.0, enabled=not args.no_progress) as progress:
            interrupt.install(loop, cfg.dsn, pid, progress)
            try:
                hits, info = await interrupt.wait_task(
                    asyncio.create_task(
                        _work(conn, mode, parsed, cfg, page_size, interactive, sql, params,
                              json_mode=args.json)
                    )
                )
            except (asyncpg.QueryCanceledError, asyncio.CancelledError) as exc:
                if interrupt.state.interrupted:
                    return await interrupt.finish_interrupt()
                raise db.as_db_error(exc, mode, timeout_ms) from exc
            finally:
                interrupt.uninstall()

        if args.json:
            payload = fmt.results_json(mode, parsed, info, hits, cfg.trackers)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if hits else 1

        lines = [fmt.render_terms(parsed)]
        if not hits:
            lines.append("no results")
            print("\n".join(lines))
            return 1

        if interactive:
            print(lines[0])
            await _run_pager(conn, cfg, parsed, mode, page_size, hits, info, timeout_ms)
        else:
            lines += _render_page(hits[:page_size], mode, cfg)
            lines.append(fmt.render_footer(info, mode, pager=False))
            print("\n".join(lines))
        return 0
    finally:
        if not conn.is_closed():
            await conn.close()


def _page_size(args, cfg, mode: str, interactive: bool) -> int:
    """Explicit --page-size wins; interactive pages fit the terminal height."""
    if args.page_size is not None:
        return max(1, args.page_size)
    if interactive:
        return fmt.auto_page_size(mode, fmt.terminal_lines())
    return max(1, cfg.page_size)


def _enable_ansi() -> None:
    """Windows consoles need VT processing switched on before ANSI escapes."""
    if sys.platform != "win32":
        return
    try:  # pragma: no cover - windows only
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
    except Exception:
        pass


def _query_plan(mode, parsed, cfg) -> tuple[str, tuple]:
    """The single (sql, params) pair used by both EXPLAIN and the data query.

    There is no paging parameter: the recall always fetches ``pool + 1`` rows
    from the start.  The extra row only tells us whether the result was
    truncated.
    """
    if mode == PROG_FTS:
        return mode_fts.SQL, (cfg.pool + 1, 0, mode_fts.tsquery_text(parsed))
    words = mode_name.dedupe_words(parsed.positive_words)
    return mode_name.recall_sql(words), (*words, cfg.pool + 1)


async def _work(conn, mode, parsed, cfg, page_size, interactive, sql, params, json_mode=False):
    """Fetch the whole pool once; the pager (or --json) decides what to show."""
    if mode == PROG_FTS:
        hits, _truncated = await mode_fts.recall(conn, parsed, cfg.pool, wide=json_mode)
        if not json_mode:
            # the minimal recall returns ids + rank only; details for the rows
            # that will be printed are fetched afterwards (~ms for one page,
            # ~70 s if done for 2,001 -- hence the wide variant above)
            await enrich.enrich(conn, hits[:page_size], mode)
        info = PageInfo(
            total=len(hits), shown=min(len(hits), page_size), page_size=page_size,
            pool=cfg.pool, candidates=None,
            # fts is relevance-ordered: rows past `pool` are the *least*
            # relevant ones, so the cut is not worth a warning (unlike name
            # mode, where truncation keeps an arbitrary subset)
            page_exhausted=False,
        )
        return hits, info

    result = await mode_name.recall(conn, parsed, cfg.pool)
    # only the rows that will be shown: the whole pool would be thousands of
    # random torrent_contents lookups (see docs §6.7.34)
    await enrich.enrich(conn, result.sorted_hits if json_mode else result.sorted_hits[:page_size], mode)
    info = PageInfo(
        total=len(result.sorted_hits),
        shown=min(len(result.sorted_hits), page_size),
        page_size=page_size,
        pool=cfg.pool,
        candidates=result.recalled,
        dropped=result.dropped,
        excluded=result.excluded,
        page_exhausted=result.truncated,
    )
    return result.sorted_hits, info


async def _reject_empty_tsquery(conn: asyncpg.Connection, parsed) -> None:
    text = await conn.fetchval(
        "SELECT websearch_to_tsquery('simple', $1)::text", mode_fts.tsquery_text(parsed)
    )
    if not text:
        raise UsageError(
            "query has no searchable lexeme\n"
            "hint  try a more specific word (mode fts drops whitespace/punctuation-only input)"
        )


def _render_page(hits, mode, cfg) -> list[str]:
    lines: list[str] = []
    for i, hit in enumerate(hits, 1):
        lines += fmt.render_hit(hit, i, mode, cfg.width, cfg.trackers)
    return lines


def _page_lines(mode, cfg, hits, info, page_no, size):
    """Render one pager page (blocks + footer) and return its lines."""
    off = (max(page_no, 1) - 1) * size
    window = hits[off : off + size]
    lines = _render_page(window, mode, cfg)
    lines.append(fmt.render_footer(info, mode, pager=True, page_no=page_no))
    return lines, len(hits) > off + size


def _fit_page_size(mode, cfg, hits, info, page, size) -> int:
    """Shrink the page until it fits the terminal height.

    The per-mode block height is only an estimate: a long name wraps, an extra
    ``video`` line appears.  Rendering the real page is cheap, so the estimate
    is validated and corrected -- otherwise the first lines scroll off and the
    page no longer starts at the top of the screen.
    """
    budget = max(8, fmt.terminal_lines() - 2)   # footer + prompt
    cols = fmt.terminal_columns()               # where the terminal wraps
    while size > 1:
        lines, _ = _page_lines(mode, cfg, hits, info, page, size)
        if fmt.visual_height(lines, cols) <= budget:
            break
        size -= 1
    return size


async def _run_pager(conn, cfg, parsed, mode, page_size, hits, info, timeout_ms) -> None:
    current = {"page": 1}
    page_size = _fit_page_size(mode, cfg, hits, info, 1, page_size)
    info.page_size = page_size   # the footer must show what the pager really uses

    def render(page_no: int) -> bool:
        current["page"] = page_no
        lines, has_next = _page_lines(mode, cfg, hits, info, page_no, page_size)
        print("\n".join(lines))
        return has_next

    async def on_detail(index: int) -> None:
        off = (current["page"] - 1) * page_size
        window = hits[off : off + page_size]
        if index > len(window):
            print(f"note: only {len(window)} rows on this page", file=sys.stderr)
            return
        hit = window[index - 1]
        await db.set_timeout(conn, SHOW_TIMEOUT_MS)
        try:
            data = await show.load(conn, hit.info_hash, 10, False, False)
        finally:
            await db.set_timeout(conn, timeout_ms)
        if data is None:
            print("note: that entry no longer exists", file=sys.stderr)
            return
        print()
        print("\n".join(show.render_text(data, cfg.width, 10, False)))
        print()
        try:
            await asyncio.get_running_loop().run_in_executor(None, input, "Enter to return to the list …")
        except EOFError:
            pass

    async def prepare(page_no: int) -> None:
        off = (max(page_no, 1) - 1) * page_size
        window = [h for h in hits[off : off + page_size] if not h.content_types]
        if window:
            await enrich.enrich(conn, window, mode)

    _enable_ansi()
    await Pager(render, on_detail=on_detail, start=1, clear=True, prepare=prepare).run()


# ------------------------------------------------------------------------ show
async def _run_show(args) -> int:
    cfg = _load_config(args)
    info_hash = show.parse_target(args.target)
    verbose = bool(args.verbose)
    files_limit = args.files if args.files is not None else (50 if verbose else 10)
    if files_limit <= 0:
        raise UsageError("--files must be >= 1")

    conn = await db.connect(cfg.dsn, SHOW_TIMEOUT_MS, trace=cfg.explain)
    try:
        # show.load() logs every statement when debug=True; the plan is added
        # for the main (torrents) statement only, so the output stays readable
        data = await show.load(conn, info_hash, files_limit, verbose, args.verify)
    except asyncpg.PostgresError as exc:
        raise db.as_db_error(exc, "show", SHOW_TIMEOUT_MS) from exc
    finally:
        await conn.close()

    if data is None:
        print(f"not found: {info_hash.hex()}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(show.to_json(data, verbose, files_limit, cfg.trackers), ensure_ascii=False, indent=2))
    else:
        print("\n".join(show.render_text(data, cfg.width, files_limit, verbose)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
