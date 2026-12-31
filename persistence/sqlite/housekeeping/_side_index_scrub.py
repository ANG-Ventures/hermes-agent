"""The stepped merge of ``_index_scrub`` on a plugin's own SQLite file (``persistence_assembly.scrub_side_index``)."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Optional

from sqlite_support import is_sqlite_wal_reset_vulnerable

from .._side_checkpoint import open_checkpoint_connection, truncating_checkpoint
from ._index_scrub import PASS_KEY, scrub_index_step, segments
from .maintenance import _scrub_steps

__all__ = ["scrub_side_index"]

logger = logging.getLogger("hermes_state")

#: Pages of each segment that are read before the write lock is taken, from where the merge is. FTS5 ends a step only
#: between two words, so the commonest word sets the longest hold: 13 MB in one write in a store of 2.5 GB. Waiting for
#: the disk was half of that hold.
_READ_AHEAD_PAGES = 2_000


class _SideFile:
    """What ``_scrub_steps`` and ``room_for_steps`` use of a ``StoreHolder``."""

    def __init__(self, conn: sqlite3.Connection, db_path: Path, meta: str) -> None:
        self.db_path, self._conn, self._meta = db_path, conn, meta
        self._checkpoints: Optional[sqlite3.Connection] = None
        self._read_to: dict[tuple[str, int], int] = {}
        conn.execute("PRAGMA cache_size=-65536")  # a step's pages fit: none is written before the commit and read again
        if sys.platform != "darwin":  # there it is needed against half-written pages, and costs little
            # A power cut may undo the last steps, never damage the file: a checkpoint syncs the log first.
            conn.execute("PRAGMA synchronous=NORMAL")
        # On a SQLite with the WAL-reset bug a checkpoint beside a writer is not safe: its own ones stay on there.
        self._may_checkpoint = not is_sqlite_wal_reset_vulnerable()
        if self._may_checkpoint:
            conn.execute("PRAGMA wal_autocheckpoint=0")  # inside COMMIT one holds the write lock

    def _read_ahead(self) -> None:
        try:
            self._read_segments()
        except (sqlite3.Error, IndexError) as exc:  # it only saves time; the step itself says what is wrong
            logger.debug("no read-ahead in the search index of %s: %s", self.db_path, exc)

    def _read_segments(self) -> None:
        state = self._conn.execute(f"SELECT value FROM {self._meta} WHERE key=?", (PASS_KEY,)).fetchone()
        if state is None or not (left := json.loads(state[0]).get("left")):
            return
        for segment, first, last in segments(self._conn, left[0]):
            begin = max(first, self._read_to.get((left[0], segment), 0) + 1)
            end = min(last, first + _READ_AHEAD_PAGES)
            if begin <= end:
                self._conn.execute(f"SELECT SUM(length(block)) FROM {left[0]}_data WHERE id BETWEEN ? AND ?",
                                   ((segment << 37) + begin, (segment << 37) + end)).fetchone()
                self._read_to[left[0], segment] = end

    def _execute_write(self, fn: Callable[[sqlite3.Connection], bool], patience_s: float) -> bool:
        self._read_ahead()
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
        try:
            if self._checkpoints is None:
                self._checkpoints = open_checkpoint_connection(self.db_path, create=False)
                self._checkpoints.execute("PRAGMA synchronous=FULL")
            return checkpoint(self._checkpoints, self.db_path)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("WAL checkpoint of %s failed: %s", self.db_path, exc)
            return False

    def close(self) -> None:
        self._try_wal_checkpoint(truncating_checkpoint)  # the pages that the merge replaced are in the log too
        if self._checkpoints is not None:
            self._checkpoints.close()


def scrub_side_index(conn: sqlite3.Connection, db_path: Path, indexes: Mapping[str, str], meta: str, budget_s: float,
                     go_on: Callable[[sqlite3.Connection], bool]) -> None:
    """See ``persistence_assembly.scrub_side_index``."""
    file = _SideFile(conn, db_path, meta)
    try:
        _scrub_steps(file, budget_s, lambda step: not go_on(step) or scrub_index_step(step, indexes, meta))
    finally:
        file.close()
