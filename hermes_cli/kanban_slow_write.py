"""One log line for a board write that waited for the write lock, held it, or wrote its journal lines, for 1 s or more
(t_49f10888).

Every worker writes through one lock per board, and nothing recorded who holds it for long. ``state.db`` has the same
idea in ``persistence/sqlite/_state/lockowners.py``. A hold is a WARNING; the others alone are INFO, because on a busy board
most writes wait, and errors.log keeps only a few hours.

The line also says which board, and where a hold went (t_0413fb9d): ``statements`` (inside ``execute``), ``journal``
(the append to the board's journal; on a WAL board that touches no file), ``commit``, and ``code``, everything else that
ran between them, fetching rows included. After the lock was released, when only this caller waits: ``journal_after_s``,
the write to the journal file, and ``checkpoint_s``, the WAL checkpoint.

``cpu_s`` is the CPU time this thread got during the hold. Far below ``hold_s``, the thread was waiting, not working:
for the GIL, which every statement gives up and takes back, for the disk, or for a core.

``longest_statement_ms`` and ``sql`` name the one statement that took longest, out of ``statements_n`` (t_11adcb4c): a
large ``statements_s`` with a small ``longest_statement_ms`` is many statements, not a slow one.

``lifted=1``: the thread was lifted out of macOS's Utility tier for this write (``kanban_lock_priority``).
``lift_ended_early=1``: the lift ended before the write did, at its CPU limit.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Iterator, Optional

from hermes_cli.kanban_lock_priority import Lift

logger = logging.getLogger(__name__)

SLOW_S = 1.0
_SQL_CHARS = 80


class TxnClock:
    """Times one ``write_txn``: enter it around BEGIN, call :meth:`ended` once COMMIT or ROLLBACK is done. The lock is
    held until :meth:`released`, or until :meth:`ended` when nobody called that. Over the same span the thread is
    lifted out of macOS's Utility tier (``kanban_lock_priority``)."""

    def __init__(self, conn: Optional[sqlite3.Connection] = None) -> None:
        self._conn = conn if isinstance(conn, TimedConnection) else None
        self._lift = Lift(self._conn)

    def __enter__(self) -> None:
        self._begun: Optional[float] = None
        self._released: Optional[float] = None
        self._cpu = 0.0
        self._spent = {"statements": 0.0, "journal": 0.0, "commit": 0.0}
        self._journal_after = 0.0
        self._gap, self._gap_after, self._last_sql = 0.0, "", "BEGIN"
        self._statements, self._longest, self._longest_sql = 0, 0.0, ""
        self._lift.start()
        self._asked = time.monotonic()

    def __exit__(self, failed, *_exc) -> None:
        if failed:
            self.ended()
            return
        self._begun = self._last_end = time.monotonic()
        self._cpu = -time.thread_time()
        if self._conn is not None:
            self._conn.txn_clock = self

    @contextlib.contextmanager
    def step(self, name: str, sql: str = "") -> Iterator[None]:
        """Book this block to ``name``, and the pause before it to the statement it followed. A Ctrl-C that arrived
        inside a statement is raised after it, or before the next one when it arrived while rows were fetched."""
        if not sql.startswith("ROLLBACK"):
            self._lift.raise_caught()
        start = time.monotonic()
        if start - self._last_end > self._gap:
            self._gap, self._gap_after = start - self._last_end, self._last_sql
        try:
            yield
        finally:
            self._last_end = time.monotonic()
            self._last_sql = sql or name
            took = self._last_end - start
            self._spent[name] += took
            if name == "statements":
                self._statements += 1
                if took > self._longest:
                    self._longest, self._longest_sql = took, sql
            self._lift.check()
            self._lift.raise_caught()

    def released(self) -> None:
        """COMMIT has returned: the write lock is free. What runs on the connection from here is not part of the hold."""
        self._released = time.monotonic()
        self._cpu += time.thread_time()
        self.detach()

    @contextlib.contextmanager
    def journal_after_lock(self) -> Iterator[None]:
        start = time.monotonic()
        try:
            yield
        finally:
            self._journal_after += time.monotonic() - start

    def detach(self) -> None:
        self._lift.end()
        if self._conn is not None:
            self._conn.txn_clock = None

    def ended(self) -> None:
        now = time.monotonic()
        if self._begun and self._released is None:
            self._cpu += time.thread_time()
        self.detach()
        wait_s = (self._begun or now) - self._asked
        free = self._released or now
        hold_s = free - self._begun if self._begun else 0.0
        if max(wait_s, hold_s, self._journal_after) < SLOW_S:
            return
        frame = sys._getframe(1)        # back to the function that holds the ``with write_txn(...)`` block
        while frame.f_back and (frame.f_code.co_filename in (__file__, contextlib.__file__)
                                or frame.f_code.co_name in ("write_txn", "heartbeat_txn")):
            frame = frame.f_back
        logger.log(logging.WARNING if hold_s >= SLOW_S else logging.INFO,
                   "kanban.db slow write: wait_s=%.1f hold_s=%.1f verb=%s.%s pid=%d%s lifted=%d%s", wait_s, hold_s,
                   Path(frame.f_code.co_filename).stem, frame.f_code.co_name, os.getpid(),
                   self._detail(hold_s, now - free) if self._begun else " (gave up waiting)",
                   self._lift.applied, " lift_ended_early=1" if self._lift.ended_early else "")

    def _detail(self, hold_s: float, after_s: float) -> str:
        if self._conn is None:
            return ""
        code_s = max(0.0, hold_s - sum(self._spent.values()))
        return (f" board={_board_name(self._conn)} "
                + " ".join(f"{name}_s={spent:.1f}" for name, spent in self._spent.items())
                + f" code_s={code_s:.1f} cpu_s={self._cpu:.2f} journal_after_s={self._journal_after:.1f}"
                + f" checkpoint_s={max(0.0, after_s - self._journal_after):.1f}"
                + f" longest_pause_s={self._gap:.1f} after={self._gap_after!r}"
                + f" statements_n={self._statements} longest_statement_ms={self._longest * 1000:.0f}"
                + f" sql={self._longest_sql!r}")


class TimedConnection(sqlite3.Connection):
    """A board connection whose statements are booked to the open :class:`TxnClock`, if there is one."""

    txn_clock: Optional[TxnClock] = None

    def execute(self, sql, *args):
        clock = self.txn_clock
        if clock is None:
            return super().execute(sql, *args)
        with clock.step("commit" if sql == "COMMIT" else "statements", " ".join(sql[:_SQL_CHARS * 2].split())[:_SQL_CHARS]):
            return super().execute(sql, *args)


@contextlib.contextmanager
def journal_step(conn: sqlite3.Connection) -> Iterator[None]:
    """Book this block as the journal append of ``conn``'s open write, if one is being timed."""
    clock = getattr(conn, "txn_clock", None)
    with clock.step("journal") if clock is not None else contextlib.nullcontext():
        yield


def _board_name(conn: sqlite3.Connection) -> str:
    """The board's name from its file: ``<home>/kanban.db`` is ``default``, others are ``boards/<name>/kanban.db``."""
    from hermes_cli.kanban_db_connect import _main_db_file
    path = Path(_main_db_file(conn) or "?")
    return path.parent.name if path.parent.parent.name == "boards" else "default"
