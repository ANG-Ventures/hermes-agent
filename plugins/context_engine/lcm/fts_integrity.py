"""The deep check of an FTS5 index of lcm.db, run on a private copy so that nobody waits for it (fork-only; t_18e89bb6).

FTS5 runs ``integrity-check`` as an INSERT, so on the live file it holds the write lock from start to finish: 132 s on
a 9.7 GB store, up to 27 minutes on the 55 GB one. It also needs a savepoint, and on a shared connection rolling that
back erased another thread's half-done ingest. Here the live file is only ever read:

* up to 64 MiB: SQLite's backup API copies the database into memory;
* larger: the file system clones it (APFS ``clonefile``, Linux ``FICLONE`` on XFS and Btrfs), which copies no data;
* no clones there (ext4), or too little free space: not checked, and the result says why. Only ``/lcm doctor repair``,
  which a person runs by hand, then checks the live file (:func:`check_for_repair`).

A clone of a hot file can hold back the next save for seconds, so a plain ``/lcm doctor`` makes none (``deep_check.py``).

Why a clone taken while others write is consistent. An open read transaction is held around both clones. It keeps
SQLite from restarting the WAL (or, when the WAL was already fully checkpointed, from changing the main file at all).
The main file is cloned first and the WAL second. A checkpoint may write to the main file between the two, but only
pages that are in the WAL, so the cloned WAL holds every page the cloned main file may have half of. Opening the clone
replays the WAL up to its last whole commit.
"""

from __future__ import annotations

import ctypes
import errno
import glob
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from .fts_index import (
    ExternalContentFtsSpec,
    _database_path_for_connection,
    _fts_count_parity_mismatch,
    _fts_needs_rebuild_structural,
    quote_sql_identifier,
)
from .sqlite_util import connect_read, guard_connection, says_nothing_about_the_data

logger = logging.getLogger(__name__)

COPY_IN_MEMORY_MAX_BYTES = 64 * 1024 * 1024
_CLONE_TIMEOUT_S = 600.0
_LEFTOVER_CLONE_AGE_S = 3600.0
_BUSY_TIMEOUT_S = 30.0
_SLOW_CLONE_S = 5.0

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


class NoSpace(NoSnapshot):
    """The disk is too full for a private copy."""

    def __init__(self, detail: object) -> None:
        super().__init__(f"no space: {detail}")


def check_external_content_fts_integrity(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """Deep-check one index on a private copy of *conn*'s database: ``{"status": pass|fail|unchecked, "detail"}``.

    *conn* itself is read at most, never written, and its write lock is never taken. Rows of a transaction that is
    still open are not part of the copy. ``unchecked`` when no copy can be made: never a verdict on the index.
    """
    try:
        return _check_a_copy(lambda: _private_copy(conn), spec)
    except NoSnapshot as exc:
        return {"status": "unchecked", "detail": str(exc)}


def check_for_repair(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """The check for ``/lcm doctor repair``: where the file system cannot snapshot, on the live file, lock held.

    On a connection of its own, because the rollback on a shared one erased another thread's half-done ingest.
    """
    try:
        return _check_a_copy(lambda: _private_copy(conn), spec)
    except NoSnapshot as exc:
        path = _database_path_for_connection(conn)
        if isinstance(exc, NoSpace) or not path:
            return {"status": "unchecked", "detail": str(exc)}
    raw = sqlite3.connect(f"{Path(path).as_uri()}?mode=rw", uri=True, timeout=_BUSY_TIMEOUT_S,
                          check_same_thread=False, isolation_level=None)
    with closing(guard_connection(raw)) as live:
        return _run_check(live, spec)  # ty: ignore[invalid-argument-type]


def check_still_file(path: str, spec: ExternalContentFtsSpec, look: Callable[[sqlite3.Connection], None]) -> dict[str, str]:
    """The same check of a database file that nobody has open, such as a backup. The file itself is only read.

    *look* is called with the private copy, WAL included, before the check.
    """
    @contextmanager
    def open_copy() -> Iterator[sqlite3.Connection]:
        with closing(_open_clone(path, still=True)) as copy:
            look(copy)
            yield copy

    try:
        return _check_a_copy(open_copy, spec)
    except NoSnapshot as exc:
        return {"status": "unchecked", "detail": str(exc)}


def _check_a_copy(
    open_copy: Callable[[], AbstractContextManager[sqlite3.Connection]], spec: ExternalContentFtsSpec,
) -> dict[str, str]:
    try:
        with open_copy() as copy:
            result = _run_check(copy, spec)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise NoSpace(exc) from exc
        raise NoSnapshot(f"no private copy: {exc}") from exc
    except sqlite3.OperationalError as exc:
        if _is_disk_full(str(exc)):
            raise NoSpace(exc) from exc
        if says_nothing_about_the_data(exc):
            return {"status": "unchecked", "detail": str(exc)}
        raise
    if result["status"] == "unchecked" and _is_disk_full(result["detail"]):
        raise NoSpace(result["detail"])
    return result


def _is_disk_full(detail: str) -> bool:
    return "disk is full" in detail or os.strerror(errno.ENOSPC) in detail


def index_note(result: dict[str, str]) -> str:
    """What ``/lcm doctor`` prints after the status: why it was not checked, or which deep check that comes from."""
    return "" if result["detail"] == "ok" else f": {result['detail']}"


def repair_state(item: dict[str, Any]) -> str:
    """One index in ``/lcm doctor repair``; an index that could not be checked is never called ok."""
    if item["needs_repair"]:
        return "repair-needed"
    return f"unchecked: {item['integrity_detail']}" if item["integrity_status"] == "unchecked" else "ok"


def repair_apply_lines(label: str, result: dict[str, Any]) -> list[str]:
    """One index in ``/lcm doctor repair apply``; an index that could not be checked was not rebuilt, and says so."""
    lines = [f"{label}_{key}: {'yes' if result[key] else 'no'}" for key in ("rebuilt", "triggers_recreated", "degraded")]
    if result.get("unchecked"):
        lines.insert(0, f"{label}: unchecked: {result['unchecked']}")
        if result["known_damage"]:
            lines.insert(1, f"{label}_known_damage: {result['known_damage']} (found by an earlier check; "
                            "the index was NOT rebuilt)")
    return lines


def _run_check(private: sqlite3.Connection, spec: ExternalContentFtsSpec) -> dict[str, str]:
    """The check itself. Takes the write lock of *private*'s file; no other thread may be using that connection."""
    table = quote_sql_identifier(spec.table_name)
    try:
        if _fts_needs_rebuild_structural(private, spec) or _fts_count_parity_mismatch(private, spec):
            return {"status": "fail", "detail": "structural repair needed"}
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


def _open_clone(path: str, *, still: bool = False) -> sqlite3.Connection:
    """A connection to a clone of the database whose files are already unlinked.

    Unlinking them at once means the space comes back even when this process is killed during the check. What the
    clone costs while it lives is a second copy of each page that a checkpoint rewrites in the live file.
    *still*: nobody writes *path*, so it needs no read transaction, and a small one is copied where nothing clones.
    Its folder is not ours: what is called like a leftover clone there may be somebody's, and stays.
    """
    if not still:
        for leftover in _leftover_clones(path):
            _remove(leftover)
    size, free = _size_with_wal(path), shutil.disk_usage(os.path.dirname(path)).free
    if free < size // 10:
        raise NoSpace(f"{free >> 20} MiB free next to a {size >> 20} MiB database")
    directory = tempfile.mkdtemp(prefix=f"{os.path.basename(path)}.check-", dir=os.path.dirname(path))
    try:
        clone = os.path.join(directory, "lcm.db")
        if still:
            duplicate = _clone_file if size > COPY_IN_MEMORY_MAX_BYTES else shutil.copyfile
            for suffix in ("", "-wal"):
                if os.path.exists(path + suffix):
                    duplicate(path + suffix, clone + suffix)
                    os.chmod(clone + suffix, 0o600)
        else:
            _clone_live_file(path, clone, size)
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


def _clone_live_file(path: str, clone: str, size: int) -> None:
    with closing(connect_read(path, timeout=_BUSY_TIMEOUT_S, isolation_level=None)) as live:
        live.execute("BEGIN")
        live.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()  # the read transaction starts here
        started = time.monotonic()
        try:
            _clone_file(path, clone)
            if os.path.exists(path + "-wal"):
                _clone_file(path + "-wal", clone + "-wal")
        finally:
            _log_clone_time(path, size, time.monotonic() - started)
        live.execute("ROLLBACK")


def _log_clone_time(path: str, size: int, seconds: float) -> None:
    """Some file systems hold back every write to a file while they clone it (XFS: 55 s for a very fragmented 5.9 GB)."""
    level = logging.WARNING if seconds > _SLOW_CLONE_S else logging.INFO
    logger.log(level, "LCM index check: cloning %s (%d MiB) took %.2f s; saves may have waited that long",
               path, size >> 20, seconds)


def remove_leftover_clones_in_background(db_path: str) -> None:
    """For the engine start: lists one directory; unlinking a large clone is slow, so a thread does that."""
    leftovers = _leftover_clones(os.path.realpath(db_path))
    if leftovers:
        threading.Thread(target=lambda: [_remove(path) for path in leftovers],
                         name="lcm-fts-check-leftovers", daemon=True).start()


def _leftover_clones(path: str) -> list[Path]:
    """Clones of a process that died between cloning and unlinking."""
    def is_old(directory: Path) -> bool:
        try:
            return time.time() - directory.stat().st_mtime > _LEFTOVER_CLONE_AGE_S
        except OSError:  # its own process removed it just now
            return False

    pattern = f"{glob.escape(os.path.basename(path))}.check-*"
    return [directory for directory in Path(path).parent.glob(pattern) if is_old(directory)]


def _remove(directory: Path) -> None:
    try:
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
            raise _clone_refused(os.strerror(ctypes.get_errno()))
        return
    if not sys.platform.startswith("linux"):
        raise _clone_refused(f"no file clones on {sys.platform}")
    try:
        done = subprocess.run(["cp", "--reflink=always", "--", source, target], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=_CLONE_TIMEOUT_S,
                              env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NoSnapshot(f"cloning failed: {exc}") from exc
    if done.returncode != 0:
        raise _clone_refused(done.stderr.strip()[-200:])


def _clone_refused(reason: str) -> NoSnapshot:
    return NoSpace(reason) if _is_disk_full(reason) else NoSnapshot(f"this file system cannot snapshot ({reason})")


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
