"""Continuity verification + exclusion for mode B (§4.3 / §2.4).

A positive term hits iff ``normalize(term)`` is a **contiguous substring** of
``normalize(name)``.  A negated term excludes the row when its normalized text
appears anywhere in the name.

Recall (§4.2) can only be index-driven by positive terms -- ``NOT LIKE`` cannot
use a 2-gram index -- so exclusions are applied here, in memory, before the
rerank.  That keeps paging correct: a page is always a slice of the
already-filtered list.
"""

from __future__ import annotations

from .lang import normalize
from .models import ParsedQuery


def verify(hits: list, parsed: ParsedQuery) -> tuple[list, int, int]:
    """Return ``(kept, dropped, excluded)``.

    ``dropped``  -- a positive term was not a contiguous substring (wrong row).
    ``excluded`` -- a negated term was present (the user's own ``-word``).

    Both counters appear in ``--json`` (``page.dropped`` / ``page.excluded``)
    and in the pager footer: they are different outcomes and must not be merged
    into one number (§1.1 可观察).
    """
    positives = parsed.positive_words
    negatives = parsed.negative_words
    if not positives and not negatives:
        return list(hits), 0, 0

    kept: list = []
    dropped = 0
    excluded = 0
    for h in hits:
        name = normalize(h.name)
        if positives and not all(p in name for p in positives):
            dropped += 1
            continue
        if negatives and any(n in name for n in negatives):
            excluded += 1
            continue
        kept.append(h)
    return kept, dropped, excluded
