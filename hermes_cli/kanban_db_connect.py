"""SQLite connection lifecycle for the Kanban DB: open/configure, cross-process init and dispatch-tick locks, WAL checkpoints, corruption detection + quarantine + repair, additive migrations and the busy-retrying ``write_txn`` boundary.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working.
"""
from __future__ import annotations
from collections.abc import Iterator
from contextvars import ContextVar
import contextlib
import functools
import hashlib
import json
import os
import random
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import socket
from dataclasses import dataclass, field
from agent.deadline import poll_until
from hermes_cli.kanban_archive_read import link_beside
from hermes_cli import kanban_close_dry_run as _dry
from hermes_cli.kanban_board_ref import BoardRef, check_pin
from hermes_cli.kanban_db_busy_cap import capped_ms, capped_seconds
from hermes_cli.kanban_db_header import _validate_sqlite_header
from hermes_cli.kanban_slow_write import TimedConnection, TxnClock
from hermes_cli.sqlite_util import add_column_if_missing as _add_column_if_missing, is_busy_error
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------
_INITIALIZED_PATHS: set[str] = set()
# resolved path -> (st_dev, st_ino, PRAGMA schema_version) of the file the init pass ran on. A
# backup restored at the same path is a different file (or schema) and must be migrated again.
_INITIALIZED_FILES: dict[str, tuple[int, int, int]] = {}
_INIT_LOCK = threading.RLock()
_INIT_DEADLINE = ContextVar("kanban_init_deadline", default=None)
DEFAULT_BUSY_TIMEOUT_MS = 120_000

# Cap on ``<db>.corrupt.<hash>.bak`` quarantines per board: content-addressing
# dedupes identical bytes, but mutating corruption mints a new fingerprint each
# time (one user hit 124). Oldest-by-mtime beyond the cap are pruned after each
# new backup.
_CORRUPT_BACKUP_RETENTION = 10

# Bounded init-lock acquire: a bare blocking flock let a wedged holder block the
# dispatcher's next-tick connect forever. Poll non-blocking until the deadline,
# then proceed without the lock (in-process _INIT_LOCK + idempotent init backstop).
_INIT_LOCK_TIMEOUT_SECONDS = 10.0
_INIT_LOCK_POLL_SECONDS = 0.05

# Cross-process healthy verdict: ``_INITIALIZED_PATHS`` is per-process, so every
# fresh CLI/worker process re-ran a full integrity_check (~2-3 s on a 740 MB
# board) under the init lock and queued the rest behind it (t_5e8801d8). A clean
# check leaves ``<db>.integrity-ok`` bound to the file (see _db_fingerprint);
# it is trusted for the TTL only. Env override (seconds, 0 disables), env-only like
# the busy timeout so connect() never loads config.yaml.
_INTEGRITY_STAMP_TTL_ENV = "HERMES_KANBAN_INTEGRITY_STAMP_TTL_SECONDS"
_INTEGRITY_STAMP_TTL_SECONDS = 900

# A corrupt verdict is acted on (quarantine copy, REINDEX, KanbanDbCorruptError)
# only when a second integrity read on a fresh connection, after this pause,
# agrees. One transient read error (SQLITE_IOERR_SHORT_READ zero-fills the page,
# so integrity_check reports it as a damaged page instead of raising) must not
# start the raw copy of db + -wal + -shm (t_3200d600).
_CORRUPT_CONFIRM_DELAY_SECONDS = 0.25


def _resolve_busy_timeout_ms() -> int:
    """Return the SQLite busy timeout for Kanban connections. Kanban is the
    shared cross-profile dispatch bus, so worker stampedes are expected; a
    long timeout lets WAL serialize writers instead of surfacing transient
    ``database is locked`` failures."""
    return capped_ms(_kb._env_int("HERMES_KANBAN_BUSY_TIMEOUT_MS", DEFAULT_BUSY_TIMEOUT_MS, minimum=1))


def _sqlite_connect(path: Path) -> sqlite3.Connection:
    """Open a Kanban SQLite connection via ``connect_tracked``: while registered,
    byte-level probes of the file are refused because an ``open()``/``close()``
    would cancel this process's POSIX advisory locks (see ``sqlite_safe_read``)."""
    from hermes_cli.sqlite_safe_read import connect_tracked

    busy_timeout_ms = _resolve_busy_timeout_ms()
    before = _kb._path_identity(path)
    if before is None:
        # sqlite creates a missing file. The board may have been archived since connect() checked it
        # (that call can wait on the init lock), so look again right before the open (t_617f08d8).
        _refuse_archived_tombstone(path)
    conn = connect_tracked(
        path,
        connect_fn=sqlite3.connect, factory=TimedConnection,
        isolation_level=None, timeout=busy_timeout_ms / 1000.0,
    )
    try:
        # The (dev, ino) of the file this connection has OPEN, for board_for_conn: the path can be
        # re-pointed later while the fd stays on the old file (Prism 1cb3ded18c44). sqlite opens the
        # main file inside connect(), so an identity unchanged across it is the opened file's. A swap
        # during the open records nothing and board_for_conn falls back to the path.
        after = _kb._path_identity(path)
        if after is not None and before in (None, after):
            conn._hermes_open_identity = after
    except AttributeError:
        pass
    try:
        # Explicit PRAGMA (besides connect(timeout=)) so it is observable and
        # survives wrapper changes; PRAGMA assignments can't bind parameters.
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        check_pin(conn, path)
        # Register on every supported writer, including connections already open at opt-in.
        from hermes_cli.kanban_linear_checkpoint import bind_writer, operational_path
        bind_writer(conn, operational_path(path))
    except BaseException:
        # A half-open connection would leak its fd AND leave a stale entry in the
        # connect_tracked registry (cleared only on close), permanently blocking
        # byte-level probes of this file.
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


@contextlib.contextmanager
def linear_dry_run_copy(source: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Yield a disposable board clone without the live checkpoint wiring. Own the destination here so cleanup cannot be
    applied to a caller's board. Keep capture and enrollment data to exercise the ordinary sync logic."""
    from hermes_cli.kanban_linear_checkpoint import detach
    from hermes_cli.sqlite_safe_read import connect_tracked

    with tempfile.TemporaryDirectory(prefix="kanban-linear-dry-run-") as tmp:
        path = Path(tmp) / "kanban.db"
        with contextlib.closing(connect_tracked(path)) as dst:
            source.backup(dst)
        link_beside(next(r[2] for r in source.execute("PRAGMA database_list") if r[1] == "main"), path)
        with contextlib.closing(connect(path)) as copy:
            with write_txn(copy):
                detach(copy)
            yield copy


def _try_lock_nb(handle) -> bool:
    """One non-blocking exclusive lock attempt on ``handle``; False when held elsewhere.
    Windows: 1-byte ``msvcrt.locking`` range at offset 0; POSIX: ``flock``."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _unlock(handle) -> None:
    """Release a lock taken by :func:`_try_lock_nb` (same byte range / flock)."""
    if _kb._IS_WINDOWS:
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_init_holder(handle):
    try:
        handle.seek(0)
        return handle.read(2048).decode("utf-8", errors="replace").strip() or "unknown"
    except OSError:
        return "unknown"


def _stamp_init_holder(handle):
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps({"pid": os.getpid(), "host": socket.gethostname()}).encode())
    handle.flush()


@contextlib.contextmanager
def _cross_process_init_lock(path: Path):
    """Serialize first-connect WAL/schema/integrity setup across processes.

    ``_INIT_LOCK`` only covers one process's threads; a dispatcher burst has
    many worker processes hit a fresh/legacy board with empty
    ``_INITIALIZED_PATHS`` caches. Post-init usage stays concurrent under WAL.

    **Bounded** acquire: a blocking ``flock`` let one stalled/stale holder hang
    every ``connect()`` (the gateway dispatcher's next tick included) with no
    traceback. After the deadline we WARN and proceed WITHOUT the lock — safe
    because ``_INIT_LOCK`` still serializes same-process threads and init is
    idempotent: two racing first-inits mean redundant work, not corruption.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".init.lock")
    handle = lock_path.open("a+b")
    acquired = False
    try:
        holder = None

        def _try_lock() -> bool:
            nonlocal holder
            try:
                if _try_lock_nb(handle):
                    return True
            except OSError:
                pass
            if holder is None:
                holder = _read_init_holder(handle)
                _kb._log.warning("kanban init waiting on %s holder=%s", lock_path, holder)
            return False

        acquired = poll_until(_try_lock, capped_seconds(_INIT_LOCK_TIMEOUT_SECONDS), _INIT_LOCK_POLL_SECONDS)
        if acquired:
            _stamp_init_holder(handle)
        if not acquired:
            _kb._log.warning(
                "kanban init lock for %s not acquired within %.0fs — proceeding "
                "without the cross-process lock (in-process lock + idempotent "
                "init are the correctness backstop). A stuck holder is no longer "
                "able to block this connect indefinitely (#36644).",
                lock_path, capped_seconds(_INIT_LOCK_TIMEOUT_SECONDS),
            )
        yield
    finally:
        try:
            if acquired:
                _unlock(handle)
        finally:
            handle.close()


@contextlib.contextmanager
def _dispatch_tick_lock(db_path: Path, who: str = ""):
    """One non-blocking try at the board's ``.dispatch.lock``, the single-writer
    guard around a dispatcher tick; yields ``True`` if this process holds it.
    ``who`` names a holder other than a tick in the stamp. A caller that waits
    polls this (``kanban_dispatch_turn.tick_lock`` for the tick).

    Two dispatchers both pass ``busy_timeout`` and race on WAL frames — the
    root cause of multi-writer corruption.
    Without ``fcntl``/``msvcrt`` it degrades to a no-op (yields ``True``).

    Motivation (issue #35240): a ``hermes gateway run --replace`` / ``gateway restart`` invoked from a shell
    on a systemd/launchd host can leave an orphan gateway whose dispatcher escapes the service cgroup,
    survives ``systemctl restart``, and becomes a *second* long-lived writer on the same ``kanban.db``. The
    startup guard (``_guard_supervised_gateway_conflict``) blocks the common way an orphan is born, but this
    lock is the defense-in-depth that prevents two dispatchers from ever writing concurrently *regardless of
    how the second one got there*.
    """
    lock_path = _tick_lock_path(db_path)
    handle = None
    acquired = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
        try:
            acquired = _try_lock_nb(handle)
        except (OSError, AttributeError):
            acquired = False
    except OSError:
        # Can't even open the lock file (permissions, read-only FS): degrade to
        # a no-op so a probe failure never blocks dispatch.
        acquired = True
        handle = None
    state = None
    try:
        if acquired and handle is not None:
            _stamp_tick_lock(handle, who)
            state = _HeldTickLock(handle, who)
            _HELD_TICK_LOCKS[str(lock_path)] = state
        yield acquired
    finally:
        if state is not None and _HELD_TICK_LOCKS.get(str(lock_path)) is state:
            del _HELD_TICK_LOCKS[str(lock_path)]
        if handle is not None:
            try:
                # A TickLockWindow left released (an exception between release and hold): the flock is
                # not ours, and the stamp on the shared file is the current holder's. Leave both alone.
                if acquired and (state is None or state.held):
                    try:
                        handle.truncate(1)
                        handle.flush()
                    except OSError:
                        _kb._log.debug("Could not clear board dispatch lock stamp", exc_info=True)
                    _unlock(handle)
            except (OSError, AttributeError):
                pass
            finally:
                handle.close()


def _tick_lock_path(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + ".dispatch.lock")


def _stamp_tick_lock(handle, who: str = "") -> None:
    try:
        # Keep byte zero for msvcrt; never replace/unlink a lock inode.
        handle.truncate(1)
        handle.write(_kb.json.dumps({
            "pid": _kb.os.getpid(),
            "monotonic": time.monotonic(),
            "acquire_site": "hermes_cli.kanban_db:_dispatch_tick_lock" + (f" ({who})" if who else ""),
        }).encode("utf-8"))
        handle.flush()
    except OSError:
        _kb._log.debug("Could not stamp board dispatch lock", exc_info=True)


class _HeldTickLock:
    """The open lock file of a tick lock THIS process acquired; ``held`` is False while a
    :class:`TickLockWindow` has handed it back."""

    def __init__(self, handle, who: str = ""):
        self.handle, self.who = handle, who
        self.held = True


# lock path -> the holder state, while this process holds that board's tick lock.
_HELD_TICK_LOCKS: dict = {}


class TickLockWindow:
    """Hand the board's tick lock back during slow per-card work, and time every phase (t_f60f502f).

    Measured 2026-11-08 on the Studio: a tick held ``.dispatch.lock`` for 60-300 s, almost all of it
    after the claim (workspace resolve, worktree / pool clone, the spawn), so ``kanban admit`` was
    refused for minutes. The work after a claim writes only the claimed run, every write ownership-
    checked (``record_placement``, ``_claim_still_held``); SQLite serializes the writes themselves.
    So the tick decides and claims under the lock, :meth:`release` hands it back for that work, and
    :meth:`hold` takes it again before the next decision. A launcher that dies while released leaves a
    claimed run with no pid: the crash reaper skips it (``worker_pid IS NOT NULL``) and the claim TTL
    reclaims it.

    ``enabled=False`` (``kanban.dispatch.narrow_lock: false``) or no lock held by this process (the
    unguarded fallback, a test lock): release/hold are no-ops, timing still runs. :meth:`mark` books
    the wall time since the previous mark to ``phase`` (held) and ``phase.unlocked`` (released).
    """

    WARN_EVERY_S = 60.0
    POLL_S = 0.05

    def __init__(self, db_path: Optional[Path] = None, *, enabled: bool = True, clock=time.monotonic):
        self._db_path = db_path
        self._state = (_HELD_TICK_LOCKS.get(str(_tick_lock_path(db_path)))
                       if enabled and db_path is not None else None)
        self._clock = clock
        now = clock()
        self._held_since: Optional[float] = now
        self._released_since: Optional[float] = None
        self._held_s = 0.0
        self._unlocked_s = 0.0
        self._mark_at = now
        self._mark_unlocked = 0.0
        self.windows = 0
        self.phases: dict = {}

    @property
    def released(self) -> bool:
        return self._released_since is not None

    def release(self) -> None:
        if self._state is None or self.released:
            return
        now = self._clock()
        try:
            self._state.handle.truncate(1)
            self._state.handle.flush()
        except OSError:
            _kb._log.debug("Could not clear board dispatch lock stamp", exc_info=True)
        _unlock(self._state.handle)
        self._state.held = False
        self._held_s += now - self._held_since
        self._held_since, self._released_since = None, now
        self.windows += 1

    @property
    def active(self) -> bool:
        """True when :meth:`release` really hands the board lock back (narrow_lock on, lock held here)."""
        return self._state is not None

    def hold(self) -> bool:
        """Take the lock back, waiting as long as it takes: every holder now keeps it only for decisions.
        True when it was handed back, i.e. the board may have moved since this tick last read it."""
        if self._state is None or not self.released:
            return False
        start = self._clock()
        warn_at = start + self.WARN_EVERY_S
        while True:
            try:
                if _try_lock_nb(self._state.handle):
                    break
            except OSError:
                pass
            now = self._clock()
            if now >= warn_at:
                _kb._log.warning("kanban tick lock: re-taking %s, waited %.0fs (holder %s)",
                                 self._db_path, now - start, _kb._read_dispatch_lock_holder(self._db_path))
                warn_at = now + self.WARN_EVERY_S
            time.sleep(self.POLL_S)
        self._state.held = True
        _stamp_tick_lock(self._state.handle, self._state.who)
        now = self._clock()
        self._unlocked_s += now - self._released_since
        self._held_since, self._released_since = now, None
        return True

    def held_s(self) -> float:
        now = self._clock()
        return self._held_s + (now - self._held_since if self._held_since is not None else 0.0)

    def _unlocked_total(self, now: float) -> float:
        return self._unlocked_s + (now - self._released_since if self._released_since is not None else 0.0)

    def mark(self, phase: str) -> None:
        now = self._clock()
        unlocked = self._unlocked_total(now)
        spent, off = now - self._mark_at, unlocked - self._mark_unlocked
        if spent - off > 0:
            self.phases[phase] = self.phases.get(phase, 0.0) + (spent - off)
        if off > 0:
            self.phases[phase + ".unlocked"] = self.phases.get(phase + ".unlocked", 0.0) + off
        self._mark_at, self._mark_unlocked = now, unlocked

# Periodic explicit WAL checkpoint from the dispatcher tick: a passive
# autocheckpoint can be starved on a busy multi-process board (any open reader
# snapshot blocks the WAL reset), letting -wal grow between gateway restarts.
# PASSIVE, not TRUNCATE (same fix class as state.db): the dispatch flock only
# makes this the sole *dispatcher* — CLI kanban commands in other processes
# write to the same board without it, so a TRUNCATE would race live writers.
# PASSIVE never takes the exclusive checkpoint lock; WAL size is bounded by
# ``journal_size_limit`` (set at connection init) on the writer's natural
# post-checkpoint reset. Best-effort, keyed per resolved DB path.
# Once per coarse interval the dispatcher issues an explicit ``wal_checkpoint(PASSIVE)``. Best-effort: a
# busy/locked checkpoint is logged at DEBUG and retried next interval. See #44795, #45383, #80255.
_WAL_CHECKPOINT_INTERVAL_SECONDS = 300.0
_LAST_WAL_CHECKPOINT: dict[str, float] = {}
_WAL_CHECKPOINT_LOCK = threading.Lock()


def _maybe_checkpoint_wal(conn: sqlite3.Connection, db_path: Path) -> None:
    """``PRAGMA wal_checkpoint(PASSIVE)`` at most once per interval per board,
    from the dispatcher tick under the dispatch lock. Never raises: pure
    hygiene, must not fail a tick."""
    try:
        key = str(db_path.resolve())
    except OSError:
        key = str(db_path)
    now = time.monotonic()
    with _WAL_CHECKPOINT_LOCK:
        last = _LAST_WAL_CHECKPOINT.get(key)
        if last is not None and (now - last) < _WAL_CHECKPOINT_INTERVAL_SECONDS:
            return
        # Claim the slot first so concurrent same-process ticks don't
        # double-checkpoint on the boundary.
        _LAST_WAL_CHECKPOINT[key] = now
    try:
        row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        _kb._log.debug(
            "kanban WAL checkpoint (PASSIVE) on %s -> %s "
            "(busy, wal_frames, checkpointed_frames)",
            key, tuple(row) if row is not None else None,
        )
    except sqlite3.Error as exc:
        _kb._log.debug("kanban WAL checkpoint on %s skipped: %s", key, exc)


class KanbanDbCorruptError(RuntimeError):
    """Raised when an existing kanban DB file fails integrity checks — a
    fail-closed guard against silently recreating a corrupt board (which would
    destroy the user's tasks). Carries the path and the backup made first."""

    def __init__(self, db_path: Path, backup_path: Optional[Path], reason: str):
        self.db_path = db_path
        self.backup_path = backup_path
        self.reason = reason
        super().__init__(
            f"Refusing to open corrupt kanban DB at {db_path}: {reason}. "
            f"Original preserved; backup at {_backup_label(backup_path)}."
        )


def _backup_label(backup_path: Optional[Path]) -> str:
    return str(backup_path) if backup_path is not None else "<backup failed>"


def _prune_corrupt_backups(parent: Path, base_name: str, keep: Optional[Path] = None) -> None:
    """Keep only the ``_CORRUPT_BACKUP_RETENTION`` newest (by mtime)
    ``<db>.corrupt.<hash>.bak`` files plus their ``-wal``/``-shm`` copies.
    ``keep`` (the just-created backup) is never pruned regardless of mtime —
    ``shutil.copy2`` preserves the source timestamp, which may be older than
    existing backups. Best-effort: prune failures never mask the corruption
    error the caller is about to raise."""
    try:
        backups = [
            candidate
            for candidate in parent.glob(f"{base_name}.corrupt.*.bak")
            if candidate.is_file() and candidate != keep
        ]
    except OSError:
        return
    budget = max(_CORRUPT_BACKUP_RETENTION - (1 if keep is not None else 0), 0)
    if len(backups) <= budget:
        return

    def _mtime(item: Path) -> float:
        try:
            return item.stat().st_mtime
        except OSError:
            return 0.0

    backups.sort(key=_mtime, reverse=True)
    for stale in backups[budget:]:
        for victim in (stale, stale.with_name(stale.name + "-wal"), stale.with_name(stale.name + "-shm")):
            with contextlib.suppress(OSError):
                victim.unlink(missing_ok=True)


def _backup_corrupt_db(path: Path) -> Optional[Path]:
    """Copy a corrupt DB (and WAL/SHM sidecars) to a content-addressed backup.
    The name is deterministic in the main DB's sha256, so repeated quarantines
    of the same bytes reuse one backup while changed bytes get a separate one.
    Returns the main backup path, or ``None`` if the copy failed (the caller
    still raises loudly). Writes are confined to the DB's parent directory:
    the basename derives only from ``path.name`` + content hash.

    The open-handle check and every raw read/copy run inside
    ``database_offline`` for THIS database only, so a tracked connection
    (``connect_tracked``) to it in this process cannot open between the check
    and the copy: it waits until the copy is done. Opens and closes of every
    other database (other boards, state.db) never wait on the copy. NOT covered: a plain
    ``sqlite3.connect`` (or any other opener that bypasses ``connect_tracked``)
    racing this copy in this process. The fd scan only sees handles already
    open when it runs. Other processes are never excluded, so the copy is not
    a coherent SQLite snapshot."""
    # Pin the resolved parent (``resolve()`` collapses ``..`` and symlinks); we
    # only ever write inside it.
    resolved = path.resolve()
    parent = resolved.parent
    base_name = resolved.name  # basename only
    # Fingerprinting reads the whole file — a close()-on-a-database-file hazard
    # (cancels this process's POSIX advisory locks; see sqlite_safe_read), so it
    # must only run once the board is out of service. Another SessionDB/kanban
    # connection in this process would still be at risk — so REFUSE rather than
    # warn-and-proceed: losing a forensic copy beats corrupting the live DB.
    from hermes_cli.sqlite_safe_read import (
        LiveConnectionError,
        database_offline,
        process_holds_open_fd,
    )

    sidecars = [parent / (base_name + suffix) for suffix in ("-wal", "-shm")]
    try:
        with database_offline(resolved, what="quarantine"):
            if any(process_holds_open_fd(p) for p in (resolved, *sidecars)):
                raise LiveConnectionError(f"{resolved} has an open descriptor in this process")
            return _copy_corrupt_db(resolved, parent, base_name, sidecars)
    except LiveConnectionError:
        _kb._log.error(
            "refusing to quarantine %s: a connection to it is still open in "
            "this process, and fingerprinting the file would cancel that "
            "connection's POSIX locks. Close all connections first.",
            resolved,
        )
        return None


def _copy_corrupt_db(resolved: Path, parent: Path, base_name: str, sidecars: list[Path]) -> Optional[Path]:
    """The raw reads and copies of :func:`_backup_corrupt_db`; the caller holds
    this database in ``database_offline``."""
    # One copy per corruption episode. A broken board keeps taking writes on
    # already-open connections, so its hash changes between refused opens and
    # content addressing alone copied the whole file on every one (10 x 512 MB
    # in 7 min on 11-17, t_54b8e6cc). The episode ends when a clean integrity
    # verdict is stamped or the file is replaced (new inode).
    fingerprint = _db_fingerprint(resolved)
    existing = _episode_backup(resolved, fingerprint)
    if existing is not None:
        return existing
    digest = hashlib.sha256()
    try:
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    candidate = parent / f"{base_name}.corrupt.{digest.hexdigest()[:16]}.bak"
    # Defensive: candidate must still be inside parent after construction.
    if candidate.parent != parent:
        return None
    if not candidate.exists():
        try:
            shutil.copy2(resolved, candidate)
        except OSError:
            return None
        # A NEW backup landed — enforce the retention cap so mutating-corruption
        # loops can't accumulate quarantines forever.
        _prune_corrupt_backups(parent, base_name, keep=candidate)
    for sidecar in sidecars:
        sidecar_backup = parent / (candidate.name + sidecar.name[len(base_name):])
        if (
            sidecar.parent != parent or not sidecar.exists()
            or sidecar_backup.parent != parent or sidecar_backup.exists()
        ):
            continue
        with contextlib.suppress(OSError):
            shutil.copy2(sidecar, sidecar_backup)
    _record_episode_backup(resolved, fingerprint, candidate)
    return candidate


def _corrupt_episode_path(resolved: Path) -> Path:
    return resolved.with_name(resolved.name + ".corrupt-episode.json")


def _episode_backup(resolved: Path, fingerprint: Optional[dict]) -> Optional[Path]:
    """The quarantine copy already taken of this exact file (same dev/ino/birth)
    since its last clean integrity verdict, or ``None``."""
    if fingerprint is None:
        return None
    try:
        data = json.loads(_corrupt_episode_path(resolved).read_text(encoding="utf-8-sig"))
        same_file = all(data[key] == fingerprint[key] for key in ("dev", "ino", "birth"))
        backup = resolved.parent / Path(str(data["backup"])).name
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    return backup if same_file and backup.is_file() else None


def _end_corrupt_episode(resolved: Path) -> None:
    """A verified-clean verdict (stamp, REINDEX repair, or ``repair_db`` ok)
    ends the copy episode: the next corruption is a new incident."""
    with contextlib.suppress(OSError):
        _corrupt_episode_path(resolved).unlink(missing_ok=True)


def _record_episode_backup(resolved: Path, fingerprint: Optional[dict], backup: Path) -> None:
    if fingerprint is None:
        return
    marker = _corrupt_episode_path(resolved)
    tmp = marker.with_name(f"{marker.name}.{os.getpid()}.tmp")
    record = {key: fingerprint[key] for key in ("dev", "ino", "birth")}
    try:
        tmp.write_text(json.dumps({**record, "backup": backup.name, "at": time.time()}), encoding="utf-8")
        os.replace(tmp, marker)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()

# Repairable integrity_check error classes — both *index-scoped*: the table
# b-tree is intact and REINDEX rebuilds the index losslessly. The index name is
# parsed generically (no hardcoded list). Anything else (page corruption,
# "malformed", freelist damage, …) keeps the fail-closed behavior.
_REPAIRABLE_INDEX_ERROR_PATTERNS = (
    re.compile(r"^wrong # of entries in index (?P<index>.+)$"),
    re.compile(r"^row \d+ missing from index (?P<index>.+)$"),
)


def _integrity_messages_ok(messages: list[str]) -> bool:
    """True iff ``PRAGMA integrity_check`` output is the single ``ok`` row."""
    return len(messages) == 1 and messages[0].strip().lower() == "ok"


def _run_integrity_check(conn: sqlite3.Connection) -> list[str]:
    """Return all ``PRAGMA integrity_check`` message rows as strings."""
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    return [str(row[0]) for row in rows if row is not None and row[0] is not None]


def _probe_integrity(path: Path) -> list[str]:
    """Open ``path`` read/write (so SQLite can recover/checkpoint a healthy WAL
    / hot-journal DB before we judge it) and return ``integrity_check``
    messages. ``OperationalError`` (locked/busy) propagates raw — not corruption."""
    probe = _sqlite_connect(path)
    try:
        return _run_integrity_check(probe)
    finally:
        probe.close()


def _repairable_index_names(messages: list[str]) -> Optional[list[str]]:
    """Distinct index names iff EVERY message is index-repairable, else ``None``
    (caller fails closed; also ``None`` for no messages). First-appearance
    order is preserved so the REINDEX pass is deterministic."""
    names: list[str] = []
    for raw in messages:
        message = (raw or "").strip()
        if not message:
            continue
        for pattern in _REPAIRABLE_INDEX_ERROR_PATTERNS:
            match = pattern.match(message)
            if match:
                break
        else:
            return None
        name = match.group("index").strip()
        if name and name not in names:
            names.append(name)
    return names or None


def _attempt_index_reindex_repair(path: Path, index_names: list[str]) -> tuple[bool, list[str]]:
    """REINDEX the named indexes (per-index first; bare ``REINDEX`` fallback if
    a parsed name is an internal/auto index), then re-run integrity_check.
    Returns ``(clean, post_repair_messages)``; never raises. Callers must hold
    the board's cross-process init flock so nothing connects mid-repair."""
    try:
        conn = _sqlite_connect(path)
    except sqlite3.Error as exc:
        return False, [f"could not reopen for REINDEX: {exc}"]
    try:
        try:
            for name in index_names:
                escaped = name.replace('"', '""')
                conn.execute(f'REINDEX "{escaped}"')
        except sqlite3.Error:
            # Per-index rebuild failed — bare REINDEX rebuilds every index.
            conn.execute("REINDEX")
        messages = _run_integrity_check(conn)
    except sqlite3.Error as exc:
        return False, [f"REINDEX failed: {exc}"]
    finally:
        conn.close()
    return _integrity_messages_ok(messages), messages


def _missing_or_empty(resolved: Path) -> bool:
    """True for a missing / zero-byte / unstat-able DB file — nothing to probe."""
    try:
        return not resolved.exists() or resolved.stat().st_size == 0
    except OSError:
        return True


def _probe_for_corruption(resolved: Path) -> tuple[Optional[list[str]], Optional[str]]:
    """``(messages, reason)`` from an integrity probe; ``reason`` is ``None``
    when healthy and ``messages`` is ``None`` when sqlite refused to open the
    file at all. ``OperationalError`` (lock/busy) is NOT corruption and
    propagates raw so a locked healthy DB is never quarantined."""
    try:
        messages = _probe_integrity(resolved)
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError as exc:
        return None, f"sqlite refused to open file: {exc}"
    if _integrity_messages_ok(messages):
        return messages, None
    return messages, f"integrity_check returned {messages[0] if messages else '<no row>'!r}"


def _confirm_corruption(
    resolved: Path, messages: Optional[list[str]], reason: str,
) -> tuple[Optional[list[str]], Optional[str]]:
    """Re-probe a corrupt verdict on a fresh connection before anything acts on
    it. Returns the confirming probe's ``(messages, reason)``: ``reason`` is
    ``None`` when the second read is clean (the first was transient).
    ``OperationalError`` on the re-probe propagates raw, as in the first probe."""
    time.sleep(_CORRUPT_CONFIRM_DELAY_SECONDS)
    confirm_messages, confirm_reason = _probe_for_corruption(resolved)
    if confirm_reason is None:
        _kb._log.warning(
            "kanban DB %s: first integrity read said %s, a fresh connection "
            "%.2fs later reads clean; treating it as a transient read error "
            "(no quarantine copy).",
            resolved, reason, _CORRUPT_CONFIRM_DELAY_SECONDS,
        )
    return confirm_messages, confirm_reason


def _integrity_stamp_path(resolved: Path) -> Path:
    return resolved.with_name(resolved.name + ".integrity-ok")


@functools.lru_cache(maxsize=1)
def _boot_id() -> str:
    """Per-boot id (Linux ``boot_id``, macOS ``kern.bootsessionuuid``); ``""``
    when unknown. Not a boot time: a clock step moves that."""
    with contextlib.suppress(OSError):
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8-sig").strip()
    if sys.platform == "darwin":
        with contextlib.suppress(OSError, AttributeError):
            import ctypes
            import ctypes.util

            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            buf, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
                return buf.value.decode("ascii", "ignore").strip()
    return ""


def _db_fingerprint(resolved: Path) -> Optional[dict]:
    """What a stamp is bound to. ``stat`` only: opening the DB file outside
    SQLite would drop this process's POSIX locks on it.

    The inode alone trusts a same-inode rewrite (Prism ed5edb9798ea), and the
    mtime cannot be used: checkpoints move it every few seconds on a live
    board. So: ``boot`` invalidates across a power loss / panic (the torn-page
    case), ``birth`` (where the OS has it) across delete-and-recreate inode
    reuse, and ``size`` is a floor checked by the reader: SQLite only shrinks
    the file on VACUUM, while a copy of an older backup over the same inode
    usually does."""
    try:
        st = os.stat(resolved)
    except OSError:
        return None
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "birth": getattr(st, "st_birthtime", None),
        "boot": _boot_id(),
        "size": st.st_size,
    }


def _integrity_stamp_is_fresh(resolved: Path, fingerprint: Optional[dict]) -> bool:
    """True iff the stamp names this exact file in this boot, the file has not
    shrunk below the checked size, and the stamp is younger than the TTL.
    Missing/unreadable/malformed/foreign/expired/future stamps are False."""
    ttl = _kb._env_int(_INTEGRITY_STAMP_TTL_ENV, _INTEGRITY_STAMP_TTL_SECONDS, minimum=0)
    if ttl <= 0 or fingerprint is None:
        return False
    try:
        data = json.loads(_integrity_stamp_path(resolved).read_text(encoding="utf-8-sig"))
        same_file = all(data[key] == fingerprint[key] for key in ("dev", "ino", "birth", "boot"))
        not_shrunk = fingerprint["size"] >= int(data["size"])
        age = time.time() - float(data["checked_at"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
    return same_file and not_shrunk and 0 <= age < ttl


def _write_integrity_stamp(resolved: Path, fingerprint: Optional[dict], checked_at: float) -> None:
    """Record a clean verdict for ``fingerprint`` (taken before the check);
    skipped if the file was swapped during the check. Best effort: a failed
    write only costs the next process a full check."""
    if fingerprint is None:
        return
    after = _db_fingerprint(resolved)
    if after is None or any(after[key] != fingerprint[key] for key in ("dev", "ino", "birth")):
        return
    stamp = _integrity_stamp_path(resolved)
    tmp = stamp.with_name(f"{stamp.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({**fingerprint, "checked_at": checked_at}), encoding="utf-8")
        os.replace(tmp, stamp)
        _corrupt_episode_path(resolved).unlink(missing_ok=True)  # clean verdict ends the episode
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _drop_integrity_stamp(resolved: Path) -> None:
    with contextlib.suppress(OSError):
        _integrity_stamp_path(resolved).unlink()


def _guard_existing_db_is_healthy(path: Path) -> None:
    """Run ``PRAGMA integrity_check`` on an existing non-empty DB file.

    Narrow auto-repair when the failure is ONLY index-scoped (table b-trees
    intact): content-addressed corrupt backup FIRST, REINDEX under the
    caller-held init flock, re-check, proceed only if clean. Anything else
    (page corruption, ``malformed``, unclean re-check) fails closed: back up
    the file + sidecars and raise :class:`KanbanDbCorruptError` so callers
    never recreate the schema on top of a damaged DB. ``OperationalError``
    (lock/busy) is NOT corruption and propagates raw (no spurious backup).
    No-op for missing / zero-byte files, paths already proven healthy this
    process, and a fresh ``<db>.integrity-ok`` stamp for this exact file
    (another process's clean verdict within the TTL). All writes are confined
    to the resolved path's parent.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return
    if _missing_or_empty(resolved) or str(resolved) in _INITIALIZED_PATHS:
        return
    fingerprint = _db_fingerprint(resolved)
    if _integrity_stamp_is_fresh(resolved, fingerprint):
        return
    checked_at = time.time()
    messages, reason = _probe_for_corruption(resolved)
    if reason is not None:
        messages, reason = _confirm_corruption(resolved, messages, reason)
    if reason is None:
        _write_integrity_stamp(resolved, fingerprint, checked_at)
        return
    _drop_integrity_stamp(resolved)
    # Quarantine FIRST — both the repair and fail-closed paths preserve the
    # pre-touch bytes before anything mutates the file.
    backup = _backup_corrupt_db(resolved)
    index_names = _repairable_index_names(messages or [])
    if index_names:
        _kb._log.warning(
            "kanban DB %s failed integrity_check with index-only errors "
            "(%s); pre-repair backup at %s — attempting REINDEX auto-repair.",
            resolved, ", ".join(index_names), _backup_label(backup),
        )
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        if repaired:
            _kb._log.warning(
                "kanban DB %s auto-repaired via REINDEX (%s); "
                "integrity_check now clean. Pre-repair copy kept at %s.",
                resolved, ", ".join(index_names), _backup_label(backup),
            )
            _end_corrupt_episode(resolved)
            return
        reason = (
            f"{reason}; REINDEX auto-repair attempted but integrity_check "
            f"still returned {post[0] if post else '<no row>'!r}"
        )
    raise KanbanDbCorruptError(resolved, backup, reason)


@dataclass
class RepairResult:
    """Outcome of :func:`repair_db`. ``status``: ``"ok"`` (already clean),
    ``"repaired"`` (index-only errors, REINDEX applied, re-check clean;
    ``backup_path`` is the pre-repair copy), ``"corrupt"`` (non-index error
    class, or re-check still dirty), ``"missing"`` (no / zero-byte file)."""

    status: str
    db_path: Path
    messages: list[str] = field(default_factory=list)
    post_repair_messages: list[str] = field(default_factory=list)
    backup_path: Optional[Path] = None
    reindexed: list[str] = field(default_factory=list)


def repair_db(db_path: Optional[Path] = None, *, board: Optional[str] = None) -> RepairResult:
    """Probe a kanban DB and apply the narrow index-REINDEX repair if needed.

    Shares the exact policy of :func:`_guard_existing_db_is_healthy`: only
    integrity failures composed *entirely* of index-scoped errors are
    repairable; the corrupt bytes are quarantined via
    :func:`_backup_corrupt_db` BEFORE any mutation; the REINDEX runs under
    the board's cross-process init flock; and anything else stays corrupt
    (fail-closed) for the caller to surface. Unlike the guard this never
    raises :class:`KanbanDbCorruptError` — it returns a structured
    :class:`RepairResult` so ``hermes kanban repair`` can report and choose
    its own exit code.

    Transient ``sqlite3.OperationalError`` (locked/busy) still propagates
    raw, exactly like the guard: a locked healthy DB is not corruption and
    must not be quarantined.
    """
    if db_path is not None:
        path = db_path
    else:
        path = _kb.kanban_db_path(board=board)
    # Same structural live-board guard connect() carries, at the OTHER
    # read-write door to a kanban_db_path()-derived board. repair_db() opens
    # the file rw through _sqlite_connect() without ever calling connect(),
    # so the connect()-side gate never runs here. Placed immediately after
    # the path is resolved — before the exists() probe, before
    # _cross_process_init_lock — so a refusal creates no lock file, no
    # quarantine .bak, and no directories: refuse before any filesystem
    # effect, exactly like connect().
    _kb._assert_live_board_write_allowed(path)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if _missing_or_empty(resolved):
        return RepairResult(status="missing", db_path=resolved)

    with _cross_process_init_lock(resolved):
        messages, reason = _probe_for_corruption(resolved)
        if reason is not None:
            messages, reason = _confirm_corruption(resolved, messages, reason)
        if messages is None:
            # Same quarantine the connect-time guard takes when sqlite
            # refuses to open the file at all.
            return RepairResult(
                status="corrupt", db_path=resolved, messages=[str(reason)],
                backup_path=_backup_corrupt_db(resolved),
            )
        if reason is None:
            _end_corrupt_episode(resolved)
            return RepairResult(status="ok", db_path=resolved, messages=messages)

        _drop_integrity_stamp(resolved)
        # Quarantine FIRST — identical policy to the connect-time guard.
        backup = _backup_corrupt_db(resolved)
        index_names = _repairable_index_names(messages)
        if not index_names:
            return RepairResult(status="corrupt", db_path=resolved, messages=messages, backup_path=backup)
        repaired, post = _attempt_index_reindex_repair(resolved, index_names)
        # The file changed on disk; force the next connect() in this process
        # to re-probe instead of trusting the stale healthy-path cache.
        with _INIT_LOCK:
            _INITIALIZED_PATHS.discard(str(resolved))
        if repaired:
            _end_corrupt_episode(resolved)
        return RepairResult(
            status="repaired" if repaired else "corrupt",
            db_path=resolved,
            messages=messages,
            post_repair_messages=post,
            backup_path=backup,
            reindexed=index_names,
        )


_STATEMENT_COUNTER = threading.local()


@contextlib.contextmanager
def count_statements():
    """Count SQL statements run on kanban connections OPENED on this thread
    inside the block (the gateway tick series' ``queries`` field). Connections
    opened outside a block get no trace callback, so nothing else pays for it.
    Yields a one-item list holding the running count."""
    box = [0]
    prev = getattr(_STATEMENT_COUNTER, "box", None)
    _STATEMENT_COUNTER.box = box
    try:
        yield box
    finally:
        _STATEMENT_COUNTER.box = prev


def _count_statements_on(conn: sqlite3.Connection) -> None:
    box = getattr(_STATEMENT_COUNTER, "box", None)
    if box is None:
        return

    def _trace(_sql, _box=box):
        _box[0] += 1

    conn.set_trace_callback(_trace)


def _schema_is_present(conn: sqlite3.Connection) -> bool:
    """Whether an open connection actually sees the kanban schema. ``tasks`` is
    the sentinel (SCHEMA_SQL always creates it; SQLite loses tables
    all-or-nothing), so one ``sqlite_master`` lookup on the resident page 1
    suffices — cheap by design, it runs on every steady-state connect()."""
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks' LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        # Unreadable schema table is not this guard's call — the full init
        # path's header/integrity probes classify and quarantine it.
        return False
    return row is not None


def _file_identity(path: Path, conn: sqlite3.Connection) -> Optional[tuple[int, int, int]]:
    """Which file, at which schema, ``conn`` has open. ``None`` when unreadable."""
    try:
        st = path.stat()
        (schema_version,) = conn.execute("PRAGMA schema_version").fetchone()
    except (OSError, sqlite3.DatabaseError):
        return None
    return st.st_dev, st.st_ino, schema_version


def _is_initialized_file(path: Path, resolved: str, conn: sqlite3.Connection) -> bool:
    """Whether ``conn`` sees the same file, at the same schema, this process initialized.
    A swapped file (backup restore, external re-create) gets a new inode; one rewritten in
    place or migrated by another process gets a new schema cookie."""
    identity = _INITIALIZED_FILES.get(resolved)
    return identity is not None and identity == _file_identity(path, conn) and _schema_is_present(conn)


def _open_configured(path: Path, under_lock) -> tuple[sqlite3.Connection, Any]:
    """Open ``path`` with the kanban PRAGMA set, then run ``under_lock(conn)``.
    WAL activation and ``under_lock`` share the ``_INIT_LOCK`` critical section:
    WAL setup can take an exclusive lock while SQLite creates sidecars for a
    fresh DB, and concurrent gateway startup threads must not race before
    ``_INITIALIZED_PATHS`` is populated. Closed if anything raises."""
    conn = _sqlite_connect(path)
    _count_statements_on(conn)
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        with _INIT_LOCK:
            # WAL doesn't work on network filesystems; the helper falls back to
            # DELETE with one ERROR log (see sqlite_support._WAL_INCOMPAT_MARKERS).
            from sqlite_support import apply_wal_with_fallback
            apply_wal_with_fallback(conn, db_label=f"kanban.db ({path.name})")
            # FULL (not NORMAL): fsync before each checkpoint to narrow the
            # crash window that can leave a b-tree page header torn.
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA wal_autocheckpoint=100")
            # Bound the WAL file: the periodic explicit checkpoint is PASSIVE
            # (never truncates), so SQLite trims -wal to this limit on the
            # writer's natural post-checkpoint reset.
            conn.execute("PRAGMA journal_size_limit=8388608")
            conn.execute("PRAGMA foreign_keys=ON")
            # Zero freed pages so a later torn write can't expose stale cells.
            conn.execute("PRAGMA secure_delete=ON")
            # Surface corrupt cells as read errors instead of silent wrong data.
            conn.execute("PRAGMA cell_size_check=ON")
            out = under_lock(conn)
    except Exception:
        conn.close()
        raise
    return conn, out


def _initialization_signature():
    """Invalidate receipts whenever any initializer implementation changes."""
    import hashlib
    root = Path(__file__).parent
    digest = hashlib.sha256()
    for name in ("kanban_db_connect.py", "kanban_db.py", "kanban_failure_ownership.py",
                 "kanban_lifecycle_guards.py", "kanban_records_schema.py"):
        digest.update((root / name).read_bytes())
    return digest.hexdigest()


# Hash ONCE, at import: the bytes this process loaded. Re-reading the files per
# call let a pre-deploy process run its OLD migrator, then stamp the NEW on-disk
# signature, so no process re-ran the migration (artifact_pointer, t_f5019c7b).
_INITIALIZATION_SIGNATURE = _initialization_signature()


@functools.lru_cache(maxsize=1)
def _schema_sql_columns() -> dict[str, frozenset[str]]:
    """Columns SCHEMA_SQL declares per table, read from a throwaway in-memory build."""
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(_kb.SCHEMA_SQL)
        tables = [r[0] for r in mem.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND substr(name, 1, 7) != 'sqlite_'")]
        return {t: frozenset(r[1] for r in mem.execute(f"PRAGMA table_info({t})")) for t in tables}
    finally:
        mem.close()


def _initialization_is_current(conn):
    # All checks are reads: fresh writer processes need no write transaction on
    # an already-migrated board. SQLite invalidates the receipt on any schema DDL.
    if not _table_exists(conn, "kanban_initialization"):
        return False
    row = conn.execute("SELECT signature, schema_version FROM kanban_initialization WHERE id=1").fetchone()
    if not (row and row[0] == _INITIALIZATION_SIGNATURE
            and row[1] == conn.execute("PRAGMA main.schema_version").fetchone()[0]):
        return False
    # A receipt is not proof of the schema: a board already stamped current while missing a
    # declared column (artifact_pointer, t_7a79b915) re-initializes instead of staying broken.
    return all(cols <= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
               for table, cols in _schema_sql_columns().items())


def _record_initialization(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS kanban_initialization "
                 "(id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT, schema_version INTEGER)")
    conn.execute("INSERT OR REPLACE INTO kanban_initialization VALUES (1, ?, ?)",
                 (_INITIALIZATION_SIGNATURE, conn.execute("PRAGMA main.schema_version").fetchone()[0]))


_FORCE_INITIALIZATION = ContextVar("kanban_force_initialization", default=False)


def _open_initialized_with_retry(path, initialize):
    """Retry transient schema/WAL lock failures within the existing init budget."""
    deadline = time.monotonic() + capped_seconds(_INIT_LOCK_TIMEOUT_SECONDS)
    delay = _INIT_LOCK_POLL_SECONDS
    while True:
        token = _INIT_DEADLINE.set(deadline)
        try:
            conn, result = _open_configured(path, initialize)
            conn.execute(f"PRAGMA busy_timeout={_resolve_busy_timeout_ms()}")
            return conn, result
        except sqlite3.OperationalError as exc:
            if not any(word in str(exc).lower() for word in ("locked", "busy")):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            # SQLite doesn't expose an external writer's PID. The advisory
            # init owner is known; don't falsely label it the SQLite writer.
            _kb._log.warning(
                "kanban SQLite init for %s waiting on writer (pid unavailable); "
                "init owner pid=%s; retry in %.2fs", path, os.getpid(), min(delay, remaining),
            )
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.5)
        finally:
            _INIT_DEADLINE.reset(token)


_READ_ONLY = ContextVar("kanban_read_only", default=False)


@contextlib.contextmanager
def read_scope(enabled=True):
    # Emergency rollback to legacy initialized connections; explicit readonly=True
    # remains authoritative for callers that require a read-only connection.
    enabled = enabled and os.environ.get("HERMES_KANBAN_READ_ONLY", "1") != "0"
    token = _READ_ONLY.set(enabled)
    try:
        yield
    finally:
        _READ_ONLY.reset(token)


def _refuse_archived_tombstone(path: Path) -> None:
    """Raise when the ``board.json`` beside ``path`` says the board is archived."""
    tombstone = path.parent / "board.json"
    if tombstone.exists():
        import json
        try:
            raw = json.loads(tombstone.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict) and _kb.board_archived(path.parent.name, raw):
            raise ValueError(
                f"kanban board {path.parent.name!r} is archived; "
                "refusing to recreate its database"
            )


def _refuse_dead_board_resurrection(path: Path, board: Optional[str]) -> None:
    """Refuse to create a fresh DB for a board that is not live.

    ``board=None`` (or ``default``) is unaffected — except that a None board
    can still *resolve* through the context board (``--board`` scope,
    ``scoped_current_board``) or a ``HERMES_KANBAN_DB`` pin to a named board dir;
    an ``archived`` tombstone in that dir gets the same refusal. For any other
    slug whose DB file does not exist yet, opening it would mkdir the board
    directory and leave an empty DB-only stub — exactly how archived boards
    (moved to ``_archived/`` with an ``archived`` tombstone ``board.json``) and
    hard-deleted boards (no directory left at all) used to reappear as empty
    active boards via stale dashboard/gateway read paths (#43243). Creation
    is the job of :func:`kanban_db.create_board` (which writes the metadata
    first); read paths get an actionable error instead of a resurrected board.
    """
    if path.exists():
        return  # existing DB: a plain open, never a resurrection
    if board is None or _kb._kanban_path_override("HERMES_KANBAN_DB"):
        # The path was named by the pin (it outranks ``board``) or by the
        # context board, not by this slug: refuse only an ``archived``
        # tombstone beside it (a fresh home has no board.json next to its
        # kanban.db, so creation still self-heals).
        _refuse_archived_tombstone(path)
        return
    try:
        slug = _kb._normalize_board_slug(board)
    except ValueError:
        return  # malformed slug: let the later open surface the error
    if not slug or slug == _kb.DEFAULT_BOARD:
        return
    meta = _kb.read_board_metadata(slug)
    if _kb.board_archived(slug, meta):
        raise ValueError(f"kanban board {slug!r} is archived; refusing to recreate its database")
    if not _kb.board_metadata_path(slug).exists():
        raise ValueError(f"kanban board {slug!r} does not exist; create it with `hermes kanban boards create {slug}`")


def board_id_at(path: Path) -> str | None:
    """Read the identity without initializing a legacy file or creating a missing one."""
    from hermes_cli.kanban_board_ref import identity

    with contextlib.closing(_kb._open_board_reader(path, worker=False)) as conn:
        return identity(conn)


def _mark_initialized(path: Path, resolved: str, conn: sqlite3.Connection) -> None:
    identity = _file_identity(path, conn)
    if identity is not None:
        _INITIALIZED_FILES[resolved] = identity
    _INITIALIZED_PATHS.add(resolved)
    _kb._install_status_audit_marker(conn)


def _open_migrated(path: Path, resolved: str) -> Optional[sqlite3.Connection]:
    """This process's first open of a board that needs no init work, without the init lock.

    ``None`` sends the caller to the locked path: a new file, a stale integrity stamp (one process
    runs the check, the others wait for its verdict), a receipt from other code, or any SQLite error
    (diagnosed, repaired or retried there). Only reads happen here, so there is nothing to serialize."""
    real = Path(resolved)
    if (_FORCE_INITIALIZATION.get() or _missing_or_empty(real)
            or not _integrity_stamp_is_fresh(real, _db_fingerprint(real))):
        return None
    from sqlite_support import preflight_db_writability
    preflight_db_writability(path, db_label=f"kanban.db ({path.name})")
    _validate_sqlite_header(path)

    def _adopt(conn: sqlite3.Connection) -> bool:
        if not _initialization_is_current(conn):
            return False
        _mark_initialized(path, resolved, conn)
        return True

    try:
        conn, migrated = _open_configured(path, _adopt)
    except sqlite3.Error:
        return None
    if migrated:
        return conn
    conn.close()
    return None


def _connect_readonly(path):
    from hermes_cli.sqlite_safe_read import connect_tracked

    conn = connect_tracked(
        path.resolve().as_uri() + "?mode=ro", tracking_path=path, uri=True,
        isolation_level=None, timeout=_resolve_busy_timeout_ms() / 1000.0,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = _kb._lossy_text
        conn.execute(f"PRAGMA busy_timeout={_resolve_busy_timeout_ms()}")
        check_pin(conn, path)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA cell_size_check=ON")
        if not _schema_is_present(conn):
            raise _kb.KanbanDbNotABoardError(path)
        return conn
    except BaseException:
        conn.close()
        raise


def _unwrap_ref(db_path, board):
    if not isinstance(db_path, BoardRef) and not isinstance(board, BoardRef):
        return db_path, board
    if board is not None and db_path is not None:
        raise ValueError('pass a board handle alone')
    ref = board if isinstance(board, BoardRef) else db_path
    if ref.board_id is None:    # from a sweep: its file may not exist yet, so the open needs the name too
        return ref.db_path, ref.slug
    if not ref.db_path.exists():
        raise FileNotFoundError(ref.db_path)
    return ref.db_path, None


def connect(
    db_path: Path | BoardRef | None = None,
    *,
    board: str | BoardRef | None = None,
    readonly: bool = False,
) -> sqlite3.Connection:
    """Open (and initialize if needed) the kanban DB.

    WAL mode is enabled on every connection; it's a no-op after the first
    time but keeps the code robust if the DB file is ever re-created.

    The first connection to a given path auto-runs :func:`init_db` so
    fresh installs and test harnesses that construct `connect()`
    directly don't have to remember a separate init step. Subsequent
    connections skip the schema check via a module-level path cache.

    Path resolution:

    * A BoardRef in either slot names its file without another slug lookup. The file must exist, unless the
      handle came from a sweep (``kanban_board_ref.swept``).
    * ``db_path`` explicit → used as-is (legacy callers, tests).
    * ``board`` explicit → resolves to that board's DB.
    * Neither → :func:`kanban_db_path` resolves via
      ``HERMES_KANBAN_DB`` env → the context board → ``default`` (S7: no
      current-board file, no board env var).
    """
    db_path, board = _unwrap_ref(db_path, board)
    path = db_path if db_path is not None else _kb.kanban_db_path(board=board)
    # Structural live-board guard. Placed BEFORE the mkdir so a refused open
    # cannot create board directories, and before every cache fast-path so a
    # second connect() in the same process cannot skip it. It covers an
    # explicit ``db_path=`` too: a probe that hands connect() the live path
    # directly is the same leak through a different door. ``init_db`` routes
    # through here, so it is covered as well.
    from agent.delegation_context import kanban_path_is_fenced
    if readonly or _READ_ONLY.get():
        _kb._refuse_noncanonical_board_path(path)
        if kanban_path_is_fenced(path):
            return _kb._connect_delegated_child(path)
        return _connect_readonly(path)
    _kb._assert_live_board_write_allowed(path)
    from hermes_cli.kanban_coordinator import refuse_if_away
    refuse_if_away(path)  # the board moved to another computer: this file is a stale copy (t_5eb5b001)
    _kb._refuse_noncanonical_board_path(path)  # before the mkdir (t_1462ab0d)
    if kanban_path_is_fenced(path):
        # Reads must not enter schema/backfill write transactions. Never create a
        # missing board or migrate on a descendant's behalf; the owner initializes it.
        return _kb._connect_delegated_child(path)
    _refuse_dead_board_resurrection(path, board)
    path.parent.mkdir(parents=True, exist_ok=True)

    # Fast path: once THIS process has initialized this path, skip the
    # cross-process init lock: one stalled holder would block the dispatcher's next
    # connect(), and steady-state has no schema/migration writes to protect. A forced
    # migration (init_db) never takes this path: another thread's open may have put
    # the entry back since init_db cleared it.
    resolved = str(path.resolve())
    if resolved in _INITIALIZED_PATHS and not _FORCE_INITIALIZATION.get():
        conn, same_file = _open_configured(path, lambda c: _is_initialized_file(path, resolved, c))
        if same_file:
            try:
                _kb._install_status_audit_marker(conn)
            except Exception:
                conn.close()
                raise
            return conn
        # Cache says "initialized", but the file is not the one this process initialized: it was
        # deleted, replaced (a backup restore) or migrated externally. Left alone, queries fail with
        # "no such table: tasks" (empty re-create) or "no such table: task_runs" (an older board)
        # for the rest of the process's life. Drop the stale entry and re-init.
        conn.close()
        with _INIT_LOCK:
            # Drop the stale cache entry and fall through to the full init path, which re-runs the header
            # and integrity probes and the schema script under the cross-process lock. See #83445.
            _INITIALIZED_PATHS.discard(resolved)
        _kb._log.warning(
            "kanban DB %s changed after this process initialized it "
            "(deleted, replaced or migrated externally); re-initializing.",
            path,
        )

    conn = _open_migrated(path, resolved)
    if conn is not None:
        return conn

    with _cross_process_init_lock(path):
        # Read-only file/sidecar preflight first, so a stray read-only kanban.db
        # fails actionably instead of "attempt to write a readonly database".
        # See #12508.
        from sqlite_support import preflight_db_writability
        preflight_db_writability(path, db_label=f"kanban.db ({path.name})")
        # Cheap byte-level header check before any sqlite connection, then the
        # full integrity probe (cached per path via _INITIALIZED_PATHS).
        _validate_sqlite_header(path)
        _guard_existing_db_is_healthy(path)
        resolved = str(path.resolve())
        # Whether this connect is the one CREATING the file. If init below
        # fails partway, sqlite has already made a 0-byte file that no
        # schema ever landed in — and a 0-byte .db is indistinguishable
        # from an empty board to every read-only reader. Remember so the
        # error path can clean it up instead of leaving a decoy behind.
        creating = not path.exists() or path.stat().st_size == 0

        def _init_if_needed(conn: sqlite3.Connection) -> None:
            # Idempotent; runs under _INIT_LOCK so same-process dispatcher
            # threads can't race the ALTER TABLE pass with stale PRAGMA snapshots.
            if _FORCE_INITIALIZATION.get() or (
                    resolved not in _INITIALIZED_PATHS and not _initialization_is_current(conn)):
                conn.executescript(_kb.SCHEMA_SQL)
                # Column-presence gates one-shot backfills. Roll back both the
                # ALTER and its backfill together if initialization is retried.
                conn.execute("BEGIN IMMEDIATE")
                try:
                    _migrate_add_optional_columns(conn)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                # Audit installation uses executescript (an implicit commit),
                # so it follows the atomic additive/backfill migration.
                _kb._ensure_status_audit(conn)
                from hermes_cli.kanban_failure_ownership import migrate
                migrate(conn)
                from hermes_cli.kanban_lifecycle_guards import install
                install(conn)
                _record_initialization(conn)
            # After the last DDL, also when another process already migrated the
            # board: the identity carries the schema cookie.
            _mark_initialized(path, resolved, conn)

        try:
            conn, _ = _open_initialized_with_retry(path, _init_if_needed)
        except Exception:
            if creating:
                _kb._discard_stub_db(path)
            raise
    return conn


def board_db_has_no_runs(path: Path) -> bool:
    """True when the database at ``path`` was READ and has no ``task_runs`` table (a zero-byte file
    included), so no worker run can be recorded there. False when it cannot be read."""
    from hermes_cli.sqlite_safe_read import connect_tracked

    try:
        with contextlib.closing(connect_tracked(f"{path.resolve().as_uri()}?mode=ro", tracking_path=path,
                                                uri=True, timeout=1.0)) as conn:
            return conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'task_runs'").fetchone() is None
    except (OSError, sqlite3.Error):
        return False


@contextlib.contextmanager
def connect_closing(db_path: Path | BoardRef | None = None, *, board: str | BoardRef | None = None,
                    readonly: bool = False):
    """Open a kanban DB connection and guarantee it is closed on exit. Use
    instead of ``with kb.connect() as conn:`` — sqlite3's context manager only
    commits/rolls back, it does NOT close the fd, so long-lived processes
    (gateway, dashboard) leak FDs until ``[Errno 24] Too many open files``.

    See #33159 for the production incident.
    """
    db_path, board = _unwrap_ref(db_path, board)
    conn = connect(db_path=db_path, board=board, **({"readonly": True} if readonly else {}))
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def init_db(
    db_path: Optional[Path] = None,
    *,
    board: Optional[str] = None,
) -> Path:
    """Create the schema if it doesn't exist; return the path used.

    Kept as a public entry point so CLI ``hermes kanban init`` and the
    daemon have something explicit to call. Unlike :func:`connect`'s
    first-time auto-init (which caches by path), ``init_db`` always
    re-runs the migration pass. Callers that know the on-disk schema
    may have drifted — tests that write legacy event kinds directly,
    external tools that upgrade an old DB file — can call this to
    force re-migration.
    """
    if db_path is not None:
        path = db_path
    else:
        path = _kb.kanban_db_path(board=board)
    if _kb._is_delegated_child():
        # A child may not create or migrate a board; it may only confirm the
        # board exists and is readable (connect raises otherwise).
        with contextlib.closing(connect(path)):
            pass
        return path
    _kb._assert_live_board_write_allowed(path)  # before the mkdir, not after
    _kb._refuse_noncanonical_board_path(path)
    _refuse_dead_board_resurrection(path, board)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Clear the cache entry so connect() re-runs schema + migrations.
    with _INIT_LOCK:
        _INITIALIZED_PATHS.discard(str(path.resolve()))
    token = _FORCE_INITIALIZATION.set(True)
    try:
        with contextlib.closing(connect(path)):
            pass
    finally:
        _FORCE_INITIALIZATION.reset(token)
    return path

# Nullable/defaulted columns of the v1 ``tasks`` CREATE TABLE that external
# harnesses seeding a board with a reduced schema have omitted. Hermes's own
# DBs always carry them, so this is a no-op there; without it a board that
# also has ``task_runs`` can fail during claim migration before initialization is cached (#112953).
# DDL must match SCHEMA_SQL exactly.
_BASE_TASK_COLUMNS = (
    ("body", "body TEXT"),
    ("assignee", "assignee TEXT"),
    ("priority", "priority INTEGER DEFAULT 0"),
    ("created_by", "created_by TEXT"),
    ("started_at", "started_at INTEGER"),
    ("completed_at", "completed_at INTEGER"),
    ("workspace_kind", "workspace_kind TEXT NOT NULL DEFAULT 'scratch'"),
    ("workspace_path", "workspace_path TEXT"),
    ("claim_lock", "claim_lock TEXT"),
    ("claim_expires", "claim_expires INTEGER"),
)

# Additive ``tasks`` columns in the order legacy DBs receive them (= physical
# column order for ``SELECT *`` on migrated boards).
_EARLY_TASK_COLUMNS = (
    ("tenant", "tenant TEXT"),
    ("result", "result TEXT"),
    ("branch_name", "branch_name TEXT"),
    ("project_id", "project_id TEXT"),
    ("idempotency_key", "idempotency_key TEXT"),
)

# (new column, ddl, legacy source column, copy statement) — see the
# RENAME-avoidance note in ``_migrate_add_optional_columns``.
_RENAMED_TASK_COLUMNS = (
    (
        "consecutive_failures", "consecutive_failures INTEGER NOT NULL DEFAULT 0",
        "spawn_failures", "UPDATE tasks SET consecutive_failures = COALESCE(spawn_failures, 0)",
    ),
    ("worker_pid", "worker_pid INTEGER", None, None),
    (
        "last_failure_error", "last_failure_error TEXT",
        "last_spawn_error", "UPDATE tasks SET last_failure_error = last_spawn_error",
    ),
)

# NULL / 0 defaults below reproduce the behaviour existing rows had before the
# column existed.
_LATER_TASK_COLUMNS = (
    ("asap", "asap INTEGER NOT NULL DEFAULT 0"),
    ("max_runtime_seconds", "max_runtime_seconds INTEGER"),
    ("last_heartbeat_at", "last_heartbeat_at INTEGER"),
    ("current_run_id", "current_run_id INTEGER"),
    ("workflow_template_id", "workflow_template_id TEXT"),
    ("current_step_key", "current_step_key TEXT"),
    # JSON array of skill names the dispatcher force-loads via --skills.
    ("skills", "skills TEXT"),
    # Per-task override for the consecutive-failure circuit breaker; NULL =
    # ``kanban.failure_limit`` config, then ``DEFAULT_FAILURE_LIMIT``.
    ("max_retries", "max_retries INTEGER"),
    ("model_override", "model_override TEXT"),
    ("provider_override", "provider_override TEXT"),
    ("reasoning_effort", "reasoning_effort TEXT"),
    ("next_eligible_at", "next_eligible_at INTEGER"),
    # Deliberate single-sub pin (t_957ca870). NULL = no pin; existing rows had none.
    ("pin_sub_reason", "pin_sub_reason TEXT"),
    ("pin_sub_fallback", "pin_sub_fallback INTEGER NOT NULL DEFAULT 0"),
    # Per-card harness brain (t_a8f335c5). NULL = the profile's foreign_lane.brain,
    # which is what existing rows were getting.
    ("brain", "brain TEXT"),
    # Ralph-style goal loop toggle; 0 = classic single-shot worker.
    ("goal_mode", "goal_mode INTEGER NOT NULL DEFAULT 0"),
    ("goal_max_turns", "goal_max_turns INTEGER"),
    ("completion_contract", "completion_contract TEXT"),
    ("session_id", "session_id TEXT"),
    # Typed block reason (VALID_BLOCK_KINDS); NULL = generic human blocker.
    ("block_kind", "block_kind TEXT"),
    ("block_recurrences", "block_recurrences INTEGER NOT NULL DEFAULT 0"),
    # Spawn-time start fingerprint of worker_pid (PID-reuse guard; NULL = legacy row).
    ("worker_started_at", "worker_started_at INTEGER"),
    # Failure signature an automated minter passes (t_mint-dedup, Ace 2026-11-05): the idempotency key minus its
    # per-occurrence sha/epoch. The signature resolver in create_task reuses the open/recent card for it and trips
    # the flap breaker after N no-code closes. NULL = not an automated mint (humans, legacy rows): resolver inert.
    ("signature", "signature TEXT"),
)
_NOTIFY_SUB_COLUMNS = (
    ("last_ping_event_id", "last_ping_event_id INTEGER NOT NULL DEFAULT 0"), ("open_claim", "open_claim TEXT"),
    ("notifier_profile", "notifier_profile TEXT"), ("made", "made TEXT"),   # made: NULL on a row older than the column
    ("delivery_mode", "delivery_mode TEXT NOT NULL DEFAULT 'notify'"),
    ("chat_type", "chat_type TEXT"),
    # Platform-specific stable alt ID (Signal UUID, Feishu union_id, ...)
    # so an active-wake replay reconstructs the SAME ``build_session_key``
    # (which prefers ``user_id_alt``). NULL is inert.
    ("user_id_alt", "user_id_alt TEXT"),
    ("delivery_metadata", "delivery_metadata TEXT"),
    # Slack workspace/team id. ``build_session_key`` inserts the Slack scope
    # BEFORE chat_id on both the DM and the group branch, so a row without it
    # drops that segment and mints a second key. NULL on legacy rows.
    ("scope_id", "scope_id TEXT"),
)
_TASK_RUN_COLUMNS = (
    # Spawn-time start fingerprint of the run's worker_pid (PID-reuse guard for the
    # terminal-worker reaper; NULL = legacy row, never signalled).
    ("worker_started_at", "worker_started_at INTEGER"),
    # Resources the run started (kanban_resources); legacy rows read as [].
    ("resources", "resources TEXT NOT NULL DEFAULT '[]'"),
    # Where the run executed (t_8bfdcc07): pool host id or 'studio'.
    ("host", "host TEXT"),
    # Why the run started no worker (t_4b313c15): operator | synthetic | refused; NULL = a worker ran / legacy.
    ("no_worker_class", "no_worker_class TEXT"),
)


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'"
    ).fetchone() is not None


def _migrate_add_optional_columns(conn: sqlite3.Connection) -> None:
    """Add columns introduced after v1 to legacy DBs (called via ``init_db``)."""
    cols = _column_names(conn, "tasks")
    for name, ddl in _BASE_TASK_COLUMNS + _EARLY_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)

    # Re-snapshot: DBs partially migrated by older releases may already carry
    # later columns (e.g. ``consecutive_failures``), keeping the legacy-column
    # migration idempotent.
    cols = _column_names(conn, "tasks")

    # Legacy renames via ADD-then-copy rather than ``RENAME COLUMN``: very old
    # DBs may lack the legacy column entirely (RENAME raises "no such column"),
    # and RENAME reparses the whole schema, failing if views/triggers reference
    # the old name. Historical counter values are preserved when present.
    for name, ddl, legacy, copy_sql in _RENAMED_TASK_COLUMNS:
        if name not in cols:
            added = _add_column_if_missing(conn, "tasks", name, ddl)
            if added and legacy is not None and legacy in cols:
                conn.execute(copy_sql)
    for name, ddl in _LATER_TASK_COLUMNS:
        if name not in cols:
            _add_column_if_missing(conn, "tasks", name, ddl)
    if _table_exists(conn, "lane_model_overrides"):
        _add_column_if_missing(
            conn, "lane_model_overrides", "reasoning_effort", "reasoning_effort TEXT"
        )
        _add_column_if_missing(
            conn, "lane_model_overrides", "pin_sub_reason", "pin_sub_reason TEXT"
        )

    # Indexes over additive ``tasks`` columns must be created AFTER the columns
    # exist: ``executescript`` parses each statement against the live schema,
    # so a ``CREATE INDEX`` over a missing column in SCHEMA_SQL would abort
    # init on legacy boards before the ALTER TABLE pass runs. ``IF NOT EXISTS``
    # keeps re-running here cheap and correct on fresh DBs.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_assignee_status ON tasks(assignee, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_signature_created ON tasks(signature, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_tenant ON tasks(tenant)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_idempotency ON tasks(idempotency_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session_id ON tasks(session_id)")

    # task_events.run_id back-fills as NULL for historical events (they predate
    # runs and can't be attributed).
    ev_cols = _column_names(conn, "task_events")
    if "run_id" not in ev_cols:
        _add_column_if_missing(conn, "task_events", "run_id", "run_id INTEGER")
    # Event provenance: who (profile + chat session) wrote the event. NULL for
    # historical rows and for execution-lane writers with no identity.
    if ev_cols and "actor_profile" not in ev_cols:
        _add_column_if_missing(
            conn, "task_events", "actor_profile", "actor_profile TEXT"
        )
    if ev_cols and "actor_session_id" not in ev_cols:
        _add_column_if_missing(
            conn, "task_events", "actor_session_id", "actor_session_id TEXT"
        )
    # CLOCK_BOOTTIME + boot id of liveness evidence (claimed/spawned/heartbeat),
    # so the session reap compares births without a wall conversion
    # (kanban_db._boot_window). NULL for historical rows and non-Linux writers.
    if ev_cols and "boottime" not in ev_cols:
        _add_column_if_missing(conn, "task_events", "boottime", "boottime REAL")
    if ev_cols and "boot_id" not in ev_cols:
        _add_column_if_missing(conn, "task_events", "boot_id", "boot_id TEXT")

    # task_comments gained per-run / per-session provenance. Two concurrent
    # sessions on the SAME profile used to be indistinguishable on the board
    # (both rendered as their shared profile name), which let contradictory
    # intent land on one card with no way to tell the writers apart.
    #
    # Existing rows stay readable and get NULL for both columns — the honest
    # value, since their provenance was never recorded. Every read surface
    # renders NULL as an explicit "unknown" marker rather than a bare author.
    cm_cols = {row["name"] for row in conn.execute("PRAGMA table_info(task_comments)")}
    if cm_cols:  # this function also runs against partially-built schemas
        if "run_id" not in cm_cols:
            _add_column_if_missing(
                conn, "task_comments", "run_id", "run_id INTEGER"
            )
        if "session_ref" not in cm_cols:
            _add_column_if_missing(
                conn, "task_comments", "session_ref", "session_ref TEXT"
            )
        if "grant_id" not in cm_cols:
            # Scoped signing grant the comment was written under (t_19c567a8).
            _add_column_if_missing(
                conn, "task_comments", "grant_id", "grant_id TEXT"
            )
        for col in ("cron_job", "cron_execution_id", "cron_receipt_sha256"):
            if col not in cm_cols:
                # Scheduler receipt columns (t_9a759526). Existing rows stay NULL:
                # they are never reclassified as scheduler-written.
                _add_column_if_missing(conn, "task_comments", col, f"{col} TEXT")
    if _table_exists(conn, "sign_grants") and "closed_at" not in _column_names(conn, "sign_grants"):
        # A background batch that ended normally closes its grant (t_4548202f).
        _add_column_if_missing(conn, "sign_grants", "closed_at", "closed_at INTEGER")

    # task_links gained a ``kind`` column (blocks | derived-from). Every
    # pre-existing edge was created under the single gating semantics, so the
    # backfill must be 'blocks' — anything else would silently un-gate live
    # dependencies. SQLite fills existing rows with the column DEFAULT on
    # ``ADD COLUMN``, and the UPDATE covers a DB where the column was added
    # without one. Guarded on table existence like ``kanban_notify_subs``
    # below: this function also runs against partially-built schemas.
    links_table_exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='task_links'"
    ).fetchone() is not None
    if links_table_exists:
        link_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(task_links)")
        }
        if "kind" not in link_cols:
            _add_column_if_missing(
                conn, "task_links", "kind",
                f"kind TEXT NOT NULL DEFAULT '{_kb.DEFAULT_LINK_KIND}'",
            )
            conn.execute(
                "UPDATE task_links SET kind = ? WHERE kind IS NULL OR kind = ''",
                (_kb.DEFAULT_LINK_KIND,),
            )

    # Same ordering rule as the ``tasks`` indexes above: index after column.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_run ON task_events(run_id, id)")

    if _table_exists(conn, "kanban_notify_subs"):
        notify_cols = _column_names(conn, "kanban_notify_subs")
        for name, ddl in _NOTIFY_SUB_COLUMNS:
            if name in notify_cols:
                continue
            _add_column_if_missing(conn, "kanban_notify_subs", name, ddl)
            if name == "delivery_mode":
                # Backfill ONLY on first-add: pre-column gateway subscriptions
                # had de facto active wake; defaulting them to 'notify' would
                # silently disable that on upgrade. TUI/CLI rows keep 'notify'
                # (matches _maybe_auto_subscribe). A later explicit downgrade
                # is never overwritten.
                conn.execute(
                    "UPDATE kanban_notify_subs SET delivery_mode = 'notify+wake' "
                    "WHERE platform != 'tui'"
                )

    if _table_exists(conn, "task_runs"):
        run_cols = _column_names(conn, "task_runs")
        for name, ddl in _TASK_RUN_COLUMNS:
            if name not in run_cols:
                _add_column_if_missing(conn, "task_runs", name, ddl)

    # One-shot event-kind rename: old names still worked but were awkward on
    # the wire. Fires once per DB — after the UPDATE no rows match.
    for old, new in (
        ("ready", "promoted"),
        ("priority", "reprioritized"),
        ("spawn_auto_blocked", "gave_up"),
    ):
        conn.execute("UPDATE task_events SET kind = ? WHERE kind = ?", (new, old))

    if "no_worker" not in cols:
        # Added LAST so a migrated legacy table keeps the fresh column order.
        _add_column_if_missing(
            conn, "tasks", "no_worker", "no_worker INTEGER NOT NULL DEFAULT 0",
        )
        if "body" in cols:
            _kb._backfill_no_worker_from_body(conn)

    if "origin_host" not in cols:
        # After no_worker: a migrated legacy table keeps the fresh column order.
        _add_column_if_missing(conn, "tasks", "origin_host", "origin_host TEXT")

    if "workspace_of" not in cols:
        # After origin_host (fresh column order). Phase 2b-i, t_6d5bc652.
        if _add_column_if_missing(conn, "tasks", "workspace_of", "workspace_of TEXT"):
            _kb._log.info("kanban migration: workspace_of backfill set %d decompose child(ren)",
                          backfill_workspace_of(conn))
    if "boomerang_wake" not in cols:
        # After workspace_of (fresh column order). Ace 2026-10-22 (t_7be18632).
        _add_column_if_missing(conn, "tasks", "boomerang_wake", "boomerang_wake INTEGER")
    if "artifact_pointer" not in cols:
        # After boomerang_wake (fresh column order). t_328f78fc; backfill is the module's CLI.
        _add_column_if_missing(conn, "tasks", "artifact_pointer", "artifact_pointer TEXT")
    # After artifact_pointer (fresh column order): the typed card records, D1 then D2 then D3 (t_f9dcfae5).
    from hermes_cli import kanban_records_schema as _krs
    _krs.migrate(conn)
    if _table_exists(conn, "board_identity"):
        slug = _kb.board_for_conn(conn)
        _krs.ensure_identity(conn, slug if slug != _kb.PINNED_SLUG else None)
    # Every init while the pre-rename ``auto_handle`` column exists: pre-update code may
    # still write it after an earlier copy (Prism 4158abbc3b1b).
    _migrate_legacy_boomerang_column(conn, cols)
    # Retention reads ``workspace_of = ?`` per GC decision (Momus pass 3 answer 4).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_workspace_of ON tasks(workspace_of) "
                 "WHERE workspace_of IS NOT NULL")

    _rebuild_drifted_tables(conn)
    # After the rebuild: a rebuilt kanban_notify_subs drops extra indexes.
    _kb._ensure_single_waker_index(conn)
    _settle_open_runs(conn)   # after the rebuild too: it renumbers the runs and drops their indexes
    # Per-tick reads (t_f6296902): spawned events of the last 24 h, open runs on closed cards and
    # rate-limited closes. After the rebuild, which drops a table's indexes, and only over columns
    # a legacy table actually has (same reason as the ``tasks`` indexes above).
    for name, table, column, ddl in _TICK_INDEXES:
        if column in _column_names(conn, table):
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}{ddl}")
    # Diagnostics read a card's history without its heartbeat log.
    if "kind" in _column_names(conn, "task_events"):
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_non_heartbeat "
                     "ON task_events(task_id, id) WHERE kind != 'heartbeat'")


_TICK_INDEXES = (
    ("idx_events_kind_created", "task_events", "kind", "(kind, created_at)"),
    ("idx_runs_ended", "task_runs", "ended_at", "(ended_at)"),
)


# The pre-rename card column (Boomerang v2 D-15). Read only by the copy below; written
# beside ``boomerang_wake`` by ``write_card_boomerang_wake`` so the two never diverge.
_LEGACY_BOOMERANG_COLUMN = "auto_handle"


def _migrate_legacy_boomerang_column(conn: sqlite3.Connection, cols) -> None:
    """Copy the legacy column into ``boomerang_wake`` where they differ (1/0 as stored; a
    NULL legacy value is never copied). Idempotent; runs on every init while the legacy
    column exists, so a late write by pre-update code is picked up. Logs only when a row
    changed. Subscription rows are NOT rewritten: the old gateway wakes only on
    ``notify+wake``/``wake`` (Apollo F-1). The level lives on the card."""
    if _LEGACY_BOOMERANG_COLUMN not in cols:
        return
    copied = conn.execute(
        f"UPDATE tasks SET boomerang_wake = {_LEGACY_BOOMERANG_COLUMN}"
        f" WHERE {_LEGACY_BOOMERANG_COLUMN} IS NOT NULL"
        f" AND (boomerang_wake IS NULL OR boomerang_wake != {_LEGACY_BOOMERANG_COLUMN})").rowcount
    if copied:
        _kb._log.info("kanban migration: boomerang_wake copied from %s on %d card(s)",
                      _LEGACY_BOOMERANG_COLUMN, copied)


def write_card_boomerang_wake(conn: sqlite3.Connection, task_id: str, stored: int) -> None:
    """Write a card's level; mirror it into the legacy column while that exists, so the
    per-init copy above cannot revert it and pre-restart code reads the same value."""
    conn.execute("UPDATE tasks SET boomerang_wake = ? WHERE id = ?", (stored, task_id))
    if _LEGACY_BOOMERANG_COLUMN in _column_names(conn, "tasks"):
        conn.execute(f"UPDATE tasks SET {_LEGACY_BOOMERANG_COLUMN} = ? WHERE id = ?",
                     (stored, task_id))


def backfill_workspace_of(conn: sqlite3.Connection) -> int:
    """Spec §6 / Q4: ``workspace_of = R`` on every NON-terminal decompose
    child (``created`` event ``from_decompose_of = R``) whose canonical
    ``workspace_path`` equals R's. Never touches a terminal row or a row that
    already has the field; idempotent (a second run sets 0). Returns the count."""
    import json
    from hermes_cli.kanban_db_workspace import canon
    n = 0
    for ev in conn.execute(
        "SELECT e.task_id, e.payload FROM task_events e JOIN tasks c ON c.id = e.task_id "
        "WHERE e.kind = 'created' AND e.payload LIKE '%from_decompose_of%' "
        "AND c.workspace_of IS NULL AND c.workspace_path IS NOT NULL AND c.workspace_path != '' "
        "AND c.status NOT IN ('done', 'archived', 'failed', 'cancelled')"
    ).fetchall():
        try:
            root = json.loads(ev[1] or "{}").get("from_decompose_of")
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(root, str) or not root or root == ev[0]:
            continue
        paths = {r[0]: r[1] for r in conn.execute(
            "SELECT id, workspace_path FROM tasks WHERE id IN (?, ?)", (ev[0], root))}
        try:
            same = bool(paths.get(root)) and canon(paths[root]) == canon(paths[ev[0]])
        except (OSError, RuntimeError, ValueError):
            continue
        if same:
            n += conn.execute(
                "UPDATE tasks SET workspace_of = ? WHERE id = ? AND workspace_of IS NULL",
                (root, ev[0]),
            ).rowcount
    return n


def _settle_open_runs(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "task_runs"):   # not on a partial board
        from hermes_cli import kanban_records_schema as _krs
        lost = _krs.lost_run_ids(conn)   # before the cleanup clears pointers
        _krs.end_finished_runs(conn)
        # A restored board may have lost a run without losing its worker. Preserve
        # ownership until the normal process checks prove it safe to reclaim. The runs
        # that get their old id back go in first, so that no new id takes one.
        conn.execute("""INSERT INTO task_runs (id, task_id, profile, status, started_at, max_runtime_seconds,
                                              claim_lock, claim_expires, worker_pid, worker_started_at, last_heartbeat_at)
                        SELECT (SELECT value FROM json_each(?) WHERE key = tasks.id) AS lost_id,
                               id, assignee, status, COALESCE(started_at, ?), max_runtime_seconds,
                               claim_lock, claim_expires, worker_pid, worker_started_at, last_heartbeat_at
                        FROM tasks WHERE status = 'running' AND claim_lock IS NOT NULL
                        AND NOT EXISTS (SELECT 1 FROM task_runs WHERE task_id = tasks.id AND ended_at IS NULL)
                        ORDER BY lost_id IS NULL""",
                     (json.dumps(lost), int(time.time())))
        conn.execute("UPDATE tasks SET current_run_id = (SELECT MAX(id) FROM task_runs "
                     "WHERE task_id = tasks.id AND ended_at IS NULL) "
                     "WHERE status IN ('running') AND NOT EXISTS "
                     "(SELECT 1 FROM task_runs WHERE id = tasks.current_run_id AND task_id = tasks.id AND ended_at IS NULL) "
                     "AND id IN (SELECT task_id FROM task_runs WHERE ended_at IS NULL)")
        _krs.enforce_one_open_run(conn, _kb._stamp_no_worker_class)
        # No end-run trigger fires for an orphan. Reclaim can also write ready -> ready.
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS trg_tasks_orphan_claim AFTER UPDATE OF status ON tasks
                         WHEN NEW.status <> 'running' AND NEW.claim_lock IS NOT NULL
                         AND NOT EXISTS (SELECT 1 FROM task_runs WHERE task_id = NEW.id AND ended_at IS NULL)
                         BEGIN {_krs._CLEAR_CLAIM} WHERE id = NEW.id; END""")

# Legacy DBs used a ``TEXT PRIMARY KEY`` id (nullable ``TEXT last_event_id``
# for ``kanban_notify_subs``); the additive migrations can't change a column
# type, so drift requires a rebuild. Each entry pairs the canonical CREATE
# TABLE with the indexes DROP TABLE takes down with it. ``idx_runs_one_open`` and the claim
# triggers of ``task_runs`` are not listed: ``enforce_one_open_run`` puts them back after the
# rebuild, because a board with two open runs for one card must open without the index.
# ``test_rebuilt_schema_matches_fresh`` guards this against SCHEMA_SQL drift.
# The current schema uses ``INTEGER PRIMARY KEY AUTOINCREMENT`` / ``INTEGER NOT NULL DEFAULT 0``. ``CREATE
# TABLE IF NOT EXISTS`` skips existing tables regardless of schema and ``_add_column_if_missing`` only adds
# columns, so neither can fix a drifted column type — the table must be rebuilt. See #35096. Each entry
# pairs the canonical CREATE TABLE with the CREATE INDEX statements that DROP TABLE would otherwise take
# down with it (including ``idx_events_run``, added by the additive pass above). To guard against this list
# drifting from SCHEMA_SQL, ``test_rebuilt_schema_matches_fresh`` asserts a rebuilt legacy DB is
# byte-identical to a fresh one.
_REBUILD_SPECS = {
    "task_events": (
        "CREATE TABLE task_events ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL,"
        " payload TEXT, created_at INTEGER NOT NULL)",
        (
            "CREATE INDEX idx_events_task ON task_events(task_id, created_at)",
            "CREATE INDEX idx_events_run ON task_events(run_id, id)",
        ),
    ),
    "task_comments": (
        "CREATE TABLE task_comments ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL,"
        " run_id INTEGER, session_ref TEXT,"
        " created_at INTEGER NOT NULL, grant_id TEXT,"
        " cron_job TEXT, cron_execution_id TEXT, cron_receipt_sha256 TEXT,"
        " actor_id TEXT, actor_kind TEXT, actor_proof TEXT, via_child INTEGER)",
        ("CREATE INDEX idx_comments_task ON task_comments(task_id, created_at)",),
    ),
    "task_runs": (
        "CREATE TABLE task_runs ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_id TEXT NOT NULL, profile TEXT, step_key TEXT,"
        " status TEXT NOT NULL, claim_lock TEXT, claim_expires INTEGER,"
        " worker_pid INTEGER, worker_started_at INTEGER, max_runtime_seconds INTEGER,"
        " last_heartbeat_at INTEGER, started_at INTEGER NOT NULL,"
        " ended_at INTEGER, outcome TEXT, summary TEXT, metadata TEXT,"
        " error TEXT, resources TEXT NOT NULL DEFAULT '[]', host TEXT, no_worker_class TEXT,"
        " role TEXT)",
        (
            "CREATE INDEX idx_runs_task ON task_runs(task_id, started_at)",
            "CREATE INDEX idx_runs_status ON task_runs(status)",
        ),
    ),
    "kanban_notify_subs": (
        "CREATE TABLE kanban_notify_subs ("
        " task_id TEXT NOT NULL, platform TEXT NOT NULL, chat_id TEXT NOT NULL,"
        " thread_id TEXT NOT NULL DEFAULT '', user_id TEXT, user_id_alt TEXT,"
        " chat_type TEXT, scope_id TEXT,"
        " notifier_profile TEXT, delivery_mode TEXT NOT NULL DEFAULT 'notify',"
        " delivery_metadata TEXT, created_at INTEGER NOT NULL,"
        " last_event_id INTEGER NOT NULL DEFAULT 0,"
        " last_ping_event_id INTEGER NOT NULL DEFAULT 0,"
        " conversation_id TEXT, open_claim TEXT, made TEXT,"
        " PRIMARY KEY (task_id, platform, chat_id, thread_id))",
        ("CREATE INDEX idx_notify_task ON kanban_notify_subs(task_id)",),
    ),
}


def _table_has_drifted(conn: sqlite3.Connection, table: str) -> bool:
    """True when ``table`` still carries the legacy (pre-AUTOINCREMENT) shape."""
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not info:
        return False  # table absent — nothing to rebuild
    if table == "kanban_notify_subs":
        lei = next((c for c in info if c["name"] == "last_event_id"), None)
        return lei is not None and (lei["type"] or "").upper() != "INTEGER"
    # task_events / task_comments / task_runs: id must be INTEGER and a PK.
    id_col = next((c for c in info if c["name"] == "id"), None)
    if id_col is None:
        return False
    return not ((id_col["type"] or "").upper() == "INTEGER" and id_col["pk"])


def _rebuild_drifted_tables(conn: sqlite3.Connection) -> None:
    """Rebuild any kanban table whose column types drifted from SCHEMA_SQL.

    Drifted boards crash the gateway notifier (``int(None)`` on a NULL id) and
    never match ``id > cursor``, silently losing every notification. Legacy
    TEXT ids are dropped (AUTOINCREMENT reassigns) and cursors reset to 0, so
    the first post-migration tick replays history once — safe for a feature
    that was already fully broken. One transaction under ``connect()``'s init
    locks so an interruption can't leave a table half-renamed. Idempotent.

    Each affected table is rebuilt with the standard SQLite pattern — CREATE new → INSERT shared columns →
    DROP old → RENAME — recreating its indexes too (DROP TABLE takes them down). See #35096.
    """
    drifted = [t for t in _REBUILD_SPECS if _table_has_drifted(conn, t)]
    if not drifted:
        return

    # Compose with the outer optional-column migration transaction. A
    # savepoint also remains atomic when this helper is called standalone.
    conn.execute("SAVEPOINT rebuild_drifted_tables")
    try:
        if "task_runs" in drifted:
            # Otherwise SQLite retargets the card trigger to task_runs_legacy on rename.
            conn.execute("DROP TRIGGER IF EXISTS trg_tasks_orphan_claim")
        for table in drifted:
            create_sql, index_sqls = _REBUILD_SPECS[table]
            old_cols = [c["name"] for c in conn.execute(f"PRAGMA table_info({table})")]
            _kb._log.info("kanban migration: rebuilding %s to match current schema", table)
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
            conn.execute(create_sql)
            new_cols = _column_names(conn, table)
            if table == "kanban_notify_subs":
                # Cast the legacy TEXT cursor to INTEGER; NULL / non-numeric → 0.
                drop, extra_cols = "last_event_id", ", last_event_id"
                extra_select = ", COALESCE(CAST(last_event_id AS INTEGER), 0)"
            else:
                # Drop the legacy TEXT id; AUTOINCREMENT reassigns it.
                drop, extra_cols, extra_select = "id", "", ""
            cols_csv = ", ".join(c for c in old_cols if c in new_cols and c != drop)
            conn.execute(
                f"INSERT INTO {table} ({cols_csv}{extra_cols}) "
                f"SELECT {cols_csv}{extra_select} FROM {table}_legacy"
            )
            conn.execute(f"DROP TABLE {table}_legacy")
            for index_sql in index_sqls:
                conn.execute(index_sql)
        conn.execute("RELEASE SAVEPOINT rebuild_drifted_tables")
    except Exception:
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("ROLLBACK TO SAVEPOINT rebuild_drifted_tables")
            conn.execute("RELEASE SAVEPOINT rebuild_drifted_tables")
        raise


def _check_file_length_invariant(conn: sqlite3.Connection) -> None:
    """Raise ``sqlite3.DatabaseError`` if the file is shorter than its header
    page count claims (torn-extend). Both sides are read WITHOUT opening the
    database file (``PRAGMA page_count`` on the existing connection; ``stat()``
    for disk): an earlier bare ``open(path,"rb")`` probe was wrong because
    ``close()`` cancels every POSIX advisory lock this process holds on the
    file, silently dropping concurrent writers' (and a running VACUUM's) locks
    and letting other processes write into a database a writer still believed
    it owned (sqlite.org/howtocorrupt.html §2.2)."""
    from hermes_cli.sqlite_safe_read import file_length_matches_header

    # In WAL mode a just-committed page can still live in -wal, so the main
    # file legitimately lags its page count; only enforce under a rollback
    # journal, where every committed page must already be in the main file.
    try:
        row = conn.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(row[0]).lower() if row and row[0] is not None else ""
    except sqlite3.Error:
        return
    if journal_mode == "wal":
        return

    if file_length_matches_header(conn) is False:
        raise sqlite3.DatabaseError(
            "torn-extend detected: the database file is shorter than its "
            "header page count claims"
        )

# SQLite's busy_timeout backoff is near-deterministic, so stampeding writers
# re-collide in lockstep; a jittered 20-150ms retry on the transaction boundary
# breaks the convoy (mirrors state.db). Only BEGIN IMMEDIATE and COMMIT are
# retried — idempotent re-issues, so a CAS inside write_txn is never replayed.
# 5 retries (not state.db's 15): the 120s busy_timeout absorbs most waits.
_BUSY_MAX_RETRIES = 5
_BUSY_RETRY_MIN_S = 0.020  # 20ms
_BUSY_RETRY_MAX_S = 0.150  # 150ms


def _execute_boundary_with_retry(conn: sqlite3.Connection, sql: str) -> None:
    for attempt in range(_BUSY_MAX_RETRIES + 1):
        try:
            conn.execute(sql)
            return
        except sqlite3.OperationalError as exc:
            if not is_busy_error(exc) or attempt == _BUSY_MAX_RETRIES:
                raise
            time.sleep(random.uniform(_BUSY_RETRY_MIN_S, _BUSY_RETRY_MAX_S))


def _main_db_file(conn: sqlite3.Connection) -> Optional[str]:
    """Filesystem path of *conn*'s main database (None for in-memory / unreadable)."""
    try:
        for _seq, name, file in conn.execute("PRAGMA database_list") or ():
            if name == "main":
                return file or None
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


# Post-commit actions keyed by connection (t_d6ce856e): a side effect outside
# SQLite (the placement headroom ledger) must happen only once the run row it
# mirrors is durable, never while the transaction can still roll back. An entry
# exists ONLY while an outer ``write_txn`` is open on that connection (created
# at BEGIN, popped at COMMIT/ROLLBACK), so nothing can outlive the transaction
# it was queued in (Prism 907d56fc45e5). Held strongly: its id cannot be reused. Third: ``journal_board``'s answer.
_POST_COMMIT: dict = {}


def on_commit(conn: sqlite3.Connection, fn) -> None:
    """Run ``fn()`` after the enclosing outer ``write_txn`` COMMITs; drop it on
    ROLLBACK (savepoint rollbacks drop the actions queued inside them). With no
    open transaction the write is already durable: run it now. Inside a
    transaction ``write_txn`` does not own (a bare BEGIN, ``conn.rollback()``
    can end it unseen) ``fn`` is DROPPED with a warning, never run early or on
    a later unrelated commit; a dropped headroom release lapses on its TTL."""
    if not getattr(conn, "in_transaction", False):
        fn()
        return
    entry = _POST_COMMIT.get(id(conn))
    if entry is None or entry[0] is not conn:
        _kb._log.warning("kanban: post-commit action dropped: transaction not opened by write_txn")
        return
    entry[1].append(fn)


def before_commit(conn: sqlite3.Connection, fn) -> None:
    """Like :func:`on_commit`, but ``fn()`` is the transaction's last step: every write in it has succeeded and the
    writer lock is still held, so a journal line it queues has its place in the commit order across processes. COMMIT
    comes next, and only then is the line written. ``fn`` is no gate: when it fails, that is logged and the write stands."""
    entry = _POST_COMMIT.get(id(conn))
    if conn.in_transaction and entry is not None and entry[0] is conn:
        entry[1].append(_Last(fn))
    else:
        on_commit(conn, fn)


class _Last(NamedTuple):
    fn: Callable[[], object]


def _run_last(conn) -> None:
    actions = _POST_COMMIT[id(conn)][1]
    last = [a.fn for a in actions if isinstance(a, _Last)]
    actions[:] = [a for a in actions if not isinstance(a, _Last)]
    for fn in last:
        try:
            fn()
        except Exception as exc:  # health: allow BLE001 -- the journal is a net, never a gate; logged
            _kb._log.warning("kanban: a journal line was not taken: %s", exc)


def _post_commit_open(conn) -> None:
    _POST_COMMIT[id(conn)] = (conn, [], [])


def _post_commit_mark(conn) -> int:
    entry = _POST_COMMIT.get(id(conn))
    return len(entry[1]) if entry is not None and entry[0] is conn else 0


def _post_commit_truncate(conn, mark: int) -> None:
    entry = _POST_COMMIT.get(id(conn))
    if entry is not None and entry[0] is conn:
        del entry[1][mark:]


def _post_commit_drop(conn) -> None:
    entry = _POST_COMMIT.pop(id(conn), None)
    if entry is not None and entry[0] is not conn:
        _POST_COMMIT[id(conn)] = entry


def _post_commit_run(conn) -> None:
    entry = _POST_COMMIT.pop(id(conn), None)
    if entry is None:
        return
    if entry[0] is not conn:
        _POST_COMMIT[id(conn)] = entry
        return
    for fn in entry[1]:
        try:
            fn()
        except Exception as exc:  # a mirror of committed state, never a gate
            _kb._log.warning("kanban: post-commit action failed: %s", exc)


@contextlib.contextmanager
def write_txn(conn: sqlite3.Connection, *, allow_nested: bool = False, journals: bool = False):
    """IMMEDIATE write transaction; a claim CAS inside is atomic: one writer succeeds. ``journals``: it will
    append journal lines, so their board is looked up before the lock (t_de07374d).

    Nesting is an explicit opt-in (``allow_nested=True`` → savepoint; otherwise
    a loud ``RuntimeError``). Only composition primitives (``create_task``,
    ``add_comment``) opt in — helpers with post-commit side effects
    (``complete_task`` & co.) must never run under an open outer transaction,
    since those side effects would fire while the outer txn can still roll back.
    """
    from hermes_cli.kanban_linear_checkpoint import name_refusal
    from hermes_cli.kanban_lock_time import commit, known_board

    _kb._assert_not_delegated_child_mutation(_main_db_file(conn))
    if getattr(conn, "in_transaction", False):
        if not allow_nested:
            raise RuntimeError(
                "write_txn: already inside a transaction. Nested composition "
                "must opt in explicitly with write_txn(conn, allow_nested=True) "
                "(savepoint semantics; the inner RELEASE is not durable until "
                "the outer transaction commits)."
            )
        savepoint = f"hermes_nested_{secrets.token_hex(8)}"
        conn.execute(f"SAVEPOINT {savepoint}")
        mark = _post_commit_mark(conn)
        try:
            yield conn
        except Exception as exc:
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")
            _post_commit_truncate(conn, mark)
            name_refusal(conn, exc)
            raise
        else:
            conn.execute(f"RELEASE {savepoint}")
        return

    boards, clock = known_board(conn) if journals else [], TxnClock(conn)
    try:
        with clock:
            _execute_boundary_with_retry(conn, "BEGIN IMMEDIATE")
        try:
            _post_commit_open(conn)
            _POST_COMMIT[id(conn)][2].extend(boards)
            _kb._recheck_pending_operator_gate(conn)
            guarded_before = _kb._recheck_pending_home_session(conn)
            yield conn
            if guarded_before is not None:
                _kb._record_pending_foreign_action(conn, guarded_before)
            _dry.discard()
        except BaseException as exc:    # a Ctrl-C too: the next write on this connection needs it closed
            # SQLite may already have auto-rolled-back (EIO, contention, corruption): that must not hide the real error.
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute("ROLLBACK")
            clock.ended()
            _post_commit_drop(conn)
            name_refusal(conn, exc)
            raise
        else:
            try:
                _run_last(conn)
                commit(conn, clock)
            except BaseException:
                # COMMIT exhausted retries or a Ctrl-C came first, with the txn still open; roll back so the next
                # BEGIN IMMEDIATE can run.
                with contextlib.suppress(sqlite3.OperationalError):
                    conn.execute("ROLLBACK")
                clock.ended()
                _post_commit_drop(conn)
                raise
            clock.ended()
            _post_commit_run(conn)
            # Post-commit torn-extend check — raise now rather than silently corrupt.
            _check_file_length_invariant(conn)
            # Cross-board home index (t_11f2cf60): mirror the cards this board's commits touched, from the committed
            # rows. Every guarded mutator and execution-lane writer commits here. Best-effort, never raises.
            _kb._sync_home_index(conn)
    except _dry.Discarded:
        pass    # a dry run: rolled back above
    finally:
        clock.detach()      # a KeyboardInterrupt can come between the branches above

# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
