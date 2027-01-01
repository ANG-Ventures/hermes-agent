"""What a board write leaves until ``kanban.db``'s one write lock is free (t_5f2a0f7b).

Every board write of the fleet waits for that lock, and an fsync takes seconds on a busy disk. So nothing but the
commit itself may wait for the disk while it is held, and a heartbeat does not even do that.
"""
from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from hermes_cli import kanban_close_dry_run as _dry, kanban_db_connect as kbc, kanban_journal
from hermes_cli.kanban_db_board_registry import PINNED_SLUG, raw_db_pin
from hermes_cli.kanban_slow_write import TimedConnection, TxnClock, journal_step


def _open_journal(conn: sqlite3.Connection, board: Optional[str]) -> Optional[kanban_journal.OpenJournal]:
    """A place for one journal line of the open ``write_txn``, queued for after COMMIT. Each line has its own, so the
    rollback of a savepoint drops exactly the lines taken inside it. None when ``write_txn`` has none open on ``conn``:
    the caller syncs its line itself."""
    entry = kbc._POST_COMMIT.get(id(conn))
    if entry is None or entry[0] is not conn:
        return None
    entry[1].append(kanban_journal.OpenJournal(board))
    return entry[1][-1]


def journal_board(conn: sqlite3.Connection, known: Optional[list] = None):
    """The board of the journal lines on ``conn``, looked up once per ``write_txn``, which keeps it in ``known``. The
    lookup goes through every board's directory: in a busy gateway one took up to 1.8 s of the write lock
    (t_de07374d). It is made again when it named no board, and when the file it named is no longer the one ``conn`` has
    open: a board can be re-pointed while the write waits for the lock. That check is one ``stat`` per line."""
    if known is None:
        entry = kbc._POST_COMMIT.get(id(conn))
        known = entry[2] if entry is not None and entry[0] is conn else []
    opened = getattr(conn, "_hermes_open_identity", None)
    if known:
        board, file = known[0]
        if kbc._kb._path_identity(file or Path(raw_db_pin()).expanduser()) == opened:
            return board
        known.clear()
    board = kbc._kb._journal_board_slug(conn)
    if isinstance(board, str) and opened is not None:
        # The pin's own board is whatever file the pin names now, so its path is not kept.
        known.append((board, None if board == PINNED_SLUG else kbc._kb._board_db_path_ignoring_pin(board)))
    return board


def known_board(conn: sqlite3.Connection) -> list:
    """:func:`journal_board` before the lock is taken: what the ``write_txn`` starts with as ``known``."""
    known: list = []
    journal_board(conn, known)
    return known


def _is_wal(conn: sqlite3.Connection) -> bool:
    return conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def append_journal_line(conn: sqlite3.Connection, board: Optional[str], task_id, kind: str, payload, **kw) -> None:
    """Take the line under the lock, so its ``seq`` is the commit order. On a WAL board the lines go to the file once
    the lock is free (:func:`commit`), and their fsync, one per transaction, runs before the board call returns. A
    rollback-journal board writes and syncs the line before COMMIT: there a power loss just after COMMIT can still
    undo the commit, and the line is what is left."""
    if _dry.active():
        return      # its write is rolled back, and a rollback-journal board would sync the line first
    into = _open_journal(conn, board) if _is_wal(conn) else None
    with journal_step(conn):
        kanban_journal.append(board, task_id, kind, payload, into=into, **kw)


def _write_journal(conn: sqlite3.Connection, clock: TxnClock) -> None:
    """The lines of the write that was just committed, in one write per journal file, before anything else that can
    take long: a process killed between COMMIT and here leaves a committed write without its lines."""
    entry = kbc._POST_COMMIT.get(id(conn))
    if entry is None or entry[0] is not conn:
        return
    journals: dict = {}
    for fn in entry[1]:
        if isinstance(fn, kanban_journal.OpenJournal) and journals.setdefault(fn.board, fn) is not fn:
            journals[fn.board].take_lines(fn)
    with clock.journal_after_lock():
        for journal in journals.values():
            journal.write_out()


def before_commit(conn: sqlite3.Connection, fn) -> None:
    """Like :func:`kanban_db_connect.on_commit`, but ``fn()`` is the transaction's last step: every write in it has succeeded and the
    writer lock is still held, so a journal line it queues has its place in the commit order across processes. COMMIT
    comes next, and only then is the line written. ``fn`` is no gate: when it fails, that is logged and the write stands."""
    entry = kbc._POST_COMMIT.get(id(conn))
    if conn.in_transaction and entry is not None and entry[0] is conn:
        entry[1].append(_Last(fn))
    else:
        kbc.on_commit(conn, fn)


class _Last(NamedTuple):
    fn: Callable[[], object]


def run_last(conn: sqlite3.Connection) -> None:
    actions = kbc._POST_COMMIT[id(conn)][1]
    last = [lambda: kbc._kb._krec.line_raw_events(conn), *(a.fn for a in actions if isinstance(a, _Last))]
    actions[:] = [a for a in actions if not isinstance(a, _Last)]
    for fn in last:
        try:
            fn()
        except Exception as exc:  # health: allow BLE001 -- the journal is a net, never a gate; logged
            kbc._kb._log.warning("kanban: a journal line was not taken: %s", exc)


def commit(conn: sqlite3.Connection, clock: TxnClock) -> None:
    """The last steps (:func:`before_commit`), COMMIT, tell ``clock`` that the lock is free, write the journal lines, then the checkpoint that SQLite would
    have run inside COMMIT.

    SQLite runs its automatic checkpoint after it has released the write lock but before COMMIT returns, so a slow one
    was counted as a hold (t_0413fb9d). This is the same checkpoint, at the same number of WAL frames and with the same
    ``synchronous``. Before SQLite 3.51 the number of frames cannot be asked for: COMMIT keeps its checkpoint there, as
    it does on a connection that is not timed, and the journal lines wait for it."""
    run_last(conn)
    split = isinstance(conn, TimedConnection) and sqlite3.sqlite_version_info >= (3, 51, 0)
    own = conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] if split else 0
    if own <= 0:
        kbc._execute_boundary_with_retry(conn, "COMMIT")
        clock.released()
        _write_journal(conn, clock)
        return
    conn.execute("PRAGMA wal_autocheckpoint=0")
    try:
        kbc._execute_boundary_with_retry(conn, "COMMIT")
        clock.released()
    finally:
        conn.execute(f"PRAGMA wal_autocheckpoint={own}")
    _write_journal(conn, clock)
    with contextlib.suppress(sqlite3.Error):        # as SQLite does: the commit stands, the next writer checkpoints
        if conn.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()[1] >= own:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()


@contextlib.contextmanager
def heartbeat_txn(conn: sqlite3.Connection, *, journals: bool = False):
    """``write_txn`` for a write that only says "still alive": the lock is held without waiting for the disk. Never for
    card state, nor for a heartbeat with a note: somebody wrote that.

    ``synchronous=NORMAL``: COMMIT does not fsync the WAL; the next ordinary commit or checkpoint does, for these
    frames too. A process crash loses nothing. A power loss can lose the last heartbeats, never the file and never a
    row that an ordinary commit made durable. ``wal_autocheckpoint=0``: the checkpoint is left to the next ordinary
    commit, so it still only runs with ``synchronous=FULL`` (``sqlite_support._enforce_macos_synchronous_full``).
    A rollback-journal board keeps FULL: there NORMAL can damage the file.

    The connection leaves here with its own settings or closed, whatever interrupts it: the next write on it may be
    card state.
    """
    relaxed = not conn.in_transaction and _is_wal(conn)
    own = {name: conn.execute(f"PRAGMA {name}").fetchone()[0]
           for name in ("synchronous", "wal_autocheckpoint")} if relaxed else {}
    restored = not relaxed
    try:
        try:
            if relaxed:
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA wal_autocheckpoint=0")
            with kbc.write_txn(conn, journals=journals):
                yield conn
        finally:
            if relaxed:
                if conn.in_transaction:     # a KeyboardInterrupt can come before write_txn's rollback; SQLite refuses
                    conn.rollback()         # the change of synchronous while a transaction is open
                for name, value in own.items():
                    conn.execute(f"PRAGMA {name}={value}")
                restored = True
    finally:
        if not restored:
            conn.close()
