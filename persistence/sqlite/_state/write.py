"""SessionDB write phases: local mutex patience and post-commit maintenance."""
from contextlib import contextmanager, suppress
import logging
import os
import sqlite3
import sys
import threading
import time
from typing import Optional

from process_identity import describe_this_process
from utils.gc_hold import automatic_collection_held
from hermes_cli.kanban_lock_priority import Lift

logger = logging.getLogger("hermes_state")

# One holder line per database per window: under a real stall every queued writer times out at
# once, and N identical lines would bury the one that names the holder.
_OWNER_LOG_INTERVAL_S = 30.0
_owner_log_lock = threading.Lock()
_owner_logged_at: dict[str, float] = {}


class WriterMutexTimeout(sqlite3.OperationalError):
    """The local writer is busy, not a damaged database or a provider failure.

    Carries SQLITE_BUSY so every caller that retries or defers on lock contention
    (``is_sqlite_lock_error``, ``classify_persistence_error`` -> ``"locked"``) treats it the same
    way; the type and the ``in-process`` wording tell it apart from a foreign SQLite writer, which
    surfaces as the ``another Hermes process held the state.db write lock`` error instead."""

    def __init__(self, message: str, holder: str = ""):
        super().__init__(message)
        self.holder = holder  # who held the mutex when this waiter gave up
        self.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.sqlite_errorname = "SQLITE_BUSY"


# A kanban worker's last transcript flush runs after its terminal board call, and the dispatcher reaps a
# worker still alive TERMINAL_WORKER_REAP_GRACE_SECONDS after that call (t_5d2adfad: 180 s patience vs
# a 120 s reap killed finished workers mid-flush). The worker's patience ends this much before the reap,
# leaving room for the final assistant turn between the board call and the flush.
_KANBAN_REAP_MARGIN_S = 30.0


def _transcript_write_patience_s(default_s: float) -> float:
    """*default_s*, or for a kanban worker the reaper's grace less _KANBAN_REAP_MARGIN_S when that is
    shorter, so a slow final write is given up instead of being killed mid-flush."""
    if not (os.environ.get("HERMES_KANBAN_TASK") or "").strip():
        return default_s
    try:
        from hermes_cli.kanban_db_dispatch import TERMINAL_WORKER_REAP_GRACE_SECONDS as grace_s
    except Exception:  # health: allow BLE001 -- no dispatcher in this install: nothing reaps this worker
        logger.debug("kanban reaper grace unavailable; transcript patience stays %.0fs", default_s, exc_info=True)
        return default_s
    return min(default_s, max(float(grace_s) - _KANBAN_REAP_MARGIN_S, float(grace_s) / 2))


_WRAPPER_NAMES = frozenset({"_write_sql", "_write_rowcount"})


def write_site(fn):
    """Where this write comes from, as code objects (no frame: locals are never retained): the
    caller of ``_execute_write`` (or of the generic ``_write_sql``/``_write_rowcount`` wrappers)
    and the write callback. Formatted only when a waiter has to name the holder."""
    caller = None
    try:
        frame = sys._getframe(2)  # 0: here, 1: _execute_write, 2: its caller
        if frame.f_code.co_name in _WRAPPER_NAMES and frame.f_back is not None:
            frame = frame.f_back
        caller = frame.f_code
    except ValueError:  # call stack shallower than expected: the callback alone names the write
        frame = None
    finally:
        frame = None
    return caller, getattr(fn, "__code__", None)


_READ_WRAPPER_NAMES = frozenset({"_read_ctx", "_read_ctx_gen", "_read_ctx_with_timeout", "__enter__", "_query_one", "_query_all", "_read_sql", "_read_one", "_read_all", "_read_retrying_ioerr"})


def read_site():
    """Where a writer-lock fallback read comes from, as a ``(caller, None)`` code-object tuple
    (same shape as ``write_site``; no frames retained)."""
    caller = None
    frame = None
    try:
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_name in _READ_WRAPPER_NAMES:
            frame = frame.f_back
        if frame is not None:
            caller = frame.f_code
    except ValueError:
        caller = None
    finally:
        frame = None
    return caller, None


def _describe_code(code) -> str:
    module = (getattr(code, "co_filename", "") or "?").rsplit("/", 1)[-1].removesuffix(".py")
    return f"{module}:{getattr(code, 'co_qualname', None) or getattr(code, 'co_name', '?')}"


def describe_site(site) -> str:
    """``module:qualname`` of the recorded caller (and callback): code locations, never arguments."""
    if not isinstance(site, tuple):
        return "?"
    caller, callback = site
    parts = [_describe_code(code) for code in (caller, callback) if code is not None]
    return " -> ".join(parts) or "?"


class WriterConnection(sqlite3.Connection):
    """A writer connection whose statements check the CPU limit of the open :class:`Lift`, if there is one. A signal
    the lift kept during a statement is raised after it, and at the latest before COMMIT."""

    lock_lift: Optional[Lift] = None

    def _step(self, run, *args):
        lift = self.lock_lift
        if lift is None:
            return run(*args)
        lift.raise_caught()
        try:
            return run(*args)
        finally:
            lift.check()
            lift.raise_caught()

    def execute(self, *args):
        return self._step(super().execute, *args)

    def executemany(self, *args):
        return self._step(super().executemany, *args)

    def commit(self):
        if self.lock_lift is not None:
            self.lock_lift.raise_caught()
        super().commit()


def restore_setting(conn, pragma):
    """Undo a connection setting a write changed. A signal the lift kept is raised after it, not instead of it: the
    connection serves every later write."""
    lift = getattr(conn, "lock_lift", None)
    if lift is None:
        conn.execute(pragma)
        return
    try:
        sqlite3.Connection.execute(conn, pragma)
    finally:
        lift.raise_caught()


@contextmanager
def _released_at_full_speed(lock, conn):
    """Release ``lock``, which the caller holds, at the end of the block. Until then a thread of a macOS process in the
    Utility tier runs at normal speed (``kanban_lock_priority``): a background delegation unit paused here keeps every
    other writer of the store waiting (t_45dbc53f)."""
    writer = conn if isinstance(conn, WriterConnection) else None
    lift = Lift(writer)
    try:
        try:
            lift.start()
            if writer is not None and lift.applied:
                writer.lock_lift = lift
            yield
        finally:
            try:
                if writer is not None and lift.applied:
                    writer.lock_lift = None
                with suppress(sqlite3.ProgrammingError):  # closed inside the block
                    lift.detach()  # before the release: the next writer sets its own handler
            finally:
                lock.release()
    finally:
        lift.end()


@contextmanager
def writer_mutex_until(lock, deadline, *, db=None, site=None, log_refusal=True):
    """Do not let an observation or lease renewal queue forever behind another writer.

    With ``db``, the holder (thread name, write callback, acquire time) is recorded on
    ``db._writer_owner`` while held, so a refused waiter can name it. Only code locations are
    recorded: no SQL, parameters or frame locals. Automatic garbage collection waits until the mutex is free.
    ``log_refusal=False``: the caller keeps what it could not write, so a refusal costs nothing and logs nothing."""
    if not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        holder = _describe_writer_owner(db) if db is not None else ""
        if db is not None and log_refusal:
            _log_writer_owner(db, site, holder)
        raise WriterMutexTimeout(
            "database is locked (in-process state.db writer mutex exceeded write patience)", holder
        )
    with _released_at_full_speed(lock, getattr(db, "_conn", None)):
        if db is not None:
            db._writer_owner = (threading.current_thread().name, site, time.monotonic())
        try:
            with automatic_collection_held():
                yield
        finally:
            if db is not None:
                db._writer_owner = None


def _describe_writer_owner(db) -> str:
    owner = getattr(db, "_writer_owner", None)
    if owner is None:
        return "an untracked holder (a read served on the writer connection, a checkpoint or maintenance)"
    name, site, since = owner
    return f"thread {name!r} in {describe_site(site)} (held for {time.monotonic() - since:.1f}s)"


def _log_writer_owner(db, waiter_site, holder: str) -> None:
    """One rate-limited WARNING naming who holds the writer mutex a waiter just gave up on."""
    key = str(getattr(db, "db_path", "?"))
    now = time.monotonic()
    with _owner_log_lock:
        if now - _owner_logged_at.get(key, -_OWNER_LOG_INTERVAL_S) < _OWNER_LOG_INTERVAL_S:
            return
        _owner_logged_at[key] = now
    logger.warning(
        "%s: in-process writer mutex unavailable within write patience for %s on thread %r (%s); held by %s. "
        "Not a foreign SQLite writer; the refused write is retried or deferred by its caller. "
        "Logged at most once per %.0fs per database.",
        getattr(getattr(db, "db_path", None), "name", key), describe_site(waiter_site),
        threading.current_thread().name, describe_this_process(), holder, _OWNER_LOG_INTERVAL_S,
    )


def maintain_after_commit(db):
    """Count committed writes and run due maintenance after releasing the writer mutex."""
    db._write_count += 1
    if db._write_count % db._CHECKPOINT_EVERY_N_WRITES == 0:
        db._try_wal_checkpoint()
    if db._write_count % db._FTS_MERGE_EVERY_N_WRITES == 0:
        db._try_incremental_merge_fts()
