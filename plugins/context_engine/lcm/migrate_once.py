"""The schema work of opening a store, once per process for a schema it left alone (fork, t_23b7c3c2, t_65ab534b).

Every engine opens three stores on one file, and each opening worked through the migrations, its own columns and the
search index again: ~230 calls that give up the interpreter lock, which in a gateway with other turns running cost
seconds per new session.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from .db_bootstrap import (
    _should_run_integrity_check,
    _should_run_parity_check,
    read_existing_schema_version,
    refuse_schema_version_too_new,
    run_versioned_migrations,
)
from .fts_index import ExternalContentFtsSpec, _database_path_for_connection, quote_sql_identifier
from .fts_rebuild import rebuild_left_something

# Database file -> the schema it had when a full pass found nothing to change.
_MIGRATED: dict[str, tuple] = {}
# (store, database file) -> the schema it had when that store's whole opening found nothing to change.
_OPENED: dict[tuple[str, str], tuple] = {}


def _schema_state(conn: sqlite3.Connection) -> tuple[str, tuple] | None:
    """(file, its schema as SQLite counts it). ``PRAGMA schema_version`` moves on every CREATE, ALTER and DROP by
    any connection or process. None inside a transaction (its DDL may roll back) and for an unnamed database."""
    path = _database_path_for_connection(conn)
    if not path or conn.in_transaction:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    counter = conn.execute("PRAGMA schema_version").fetchone()[0]
    return path, (st.st_dev, st.st_ino, counter, read_existing_schema_version(conn))


def migrate_once(conn: sqlite3.Connection) -> None:
    refuse_schema_version_too_new(conn)
    before = _schema_state(conn)
    if before is not None and _MIGRATED.get(before[0]) == before[1]:
        return
    run_versioned_migrations(conn)
    if before is not None and _schema_state(conn) == before:
        _MIGRATED[before[0]] = before[1]


class Opening:
    """One opening of one store. ``known`` when this process opened the store before, had nothing to change, and the
    schema is still that one; then only what depends on the rows or the clock is left to look at. Raises for a
    database of a newer build."""

    def __init__(self, conn: sqlite3.Connection, db_path: Path, store: str) -> None:
        self._conn, self._db_path, self._key = conn, db_path, (store, str(db_path))
        self._before = self._state()
        self.known = self._before is not None and _OPENED.get(self._key) == self._before
        if not self.known:
            refuse_schema_version_too_new(conn)

    def _state(self) -> tuple | None:
        """The file and its schema as ``_schema_state`` tells them, in fewer calls. None for a database without one."""
        if self._conn.in_transaction:
            return None
        try:
            st = os.stat(self._db_path)
            counter = self._conn.execute("PRAGMA schema_version").fetchone()[0]
            version = self._conn.execute("SELECT value FROM metadata WHERE key = 'schema_version'").fetchone()
        except (OSError, sqlite3.Error):
            return None
        return st.st_dev, st.st_ino, counter, version and version[0]

    def finish(self, spec: ExternalContentFtsSpec | None = None, repair: Mapping[str, Any] | None = None) -> None:
        """The whole opening is done. *repair*: what ``ensure_external_content_fts`` did to the index *spec*; one that
        needed anything, or that a rebuild left something of, is looked at in full next time too."""
        if repair and (repair["rebuilt"] or repair["degraded"] or repair["triggers_recreated"]):
            return
        if spec and rebuild_left_something(self._conn, spec):
            return
        if self._before is not None and self._state() == self._before:
            _OPENED[self._key] = self._before


def index_wants_a_look(conn: sqlite3.Connection, spec: ExternalContentFtsSpec) -> bool:
    """Whether the index of a ``known`` store cannot be loaded, or one of its timed checks is due."""
    try:
        columns = conn.execute(f"PRAGMA table_info({quote_sql_identifier(spec.table_name)})").fetchall()
        return not columns or _should_run_parity_check(conn, spec) or _should_run_integrity_check(conn, spec)
    except sqlite3.Error:
        return True
