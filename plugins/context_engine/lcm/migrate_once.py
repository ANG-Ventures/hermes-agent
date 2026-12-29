"""``run_versioned_migrations`` once per process for a schema it left alone (fork, t_23b7c3c2).

Every engine opens three stores on one file, and each opening ran the whole pass: ~50 calls that give up the
interpreter lock, which in a gateway with other turns running cost seconds per new session.
"""

from __future__ import annotations

import os
import sqlite3

from .db_bootstrap import read_existing_schema_version, refuse_schema_version_too_new, run_versioned_migrations
from .fts_index import _database_path_for_connection

# Database file -> the schema it had when a full pass found nothing to change.
_MIGRATED: dict[str, tuple] = {}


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
