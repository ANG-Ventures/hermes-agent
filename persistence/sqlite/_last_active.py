"""Fork: ``sessions.effective_last_active``, the denormalized recency of a session list row.

The value is the newest message time over a row's compression chain, stored on the chain's root and NULL on rows
the list hides. ``dashboard.session_list_denorm`` lets the list read it instead of walking every chain. Every write
that adds messages, or changes a parent, an end reason or a delegate marker, recomputes it in its own transaction
through the functions below, each of which takes that transaction's connection.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Any, Optional

from persistence.sqlite._state.common import _id_chunks

from ._schema_ddl import _BRANCH_CHILD_SQL, _sql_json_extract

if TYPE_CHECKING:
    from ._holder import StoreHolder

logger = logging.getLogger("hermes_state")

_EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY = "effective_last_active_backfill_version"
_EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION = "5"


def in_session_file(conn) -> bool:
    """Whether ``conn`` writes a session's own file (``_session_router.FileConnection``)."""
    return getattr(conn, "in_session_file", False)


def _effective_last_active_visible_clause(alias: str = "s") -> tuple[str, list[str]]:
    """SQL predicate for rows whose denormalized recency should be non-NULL."""
    return (
        f"(({alias}.parent_session_id IS NULL OR {_BRANCH_CHILD_SQL.format(a=alias)}) "
        f"AND {_sql_json_extract(f'{alias}.model_config', '$._delegate_from')} IS NULL)",
        [],
    )


def _row_exists(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sessions WHERE id = ? LIMIT 1",
        (session_id,),
    ).fetchone() is not None


def _is_effective_last_active_visible(conn: sqlite3.Connection, session_id: str) -> bool:
    visible_sql, visible_params = _effective_last_active_visible_clause("s")
    return conn.execute(
        f"SELECT 1 FROM sessions s WHERE s.id = ? AND {visible_sql} LIMIT 1",
        (session_id, *visible_params),
    ).fetchone() is not None


def _resolve_effective_last_active_root(
    conn: sqlite3.Connection,
    session_id: str,
) -> Optional[str]:
    """Walk child→parent compression edges and return the recency root."""
    # One primary-key lookup per step, like upstream's ``detached_results._compression_lineage``: as one recursive
    # join, SQLite scanned ``sessions`` at each step when its statistics were stale, with the writer held.
    if not _row_exists(conn, session_id):
        return None
    root, seen = session_id, {session_id}
    while True:
        child = conn.execute(
            f"""
            SELECT parent_session_id FROM sessions child WHERE child.id = ?
              AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
              AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
            """,
            (root,),
        ).fetchone()
        parent_id = child[0] if child else None
        if not parent_id or parent_id in seen or conn.execute(
            "SELECT 1 FROM sessions WHERE id = ? AND end_reason = 'compression'", (parent_id,)
        ).fetchone() is None:
            return root
        seen.add(parent_id)
        root = parent_id


def _expected_effective_last_active(
    conn: sqlite3.Connection,
    session_id: str,
) -> Optional[float]:
    """Fresh CTE oracle for one row's stored recency/visibility value; None for a row that is hidden or missing."""
    if not _is_effective_last_active_visible(conn, session_id):
        return None
    # CROSS JOIN pins the order (chain first), so each step is an index lookup.
    row = conn.execute(
        f"""
        WITH RECURSIVE chain(cur_id, depth) AS (
            SELECT s.id, 0 FROM sessions s WHERE s.id = ?
            UNION
            SELECT child.id, chain.depth + 1
            FROM chain
            CROSS JOIN sessions parent ON parent.id = chain.cur_id
            CROSS JOIN sessions child ON child.parent_session_id = chain.cur_id
            WHERE parent.end_reason = 'compression'
              AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
              AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
        )
        SELECT MAX(COALESCE(
            (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = chain.cur_id),
            (SELECT ss.started_at FROM sessions ss WHERE ss.id = chain.cur_id)
        )) AS value
        FROM chain
        """,
        (session_id,),
    ).fetchone()
    return row["value"] if row else None


def _recompute_effective_last_active(
    conn: sqlite3.Connection,
    session_id: Optional[str],
) -> Optional[float]:
    """Single scoped recompute chokepoint for the denormalized recency value."""
    if not session_id or in_session_file(conn):
        return None
    value = _expected_effective_last_active(conn, session_id)
    conn.execute(
        "UPDATE sessions SET effective_last_active = ? WHERE id = ?",
        (value, session_id),
    )
    return value


def _recompute_effective_last_active_for_session(
    conn: sqlite3.Connection,
    session_id: Optional[str],
) -> None:
    if not session_id or in_session_file(conn):  # a column of ``state.db``, which the check-in of the file computes
        return
    root_id = _resolve_effective_last_active_root(conn, session_id)
    for sid in dict.fromkeys([session_id, root_id]):
        _recompute_effective_last_active(conn, sid)


def _bump_effective_last_active_for_message(
    conn: sqlite3.Connection,
    session_id: str,
    message_timestamp: float,
    rows: int = 1,
) -> None:
    """Move the recency forward after *rows* messages were inserted, the newest at *message_timestamp*. Call it once
    per batch: every statement gives up the GIL, and in a process with many busy agents getting it back can take
    longer than the whole write, with the writer mutex held (t_bf71cab6)."""
    if in_session_file(conn):
        return
    root_id = _resolve_effective_last_active_root(conn, session_id)
    if not root_id:
        return
    # The legacy CTE uses the latest message timestamp when a session has
    # messages, falling back to started_at only for empty rows. A first
    # persisted message can legitimately carry a timestamp older than the
    # pre-created session row (gateway/desktop replay path), so a pure
    # monotonic bump would leave effective_last_active stuck at started_at.
    # Bounded probe (upstream's append-work contract): we only need "were there rows before these".
    if conn.execute(
        "SELECT 1 FROM messages WHERE session_id = ? LIMIT 1 OFFSET ?",
        (session_id, rows),
    ).fetchone() is None:
        _recompute_effective_last_active_for_session(conn, session_id)
        return
    if not _is_effective_last_active_visible(conn, root_id):
        _recompute_effective_last_active(conn, root_id)
        return
    conn.execute(
        """
        UPDATE sessions
        SET effective_last_active = CASE
            WHEN effective_last_active IS NULL OR effective_last_active < ? THEN ?
            ELSE effective_last_active
        END
        WHERE id = ?
        """,
        (message_timestamp, message_timestamp, root_id),
    )


def _collect_orphan_effective_last_active_targets(
    conn: sqlite3.Connection,
    parent_ids: list[str],
) -> tuple[list[str], list[str]]:
    if not parent_ids:
        return [], []
    # Chunked like every other IN-list over session ids: a bulk prune/delete hands this
    # thousands of parents at once (SQLITE_LIMIT_VARIABLE_NUMBER, legacy ceiling 999).
    children: list[str] = []
    for chunk in _id_chunks(parent_ids):
        children.extend(row["id"] for row in conn.execute(
            f"SELECT id FROM sessions WHERE parent_session_id IN ({','.join('?' for _ in chunk)})",
            chunk,
        ).fetchall())
    roots: list[str] = []
    for child_id in children:
        root_id = _resolve_effective_last_active_root(conn, child_id)
        if root_id and root_id not in roots:
            roots.append(root_id)
    return children, roots


def _recompute_effective_last_active_many(
    conn: sqlite3.Connection,
    session_ids: list[str],
) -> None:
    for session_id in dict.fromkeys(sid for sid in session_ids if sid):
        _recompute_effective_last_active(conn, session_id)


def _backfill_effective_last_active(conn: sqlite3.Connection) -> None:
    """Recompute the denormalized list recency column for every session."""
    visible_sql, visible_params = _effective_last_active_visible_clause("s")
    hidden_sql, hidden_params = _effective_last_active_visible_clause("sessions")
    conn.execute(
        f"""
        WITH RECURSIVE chain(root_id, cur_id, depth) AS (
            SELECT s.id, s.id, 0
            FROM sessions s
            WHERE {visible_sql}
            UNION
            SELECT chain.root_id, child.id, chain.depth + 1
            FROM chain
            CROSS JOIN sessions parent ON parent.id = chain.cur_id
            CROSS JOIN sessions child ON child.parent_session_id = chain.cur_id
            WHERE parent.end_reason = 'compression'
              AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
              AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
        ),
        chain_max AS (
            SELECT root_id,
                   MAX(COALESCE(
                       (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = cur_id),
                       (SELECT started_at FROM sessions ss WHERE ss.id = cur_id)
                   )) AS value
            FROM chain
            GROUP BY root_id
        )
        UPDATE sessions
        SET effective_last_active = (
            SELECT value FROM chain_max WHERE chain_max.root_id = sessions.id
        )
        WHERE id IN (SELECT root_id FROM chain_max)
        """,
        visible_params,
    )
    conn.execute(
        f"UPDATE sessions SET effective_last_active = NULL WHERE NOT ({hidden_sql})",
        hidden_params,
    )


def _record_effective_last_active_backfill(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
        (
            _EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY,
            _EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION,
        ),
    )
    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO state_meta (key, value) VALUES (?, ?)",
            ("effective_last_active_migration_journal_mode", str(journal_mode)),
        )
    except sqlite3.OperationalError:
        pass


def _needs_effective_last_active_backfill(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key = ?",
            (_EFFECTIVE_LAST_ACTIVE_BACKFILL_META_KEY,),
        ).fetchone()
    except sqlite3.OperationalError:
        return True
    if row is None:
        return True
    value = row["value"] if isinstance(row, sqlite3.Row) else row[0]
    return value != _EFFECTIVE_LAST_ACTIVE_BACKFILL_VERSION


def expected_effective_last_active(holder: StoreHolder, session_id: str) -> Optional[float]:
    with holder._read_ctx() as conn:
        return _expected_effective_last_active(conn, session_id)


def recompute_effective_last_active(holder: StoreHolder, session_id: str) -> None:
    holder._execute_write(lambda conn: _recompute_effective_last_active_for_session(conn, session_id))


def backfill_effective_last_active(holder: StoreHolder) -> None:
    def _do(conn):
        _backfill_effective_last_active(conn)
        _record_effective_last_active_backfill(conn)
    holder._execute_write(_do)


def audit_effective_last_active(holder: StoreHolder, limit: int = 100) -> list[dict[str, Any]]:
    """The newest *limit* rows whose stored recency differs from a fresh walk of their chain."""
    with holder._read_ctx() as conn:
        rows = conn.execute(
            "SELECT id, effective_last_active FROM sessions ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        drift: list[dict[str, Any]] = []
        for row in rows:
            expected = _expected_effective_last_active(conn, row["id"])
            stored = row["effective_last_active"]
            if stored != expected:
                drift.append({"id": row["id"], "stored": stored, "expected": expected})
        if drift:
            logger.warning("effective_last_active drift: %s", drift)
        return drift
