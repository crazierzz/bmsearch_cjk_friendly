"""Configuration: defaults, optional TOML file, environment overrides.

Priority (low -> high): built-in defaults < config file < environment < CLI flags.
The config file is looked up in $BMSEARCH_CONFIG, ./bmsearch.toml,
~/.config/bmsearch/config.toml (first existing wins).  Config files are optional.

    [db]
    dsn = "postgresql://postgres:postgres@localhost:5432/bitmagnet"

    [magnet]
    trackers = ["udp://tracker.example:6969/announce"]

    [search]
    page_size = 10
    pool = 2000

    [timeout]
    fts_ms = 240000
    name_ms = 45000
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/bitmagnet"
ENV_DSN = "BMSEARCH_DSN"
ENV_CONFIG = "BMSEARCH_CONFIG"

DEFAULT_PAGE_SIZE = 10
DEFAULT_POOL = 2000
DEFAULT_TIMEOUT_FTS_MS = 240_000
DEFAULT_TIMEOUT_NAME_MS = 45_000
# show runs a handful of small per-hash queries; 15 s leaves room for a
# database that is busy with a crawl right after a cold fts scan.
SHOW_TIMEOUT_MS = 15_000
MIN_WIDTH = 60
PROGRESS_WIDTH = 28
PROGRESS_HZ = 5.0
PROGRESS_DELAY_S = 0.3


def config_candidates() -> list[Path]:
    out: list[Path] = []
    env = os.environ.get(ENV_CONFIG)
    if env:
        out.append(Path(env))
    out.append(Path("bmsearch.toml"))
    home = Path.home()
    out.append(home / ".config" / "bmsearch" / "config.toml")
    out.append(home / "bmsearch.toml")
    return out


@dataclass(slots=True)
class Config:
    dsn: str = DEFAULT_DSN
    page_size: int = DEFAULT_PAGE_SIZE
    pool: int = DEFAULT_POOL
    timeout_fts_ms: int = DEFAULT_TIMEOUT_FTS_MS
    timeout_name_ms: int = DEFAULT_TIMEOUT_NAME_MS
    trackers: list[str] = field(default_factory=list)
    width: int | None = None
    explain: bool = False
    source: str = "<defaults>"

    def timeout_ms(self, mode: str) -> int:
        return self.timeout_fts_ms if mode == "fts" else self.timeout_name_ms


def _from_file(path: Path) -> dict:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def load(path: str | Path | None = None) -> Config:
    cfg = Config()
    chosen: Path | None = None
    if path is not None:
        chosen = Path(path)
        if not chosen.exists():
            raise FileNotFoundError(f"config file not found: {chosen}")
    else:
        for cand in config_candidates():
            if cand.is_file():
                chosen = cand
                break

    if chosen is not None:
        raw = _from_file(chosen)
        db = raw.get("db", {})
        magnet = raw.get("magnet", {})
        search = raw.get("search", {})
        timeout = raw.get("timeout", {})
        cfg = replace(
            cfg,
            dsn=db.get("dsn", cfg.dsn),
            page_size=int(search.get("page_size", cfg.page_size)),
            pool=int(search.get("pool", cfg.pool)),
            timeout_fts_ms=int(timeout.get("fts_ms", cfg.timeout_fts_ms)),
            timeout_name_ms=int(timeout.get("name_ms", cfg.timeout_name_ms)),
            trackers=list(magnet.get("trackers", cfg.trackers)),
            source=str(chosen),
        )

    env_dsn = os.environ.get(ENV_DSN)
    if env_dsn:
        cfg = replace(cfg, dsn=env_dsn, source=f"{cfg.source} + ${ENV_DSN}")
    return cfg
