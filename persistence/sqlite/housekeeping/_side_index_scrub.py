"""The stepped merge of ``_index_scrub`` on a plugin's own SQLite file (``persistence_assembly.scrub_side_index``)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Optional

from sqlite_support import is_sqlite_wal_reset_vulnerable

from .._side_checkpoint import open_checkpoint_connection, truncating_checkpoint
from ._index_scrub import scrub_index_step
from .maintenance import _scrub_steps

__all__ = ["scrub_side_index"]


class _SideFile:
    """What ``_scrub_steps`` and ``room_for_steps`` use of a ``StoreHolder``."""

    def __init__(self, conn: sqlite3.Connection, db_path: Path) -> None:
        self.db_path, self._conn = db_path, conn
        self._checkpoints: Optional[sqlite3.Connection] = None
        # On a SQLite with the WAL-reset bug a checkpoint beside a writer is not safe: its own ones stay on there.
        self._may_checkpoint = not is_sqlite_wal_reset_vulnerable()
        if self._may_checkpoint:
            conn.execute("PRAGMA wal_autocheckpoint=0")  # inside COMMIT one holds the write lock

    def _execute_write(self, fn: Callable[[sqlite3.Connection], bool], patience_s: float) -> bool:
        self._conn.execute(f"PRAGMA busy_timeout={int(patience_s * 1000)}")
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(self._conn)
            self._conn.execute("COMMIT")
            return result
        except BaseException:
            if self._conn.in_transaction:  # a full disk ends it by itself
                self._conn.execute("ROLLBACK")
            raise

    def _try_wal_checkpoint(self, checkpoint: Callable[[sqlite3.Connection, Path], bool]) -> bool:
        if not self._may_checkpoint:
            return False
        if self._checkpoints is None:
            self._checkpoints = open_checkpoint_connection(self.db_path, create=False)
            self._checkpoints.execute("PRAGMA synchronous=FULL")
        return checkpoint(self._checkpoints, self.db_path)

    def close(self) -> None:
        if self._checkpoints is not None:
            self._checkpoints.close()


def scrub_side_index(conn: sqlite3.Connection, db_path: Path, indexes: Mapping[str, str], meta: str, budget_s: float,
                     go_on: Callable[[sqlite3.Connection], bool]) -> None:
    """See ``persistence_assembly.scrub_side_index``."""
    file = _SideFile(conn, db_path)
    try:
        _scrub_steps(file, budget_s, lambda step_conn: not go_on(step_conn) or scrub_index_step(step_conn, indexes, meta))
    finally:  # the pages that the merge replaced are in the log too; and when the disk filled up, that is given back
        try:
            file._try_wal_checkpoint(truncating_checkpoint)
        finally:
            file.close()
