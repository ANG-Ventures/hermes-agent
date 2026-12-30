"""WAL checkpoints on a connection and a thread of their own, so that no commit waits for one.

SQLite's automatic checkpoint runs inside COMMIT, while the caller still holds its own locks: 9.8 s, 18.2 s and 283.9 s
on state.db (t_b6742fb1). A writer that uses this module runs with ``wal_autocheckpoint=0`` instead, and every
``CHECKPOINT_EVERY_N_WRITES`` commits a side thread copies the WAL into the database with a PASSIVE checkpoint, which
blocks no writer. Durability is unchanged: a checkpoint copies frames the commit has already synced.

``StoreHolder`` drives the functions here for state.db, under its own generation guards. ``SideCheckpointer`` drives them
for a plugin's own file (``persistence_assembly.side_checkpointer``).
"""

import logging
import os
import sqlite3
import struct
import threading
from pathlib import Path
from typing import Optional

from persistence.sqlite._state.dbfile import _connect_tracked_db
from sqlite_support import (
    _apply_macos_checkpoint_barrier, _enforce_macos_synchronous_full, empty_wal, is_sqlite_wal_reset_vulnerable,
)

# The holder's logger, so log filtering/capture is unchanged.
logger = logging.getLogger("hermes_state")

CHECKPOINT_EVERY_N_WRITES = 50


def wal_header_damage(db_path: Path) -> Optional[str]:
    """Why the -wal header is not one SQLite wrote, or None (absent or empty WAL is fine).

    A handle that never read the damage still trusts its -shm index, so a checkpoint copies whatever
    now sits at those -wal offsets over the main file (#146297 scenario B). O(1): magic, version,
    page size and header checksum. SQLite holds no POSIX locks on -wal (they live on the main file
    and -shm), so this plain open/close cancels none of the process's locks."""
    wal_path = os.fspath(db_path) + "-wal"
    try:
        with open(wal_path, "rb") as fh:
            head = fh.read(32)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"an unreadable WAL header ({exc})"
    if not head:
        return None
    if len(head) < 32:
        return f"a truncated WAL header ({len(head)} bytes)"
    magic, version, page_size = struct.unpack(">III", head[:12])
    if (magic not in (0x377F0682, 0x377F0683) or version != 3007000
            or page_size & (page_size - 1) or not 512 <= page_size <= 65536):
        return "a WAL header SQLite did not write"
    words = struct.unpack(("<", ">")[magic & 1] + "6I", head[:24])
    s0 = s1 = 0
    for i in range(0, 6, 2):
        s0 = (s0 + words[i] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[i + 1] + s0) & 0xFFFFFFFF
    if (s0, s1) != struct.unpack(">II", head[24:32]):
        return "a WAL header with a bad checksum"
    return None


def open_checkpoint_connection(db_path: Path, *, create: bool = True) -> sqlite3.Connection:
    conn = _connect_tracked_db(
        db_path if create else f"{db_path.as_uri()}?mode=rw", uri=not create,
        tracking_path=db_path, check_same_thread=False, timeout=1.0, isolation_level=None,
    )
    # Per-connection pragmas: the writer's barrier does not reach the connection that actually
    # checkpoints. Without F_FULLFSYNC a panic after the WAL reset can lose the copied pages (t_e8c62e86).
    _apply_macos_checkpoint_barrier(conn)
    _enforce_macos_synchronous_full(conn)
    return conn


def passive_checkpoint(conn: sqlite3.Connection, db_path: Path) -> None:
    damage = wal_header_damage(db_path)
    if damage is not None:
        logger.warning("WAL checkpoint (PASSIVE) skipped for %s: %s", db_path, damage)
        return
    result = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    if result and result[1] > 0:
        logger.debug("WAL checkpoint: %d/%d pages checkpointed", result[2], result[1])


def truncating_checkpoint(conn: sqlite3.Connection, db_path: Path, *, wait_ms: int = 250) -> bool:
    """Empty the -wal, for text a user's delete removed -> whether it is empty. The PASSIVE checkpoint before it copies
    the bulk while writers go on; the TRUNCATE holds them for the few frames left and at most *wait_ms* of waiting."""
    if wal_header_damage(db_path) is None:
        passive_checkpoint(conn, db_path)
        return empty_wal(conn, wait_ms=wait_ms)
    return False


class SideCheckpointer:
    """The checkpoints of one database file for all of this process's connections to it.

    Each connection that runs with ``wal_autocheckpoint=0`` holds it from :func:`acquire` to :meth:`release` and calls
    :meth:`wrote` after each of its commits, with the database's write lock let go. The last release closes the
    checkpoint connection, or leaves that to a checkpoint still running, so a close never waits for one. After it no
    checkpoint starts and no file is created: a reset may have deleted the database by then."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()  # guards the fields below; never held during a checkpoint
        self._holders = 0
        self._writes = 0
        self._running = False
        self._pending = False  # an interval ended during the running checkpoint, which may have missed its commits
        self._conn: Optional[sqlite3.Connection] = None

    def wrote(self) -> None:
        with self._lock:
            self._writes += 1
            if self._writes % CHECKPOINT_EVERY_N_WRITES:
                return
            if self._running:
                self._pending = True
                return
            self._running = True
        try:
            threading.Thread(  # health: allow HX012 -- it checkpoints one named file and reads no profile state
                target=self._checkpoint, name="side-wal-checkpoint", daemon=True).start()
        except RuntimeError:  # no thread to be had (limit reached, interpreter exit): the next interval tries again
            self._running = False
            logger.warning("WAL checkpoint (PASSIVE) of %s could not start", self._db_path, exc_info=True)

    def _checkpoint(self) -> None:
        again = True
        while again:
            if self._holders:
                self._checkpoint_once()
            with self._lock:
                again = self._running = self._pending and self._holders > 0
                self._pending = False
        self._close_if_unused()

    def _checkpoint_once(self) -> None:
        try:
            if self._conn is None:
                self._conn = self._open()
            passive_checkpoint(self._conn, self._db_path)
        except Exception as exc:  # health: allow BLE001 -- a failed checkpoint is logged; the write has committed
            logger.warning("WAL checkpoint (PASSIVE) of %s failed: %s", self._db_path, exc)

    def _open(self) -> sqlite3.Connection:
        conn = open_checkpoint_connection(self._db_path, create=False)
        # Whatever this SQLite was built with: the writer may reuse the WAL once the pages count as copied.
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def release(self) -> None:
        with _shared_lock:
            self._holders -= 1
            if not self._holders:
                _shared.pop(os.fspath(self._db_path), None)
        self._close_if_unused()

    def _close_if_unused(self) -> None:
        with self._lock:
            if self._holders or self._running:
                return
            conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()


_shared_lock = threading.Lock()
_shared: dict[str, SideCheckpointer] = {}


def acquire(db_path: str) -> Optional[SideCheckpointer]:
    """This process's checkpointer of the file, held until ``release``. None on a SQLite with the WAL-reset bug, which a
    checkpoint racing a writer can trigger: the caller keeps SQLite's own checkpoints there."""
    if is_sqlite_wal_reset_vulnerable():
        return None
    key = os.path.realpath(db_path)
    with _shared_lock:
        checkpointer = _shared.setdefault(key, SideCheckpointer(Path(key)))
        checkpointer._holders += 1
        return checkpointer
