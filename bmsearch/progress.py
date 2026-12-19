"""Time-based progress indicator on stderr (§5.7).

PostgreSQL exposes progress views for VACUUM / CREATE INDEX / ANALYZE / COPY,
but **not for plain SELECT** -- so there is no percentage to show.  We only
report elapsed / budget / remaining, and never claim to know how far along the
query is.
"""

from __future__ import annotations

import sys
import threading
import time

from .config import PROGRESS_DELAY_S, PROGRESS_HZ, PROGRESS_WIDTH


class Progress:
    def __init__(
        self,
        budget_s: float,
        stream=None,
        enabled: bool = True,
        delay_s: float = PROGRESS_DELAY_S,
    ) -> None:
        self.budget_s = max(budget_s, 0.1)
        self.stream = stream or sys.stderr
        self.delay_s = delay_s
        self.enabled = enabled and self._is_tty()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = 0.0
        self._drawn = False

    def _is_tty(self) -> bool:
        try:
            return bool(self.stream.isatty())
        except Exception:
            return False

    def __enter__(self) -> "Progress":
        if not self.enabled:
            return self
        self._started = time.monotonic()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        if not self.enabled:
            return
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=0.5)
        self.clear()

    def clear(self) -> None:
        if not self.enabled or not self._drawn:
            return
        try:
            self.stream.write("\r" + " " * 100 + "\r")
            self.stream.flush()
        except Exception:
            pass
        self._drawn = False

    def _loop(self) -> None:
        interval = 1.0 / PROGRESS_HZ
        while not self._stop.wait(interval):
            self._draw()

    def _draw(self) -> None:
        elapsed = time.monotonic() - self._started
        if elapsed < self.delay_s:
            return
        remaining = max(0.0, self.budget_s - elapsed)
        filled = min(PROGRESS_WIDTH, int(PROGRESS_WIDTH * elapsed / self.budget_s))
        bar = "█" * filled + "░" * (PROGRESS_WIDTH - filled)
        line = (
            f"\rquerying [{bar}] {elapsed:.1f}s / {self.budget_s:.0f}s"
            f"   {remaining:.0f}s left   Ctrl+C to cancel"
        )
        try:
            self.stream.write(line)
            self.stream.flush()
        except Exception:
            return
        self._drawn = True
