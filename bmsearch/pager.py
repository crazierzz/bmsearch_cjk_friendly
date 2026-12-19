"""Interactive pager (§5.8): n / p / number / q, Enter after each key.

Enabled only when stdout is a TTY and ``--page`` was not given.  A page is
rendered once; commands that do not change the page (a rejected ``n`` on the
last page, an unknown key) only print a note on stderr instead of redrawing.
"""

from __future__ import annotations

import inspect
import sys
from typing import Awaitable, Callable

PROMPT = "> "
CLEAR = "[H[2J"   # home cursor, then clear

NEXT = ("", "n", "next", " ")
PREV = ("p", "prev", "b", "back")
QUIT = ("q", "quit", "exit")


class Pager:
    def __init__(
        self,
        render: Callable[[int], bool],
        on_detail: Callable[[int], Awaitable[None] | None] | None = None,
        prepare: Callable[[int], Awaitable[None]] | None = None,
        start: int = 1,
        stdin=None,
        stdout=None,
        stderr=None,
        clear: bool = False,
    ) -> None:
        self.render = render  # returns has_next
        self.on_detail = on_detail
        self.prepare = prepare   # async, called before rendering a page
        self.page = start
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.stderr = stderr or sys.stderr
        self.clear = clear

    async def run(self) -> int:
        while True:
            if self.prepare is not None:
                await self.prepare(self.page)
            self._clear()
            has_next = self.render(self.page)
            moved = False
            while not moved:
                cmd = self._read()
                if cmd == "quit":
                    return self.page
                if cmd == "next":
                    if has_next:
                        self.page += 1
                        moved = True
                    else:
                        self._note("already on the last page")
                elif cmd == "prev":
                    if self.page > 1:
                        self.page -= 1
                        moved = True
                    else:
                        self._note("already on the first page")
                elif isinstance(cmd, int):
                    if self.on_detail is None:
                        self._note("details are not available here")
                    elif 1 <= cmd <= 99:
                        result = self.on_detail(cmd)
                        if inspect.isawaitable(result):
                            await result
                        # redraw the page the user came from, so the list is
                        # back on screen after "回车返回列表"
                        moved = True
                    else:
                        self._note("index out of range")
                else:
                    self._note("unknown command: n next / p prev / <number> details / q quit")

    def _clear(self) -> None:
        """Put the first line of the page at the top of the terminal."""
        if not self.clear:
            return
        try:
            self.stdout.write(CLEAR)
            self.stdout.flush()
        except Exception:  # pragma: no cover
            pass

    def _read(self):
        try:
            self.stdout.write(PROMPT)
            self.stdout.flush()
            raw = self.stdin.readline()
        except (EOFError, KeyboardInterrupt):
            self.stdout.write("\n")
            return "quit"
        if raw == "":
            self.stdout.write("\n")
            return "quit"
        cmd = raw.strip().lower()
        if cmd in QUIT:
            return "quit"
        if cmd in NEXT:
            return "next"
        if cmd in PREV:
            return "prev"
        if cmd.isdigit():
            return int(cmd)
        return "unknown"

    def _note(self, msg: str) -> None:
        self.stderr.write(f"note: {msg}\n")
        self.stderr.flush()
