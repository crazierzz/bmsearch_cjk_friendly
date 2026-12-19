"""Query parsing (bmsearch-design.md §2.1 / §2.3 / §2.4).

Grammar::

    query := term+
    term  := ["-"] bare
    bare  := 非空白连续片段

Semantics:

* whitespace splits terms; every term is AND'ed;
* a leading ``-`` negates the term (exclusion); ``+`` is rejected because
  nothing is defined for it;
* quotes are **not** syntax: like every other punctuation character they are
  dropped by normalization (§2.2).  There is no phrase term, no ``"a b"``,
  no contiguity check -- fewer moving parts, no shell-quoting traps;
* an unquoted CJK token is segmented (jieba); a token that would segment into a
  1-character fragment is kept whole (a 2-gram index cannot use 1 char);
* every term must normalize to >= 2 characters, and at least one term must be
  positive -- otherwise exit 2 **before** connecting.  The reason differs per
  mode (mode name: a 2-gram index cannot use 1 char; mode fts: a 1-char tsv
  lexeme matches millions of rows -- `tsv @@ '7'` did not finish in 120 s), so
  the hint names the actual constraint.
"""

from __future__ import annotations

from .lang import has_cjk, normalize, split_latin_cjk
from .models import ParsedQuery, Term, UsageError


def tokenize(raw: str) -> list[tuple[str, bool]]:
    """Split on whitespace into ``[(text, negated)]``; ``-`` starts a negation."""
    tokens: list[tuple[str, bool]] = []
    for chunk in raw.split():
        if chunk.startswith("-") and len(chunk) > 1:
            tokens.append((chunk[1:], True))
        else:
            tokens.append((chunk, False))
    return tokens


def _min_length_check(raw_term: str, words: list[str], mode: str | None = None) -> None:
    for w in words:
        if len(w) < 2:
            if mode == "fts":
                why = ("hint  mode fts needs at least 2 characters per term: a 1-character "
                       "token matches millions of rows in tsv (measured: never finished in 120 s)")
            else:
                why = "hint  the 2-gram index needs at least 2 characters; please complete the term"
            raise UsageError(f"term too short: {raw_term!r} (normalized: {w!r})\n{why}")


def _segments(norm: str) -> list[str]:
    """Normalized token -> list of terms (CJK segmented, latin kept whole)."""
    pieces: list[str] = []
    for chunk in norm.split():
        if not has_cjk(chunk):
            pieces.append(chunk)
            continue
        segs = split_latin_cjk(chunk)
        if len(segs) > 1 and any(len(x) < 2 for x in segs):
            # A 1-char fragment cannot be indexed by a 2-gram, and dropping it
            # would silently broaden the query (§1.1): keep the token whole.
            segs = [chunk]
        pieces.extend(segs)
    return pieces


def parse(raw: str, mode: str | None = None) -> ParsedQuery:
    raw = (raw or "").strip()
    if not raw:
        raise UsageError("empty query")

    terms: list[Term] = []
    for text, negated in tokenize(raw):
        if text.startswith("+"):
            raise UsageError(
                f'unsupported operator prefix: {text!r}\n'
                f"hint  only - is supported (e.g. 'example -cam'); + has no meaning, just drop it"
            )
        prefix = "-" if negated else ""
        norm = normalize(text)
        if not norm:
            raise UsageError(
                f"term has no searchable characters: {text!r}\n"
                f"hint  only letters, digits and CJK are kept; punctuation (including quotes) acts as a separator"
            )
        pieces = _segments(norm)
        _min_length_check(text, pieces, mode)
        for piece in pieces:
            terms.append(Term(text=piece, raw=prefix + text, negated=negated))

    if not terms:
        raise UsageError("empty query")
    if all(t.negated for t in terms):
        raise UsageError(
            "query has no positive term, only exclusions\n"
            "hint  - only excludes noise; a purely negative query has no index to use (it becomes a full scan) -- "
            "give at least one positive word (e.g. '示例 -sample')"
        )
    return ParsedQuery(terms=terms, original=raw)
