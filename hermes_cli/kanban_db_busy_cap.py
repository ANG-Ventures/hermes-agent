"""A shorter wait for a board's locks, for a caller whose asker stops waiting.

A board open waits the configured busy timeout for another writer, and its first open in a process waits the init
lock too, before the caller holds a connection it could set a wait on. :func:`busy_wait_capped` caps both for every
open made inside it; ``kanban_db_connect`` reads the cap through :func:`capped_ms` and :func:`capped_seconds`.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import Iterator, Optional

_CAP_MS: ContextVar[Optional[int]] = ContextVar("kanban_busy_cap_ms", default=None)


@contextlib.contextmanager
def busy_wait_capped(ms: float) -> Iterator[None]:
    """A connection opened inside waits at most ``ms`` for a lock per try, from its first statement on: the open and
    the first-open initialization too. For the notifier on a board's home (``gateway.kanban_watchers_notifier``)."""
    token = _CAP_MS.set(max(1, int(ms)))
    try:
        yield
    finally:
        _CAP_MS.reset(token)


def capped_ms(timeout_ms: int) -> int:
    cap = _CAP_MS.get()
    return timeout_ms if cap is None else min(timeout_ms, cap)


def capped_seconds(seconds: float) -> float:
    cap = _CAP_MS.get()
    return seconds if cap is None else min(seconds, cap / 1000.0)
