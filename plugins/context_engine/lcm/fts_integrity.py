"""The deep check of an FTS5 index of lcm.db, run on a private copy so that nobody waits for it (fork-only; t_18e89bb6).

FTS5 runs ``integrity-check`` as an INSERT, so on the live file it holds the write lock from start to finish: 132 s on
a 9.7 GB store, up to 27 minutes on the 55 GB one. It also needs a savepoint, and on a shared connection rolling that
back erased another thread's half-done ingest. Here the live file is only ever read:

* up to 64 MiB: SQLite's backup API copies the database into memory;
* larger: the file system clones it (APFS ``clonefile``, Linux ``FICLONE`` on XFS and Btrfs), which copies no data;
* no clones there (ext4): no copy. The check reports ``unchecked`` with ``no_snapshot``, and the background scan runs
  it on the live file at most weekly, while the profile is idle (:func:`check_live_when_idle`).

Why a clone taken while others write is consistent. An open read transaction is held around both clones. It keeps
SQLite from restarting the WAL (or, when the WAL was already fully checkpointed, from changing the main file at all).
The main file is cloned first and the WAL second. A checkpoint may write to the main file between the two, but only
pages that are in the WAL, so the cloned WAL holds every page the cloned main file may have half of. Opening the clone
replays the WAL up to its last whole commit.
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .fts_index import (
    ExternalContentFtsSpec,
    _database_path_for_connection,
    _fts_count_parity_mismatch,
    _fts_needs_rebuild_structural,
    quote_sql_identifier,
)
from .sqlite_util import connect_read, guard_connection

logger = logging.getLogger(__name__)

COPY_IN_MEMORY_MAX_BYTES = 64 * 1024 * 1024
_CLONE_TIMEOUT_S = 600.0
_LEFTOVER_CLONE_AGE_S = 3600.0
_BUSY_TIMEOUT_S = 30.0
_IDLE_POLL_S = 60.0
_TURN_POLL_S = 2.0

# SQLite/FTS5 error substrings that denote genuine corruption or index drift
# (SQLITE_CORRUPT / SQLITE_NOTADB, and the FTS5 integrity-check's own
# ``checksum mismatch`` for same-row-count stale drift). Everything else a
# writable integrity-check can raise — SQLITE_BUSY / SQLITE_LOCKED "database is
# locked", timeouts — is transient and must classify as ``unchecked``, never
# ``fail`` (which records a corruption flag).
_FTS_CORRUPTION_SIGNATURES = (
    "malformed",
    "disk image",
    "not a database",
    "corrupt",
    "checksum mismatch",
)


def _is_fts_corruption_error(detail: str) -> bool:
    lowered = detail.lower()
    return any(signature in lowered for signature in _FTS_CORRUPTION_SIGNATURES)


class NoSnapshot(Exception):
    """No cheap private copy of the database can be made here."""


def check_external_content_fts_integrity(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """Deep-check one index on a private copy of *conn*'s database: ``{"status": pass|fail|unchecked, "detail"}``.

    *conn* itself is read at most, never written, and its write lock is never taken. Rows of a transaction that is
    still open are not part of the copy. The only way this check runs, for ``lcm_doctor`` and ``/lcm doctor`` too.
    """
    try:
        with _private_copy(conn) as copy:
            return _run_check(copy, spec)
    except NoSnapshot as exc:
        return {"status": "unchecked", "detail": str(exc), "no_snapshot": "yes"}


def _run_check(private: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """The check itself. Takes the write lock of *private*'s file, which no other thread may be using."""
    if _fts_needs_rebuild_structural(private, spec) or _fts_count_parity_mismatch(private, spec):
        return {"status": "fail", "detail": "structural repair needed"}
    table = quote_sql_identifier(spec.table_name)
    try:
        private.execute("BEGIN IMMEDIATE")
        private.execute(f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)")
    except sqlite3.DatabaseError as exc:
        # Only a corruption signature fails the check. A lock, a timeout, an interrupt or a read-only file must
        # not: the background scan would wedge a false ``fts_integrity_failed`` flag (F3).
        return {"status": "fail" if _is_fts_corruption_error(str(exc)) else "unchecked", "detail": str(exc)}
    finally:
        if private.in_transaction:
            private.execute("ROLLBACK")
    return {"status": "pass", "detail": "ok"}


@contextmanager
def _private_copy(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    path = _database_path_for_connection(conn)  # "" for an in-memory database: its one connection is the only way in
    path = os.path.realpath(path) if path else ""
    if path and _size_with_wal(path) > COPY_IN_MEMORY_MAX_BYTES:
        with closing(_open_clone(path)) as copy:
            yield copy
        return
    with closing(sqlite3.connect(":memory:", check_same_thread=False)) as copy:
        if path:
            with closing(connect_read(path, timeout=_BUSY_TIMEOUT_S)) as live:
                live.backup(copy)
        elif conn.in_transaction:  # SQLite refuses to back up from a connection that is writing
            raise NoSnapshot("an in-memory database with a transaction open")
        else:
            conn.backup(copy)
        yield copy


def _size_with_wal(path: str) -> int:
    wal = path + "-wal"
    return os.path.getsize(path) + (os.path.getsize(wal) if os.path.exists(wal) else 0)


def _open_clone(path: str) -> sqlite3.Connection:
    """A connection to a clone of the database whose files are already unlinked.

    Unlinking them at once means the space comes back even when this process is killed during the check. What the
    clone costs while it lives is a second copy of each page that a checkpoint rewrites in the live file.
    """
    _remove_leftover_clones(path)
    size, free = _size_with_wal(path), shutil.disk_usage(os.path.dirname(path)).free
    if free < size // 10:
        raise NoSnapshot(f"only {free >> 20} MiB free next to a {size >> 20} MiB database")
    directory = tempfile.mkdtemp(prefix=f"{os.path.basename(path)}.check-", dir=os.path.dirname(path))
    try:
        clone = os.path.join(directory, "lcm.db")
        with closing(connect_read(path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)) as live:
            live.execute("BEGIN")
            live.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()  # the read transaction starts here
            _clone_file(path, clone)
            if os.path.exists(path + "-wal"):
                _clone_file(path + "-wal", clone + "-wal")
            live.execute("ROLLBACK")
        copy = sqlite3.connect(clone, check_same_thread=False, isolation_level=None)
        try:
            copy.execute("PRAGMA temp_store = MEMORY")
            copy.execute("PRAGMA synchronous = OFF")
            copy.execute("PRAGMA locking_mode = EXCLUSIVE")  # this connection is the clone's only user, ever
            copy.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()  # opens both files, replays the WAL
        except BaseException:
            copy.close()
            raise
        return copy
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _remove_leftover_clones(path: str) -> None:
    """Clones of a process that died between cloning and unlinking."""
    for directory in Path(path).parent.glob(f"{os.path.basename(path)}.check-*"):
        try:
            if time.time() - directory.stat().st_mtime > _LEFTOVER_CLONE_AGE_S:
                shutil.rmtree(directory)
        except OSError:
            logger.debug("LCM could not remove the leftover clone %s", directory, exc_info=True)


def _clone_file(source: str, target: str) -> None:
    """Clone or raise :class:`NoSnapshot`; never copies the bytes.

    This process must not open the database file itself: closing any descriptor of a file drops every POSIX lock the
    process holds on it, SQLite's included. ``clonefile`` takes paths; ``FICLONE`` needs descriptors, so on Linux
    another process (``cp``) does it.
    """
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.clonefile(os.fsencode(source), os.fsencode(target), 0) != 0:
            raise NoSnapshot(f"this file system cannot clone files: {os.strerror(ctypes.get_errno())}")
        return
    if not sys.platform.startswith("linux"):
        raise NoSnapshot(f"no file clones on {sys.platform}")
    try:
        done = subprocess.run(["cp", "--reflink=always", "--", source, target], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=_CLONE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NoSnapshot(f"cloning failed: {exc}") from exc
    if done.returncode != 0:
        raise NoSnapshot(f"this file system cannot clone files: {done.stderr.strip()[-200:]}")


def run_at_low_priority(work: Callable[[], Any], still_running: Callable[[], None], every_s: float) -> Any:
    """Run *work* on a thread of its own at the lowest priority; call *still_running* every *every_s* until it ends.

    A thread of its own because Linux does not let a thread raise its priority again, and the caller goes on to
    write the result to the live database, where a starved holder of the write lock is the fault being avoided.
    """
    outcome: dict[str, Any] = {}

    def body() -> None:
        try:
            _lower_this_threads_priority()
            outcome["result"] = work()
        except BaseException as exc:  # health: allow BLE001 -- handed to the waiting caller, which raises it
            outcome["error"] = exc

    thread = threading.Thread(target=body, name="lcm-fts-check", daemon=True)
    thread.start()
    while True:
        thread.join(every_s)
        if not thread.is_alive():
            break
        still_running()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _lower_this_threads_priority() -> None:
    try:
        if sys.platform == "darwin":
            os.setpriority(3, 0, 0x1000)  # PRIO_DARWIN_THREAD, this thread, PRIO_DARWIN_BG: low CPU and disk priority
        elif sys.platform.startswith("linux"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
    except OSError:
        logger.debug("LCM could not lower the priority of the index check", exc_info=True)


def check_live_when_idle(
    db_path: str, spec: ExternalContentFtsSpec, *, idle_minutes: int, still_due: Callable[[], bool]
) -> dict[str, str]:
    """Where no clone can be made: wait until the profile is idle, then check the live file, lock held.

    Idle means nothing written to the database for *idle_minutes* and no turn lease in the profile's session store. A turn that
    starts meanwhile interrupts the check, which then waits for the next idle stretch. Blocks its daemon thread for
    as long as that takes; returns ``unchecked`` once *still_due* says that another process has done it.
    """
    home, pause = Path(db_path).parent, threading.Event()
    while still_due():
        if _idle_for(db_path) >= idle_minutes * 60 and not _turn_in_flight(home):
            result = _check_live(db_path, spec, lambda: _turn_in_flight(home))
            if result["status"] != "unchecked":
                return result
            logger.info("LCM index check of '%s' put off: %s", spec.table_name, result["detail"])
        pause.wait(_IDLE_POLL_S)
    return {"status": "unchecked", "detail": "done by another process"}


def _check_live(db_path: str, spec: ExternalContentFtsSpec, must_stop: Callable[[], bool]) -> dict[str, str]:
    raw = sqlite3.connect(db_path, timeout=_BUSY_TIMEOUT_S, check_same_thread=False, isolation_level=None)
    with closing(guard_connection(raw)) as conn:
        done = threading.Event()

        def stop_for_a_turn() -> None:
            while not done.wait(_TURN_POLL_S):
                if must_stop():
                    raw.interrupt()

        watcher = threading.Thread(target=stop_for_a_turn, name="lcm-fts-check-stop", daemon=True)
        watcher.start()
        try:
            return _run_check(conn, spec)  # ty: ignore[invalid-argument-type]
        finally:
            done.set()
            watcher.join()


def _idle_for(db_path: str) -> float:
    """Seconds since anything was written to the database."""
    written = [os.path.getmtime(path) for path in (db_path, db_path + "-wal") if os.path.exists(path)]
    return time.time() - max(written, default=0.0)


def _turn_in_flight(home: Path) -> bool:
    """Whether any process runs a turn on this profile. True when the session store cannot say."""
    try:
        from persistence_assembly import open_persistence_reader

        with open_persistence_reader(home, patience_s=1.0, record_init_error=False) as reader:
            holders = reader.coordination.list_unexpired_turn_lease_holders(now=time.time())
    except Exception:  # health: allow BLE001 -- not knowing must read as busy, whatever the store backend raised
        logger.debug("LCM could not read the turn leases of %s", home, exc_info=True)
        return True
    return holders is None or bool(holders)
