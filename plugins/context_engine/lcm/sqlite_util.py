"""SQLite lock-contention helpers shared by the LCM engine.

Isolated from ``engine.py`` (WS5 seam): lock-contention detection, bounded
``busy_timeout`` changes, and transaction-preserving savepoints are pure SQLite
concerns with no engine state. Callers keep their own policy constants (for
example the session-end timeout budget).
"""

from __future__ import annotations

import contextvars
import functools
import logging
import re
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Iterator, List

logger = logging.getLogger(__name__)


def as_this_turn(job: Callable[..., Any]) -> Callable[..., Any]:
    """*job* for a worker thread that opens a store. A new thread has no profile bound and would read the launch
    profile's ``lcm.*`` settings; this binds what the caller has bound."""
    return functools.partial(contextvars.copy_context().run, job)


def _is_sqlite_locked_error(exc: BaseException) -> bool:
    """Return True when an exception chain represents SQLite lock contention."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current).lower()
        if isinstance(current, sqlite3.Error) and "locked" in message:
            return True
        current = current.__cause__ or current.__context__
    return False


_NOTHING_ABOUT_THE_DATA = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_PROTOCOL,
                                     sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_FULL})


def says_nothing_about_the_data(exc: BaseException) -> bool:
    """A lock, an interrupt, a full disk or a closed connection stopped the statement: no evidence of damage."""
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in _NOTHING_ABOUT_THE_DATA
    return isinstance(exc, StoreClosed) or _is_sqlite_locked_error(exc)


def _sqlite_busy_timeout_ms(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA busy_timeout").fetchone()
    return int(row[0]) if row and row[0] is not None else 0


@contextmanager
def _sqlite_savepoint(conn: sqlite3.Connection) -> Iterator[None]:
    """Isolate helper writes without taking ownership of a caller transaction."""
    # UUID hex contains only identifier-safe characters and keeps every nested
    # helper's SAVEPOINT name unique with a fixed upper bound on name length.
    name = f"lcm_{uuid.uuid4().hex}"
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        finally:
            conn.execute(f"RELEASE SAVEPOINT {name}")
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {name}")


@contextmanager
def _temporary_sqlite_busy_timeout(
    connections: List[sqlite3.Connection | None],
    timeout_ms: int,
) -> Iterator[None]:
    """Temporarily bound SQLite lock waits for gateway-critical paths."""
    bounded_timeout = max(0, int(timeout_ms))
    originals: list[tuple[sqlite3.Connection, int]] = []
    for conn in connections:
        if conn is None:
            continue
        original = _sqlite_busy_timeout_ms(conn)
        conn.execute(f"PRAGMA busy_timeout={bounded_timeout}")
        originals.append((conn, original))
    try:
        yield
    finally:
        for conn, original in reversed(originals):
            conn.execute(f"PRAGMA busy_timeout={original}")


def connect_read(database: str, **kwargs) -> sqlite3.Connection:
    """Open an LCM READ connection: ``sqlite3.connect`` plus ``PRAGMA temp_store = MEMORY``.

    Every read connection in this plugin goes through here (contract test:
    tests/context_engine/test_lcm_read_connections_temp_store.py). With the default temp_store a
    search's ORDER BY / GROUP BY B-trees spill to etilqs_* files once they outgrow the page
    cache: on a copy of the Studio's 14 GB lcm.db one lcm_grep FTS read wrote up to 7.4 GB of
    temp files (660 MB inside the 3 s hybrid deadline; t_188b19e8). With MEMORY the same 24
    queries wrote nothing and peak RSS rose from 310 MB to 458 MB.
    """
    conn = sqlite3.connect(database, **kwargs)
    try:
        conn.execute("PRAGMA temp_store = MEMORY")
    except BaseException:
        conn.close()
        raise
    return conn


class StoreClosed(sqlite3.Error):
    """The connection was closed; the call never touched SQLite.

    Subclasses ``sqlite3.Error`` so existing fail-open ``except sqlite3.Error`` callers keep working.
    """


_LEDGERED_CALLS = frozenset({"execute", "executemany", "executescript", "commit", "rollback"})
_MAYBE_AN_OLD_SCHEMA = re.compile(r"no such (?:table|column)|has no column named")
_COMMIT = re.compile(r"\s*(?:COMMIT|END)\b", re.I)
_WRITE = re.compile(
    r"\s*(?:(?P<begin>BEGIN\s+(?:IMMEDIATE|EXCLUSIVE))\b"
    r"|CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(?P<temp>\w+)"
    r"|(?:INSERT|REPLACE|UPDATE|DELETE|CREATE|DROP|ALTER)\s+(?:OR\s+\w+\s+)?(?:UNIQUE\s+|VIRTUAL\s+)?"
    r"(?:(?:INTO|FROM|TABLE|INDEX|TRIGGER)\s+)?(?:IF\s+(?:NOT\s+)?EXISTS\s+)?[\"`\[]?(?P<table>(?!TEMP\b)\w+))", re.I)
_LEDGER_PLUMBING = frozenset({"_write_transaction", "_begin_write", "__enter__", "wrapper", "wrapped", "execute"})


class _HoldLedger:
    """Records one connection's holds of the ``lcm.db`` write lock of 2 s or more, in the format and with the code
    state.db uses (``persistence_assembly.write_lock_ledger``), under ``<lcm.db>.lockholders/history.jsonl``.
    It only observes: it never runs SQL of its own, and never opens, commits or rolls back a transaction.
    Every method runs under the connection's guard lock. Off: ``lcm.lock_hold_ledger: false``."""

    __slots__ = ("_api", "_path", "_temp_tables", "_token")

    def __init__(self, api, path: str) -> None:
        self._api, self._path, self._token = api, path, None
        self._temp_tables: set[str] = set()  # a write to one never takes the lock on lcm.db

    def run(self, raw: sqlite3.Connection, name: str, args: tuple, kwargs: dict):
        """Call ``raw.<name>`` and note where the write lock was taken and let go."""
        sql = args[0] if name != "commit" and args and isinstance(args[0], str) else ""
        if self._token is not None:
            if name == "commit" or _COMMIT.match(sql):
                self._api.hold_committing(self._token)
            try:
                return getattr(raw, name)(*args, **kwargs)
            finally:
                self.settle(raw)
        write = _WRITE.match(sql)
        if write is not None and write["temp"]:
            self._temp_tables.add(write["temp"].lower())
        if write is None or write["temp"] or (write["table"] or "").lower() in self._temp_tables:
            return getattr(raw, name)(*args, **kwargs)
        self._api.ensure_watchdog()
        began = self._api.hold_clock()
        try:
            result = getattr(raw, name)(*args, **kwargs)
        except sqlite3.IntegrityError:  # it had the lock, and keeps it while the caller's transaction is open
            self._wait_plus_hold(raw, began)
            raise
        if write["begin"]:
            self._token = self._api.hold_started(self._path, _write_op(), defer=True,
                                                 waited_s=round(time.monotonic() - began[0], 1))
        else:
            self._wait_plus_hold(raw, began)
        return result

    def _wait_plus_hold(self, raw: sqlite3.Connection, began: tuple) -> None:
        """The lock was taken somewhere inside one statement (Python's implicit transaction, a SAVEPOINT, autocommit),
        so the wait for it cannot be told from the hold. ``held_s`` runs from before that statement and is an upper
        bound; without ``first_stmt_s``, the statement's own time, it is a lower bound."""
        self._token = self._api.hold_started(self._path, _write_op(), defer=True, began=began, includes_wait=True,
                                             first_stmt_s=round(time.monotonic() - began[0], 1))
        self.settle(raw)

    def run_exit(self, raw: sqlite3.Connection, exc: tuple):
        """``with conn:`` ends: a commit, or a rollback when the block raised."""
        if self._token is not None and exc[0] is None:
            self._api.hold_committing(self._token)
        try:
            return raw.__exit__(*exc)
        finally:
            self.settle(raw)

    def settle(self, raw: sqlite3.Connection) -> None:
        if self._token is not None and not raw.in_transaction:
            self.ended()

    def ended(self) -> None:
        token, self._token = self._token, None
        self._api.hold_ended(token)


def _write_op() -> str:
    """``<module>.<function>`` of the LCM code that took the lock; never raises."""
    try:
        frame = sys._getframe(2)
        for _ in range(14):
            if frame is None:
                break
            code = frame.f_code
            stem = code.co_filename.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".py")
            if stem not in ("sqlite_util", "contextlib") and code.co_name not in _LEDGER_PLUMBING:
                return f"{stem}.{code.co_name}"
            frame = frame.f_back
    except Exception:  # health: allow BLE001 -- an audit hook may deny frame access; attribution must not stop a write
        logger.debug("LCM lock-hold ledger could not name a write", exc_info=True)
    return "write"


def _hold_ledger(raw: sqlite3.Connection) -> _HoldLedger | None:
    """The ledger for *raw*, or None: switched off, not a file, or LCM running outside Hermes."""
    try:
        from .config import lock_hold_ledger_enabled

        path = raw.execute("PRAGMA database_list").fetchone()[2]
        if not path or not lock_hold_ledger_enabled():
            return None
        from persistence_assembly import write_lock_ledger

        return _HoldLedger(write_lock_ledger(), path)
    except Exception:  # health: allow BLE001 -- diagnostics only: never the reason a store does not open
        logger.debug("LCM lock-hold ledger unavailable", exc_info=True)
        return None


def _side_checkpointer(raw: sqlite3.Connection):
    """state.db's side checkpointer for *raw*'s file, or None: switched off, not a file, or LCM running outside Hermes."""
    from .config import side_checkpoint_enabled

    if not side_checkpoint_enabled():
        return None
    try:
        from persistence_assembly import side_checkpointer

        path = raw.execute("PRAGMA database_list").fetchone()[2]
        return side_checkpointer(path) if path else None
    except Exception:  # health: allow BLE001 -- SQLite's own checkpoints stay on then: never the reason a store does not open
        logger.warning("LCM side checkpoints unavailable; checkpoints stay inside commits", exc_info=True)
        return None


@contextmanager
def _no_half_open_transaction(raw: sqlite3.Connection) -> Iterator[None]:
    """Undo the BEGIN that Python issued for a write statement that then failed; runs under the guard lock.

    Python opens a deferred transaction before the first INSERT/UPDATE/DELETE. When SQLite refuses that
    statement (``database is locked``) the transaction stays open. The next read on the connection pins its
    snapshot, and once anybody else has written, every later write here fails with SQLITE_BUSY_SNAPSHOT, at
    once and with the lock free, until something rolls back (t_1792b8ac: a session whose summaries failed for
    hours). Only a transaction that this one call opened and that changed no row is undone, so a caller's own
    transaction, rows kept by ``INSERT OR FAIL`` and a failed constraint stay the caller's business.
    """
    was_open, changes = raw.in_transaction, raw.total_changes
    try:
        yield
    except sqlite3.IntegrityError:
        raise
    except BaseException:
        if not was_open and raw.in_transaction and raw.total_changes == changes:
            raw.rollback()
        raise


class GuardedConnection:
    """A ``check_same_thread=False`` connection whose every use and whose ``close()`` share one lock.

    Closing a sqlite3 connection while another thread is inside ``execute``/``fetch`` on it is a
    use-after-free in ``_sqlite3`` (gateway SIGSEGV 2026-11-02, t_055f9d8d; 2026-11-10 in the
    lifecycle store, t_35b4c55d). Every long-lived LCM connection is wrapped at ``sqlite3.connect``
    so the rule holds for store methods and for raw ``store.connection`` users alike: a call waits
    for an in-flight one, and once ``close()`` ran every call raises :class:`StoreClosed`.
    The lock is a leaf: nothing acquires another lock while holding it.
    """

    __slots__ = ("_raw", "_guard_lock", "_closed", "_ledger", "_side", "_changes_seen")

    def __init__(self, raw: sqlite3.Connection) -> None:
        object.__setattr__(self, "_ledger", _hold_ledger(raw))
        object.__setattr__(self, "_raw", raw)
        object.__setattr__(self, "_guard_lock", threading.RLock())
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_side", None)
        object.__setattr__(self, "_changes_seen", 0)

    def move_checkpoints_aside(self) -> None:
        """With ``lcm.side_checkpoint`` on, checkpoint on a side thread after this connection's commits, not inside
        them. Call it after ``PRAGMA wal_autocheckpoint``, which it overrides."""
        with self._guard_lock:
            raw = self._live()
            if self._side is None:
                object.__setattr__(self, "_side", _side_checkpointer(raw))
            if self._side is not None:
                raw.execute("PRAGMA wal_autocheckpoint=0")

    def _side_to_tell(self, raw: sqlite3.Connection):
        """The side checkpointer when rows have been committed since the last call; runs under the guard lock. The
        caller tells it after letting go of that lock, because starting a thread can take long under load."""
        if self._side is None or raw.in_transaction or raw.total_changes == self._changes_seen:
            return None
        object.__setattr__(self, "_changes_seen", raw.total_changes)
        return self._side

    def _live(self) -> sqlite3.Connection:
        if self._closed:
            raise StoreClosed("LCM sqlite connection is closed")
        return self._raw

    def _run(self, raw: sqlite3.Connection, name: str, args: tuple, kwargs: dict):
        if name not in _LEDGERED_CALLS:
            return getattr(raw, name)(*args, **kwargs)
        with _no_half_open_transaction(raw):
            if self._ledger is not None:
                return self._ledger.run(raw, name, args, kwargs)
            return getattr(raw, name)(*args, **kwargs)

    def _call(self, name: str, *args, **kwargs):
        with self._guard_lock:
            raw = self._live()
            try:
                result = self._run(raw, name, args, kwargs)
            except sqlite3.OperationalError as exc:
                if name != "execute" or not _MAYBE_AN_OLD_SCHEMA.search(str(exc)):
                    raise
                # Another connection may have changed the schema, as an index rebuild does. SQLite notices that
                # when a statement starts to run, but this one failed before, on a trigger or table that is gone.
                # Any read that runs loads the schema anew; the failed statement has changed nothing.
                raw.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                result = self._run(raw, name, args, kwargs)
            side = self._side_to_tell(raw)
        if side is not None:
            side.wrote()
        return GuardedCursor(result, self) if isinstance(result, sqlite3.Cursor) else result

    def __getattr__(self, name: str):
        if name in GuardedConnection.__slots__:  # half-built instance: never recurse
            raise AttributeError(name)
        with self._guard_lock:
            value = getattr(self._live(), name)
        if callable(value):
            return functools.partial(self._call, name)
        return value

    def __setattr__(self, name: str, value) -> None:
        with self._guard_lock:
            setattr(self._live(), name, value)

    def __enter__(self):
        with self._guard_lock:
            self._live().__enter__()
        return self

    def __exit__(self, *exc):
        with self._guard_lock:
            raw = self._live()
            result = raw.__exit__(*exc) if self._ledger is None else self._ledger.run_exit(raw, exc)
            side = self._side_to_tell(raw)
        if side is not None:
            side.wrote()
        return result

    def backup(self, target, *args, **kwargs):
        if isinstance(target, GuardedConnection):
            with target._guard_lock:
                return self._call("backup", target._live(), *args, **kwargs)
        return self._call("backup", target, *args, **kwargs)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._guard_lock:
            if self._closed:
                return
            object.__setattr__(self, "_closed", True)
            try:
                self._raw.close()
            finally:
                if self._ledger is not None:
                    self._ledger.ended()  # closing rolls an open transaction back
                if self._side is not None:
                    self._side.release()


class GuardedCursor:
    """A cursor from a :class:`GuardedConnection`; fetching runs under the connection's lock."""

    __slots__ = ("_raw", "_conn")

    def __init__(self, raw: sqlite3.Cursor, conn: GuardedConnection) -> None:
        self._raw = raw
        self._conn = conn

    def _call(self, name: str, *args, **kwargs):
        with self._conn._guard_lock:
            self._conn._live()
            result = getattr(self._raw, name)(*args, **kwargs)
            return self if result is self._raw else result

    def __getattr__(self, name: str):
        with self._conn._guard_lock:
            self._conn._live()
            value = getattr(self._raw, name)
        if callable(value):
            return functools.partial(self._call, name)
        return value

    def __iter__(self):
        return self

    def __next__(self):
        with self._conn._guard_lock:
            self._conn._live()
            return next(self._raw)


def guard_connection(raw: sqlite3.Connection, *, checkpoints_aside: bool = False) -> GuardedConnection:
    """Wrap a long-lived shared connection; see :class:`GuardedConnection`. *checkpoints_aside*: for a connection that
    ``configure_connection`` saw before it was wrapped."""
    guarded = GuardedConnection(raw)
    if checkpoints_aside:
        guarded.move_checkpoints_aside()
    return guarded
