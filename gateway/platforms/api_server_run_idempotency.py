"""Durable idempotency reservations for API server runs."""

import hmac
import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict

from gateway.hosted_room_peer import MAX_STATUS_GRANT_TTL_SECONDS
from gateway.platforms.api_server_deleted_sessions import (
    deleted_sessions, mark_scrub_due, prepare_scrub, scrub, scrub_if_due)
from persistence import AuthorityRefusal
from sqlite_support import add_column_if_missing, apply_wal_with_fallback, secure_db_files


# Keep the extracted store's log records on the API server logger.
logger = logging.getLogger("gateway.platforms.api_server")

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
# A key closed by ``find_or_close``: no request body hashes to it, so it never replays as a run.
_CLOSED_FINGERPRINT = "closed"
_DB_NAME = "runs_idempotency.db"

_SELECT_BY_KEY = (
    "SELECT fingerprint, run_id, status_json, owner_pid, owner_started, updated_at "
    "FROM run_idempotency WHERE scope=? AND idempotency_key=?")
_EXTEND_RETENTION_BY_KEY = (
    "UPDATE run_idempotency SET retention_until=MAX(retention_until, ?) "
    "WHERE scope=? AND idempotency_key=? AND fingerprint=?")
_EXTEND_RETENTION_BY_RUN = (
    "UPDATE run_idempotency SET retention_until=MAX(retention_until, ?) "
    "WHERE scope=? AND run_id=?")
# Columns added after the first schema shipped; applied when missing.
_MIGRATIONS = {
    "owner_pid": "INTEGER NOT NULL DEFAULT 0",
    "owner_started": "INTEGER NOT NULL DEFAULT 0",
    "retention_until": "REAL NOT NULL DEFAULT 0",
    "acknowledged_at": "REAL",
    # The sessions the run's text came from (JSON list) and the home whose state.db names the deleted ones.
    "sessions": "TEXT NOT NULL DEFAULT '[]'",
    "home": "TEXT NOT NULL DEFAULT ''"}


def _encode_status(status: dict[str, Any]) -> str:
    return json.dumps(status, sort_keys=True, separators=(",", ":"))


# What is left of a run whose session the user deleted: its key stays spent, for the usual retention.
_DELETED_STATUS = _encode_status({"status": "cancelled", "session_deleted": True})


def forget_deleted_runs(home: Path) -> None:
    """Take the text of the runs of *home*'s deleted sessions out of every run store of its install: a gateway keeps
    the runs of all the profiles it serves in the store of its own home. Opening a store does it; its ``-wal`` is then
    emptied, also when nothing was dropped: a run that aged out before its chat was deleted left its text there."""
    from hermes_constants import fleet_home_for
    root = fleet_home_for(home)
    for path in (root / _DB_NAME, *sorted(root.glob(f"profiles/*/{_DB_NAME}"))):
        if path.exists():
            store = RunIdempotencyStore(str(path), busy_s=1.0)
            store.scrub()
            store.close()
            if not store.durable:
                raise OSError("a run store could not be opened")


def _record(run_id, status_json, owner_pid, owner_started, updated_at) -> dict[str, Any]:
    return {
        "run_id": run_id, "status": json.loads(status_json), "owner_pid": int(owner_pid or 0),
        "owner_started": int(owner_started or 0), "updated_at": float(updated_at or 0)}


def _sessions(stored: str, status_json: str, more=()) -> list[str]:
    """Every session a run named so far; a row of an earlier release has only its status to tell."""
    return sorted({*json.loads(stored), *more, json.loads(status_json).get("session_id")} - {None, ""})


def _outcome(row, fingerprint):
    """Classify a stored ``(scope, key)`` row against the caller's fingerprint."""
    return ("reused" if hmac.compare_digest(row[0], fingerprint) else "conflict"), _record(*row[1:])


class RunIdempotencyStore:
    """Durable, tenant-scoped reservations for ``POST /v1/runs``: a unique ``(scope, key)`` row
    inserted inside ``BEGIN IMMEDIATE`` so separate workers cannot both admit one request. Only
    fingerprints and public run status are stored — never request bodies or credentials.

    The status of a finished run holds its answer. Once the user deleted a session it came from, ``session_deleted``
    says so and only ``_DELETED_STATUS`` is left of it."""

    RETENTION_SECONDS = 24 * 60 * 60
    ACKNOWLEDGED_RETENTION_SECONDS = 24 * 60 * 60

    @property
    def durable(self) -> bool:
        """Whether reservations survive this process."""
        return self._db_path is not None
    def __init__(self, db_path: str | None = None, *, busy_s: float = 30):
        if db_path is None:
            try:
                from hermes_cli.config import get_hermes_home
                db_path = str(get_hermes_home() / _DB_NAME)
            except Exception:
                db_path = ":memory:"
        self._db_path = None if db_path == ":memory:" else db_path
        try:
            self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=busy_s)
        except Exception as exc:
            logger.warning(
                "Run idempotency storage is unavailable; falling back to "
                "process memory, so replay will not survive a restart: %s", exc)
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._db_path = None
        apply_wal_with_fallback(self._conn, db_label=_DB_NAME)
        prepare_scrub(self._conn)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS run_idempotency (
                scope TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                run_id TEXT NOT NULL,
                status_json TEXT NOT NULL,
                owner_pid INTEGER NOT NULL DEFAULT 0,
                owner_started INTEGER NOT NULL DEFAULT 0,
                retention_until REAL NOT NULL DEFAULT 0,
                acknowledged_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, idempotency_key)
            )"""
        )
        columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(run_idempotency)")}
        for column, ddl in _MIGRATIONS.items():
            if column not in columns:
                add_column_if_missing(self._conn, "run_idempotency", column, f"{column} {ddl}")
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS run_idempotency_run_id ON run_idempotency(run_id)")
        self._conn.commit()
        self._lock = threading.Lock()
        self._tighten_permissions()
        self._drop_deleted()

    def _tighten_permissions(self) -> None:
        if not self._db_path:
            return
        secure_db_files(Path(self._db_path), best_effort_log=logger)

    @contextmanager
    def _immediate_txn(self):
        """Hold the lock inside ``BEGIN IMMEDIATE``; the body commits, errors roll back."""
        with self._lock:
            scrub_if_due(self._conn, _DB_NAME)
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._conn.rollback()
                raise

    def reserve(self, scope: str, key: str, fingerprint: str, run_id: str, status: dict[str, Any], *,
                owner_pid: int = 0, owner_started: int = 0, retention_until: float = 0, home: Path | None = None):
        """Atomically reserve a key; return ``(outcome, stored_record)``. *home*: the profile home the run belongs to."""
        now = time.time()
        retention_until = max(0.0, float(retention_until or 0))
        encoded = _encode_status(status)
        with self._immediate_txn():
            self._prune_stale_terminal_locked(now)
            row = self._conn.execute(_SELECT_BY_KEY, (scope, key)).fetchone()
            if row is not None:
                if retention_until:
                    self._conn.execute(_EXTEND_RETENTION_BY_KEY, (retention_until, scope, key, fingerprint))
                self._conn.commit()
                return _outcome(row, fingerprint)
            self._conn.execute(
                "INSERT INTO run_idempotency("
                "scope,idempotency_key,fingerprint,run_id,status_json,"
                "owner_pid,owner_started,retention_until,created_at,updated_at,sessions,home"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope, key, fingerprint, run_id, encoded, int(owner_pid or 0), int(owner_started or 0),
                 retention_until, now, now, json.dumps(_sessions("[]", encoded)), str(home or "")))
            self._conn.commit()
            return "created", _record(run_id, encoded, owner_pid, owner_started, now) | {"status": status}

    def lookup(self, scope: str, key: str, fingerprint: str, *, retention_until: float = 0):
        """Return ``missing``, ``reused`` or ``conflict`` without reserving."""
        now = time.time()
        retention_until = max(0.0, float(retention_until or 0))
        with self._immediate_txn():
            if retention_until:
                self._conn.execute(_EXTEND_RETENTION_BY_KEY, (retention_until, scope, key, fingerprint))
            self._prune_stale_terminal_locked(now)
            row = self._conn.execute(_SELECT_BY_KEY, (scope, key)).fetchone()
            self._conn.commit()
        return ("missing", None) if row is None else _outcome(row, fingerprint)

    def find_or_close(self, scope: str, key: str):
        """``("found", record)`` for the run *key* admitted, else ``("closed", None)`` after
        closing it in the same write transaction as ``reserve``: a closed key never admits, since
        a later POST under it answers a fingerprint conflict. A key whose run ended and aged out
        (only terminal rows are pruned) is closed too, which still means nothing runs under it."""
        now = time.time()
        # Another grant alive at this close may outlast the one carrying the request.
        retention_until = now + MAX_STATUS_GRANT_TTL_SECONDS
        with self._immediate_txn():
            self._prune_stale_terminal_locked(now)
            row = self._conn.execute(_SELECT_BY_KEY, (scope, key)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO run_idempotency(scope,idempotency_key,fingerprint,run_id,status_json,"
                    "retention_until,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (scope, key, _CLOSED_FINGERPRINT, f"closed_{uuid.uuid4().hex}",
                     _encode_status({"status": "cancelled"}), retention_until, now, now))
            elif row[0] == _CLOSED_FINGERPRINT:
                self._conn.execute(_EXTEND_RETENTION_BY_KEY,
                                   (retention_until, scope, key, _CLOSED_FINGERPRINT))
            self._conn.commit()
        if row is None or row[0] == _CLOSED_FINGERPRINT:
            return "closed", None
        return "found", _record(*row[1:])

    def _prune_stale_terminal_locked(self, now: float) -> None:
        """Prune aged replay records only once their stored run is terminal (caller holds the
        lock + transaction): a long or disconnected room turn may outlive the retention window."""
        stale = self._conn.execute(
            """SELECT scope, idempotency_key, status_json
                 FROM run_idempotency
                WHERE acknowledged_at <= ?
                   OR (retention_until > 0 AND retention_until <= ?)
                   OR (retention_until <= 0 AND updated_at < ?)""",
            (now - self.ACKNOWLEDGED_RETENTION_SECONDS, now, now - self.RETENTION_SECONDS),
        ).fetchall()
        for stale_scope, stale_key, stale_status in stale:
            try:
                terminal = json.loads(stale_status).get("status") in TERMINAL_STATUSES
            except Exception:
                terminal = False
            if terminal:
                self._conn.execute(
                    "DELETE FROM run_idempotency WHERE scope=? AND idempotency_key=?", (stale_scope, stale_key))

    def status_for_run(self, scope: str, run_id: str, *, retention_until: float = 0) -> dict[str, Any] | None:
        """Load one durable run status inside its authenticated scope."""
        retention_until = max(0.0, float(retention_until or 0))
        with self._lock:
            if retention_until:
                self._conn.execute(_EXTEND_RETENTION_BY_RUN, (retention_until, scope, run_id))
                self._conn.commit()
            row = self._conn.execute(
                "SELECT status_json, owner_pid, owner_started, updated_at "
                "FROM run_idempotency WHERE scope=? AND run_id=?",
                (scope, run_id)).fetchone()
        if row is None:
            return None
        return {k: v for k, v in _record(None, *row).items() if k != "run_id"}

    def extend_retention(self, scope: str, run_id: str, until: float) -> bool:
        """Persist the latest verified recovery horizon for an active grant."""
        checked_until = max(0.0, float(until or 0))
        if not checked_until:
            return False
        with self._lock:
            changed = self._conn.execute(_EXTEND_RETENTION_BY_RUN, (checked_until, scope, run_id)).rowcount
            self._conn.commit()
        return changed == 1

    def owns_run(self, scope: str, run_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM run_idempotency WHERE scope=? AND run_id=?", (scope, run_id)).fetchone()
        return row is not None

    def update_status(self, run_id: str, status: dict[str, Any], *, sessions=()) -> None:
        """Store the run's status. *sessions*: the ones it came from, beside its own ``session_id``. A finished run is
        written first and ``state.db`` asked then, so of a delete at the same time one of the two drops the text."""
        encoded = _encode_status(status)
        with self._immediate_txn():
            row = self._conn.execute("SELECT sessions FROM run_idempotency WHERE run_id=? AND status_json<>?",
                                     (run_id, _DELETED_STATUS)).fetchone()
            if row is not None:
                self._conn.execute(
                    "UPDATE run_idempotency SET status_json=?, updated_at=?, sessions=? WHERE run_id=?",
                    (encoded, time.time(), json.dumps(_sessions(row[0], encoded, sessions)), run_id))
            self._conn.commit()
        if row is not None and status.get("status") in TERMINAL_STATUSES:
            self._drop_deleted(run_id)

    def session_deleted(self, run_id: str) -> bool:
        """Whether the user deleted a session this run came from; its text is dropped then. Refuses
        ``storage_unavailable`` when that cannot be told."""
        with self._lock:
            row = self._conn.execute("SELECT status_json FROM run_idempotency WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return False
        return row[0] == _DELETED_STATUS or self._drop_deleted(run_id, strict=True)

    def _drop_deleted(self, run_id: str | None = None, *, strict: bool = False) -> bool:
        """Drop the text of the runs, or of the one, whose session the user deleted -> whether there was one. Without
        *strict* a home whose ``state.db`` cannot be read is left: ``session_deleted`` asks again before it serves."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id, home, sessions, status_json FROM run_idempotency WHERE status_json<>? "
                "AND run_id=COALESCE(?, run_id)", (_DELETED_STATUS, run_id)).fetchall()
        own_home = str(Path(self._db_path).parent) if self._db_path else ""
        by_home: dict[str, dict[str, list[str]]] = {}
        for found, home, named, encoded in rows:
            by_home.setdefault(home or own_home, {})[found] = _sessions(named, encoded)
        dropped = []
        for home, runs in by_home.items():
            try:
                gone = deleted_sessions(Path(home) if home else None, {sid for named in runs.values() for sid in named})
            except AuthorityRefusal:
                if strict:
                    raise
                continue
            dropped += [found for found, named in runs.items() if gone.intersection(named)]
        if dropped:
            with self._immediate_txn():
                self._conn.executemany(
                    "UPDATE run_idempotency SET status_json=?, sessions='[]', updated_at=? WHERE run_id=?",
                    [(_DELETED_STATUS, time.time(), found) for found in dropped])
                mark_scrub_due(self._conn)
                self._conn.commit()
            self.scrub()
        return bool(dropped)

    def scrub(self) -> None:
        """Take text a user's delete removed out of the ``-wal`` too."""
        with self._lock:
            if self._db_path is not None:
                scrub(self._conn, _DB_NAME)

    def scrub_if_due(self) -> None:
        """The minute timer's turn at the ``-wal`` a delete could not empty."""
        with self._lock:
            scrub_if_due(self._conn, _DB_NAME)

    def forget(self, scope: str, key: str) -> None:
        """Release a reservation whose run was refused before it existed."""
        with self._lock:
            self._conn.execute("DELETE FROM run_idempotency WHERE scope=? AND idempotency_key=?", (scope, key))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
