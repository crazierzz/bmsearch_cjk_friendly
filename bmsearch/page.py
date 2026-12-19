"""Paging arithmetic that is still used: memory paging inside the pager.

The SQL no longer takes LIMIT/OFFSET paging parameters (see docs §3.3.5), so
``offset`` / ``slice_window`` only serve the interactive pager (which slices the
already-recalled list) and ``total_pages`` feeds the footer.
"""

from __future__ import annotations


def offset(page: int, page_size: int) -> int:
    return (max(page, 1) - 1) * page_size


def total_pages(total: int, page_size: int) -> int:
    if page_size <= 0:
        return 0
    return (total + page_size - 1) // page_size


def slice_window(items: list, page: int, page_size: int) -> tuple[list, bool]:
    """Return ``(page_items, has_next)`` for an in-memory list."""
    off = offset(page, page_size)
    return items[off : off + page_size], len(items) > off + page_size
