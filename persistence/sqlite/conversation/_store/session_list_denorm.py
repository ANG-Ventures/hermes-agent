"""Fork: the indexed ``order_by_last_active`` page over ``sessions.effective_last_active``
(``dashboard.session_list_denorm``, off by default)."""

from __future__ import annotations

import sqlite3
from typing import Any

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import _sql_json_extract


def _finish_session_list_rows(
    holder: StoreHolder,
    rows: list[sqlite3.Row],
    *,
    project_compression_tips: bool,
    include_children: bool,
) -> list[dict[str, Any]]:
    """Shared tail of the denorm fast path: the SAME row projection, tip projection and
    ``unread`` stamp as the CTE path in ``list_sessions_rich`` (``_list_row`` /
    ``project_compression_tips``), so the two paths produce byte-identical rows."""
    # sessions.py calls this module, so its helpers are looked up at the call.
    from persistence.sqlite.conversation._store.portability import hydrate_branch_first_messages
    from persistence.sqlite.conversation._store.sessions import _list_row, session_unread

    sessions = [_list_row(row) for row in rows]
    if project_compression_tips and not include_children:
        from persistence.sqlite.conversation._store.session_list import project_compression_tips as _project_tips

        sessions = _project_tips(holder, sessions, False)
    hydrate_branch_first_messages(holder, sessions)
    for s in sessions:
        s["unread"] = session_unread(s)
    return sessions


def _list_sessions_rich_denorm(
    holder: StoreHolder,
    *,
    source: str | None = None,
    exclude_sources: list[str] | None = None,
    cwd_prefix: str | None = None,
    limit: int = 20,
    offset: int = 0,
    min_message_count: int = 0,
    project_compression_tips: bool = True,
    include_archived: bool = False,
    archived_only: bool = False,
    id_query: str | None = None,
) -> list[dict[str, Any]]:
    """Indexed two-stage order_by_last_active path gated by config."""
    from persistence.sqlite.conversation._store.sessions import _cwd_prefix_clause

    where_clauses = ["s.effective_last_active IS NOT NULL"]
    params: list[Any] = []
    if source:
        where_clauses.append("s.source = ?")
        params.append(source)
    if exclude_sources:
        placeholders = ",".join("?" for _ in exclude_sources)
        where_clauses.append(f"s.source NOT IN ({placeholders})")
        params.extend(exclude_sources)
    if cwd_prefix:
        clause, clause_params = _cwd_prefix_clause(cwd_prefix)
        where_clauses.append(clause)
        params.extend(clause_params)
    if min_message_count > 0:
        where_clauses.append("s.message_count >= ?")
        params.append(min_message_count)
    if archived_only:
        where_clauses.append("s.archived = 1")
    elif not include_archived:
        where_clauses.append("s.archived = 0")

    id_needle = (id_query or "").strip().lower()
    if id_needle:
        like_pattern = (
            "%"
            + id_needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "%"
        )
        where_clauses.append(
            "(LOWER(s.id) LIKE ? ESCAPE '\\' "
            "OR EXISTS ("
            "  WITH RECURSIVE id_chain(cur_id, depth) AS ("
            "    SELECT child.id, 1 "
            "    FROM sessions parent "
            "    JOIN sessions child ON child.parent_session_id = parent.id "
            "    WHERE parent.id = s.id "
            "      AND parent.end_reason = 'compression' "
            f"      AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL "
            f"      AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL "
            "      AND COALESCE(child.source, '') != 'tool' "
            "    UNION ALL "
            "    SELECT child.id, id_chain.depth + 1 "
            "    FROM id_chain "
            "    JOIN sessions parent ON parent.id = id_chain.cur_id "
            "    JOIN sessions child ON child.parent_session_id = id_chain.cur_id "
            "    WHERE parent.end_reason = 'compression' "
            f"      AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL "
            f"      AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL "
            "      AND COALESCE(child.source, '') != 'tool' "
            "  ) "
            "  SELECT 1 FROM id_chain WHERE LOWER(cur_id) LIKE ? ESCAPE '\\' LIMIT 1"
            "))"
        )
        params.extend([like_pattern, like_pattern])

    where_sql = f"WHERE {' AND '.join(where_clauses)}"
    query = f"""
        WITH selected AS (
            SELECT s.id, s.effective_last_active AS _effective_last_active,
                   s.started_at AS _selected_started_at
            FROM sessions s
            {where_sql}
            ORDER BY s.effective_last_active DESC, s.started_at DESC, s.id DESC
            LIMIT ? OFFSET ?
        )
        SELECT s.*,
            COALESCE(
                (SELECT SUBSTR(REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' '), 1, 63)
                 FROM messages m
                 WHERE m.session_id = s.id AND m.role = 'user' AND m.content IS NOT NULL
                 ORDER BY m.timestamp, m.id LIMIT 1),
                ''
            ) AS _preview_raw,
            COALESCE(
                (SELECT MAX(m2.timestamp) FROM messages m2 WHERE m2.session_id = s.id),
                s.started_at
            ) AS last_active,
            selected._effective_last_active AS _effective_last_active
        FROM selected
        JOIN sessions s ON s.id = selected.id
        ORDER BY selected._effective_last_active DESC,
                 selected._selected_started_at DESC,
                 selected.id DESC
    """
    with holder._read_ctx() as conn:
        rows = conn.execute(query, params + [limit, offset]).fetchall()
    return _finish_session_list_rows(
        holder,
        rows,
        project_compression_tips=project_compression_tips,
        include_children=False,
    )
