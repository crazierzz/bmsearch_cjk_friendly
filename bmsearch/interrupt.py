"""Ctrl+C handling: the server-side query must really stop (§6.5).

Closing the connection is *not* a cancel -- PostgreSQL would keep scanning for
up to ``statement_timeout``.  So on SIGINT we issue ``pg_cancel_backend(pid)``
from a short-lived control connection, wait until ``pg_stat_activity`` reports
the backend idle, and only then exit with code 130.  A second Ctrl+C escalates
to ``pg_terminate_backend``.

Windows note: ``loop.add_signal_handler`` is unavailable there, and the
interpreter only runs ``signal.signal`` handlers at bytecode boundaries.  The
main coroutine therefore waits in 100 ms slices (see :func:`wait_task`), which
keeps the handler latency bounded on every platform.
"""

from __future__ import annotations

import asyncio
import signal
import sys
from dataclasses import dataclass, field

import asyncpg

from . import db


@dataclass
class InterruptState:
    loop: asyncio.AbstractEventLoop | None = None
    dsn: str = ""
    pid: int = 0
    count: int = 0
    progress: object | None = None
    busy: bool = False

    def reset(self) -> None:
        self.count = 0
        self.busy = False

    @property
    def interrupted(self) -> bool:
        return self.count > 0

    def as_json(self) -> dict:
        return {"count": self.count, "pid": self.pid}


state = InterruptState()


def install(loop: asyncio.AbstractEventLoop, dsn: str, pid: int, progress=None) -> None:
    state.loop = loop
    state.dsn = dsn
    state.pid = pid
    state.progress = progress
    state.reset()
    try:
        if sys.platform != "win32":
            loop.add_signal_handler(signal.SIGINT, _handle)
            return
    except (NotImplementedError, RuntimeError):  # pragma: no cover
        pass
    signal.signal(signal.SIGINT, _handle)


def uninstall() -> None:
    try:
        if sys.platform != "win32" and state.loop is not None:
            state.loop.remove_signal_handler(signal.SIGINT)
            return
    except (NotImplementedError, RuntimeError, ValueError):  # pragma: no cover
        pass
    try:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    except (ValueError, OSError):  # pragma: no cover
        pass


def _handle(signum=None, frame=None) -> None:  # noqa: ARG001 - signal signature
    loop = state.loop
    if loop is None or loop.is_closed():
        raise KeyboardInterrupt
    state.count += 1
    if state.progress is not None:
        try:
            state.progress.clear()
        except Exception:  # pragma: no cover
            pass
    if state.count == 1:
        _stderr("canceling …")
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_cancel(False)))
    else:
        _stderr("terminating …")
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_cancel(True)))


def _stderr(msg: str) -> None:
    try:
        sys.stderr.write(msg + "\n")
        sys.stderr.flush()
    except Exception:  # pragma: no cover
        pass


async def _cancel(terminate: bool) -> None:
    try:
        await db.cancel_and_verify(state.dsn, state.pid, terminate=terminate)
    except Exception:  # pragma: no cover - best effort
        pass


async def wait_task(task: asyncio.Task):
    """Await ``task`` while staying responsive to SIGINT (100 ms slices)."""
    while True:
        done, _ = await asyncio.wait({task}, timeout=0.1)
        if done:
            return task.result()


async def finish_interrupt() -> int:
    """Confirm the backend is idle and report the cancel."""
    if state.pid:
        try:
            await db.cancel_and_verify(state.dsn, state.pid, terminate=state.count > 1)
        except Exception:  # pragma: no cover - best effort
            pass
    _stderr("canceled")
    return 130


def is_cancel(exc: BaseException) -> bool:
    return isinstance(exc, asyncpg.exceptions.QueryCanceledError)
