"""Data types shared by parse / recall / rerank / render."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class UsageError(Exception):
    """Exit code 2: bad arguments / query that must not reach the database."""


class DbError(Exception):
    """Exit code 3: connection failure, timeout, or any server error."""

    def __init__(self, message: str, hint: str | None = None, timed_out: bool = False):
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.timed_out = timed_out


@dataclass(slots=True, frozen=True)
class Term:
    """One search term after parsing: a single word, optionally negated.

    ``text`` is the normalized form (see lang.normalize); ``raw`` is what the
    user typed so error messages can quote it back.  There is no phrase kind:
    quotes are punctuation (§2.1).
    """

    text: str
    raw: str
    negated: bool = False

    def as_json(self) -> dict[str, object]:
        return {"text": self.text, "raw": self.raw, "negated": self.negated}

    def echo_text(self) -> str:
        return ("-" if self.negated else "") + self.text


@dataclass(slots=True)
class ParsedQuery:
    terms: list[Term]
    original: str

    @property
    def positive_terms(self) -> list[Term]:
        return [t for t in self.terms if not t.negated]

    @property
    def negative_terms(self) -> list[Term]:
        return [t for t in self.terms if t.negated]

    @property
    def positive_words(self) -> list[str]:
        return [t.text for t in self.positive_terms]

    @property
    def negative_words(self) -> list[str]:
        return [t.text for t in self.negative_terms]

    @property
    def words(self) -> list[str]:
        """Positive words that drive the index recall (§4.2)."""
        return self.positive_words

    @property
    def has_cjk(self) -> bool:
        from .lang import has_cjk

        return any(has_cjk(t.text) for t in self.terms)

    def echo(self) -> str:
        return " | ".join(t.echo_text() for t in self.terms)

    def as_json(self) -> list[dict[str, object]]:
        return [t.as_json() for t in self.terms]


@dataclass(slots=True)
class Hit:
    """One result row.

    ``fts`` rows carry rank/content_type/seeders, ``name`` rows carry the
    rerank score and its feature components.
    """

    info_hash: bytes
    name: str
    size: int
    extension: str | None = None
    files_count: int | None = None
    files_status: str | None = None
    private: bool | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # mode A only
    rank: float | None = None
    content_type: str | None = None
    content_source: str | None = None
    content_id: str | None = None
    seeders: int | None = None
    leechers: int | None = None
    published_at: datetime | None = None
    languages: Any = None
    video_resolution: str | None = None
    video_source: str | None = None
    video_codec: str | None = None
    video_modifier: str | None = None
    # both modes: bitmagnet's classification (movie / tv_show / xxx / comic ...)
    content_types: list[str] = field(default_factory=list)
    # mode B only
    score: float | None = None
    feats: dict[str, Any] = field(default_factory=dict)

    @property
    def hex_hash(self) -> str:
        return self.info_hash.hex()


@dataclass(slots=True)
class PageInfo:
    """What one recall produced (no paging parameters any more).

    ``total`` is every row kept in memory after verify + rerank; ``shown`` is
    how many of them a non-interactive run printed (``--page-size``).  ``--json``
    returns ``total`` rows.
    """

    total: int
    shown: int
    page_size: int
    pool: int
    candidates: int | None = None
    dropped: int | None = None
    excluded: int | None = None
    page_exhausted: bool = False


