"""Once a week at most: the words of deleted chats leave the search indexes of ``lcm.db`` (fork-only; t_96bc3f1e).

An FTS5 delete only adds a marker; the words of the row stay in the index, in order, until a merge has read both. The
host's stepped merge (``persistence_assembly.scrub_side_index``) does that. It writes the indexes about five times over,
40 GB for the largest store of the fleet, so the owner's ruling is one pass a week and not one per delete
(2026-12-30). Pages that SQLite frees are not overwritten: they keep their text until they are used again.

Marks in ``metadata``: a delete sets ``INDEX_SCRUB_DUE`` in its own transaction, and the host's merge keeps its place
under ``INDEX_SCRUB_PASS``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Collection
from contextlib import closing
from pathlib import Path

from .sqlite_util import guard_connection

logger = logging.getLogger(__name__)

#: From the start of one pass to the start of the next.
PASS_EVERY_S = 7 * 86400.0
INDEX_SCRUB_DUE = "fts.scrub.due.v1"
INDEX_SCRUB_PASS = "fts.scrub.pass.v1"
#: When the last pass began.
_BEGAN_AT = "fts.scrub.began_at.v1"
_PUT = "INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value"


def mark_index_scrub_due(conn: sqlite3.Connection) -> None:
    """In the transaction that deletes rows of chats a user deleted."""
    conn.execute(_PUT, (INDEX_SCRUB_DUE, uuid.uuid4().hex))


def _get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _open(store_path: Path):
    return closing(guard_connection(sqlite3.connect(f"{store_path.as_uri()}?mode=rw", uri=True, timeout=1.0,
                                                    isolation_level=None, check_same_thread=False)))


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _runs_now(conn: sqlite3.Connection) -> bool:
    """A pass is open, or one is due and the last one began a week ago."""
    if _get(conn, INDEX_SCRUB_DUE) is None:
        return False
    since = time.time() - float(_get(conn, _BEGAN_AT) or 0.0)
    return _get(conn, INDEX_SCRUB_PASS) is not None or not 0 <= since < PASS_EVERY_S


def clear_index(store_path: Path, budget_s: float) -> None:
    """Go on with this week's pass for about *budget_s* seconds, or begin it. A few reads when there is none."""
    store_path = store_path.absolute()  # LCM_DATABASE_PATH can be relative, and the merge opens the file as a URI
    if not store_path.exists():
        return
    with _open(store_path) as conn:
        if "metadata" not in _tables(conn) or not _runs_now(conn):
            return
        from persistence_assembly import scrub_side_index

        from .dag import build_nodes_fts_spec
        from .db_bootstrap import configure_connection, integrity_flagged
        from .fts_rebuild import rebuild_is_running
        from .store import build_message_fts_spec

        specs = (build_message_fts_spec(), build_nodes_fts_spec())

        def go_on(step: sqlite3.Connection) -> bool:
            if not _runs_now(step):  # it is done, or another process has done it
                return False
            # A damaged index is rebuilt from the rows that are left, and so is one that is being rebuilt.
            if any(integrity_flagged(step, spec) or rebuild_is_running(step, spec) for spec in specs):
                return False
            if _get(step, INDEX_SCRUB_PASS) is None:
                step.execute(_PUT, (_BEGAN_AT, str(time.time())))
                logger.info("LCM begins to take the words of deleted sessions out of the search indexes of %s", store_path)
            return True

        configure_connection(conn)
        scrub_side_index(conn, store_path, {spec.table_name: spec.indexed_column for spec in specs}, "metadata", budget_s, go_on)
        if not _runs_now(conn):
            logger.info("LCM has taken the words of deleted sessions out of the search indexes of %s", store_path)


def held_sessions(store_path: Path, session_ids: Collection[str]) -> set[str]:
    """Those of these deleted chats that still have rows in ``lcm.db`` or ``lcm-archive.db``. One whose only rows are
    summaries that also cover a living chat is not named. The first time it is asked about any, it makes a pass over the
    indexes due: a chat deleted before this pass existed left no mark."""
    from .moved_rows import moved_rows

    store_path = store_path.absolute()
    asked = json.dumps(sorted(session_ids))
    held: set[str] = set()
    with moved_rows(store_path) as moved:
        held.update(moved.sessions_among(asked))
    if not store_path.exists():
        return held
    with _open(store_path) as conn:
        there = _tables(conn)
        for table in ("messages", "summary_nodes"):
            if table in there:
                but = " AND value NOT IN (SELECT session_id FROM lcm_deleted_chats)" \
                    if table == "summary_nodes" and "lcm_deleted_chats" in there else ""
                held.update(row[0] for row in conn.execute(
                    f"SELECT value FROM json_each(?) WHERE EXISTS (SELECT 1 FROM {table} WHERE session_id = value){but}",
                    (asked,)))
        if "metadata" in there and _get(conn, _BEGAN_AT) is None and _get(conn, INDEX_SCRUB_DUE) is None:
            mark_index_scrub_due(conn)
    return held
