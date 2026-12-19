"""Mode B rerank: feature extraction + score + total order (§4.6).

The score is used for **ordering only**.  It never filters: every row that
survives verification (§4.3) appears on some page.

    score = 0.40*pack + 0.30*season + 0.15*qgrade + 0.05*tech
          + 0.12*len_band + 0.05*pos_band
          - 0.12*episode - 0.60*junk

Invariant that must hold after any weight change::

    worst_good() = 0.384  >  best_bad() = 0.25
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

W_PACK = 0.40
W_SEASON = 0.30
W_QGRADE = 0.15
W_TECH = 0.05
W_LEN_BAND = 0.12
W_POS_BAND = 0.05
W_EPISODE = -0.12
W_JUNK = -0.60

W_START = r"(?<![0-9A-Za-z_])"
W_END = r"(?![0-9A-Za-z_])"
RANGE = r"[-~－～—]"

PACK_RE = re.compile(
    "("
    r"全\s*\d+\s*[集话話季]"
    r"|全集|合集|complete"
    rf"|S\d{{2}}E\d{{1,3}}\s*{RANGE}\s*E?\d{{1,3}}"
    rf"|S\d{{2}}\s*{RANGE}\s*S\d{{2}}"
    rf"|第\s*\d{{1,4}}\s*{RANGE}\s*\d{{1,4}}\s*[集话話期季]"
    rf"|\[\s*\d{{1,3}}\s*{RANGE}\s*\d{{1,3}}"
    r"|\d+\s*[集话話]\s*全"
    ")",
    re.IGNORECASE,
)
SEASON_RE = re.compile(rf"({W_START}S\d{{2}}{W_END}|season\s*\d)", re.IGNORECASE)
EPISODE_RE = re.compile(
    "("
    r"S\d{2}E\d{1,3}"
    r"|第\s*\d{1,4}\s*[集话話期]"
    rf"|\d{{1,3}}\s*\.(mp4|mkv|avi|rmvb|wmv|ts){W_END}"
    rf"|[-_]\s*\d{{1,3}}{W_END}"
    ")",
    re.IGNORECASE,
)
Q2160_RE = re.compile(r"(2160p|4k|uhd)", re.IGNORECASE)
Q1080_RE = re.compile(r"1080p", re.IGNORECASE)
Q720_RE = re.compile(r"720p", re.IGNORECASE)
TECH_RE = re.compile(
    r"(bluray|blu-ray|web-?dl|webrip|bdrip|remux|x265|hevc|x264"
    r"|h\.?26[45]|avc|高码|全景声|杜比视界|hdr|atmos)",
    re.IGNORECASE,
)
JUNK_RE = re.compile(rf"({W_START}(sample|trailer){W_END}|预告|花絮|抢先版)", re.IGNORECASE)

LEN_SOFT = 80


@dataclass(slots=True)
class Features:
    pack: int
    season: int
    episode: int
    qgrade: float
    tech: int
    len_band: float
    pos_band: float
    junk: int
    length: int
    score: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "pack": self.pack,
            "season": self.season,
            "episode": self.episode,
            "qgrade": self.qgrade,
            "tech": self.tech,
            "len_band": self.len_band,
            "pos_band": self.pos_band,
            "junk": self.junk,
            "len": self.length,
            "score": round(self.score, 4),
        }

    def compact(self) -> str:
        return (
            f"pack={self.pack} season={self.season} ep={self.episode} "
            f"qgrade={self.qgrade:.1f} tech={self.tech} "
            f"len_band={self.len_band:.1f} pos_band={self.pos_band:.1f}"
            + (f" junk=1" if self.junk else "")
            + f" → {self.score:.2f}"
        )


def qgrade(name: str) -> float:
    if Q2160_RE.search(name):
        return 1.0
    if Q1080_RE.search(name):
        return 0.7
    if Q720_RE.search(name):
        return 0.4
    return 0.0


def position_band(normalized_name: str, first_word: str) -> float:
    if not first_word:
        return 0.0
    pos = normalized_name.find(first_word)
    if pos < 0:
        return 0.0
    return 1.0 if pos <= 5 else 0.5


def features(name: str, normalized_name: str, first_word: str) -> Features:
    pack_raw = bool(PACK_RE.search(name))
    season_raw = bool(SEASON_RE.search(name))
    ep_raw = bool(EPISODE_RE.search(name))

    # §4.6.3: flags are mutually exclusive, pack > season > episode.
    pack = 1 if pack_raw else 0
    season = 1 if (season_raw and not ep_raw and not pack_raw) else 0
    episode = 1 if (ep_raw and not pack_raw) else 0

    f = Features(
        pack=pack,
        season=season,
        episode=episode,
        qgrade=qgrade(name),
        tech=1 if TECH_RE.search(name) else 0,
        len_band=1.0 if len(name) <= LEN_SOFT else 0.7,
        pos_band=position_band(normalized_name, first_word),
        junk=1 if JUNK_RE.search(name) else 0,
        length=len(name),
    )
    f.score = score(f)
    return f


def score(f: Features) -> float:
    return (
        W_PACK * f.pack
        + W_SEASON * f.season
        + W_QGRADE * f.qgrade
        + W_TECH * f.tech
        + W_LEN_BAND * f.len_band
        + W_POS_BAND * f.pos_band
        + W_EPISODE * f.episode
        + W_JUNK * f.junk
    )


def sort_key(hit) -> tuple:
    """Total order: score DESC, size DESC, info_hash ASC (§4.6.4)."""
    return (-(hit.score or 0.0), -(hit.size or 0), hit.info_hash)


def worst_good() -> float:
    """Lowest possible score of a good row (pack or season, nothing else)."""
    return min(W_SEASON, W_PACK) + W_LEN_BAND * 0.7


def best_bad() -> float:
    """Highest possible score of a single-episode row."""
    return W_EPISODE + W_QGRADE + W_TECH + W_LEN_BAND + W_POS_BAND


def best_junk() -> float:
    return best_bad() + W_JUNK
