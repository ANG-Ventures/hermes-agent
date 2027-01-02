"""The dispatcher tick's turn at a board's dispatch lock (t_3e5a3881).

The tick used to try ``.dispatch.lock`` once and give up, while every ``kanban admit`` polled it for up to
300 s, so under many admits the tick lost each time (2026-12-26: 23 of 29 ticks skipped in two half hours).
Waiting alone is not enough: N polling admits still win most gaps. So the waiting tick also holds a second
lock, ``<db>.dispatch.turn.lock``, and an admit does not try the board lock while that one is held: the tick gets
the next gap, whoever is queued.

Admit cannot starve in turn. A tick holds the turn only while it waits (at most its own bound), and a turn is
taken at most once per :data:`TURN_SPACING` bounds per board, whatever the tick rate or the number of
dispatchers; in between, tick and admit compete as before. The turn is an OS file lock, so a dispatcher that
dies waiting frees it.
"""
from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Optional

from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc

# Median admit hold: 8.8 s (1,040 holds on 2026-12-26; 13% held longer than 15 s).
TICK_LOCK_WAIT_S = 15.0
TURN_SPACING = 2.0
_POLL_S = 0.05


@dataclass
class TickLock:
    """``held``: this tick has the board. ``paused``, ``waited_s`` and ``holder`` (the last one seen) explain
    a skip."""

    held: bool = False
    paused: bool = False
    waited_s: float = 0.0
    holder: dict = field(default_factory=dict)


def _turn_path(db_path: Path) -> Path:
    # ``.lock``: hermes-home's board snapshot retention moves any other old ``kanban.db.*`` to the trash.
    return db_path.with_name(db_path.name + ".dispatch.turn.lock")


def _try_exclusive(handle: BinaryIO) -> bool:
    try:
        return _kbc._try_lock_nb(handle)
    except OSError:
        return False


class _Turn:
    """This tick's claim on the next gap; a board whose turn file cannot be opened or stamped has no turns."""

    def __init__(self, db_path: Path, wait_s: float):
        self._spacing_s = TURN_SPACING * wait_s
        self._claimed = False
        self._handle: Optional[BinaryIO] = None
        if wait_s > 0:
            with contextlib.suppress(OSError):
                # Unbuffered: a stamp that failed must not be tried again, and raise, when the file closes.
                self._handle = _turn_path(db_path).open("a+b", buffering=0)

    def claim(self) -> None:
        if self._handle is None or self._claimed or not _try_exclusive(self._handle):
            return
        now = time.time()
        try:
            # A stamp from the future (the clock was set back) does not block a turn.
            if 0 <= now - self._last_claim() < self._spacing_s:
                _kbc._unlock(self._handle)
                return
            self._handle.truncate(0)
            self._handle.write(repr(now).encode("ascii"))
        except OSError:  # without its stamp a turn has no spacing: this tick only polls the board lock
            self.close()
            return
        self._claimed = True

    def _last_claim(self) -> float:
        assert self._handle is not None
        self._handle.seek(0)
        try:
            return float(self._handle.read(64))
        except ValueError:
            return float("-inf")

    def close(self) -> None:
        if self._handle is None:
            return
        if self._claimed:
            _kbc._unlock(self._handle)
        self._handle.close()
        self._handle = None


@contextlib.contextmanager
def tick_lock(db_path: Path, wait_s: float,
              may_dispatch: Optional[Callable[[], bool]] = None) -> Iterator[TickLock]:
    """The board's dispatch lock for one tick, waiting at most ``wait_s`` (0 = one try) with the turn held.
    Blocks the calling thread, so the gateway runs its tick off the event loop. ``may_dispatch`` is the pause
    gate the caller read before the tick; it is read again here, because a pause may have been set while this
    board, or one before it in the same pass, waited. So is where the board lives: the last pack of a board move holds
    this lock (``kanban_move_guard.no_dispatch``), and a tick that gets it after that has a stale copy open."""
    from hermes_cli.kanban_move_guard import closed
    start = time.monotonic()
    got = TickLock()
    with contextlib.closing(_Turn(db_path, wait_s)) as turn:
        while True:
            with _kbc._dispatch_tick_lock(db_path) as held:
                got.waited_s = time.monotonic() - start
                if held:
                    turn.close()  # the turn is for waiting: admits queue on the board lock again
                    got.held = (may_dispatch is None or may_dispatch()) and not closed(db_path)
                    got.paused = not got.held
                    yield got
                    return
            got.holder = _kb._read_dispatch_lock_holder(db_path) or got.holder
            if got.waited_s >= wait_s:
                break
            turn.claim()
            time.sleep(min(_POLL_S, wait_s - got.waited_s))
    yield got


def skipped_tick(lock: TickLock, db_path: Path) -> _kb.DispatchResult:
    """The logged result of a tick that changed nothing: the board lock stayed taken, or a pause came first."""
    if lock.paused:
        _kb._log.info("skipped: dispatch was paused while this tick waited %.1fs for the board lock (board=%s)",
                      lock.waited_s, db_path)
        return _kb.DispatchResult(skipped_locked=True, spawn_paused="dispatch paused during the lock wait")
    _kb._log.warning("%s; this tick waited %.1fs (board=%s)",
                     _kb.format_dispatch_lock_skip(lock.holder), lock.waited_s, db_path)
    return _kb.DispatchResult(skipped_locked=True, lock_holder=lock.holder)


def tick_is_waiting(db_path: Path) -> bool:
    """True while a dispatcher tick holds the turn: an admit leaves the board lock's next gap to it."""
    try:
        handle = _turn_path(db_path).open("rb")
    except OSError:
        return False
    with handle:
        return not _shareable(handle)


def _shareable(handle: BinaryIO) -> bool:
    """No exclusive holder. POSIX asks for a SHARED lock, so two admits looking at once never read each other
    as a tick; Windows has none, and there such a clash costs the admit one poll."""
    if os.name == "nt":
        free = _try_exclusive(handle)
        if free:
            _kbc._unlock(handle)
        return free
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError:
        return True  # no flock here: nobody can hold a turn either
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    return True
