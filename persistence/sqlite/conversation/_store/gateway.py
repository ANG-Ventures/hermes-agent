"""Gateway session listing."""


from __future__ import annotations
from typing import Any, Optional
from persistence.sqlite.conversation._store.sql_common import _sql_session_last_active
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.core import _session_row_dict


def list_gateway_sessions(
    holder: StoreHolder, *, platform: Optional[str] = None, active_only: bool = True) -> list[dict[str, Any]]:
    """List gateway sessions (rows with a session_key): newest row per key, one live
    mapping per routing key. ``platform`` filters on ``source``."""
    # Full rows carry token/cost totals — drain queued async accounting deltas first.
    holder.flush_for_read()
    # Rank (id, last_active) only, then join the full rows by id and order in Python.
    # ``sessions.* + resolved prompt ... ORDER BY`` sorted whole rows (~100 KB prompts):
    # 117 MB of etilqs temp files per discord channel-directory read (t_d24713d3).
    keyed = f"""
            SELECT sessions.id AS id,
                   {_sql_session_last_active("sessions")} AS last_active
            FROM sessions
            WHERE session_key IS NOT NULL
              AND started_at = (
                  SELECT MAX(s2.started_at) FROM sessions s2
                  WHERE s2.session_key = sessions.session_key
              )
        """
    params: list = [platform] if platform else []
    keyed += (" AND LOWER(source) = LOWER(?)" if platform else "") + (
        " AND ended_at IS NULL" if active_only else "")
    query = f"""
            SELECT sessions.*,
                   COALESCE(sp.prompt, sessions.system_prompt)
                       AS _system_prompt_resolved,
                   k.last_active AS last_active,
                   k.rn AS _gateway_list_rn
            FROM (SELECT id, last_active, row_number() OVER (ORDER BY last_active DESC) AS rn
                  FROM ({keyed})) k
            JOIN sessions ON sessions.id = k.id
            LEFT JOIN system_prompts sp
              ON sp.hash = sessions.system_prompt_hash
        """
    rows = sorted((_session_row_dict(r) for r in holder._read_all(query, params)),
                  key=lambda d: d["_gateway_list_rn"])
    for row in rows:
        del row["_gateway_list_rn"]
    return rows
