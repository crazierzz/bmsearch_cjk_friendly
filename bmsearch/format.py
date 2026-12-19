"""Rendering: detail blocks, footer, explain line, JSON (§5.3 - §5.9).

Width is measured in *display columns* (``east_asian_width`` W/F count as 2),
so CJK names and ASCII names align in the same column.
"""

from __future__ import annotations

import json
import shutil
import unicodedata
from datetime import datetime, timezone
from typing import Any

from . import magnet as magnet_mod
from .page import total_pages
from .models import Hit, PageInfo, ParsedQuery

LABEL_W = 14  # including the single leading space
MIN_WIDTH = 60


# ---------------------------------------------------------------- width utils
def dwidth(s: str) -> int:
    total = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def take_width(s: str, limit: int) -> tuple[str, str]:
    """Split ``s`` into (prefix that fits ``limit`` columns, rest)."""
    if limit <= 0:
        return "", s
    acc = 0
    for i, ch in enumerate(s):
        w = dwidth(ch)
        if acc + w > limit:
            return s[:i], s[i:]
        acc += w
    return s, ""


def terminal_width(explicit: int | None) -> int:
    if explicit:
        return max(MIN_WIDTH, int(explicit))
    try:
        cols = shutil.get_terminal_size((100, 24)).columns
    except Exception:  # pragma: no cover - exotic environments
        cols = 100
    return max(MIN_WIDTH, cols)


def terminal_columns() -> int:
    """Actual terminal width -- what the terminal wraps at, not ``--width``."""
    try:
        cols = shutil.get_terminal_size((100, 24)).columns
    except Exception:  # pragma: no cover
        cols = 100
    return max(20, cols)


def visual_height(lines: list[str], cols: int) -> int:
    """How many screen rows these lines occupy after the terminal wraps them.

    The magnet link is never wrapped by us (it must stay copyable), so a single
    "line" can be 3-8 screen rows: counting list entries instead of wrapped rows
    made a page overflow on any result with a long name.
    """
    total = 0
    for line in lines:
        total += max(1, -(-dwidth(line) // max(cols, 1)))
    return total


def terminal_lines() -> int:
    try:
        rows = shutil.get_terminal_size((100, 24)).lines
    except Exception:  # pragma: no cover
        rows = 24
    return max(10, rows)


# Lines a block takes on screen, used to fit a page into the terminal height:
# one separator + the fields (name may wrap to 2) + magnet.
BLOCK_LINES = {"name": 7, "fts": 8}  # same layout => same height
RESERVED_LINES = 4  # terms line + footer + prompt + one row of slack


def auto_page_size(mode: str, rows: int) -> int:
    """How many result blocks fit a terminal of ``rows`` lines."""
    per_block = BLOCK_LINES.get(mode, 8)
    return max(1, (max(rows, 10) - RESERVED_LINES) // per_block)


def _pad_label(label: str) -> str:
    return " " + label + " " * max(1, LABEL_W - 1 - dwidth(label))


_HEX = set("0123456789ABCDEFabcdef")


def _split_escape_safe(head: str) -> tuple[str, str]:
    """Move a dangling ``%``/``%X`` from the head to the tail (no data loss)."""
    if head.endswith("%"):
        return head[:-1], "%"
    if len(head) >= 2 and head[-2] == "%" and head[-1] in _HEX:
        return head[:-2], head[-2:]
    return head, ""


def wrap_value(label: str, value: str, width: int) -> list[str]:
    """Wrap ``value`` into the label column; continuation lines stay aligned.

    Never used for the magnet link: a wrapped link cannot be pasted (it arrives
    as two links), so the magnet is always printed on one line even when that
    exceeds ``--width``.
    """
    room = max(10, width - LABEL_W)
    lines: list[str] = []
    first = True
    while dwidth(value) > room:
        head, value = take_width(value, room)
        cut = max(head.rfind("&"), head.rfind(" "))
        if cut > room // 2:
            value = head[cut:] + value
            head = head[:cut]
        head, moved = _split_escape_safe(head)
        if moved:
            value = moved + value
        lines.append((_pad_label(label) if first else " " * LABEL_W) + head)
        first = False
    lines.append((_pad_label(label) if first else " " * LABEL_W) + value)
    return lines


def separator(index: int, width: int) -> str:
    prefix = f" [{index}] "
    return prefix + "─" * max(0, width - dwidth(prefix))


# ------------------------------------------------------------------ formatting
def human_size(size: int | None) -> str:
    if size is None:
        return "-"
    if size == 0:
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"]
    value = float(size)
    unit = units[0]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            break
        value /= 1024
    if unit == "B":
        return f"{int(value)} B"
    return f"{value:.2f} {unit}"



# Fixed sub-column widths so that a value always starts at the same display
# column, independent of how wide the previous value was ("153.66 GiB" vs
# "1.38 GiB", "multi" vs "over_threshold"). Alignment across rows beats saving
# a few spaces.
SIZE_W = 10      # "153.66 GiB"
EXT_W = 5        # "webm" / "rmvb"
FILES_W = 5      # 88561
CONTENT_W = 20   # "movie / tmdb / 603"


def size_line(hit, extra: str | None = None) -> str:
    """``size`` + ``ext`` + ``files`` (+ optional extra) on one aligned line.

    The size value is **left** aligned so it starts in the same column as every
    other field's value below it; the padding after it keeps ``ext``/``files``
    in fixed columns.
    """
    size = human_size(hit.size).ljust(SIZE_W)
    ext = (hit.extension or "-").ljust(EXT_W)
    files = ("-" if hit.files_count is None else str(hit.files_count)).rjust(FILES_W)
    line = f" size         {size}   ext {ext}   files {files}"
    if extra:
        line += f"   {extra}"
    return line


def seed_line(hit, extra: str | None = None) -> str:
    """``seed/leech`` -- both counters left aligned, like every other value."""
    seed = "-" if hit.seeders is None else str(hit.seeders)
    leech = "-" if hit.leechers is None else str(hit.leechers)
    line = f" seed/leech   {seed} / {leech}"
    if extra:
        line += f"   {extra}"
    return line


def status_line(hit) -> str:
    """``files_status`` + bitmagnet classification.

    No padding: the classification width varies from ``-`` to
    ``audiobook, comic``, and padding the status to ``over_threshold`` would
    leave a hole in the majority of rows (``multi`` is 9 characters shorter).
    The timestamps get their own line (below), exactly like the fts block.
    """
    content = ", ".join(hit.content_types) or "-"
    return f" status       {hit.files_status or '-'}   {content}"


def dates_line(hit) -> str:
    """``added`` time; ``updated`` only when it differs (it usually does not)."""
    added = fmt_date(hit.created_at, with_time=True)
    updated = fmt_date(hit.updated_at, with_time=True)
    line = f" added        {added}"
    if updated != added:
        line += f"   updated {updated}"
    return line


def fmt_date(value: datetime | None, with_time: bool = False) -> str:
    if value is None:
        return "-"
    if with_time:
        return value.strftime("%Y-%m-%d %H:%M")
    return value.strftime("%Y-%m-%d")


def fmt_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _languages(value: Any) -> str | None:
    if value is None:
        return None
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return value or None
    if isinstance(data, list):
        items = [str(x) for x in data if x not in (None, "")]
        return ", ".join(items) if items else None
    return json.dumps(data, ensure_ascii=False)


def _video(hit: Hit) -> str | None:
    parts = [hit.video_resolution, hit.video_source, hit.video_codec, hit.video_modifier]
    text = " · ".join(p for p in parts if p)
    return text or None


def _seed_leech(hit: Hit) -> str:
    seed = "-" if hit.seeders is None else str(hit.seeders)
    leech = "-" if hit.leechers is None else str(hit.leechers)
    return f"{seed} / {leech}"


def render_terms(parsed: ParsedQuery) -> str:
    return "terms: " + parsed.echo()


def render_hit(
    hit: Hit,
    index: int,
    mode: str,
    width: int,
    trackers: list[str] | None = None,
) -> list[str]:
    lines = [separator(index, width)]
    mag = magnet_mod.build_magnet(hit.info_hash, hit.name, hit.size, trackers)

    # --- one layout for both modes -------------------------------------
    # name / size / content+added / [video+languages] / seed-leech /
    # info_hash / magnet
    lines += wrap_value("name", hit.name, width)
    lines.append(size_line(hit))

    if mode == "fts":
        content = " / ".join(
            p for p in (hit.content_type, hit.content_source, hit.content_id) if p
        )
    else:
        content = ", ".join(hit.content_types)
    added = fmt_date(hit.created_at, with_time=True)
    updated = fmt_date(hit.updated_at, with_time=True)
    tail = f"added {added}"
    if updated != added:
        tail += f"   updated {updated}"
    lines.append(f" content      {(content or '-'):<{CONTENT_W}}   {tail}")

    video = _video(hit)
    langs = _languages(hit.languages)
    if video and langs:
        lines.append(f" video        {video}   languages {langs}")
    elif video:
        lines.append(f" video        {video}")
    elif langs:
        lines.append(f" languages    {langs}")

    lines.append(seed_line(hit))
    lines.append(_pad_label("info_hash") + hit.hex_hash)
    lines.append(_pad_label("magnet") + mag)
    return lines


def render_footer(info: PageInfo, mode: str, pager: bool, page_no: int = 1) -> str:
    """One line under the results (English, like the rest of the output)."""
    bits: list[str] = []
    if pager:
        pages = max(1, total_pages(info.total, info.page_size))
        bits += [f"page {page_no}/{pages}", f"{info.page_size} per page", f"{info.total} rows"]
    else:
        if info.page_exhausted:
            # mode name: the pool holds an arbitrary subset -- say so
            bits.append(f"{info.total}+ rows (pool={info.pool} hit, incomplete)")
        elif info.total >= info.pool:
            # mode fts cuts silently at the pool: the rows past it are the least
            # relevant ones, so do not claim the total either
            bits.append(f"{info.total} rows")
        else:
            bits.append(f"{info.total} rows")
        if info.shown < info.total:
            bits.append(f"showing first {info.shown} (--json shows all)")
    if info.dropped:
        bits.append(f"dropped {info.dropped}")
    if info.excluded:
        bits.append(f"excluded {info.excluded}")
    line = " · ".join(bits)
    if pager:
        line += "   [n]next  [p]prev  [number]details  [q]quit"
    return line


# ----------------------------------------------------------------------- JSON
def hit_json(hit: Hit, mode: str, trackers: list[str] | None = None) -> dict:
    base = {
        "name": hit.name,
        "size": hit.size,
        "size_human": human_size(hit.size),
        "extension": hit.extension,
        "files_count": hit.files_count,
        "files_status": hit.files_status,
        "private": hit.private,
        "created_at": fmt_iso(hit.created_at),
        "updated_at": fmt_iso(hit.updated_at),
        "info_hash": hit.hex_hash,
        "magnet": magnet_mod.build_magnet(hit.info_hash, hit.name, hit.size, trackers),
    }
    if mode == "fts":
        base.update(
            {
                "rank": hit.rank,
                "content_type": hit.content_type,
                "content_source": hit.content_source,
                "content_id": hit.content_id,
                "video": {
                    "resolution": hit.video_resolution,
                    "source": hit.video_source,
                    "codec": hit.video_codec,
                    "modifier": hit.video_modifier,
                },
                "languages": _json_languages(hit.languages),
                "seeders": hit.seeders,
                "leechers": hit.leechers,
                "published_at": fmt_iso(hit.published_at),
            }
        )
    else:
        base.update(
            {
                "score": None if hit.score is None else round(hit.score, 4),
                "feats": hit.feats,
                "content_types": hit.content_types,
            }
        )
    return base


def _json_languages(value: Any):
    if value is None:
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def results_json(
    mode: str,
    parsed: ParsedQuery,
    info: PageInfo,
    hits: list[Hit],
    trackers: list[str] | None = None,
) -> dict:
    """The whole recalled set (no paging): every row that survived verify/rerank."""
    return {
        "mode": mode,
        "terms": parsed.as_json(),
        "pool": info.pool,
        "candidates": info.candidates,
        "returned": len(hits),
        "dropped": info.dropped,
        "excluded": info.excluded,
        "page_exhausted": info.page_exhausted,
        "results": [hit_json(h, mode, trackers) for h in hits],
    }
