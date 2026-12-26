"""What a board write leaves until ``kanban.db``'s one write lock is free (t_5f2a0f7b).

Every board write of the fleet waits for that lock, and an fsync takes seconds on a busy disk. So nothing but the
commit itself may wait for the disk while it is held, and a heartbeat does not even do that.
"""
from __future__ import annotations

import contextlib
import sqlite3
from typing import Callable, Optional

from hermes_cli import kanban_db_connect as kbc, kanban_journal


def after_commit_once(conn: sqlite3.Connection, fn: Callable[[], object]) -> bool:
    """Queue ``fn`` for after the open ``write_txn``'s COMMIT, unless an equal one is queued. False, and nothing is
    queued, when ``write_txn`` has none open on ``conn``: the caller does the work itself."""
    entry = kbc._POST_COMMIT.get(id(conn))
    if entry is None or entry[0] is not conn:
        return False
    if fn not in entry[1]:
        entry[1].append(fn)
    return True


def append_journal_line(conn: sqlite3.Connection, board: Optional[str], task_id, kind: str, payload, **kw) -> None:
    """Append under the lock, so the journal's order is the commit order; its fsync, one per transaction, runs once the
    lock is free and before the board call returns."""
    later = after_commit_once(conn, kanban_journal.Sync(board))
    kanban_journal.append(board, task_id, kind, payload, sync=not later, **kw)


@contextlib.contextmanager
def heartbeat_txn(conn: sqlite3.Connection):
    """``write_txn`` for a write that only says "still alive": the lock is held without waiting for the disk. Never for
    card state.

    ``synchronous=NORMAL``: COMMIT does not fsync the WAL; the next ordinary commit or checkpoint does, for these
    frames too. A process crash loses nothing. A power loss can lose the last heartbeats, never the file and never a
    row that an ordinary commit made durable. ``wal_autocheckpoint=0``: the checkpoint is left to the next ordinary
    commit, so it still only runs with ``synchronous=FULL`` (``sqlite_support._enforce_macos_synchronous_full``).
    A rollback-journal board keeps FULL: there NORMAL can damage the file.
    """
    relaxed = not conn.in_transaction and conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    if relaxed:
        [(pages,)] = conn.execute("PRAGMA wal_autocheckpoint")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    try:
        with kbc.write_txn(conn):
            yield conn
    finally:
        if relaxed:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(f"PRAGMA wal_autocheckpoint={pages}")
