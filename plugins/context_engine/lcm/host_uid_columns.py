"""The host's message ids on the engine's own rows: schema and write values (fork-only; t_f9f14fcc).

Design: docs/ontology/a1-providers-messages-cron.md, section 5. The columns are written, not read yet.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, Mapping

from .db_bootstrap import add_column_if_missing

logger = logging.getLogger(__name__)


def host_uid_values(msg: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """``(host_uid, host_absorbed_uids)`` for one row: the host's durable ``message_uid``, and the JSON list of the
    uids it merged into the row (``_absorbed_message_uids``). NULL when absent; never coerced or minted here."""
    uid = msg.get("message_uid")
    absorbed = msg.get("_absorbed_message_uids")
    uids = list(dict.fromkeys(u for u in absorbed if isinstance(u, str) and u)) if isinstance(absorbed, list) else []
    return (uid if isinstance(uid, str) and uid else None), (json.dumps(uids) if uids else None)


def ensure_host_uid_columns(conn: sqlite3.Connection) -> None:
    """Add the two columns, their index, and the table of rows the engine itself emits.

    Rows from before the columns stay NULL. The index build reads the whole ``messages`` table once under the write
    lock (50 GB store: 4 s from the page cache, 118 s from disk), so on a large store the operator builds it before
    the deploy. Existence is checked first: later opens take no write lock.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()}
    for column in ("host_uid", "host_absorbed_uids"):
        add_column_if_missing(conn, columns, column, f"ALTER TABLE messages ADD COLUMN {column} TEXT")
    existing = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('idx_msg_host_uid', 'emitted_rows')").fetchall()}
    if "idx_msg_host_uid" not in existing:
        started = time.monotonic()
        conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_host_uid "
                     "ON messages(session_id, host_uid) WHERE host_uid IS NOT NULL")
        elapsed = time.monotonic() - started
        if elapsed > 1.0:
            logger.info("lcm: built idx_msg_host_uid in %.1f s (one-time migration)", elapsed)
    if "emitted_rows" not in existing:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS emitted_rows (
                   host_uid TEXT PRIMARY KEY,
                   session_id TEXT NOT NULL,
                   kind TEXT NOT NULL CHECK (kind IN ('summary','objective','note')),
                   node_ids TEXT,
                   created_at REAL NOT NULL
               )"""
        )
