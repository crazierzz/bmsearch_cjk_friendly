"""Language helpers: normalize, CJK detection, jieba segmentation.

All behaviour here is specified in bmsearch-design.md §2.2 / §2.3.
"""

from __future__ import annotations

import re
import unicodedata

# §2.2 step 3: keep [0-9a-zA-Z], CJK (U+4E00..U+9FFF) and fold everything else
# to a single space.
_SPLIT_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

_jieba = None


def normalize(s: str) -> str:
    """NFKC -> lower -> non-word runs to single space -> collapse/trim.

    >>> normalize("The.Example.1999.1080p")
    'the example 1999 1080p'
    >>> normalize("S01.E03")
    's01 e03'
    """
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s).lower()
    s = _SPLIT_RE.sub(" ", s)
    return " ".join(s.split())


def has_cjk(s: str) -> bool:
    return bool(_CJK_RE.search(s or ""))


def _get_jieba():
    global _jieba
    if _jieba is None:
        import logging

        import jieba

        jieba.setLogLevel(logging.WARNING)
        _jieba = jieba
    return _jieba


def segment_cjk(text: str) -> list[str]:
    """Split a CJK-bearing token into words, dropping empties.

    ``cut`` (not ``cut_for_search``) is used on purpose: the latter returns
    overlapping sub-words (``第四`` / ``四季`` / ``第四季``), which would show up
    in the ``terms:`` echo and add useless AND conditions.  parse() falls back to
    the whole token when a piece would be a single character (§2.3).
    """
    jieba = _get_jieba()
    out: list[str] = []
    for piece in jieba.cut(text):
        piece = piece.strip()
        if piece:
            out.append(piece)
    return out or [text]


def split_latin_cjk(text: str) -> list[str]:
    """Split ``示例S01`` into ``['示例', 's01']``; keeps latin/digit runs as-is."""
    out: list[str] = []
    for chunk in re.findall(r"[0-9a-zA-Z]+|[^\x00-\x7f]+", text):
        if has_cjk(chunk):
            out.extend(segment_cjk(chunk))
        else:
            out.append(chunk)
    return out or [text]


def contains_all(haystack_normalized: str, needles: list[str]) -> bool:
    """§4.3: term hit <=> normalize(term) is a contiguous substring of name."""
    return all(n in haystack_normalized for n in needles)
