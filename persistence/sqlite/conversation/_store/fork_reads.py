"""Fork: session reads upstream has no verb for."""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Optional

from hermes_state_ext import (
    _session_title_search_like, _session_title_search_platform_sources, _session_title_search_score,
)
from persistence.conversation.messages import CONTENT_REFUSED_DISPLAY_KIND
from persistence.sqlite._holder import ReadHolder
from persistence.sqlite._session_router import each_file, has_files
from persistence.sqlite.conversation._store.sessions import _delegate_from_json
from persistence.sqlite.conversation._store.messages import _decode_content
from persistence.sqlite.conversation._store.sql_common import _LISTABLE_CHILD_SQL
from session_rules.fork_markers import STEER_ORIGIN_HEADER
from session_rules.turns import STEER_DISPLAY_KIND


def most_recent_interrupt_close_session(
    holder: ReadHolder, *, source: str = "cli", within_seconds: Optional[float] = None,
    local_created_sources: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    """Return the most-recent human-facing session whose LAST active message
    was closed by an interrupted turn (``finish_reason='interrupt_close'``),
    or ``None``.

    Used by the CLI launch banner to nudge ``hermes chat -c`` when a prior
    turn was cut off mid-flight by a restart/reboot/terminal-close — the
    tool+API work is already persisted (the incremental flush +
    ``update_message_finish_reason`` re-persist the marker), so the user
    can resume without re-running it. Only the session whose newest message
    carries the marker qualifies; a session that was interrupted but then
    resumed and completed normally will have a later non-marker tail and is
    correctly skipped.

    ``within_seconds`` bounds recency (skip a stale interrupt from days ago).
    ``local_created_sources`` also matches gateway rows stored as ``local`` that one of
    those surfaces created (as in the session listing).
    Returns ``{"id", "title", "last_ts"}`` for the newest qualifying session.
    """
    from persistence.sqlite.conversation._store.sessions import _source_match_clause
    source_clause, source_params = _source_match_clause([source], local_created_sources)
    try:
        with holder._read_ctx() as conn:
            row = conn.execute(
                f"""
                SELECT s.id AS id, s.title AS title, m.timestamp AS last_ts
                FROM sessions s
                JOIN messages m ON m.id = (
                    SELECT m2.id FROM messages m2
                    WHERE m2.session_id = s.id AND m2.active = 1
                    ORDER BY m2.timestamp DESC, m2.id DESC
                    LIMIT 1
                )
                WHERE {source_clause}
                  AND s.archived = 0
                  AND m.finish_reason = ?
                ORDER BY m.timestamp DESC, m.id DESC
                LIMIT 1
                """,
                (*source_params, "interrupt_close"),
            ).fetchone()
    except sqlite3.OperationalError:
        return None
    if not row:
        return None
    last_ts = row["last_ts"] if isinstance(row, sqlite3.Row) else row[2]
    if within_seconds is not None and last_ts is not None:
        if (time.time() - float(last_ts)) > float(within_seconds):
            return None
    return {
        "id": row["id"] if isinstance(row, sqlite3.Row) else row[0],
        "title": row["title"] if isinstance(row, sqlite3.Row) else row[1],
        "last_ts": last_ts,
    }


def get_last_turn_usage(holder: ReadHolder, session_id: str) -> Optional[dict[str, int]]:
    """Return the most recent turn's token split for a session, or None.

    The per-turn snapshot is persisted to the sessions row by
    update_token_counts(), so it survives idle-sweep eviction of the
    in-memory AIAgent instance (unlike agent.last_turn_usage). Returns
    None if the session is unknown or no turn has been recorded yet.
    """
    with holder._read_ctx() as conn:
        row = conn.execute(
            """SELECT last_turn_input_tokens, last_turn_output_tokens,
                      last_turn_cache_read_tokens, last_turn_cache_write_tokens,
                      last_turn_reasoning_tokens,
                      last_turn_input_tokens_unknown,
                      last_turn_output_tokens_unknown,
                      last_turn_cache_read_tokens_unknown,
                      last_turn_cache_write_tokens_unknown,
                      last_turn_usage_unknown
               FROM sessions WHERE id = ?""",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        vals = tuple(row)[:5]
        flags = tuple(row)[5:]
        # No turn recorded yet (all snapshot columns still NULL).
        if all(v is None for v in vals):
            return None
        keys = (
            "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_tokens", "reasoning_tokens",
        )
        snapshot = {k: (v or 0) for k, v in zip(keys, vals)}
        # UNKNOWN != 0: carry the discriminators back out so a consumer
        # reading a persisted snapshot (post idle-sweep eviction) sees the
        # same unmeasured state the live agent had.
        #
        # Added ONLY when something is actually unknown. Absent already
        # means "measured" everywhere in this contract (every reader goes
        # through ``_usage_get(usage, key, False)``), so a fully-measured
        # turn — and every legacy row, whose flag columns are NULL — keeps
        # returning the exact 5-key dict it always has.
        flag_keys = (
            "input_tokens_unknown", "output_tokens_unknown",
            "cache_read_tokens_unknown", "cache_write_tokens_unknown",
            "usage_unknown",
        )
        if any(flags):
            snapshot.update({k: bool(v) for k, v in zip(flag_keys, flags)})
        return snapshot


def search_sessions_by_title(
    holder: ReadHolder,
    query: str,
    limit: int = 20,
    include_archived: bool = True,
) -> list[dict[str, Any]]:
    """Search surfaced sessions by title, channel/thread name, and platform.

    Titles are human-assigned intent (``/title`` on any platform, the
    desktop rename action, auto-titling), so a title hit should outrank a
    message-content hit in cross-surface search. Beyond titles, sessions
    born on messaging platforms carry ``display_name`` (the gateway's
    presentation path, e.g. ``"Daemonarchy / #general / My Thread"``) and
    ``source`` (the platform id) — both are searched so a query like
    ``"general discord"`` surfaces that channel's sessions even when no
    title mentions it.

    Matching is per-token with partial credit: every whitespace token that
    hits the title, the display path, or the platform name/alias counts.
    Rows matching more tokens rank first; ties break on where the best
    match landed (whole-phrase title exact > prefix > substring > token in
    title > token in channel/thread path > platform-only), then recency
    (``started_at`` DESC). Only listable rows are returned (sub-agent runs
    and compression continuations excluded — same visibility contract as
    the sidebar).

    A plain ``LIKE`` scan is deliberate: ``sessions`` is a small table
    (tens of thousands of rows), so no FTS index is warranted.
    """
    needle = (query or "").strip().lower()
    if not needle or limit <= 0:
        return []

    tokens = [t for t in needle.split() if t]

    # Candidate fetch: any token substring-hits title or display_name, or
    # names a platform. Python does the real ranking; SQL just narrows.
    or_clauses: list[str] = []
    params: list[Any] = []
    for tok in tokens:
        or_clauses.append("LOWER(COALESCE(s.title, '')) LIKE ? ESCAPE '\\'")
        params.append(_session_title_search_like(tok))
        or_clauses.append(
            "LOWER(COALESCE(s.display_name, '')) LIKE ? ESCAPE '\\'"
        )
        params.append(_session_title_search_like(tok))
    platform_sources = _session_title_search_platform_sources(tokens)
    if platform_sources:
        marks = ",".join("?" for _ in platform_sources)
        or_clauses.append(f"s.source IN ({marks})")
        params.extend(platform_sources)

    where = [
        f"({' OR '.join(or_clauses)})",
        # Findable rows carry human-facing text: a title or a display path.
        "(COALESCE(TRIM(s.title), '') != '' OR "
        " COALESCE(TRIM(s.display_name), '') != '')",
        _LISTABLE_CHILD_SQL,
        f"{_delegate_from_json('s.model_config')} IS NULL",
    ]
    if not include_archived:
        where.append("s.archived = 0")

    with holder._read_ctx() as conn:
        rows = conn.execute(
            "SELECT s.id, s.title, s.display_name, s.source, s.model, "
            "s.started_at, "
            "(SELECT m.content FROM messages m "
            " WHERE m.session_id = s.id AND m.role = 'user' "
            " ORDER BY m.timestamp ASC LIMIT 1) AS preview "
            f"FROM sessions s WHERE {' AND '.join(where)} "
            "ORDER BY s.started_at DESC "
            "LIMIT ?",
            params + [max(limit * 8, 80)],
        ).fetchall()

    ranked = sorted(
        enumerate(rows),
        key=lambda item: (
            *_session_title_search_score(item[1], tokens, needle),
            item[0],
        ),
    )
    out: list[dict[str, Any]] = []
    for _, row in ranked[:limit]:
        if _session_title_search_score(row, tokens, needle)[0] == 0:
            continue  # candidate row that no token actually scored on
        d = dict(row)
        preview = (d.get("preview") or "").strip()
        d["preview"] = preview[:200] if preview else ""
        out.append(d)
    return out


def knows_platform_message_id(
        holder: ReadHolder, platform_message_id: str, unless_flag: str, transport_profile: Optional[str] = None) -> bool:
    """``has_platform_message_id`` over every session of the store, or only over those that name the given
    ``transport_profile``: a session that names none does not count then.

    The partial index holds only the rows with a platform message id and starts with ``session_id``, so this reads
    that index from end to end (1-2 ms over the 30,000 entries of an 8,000,000-row store). Without the hint SQLite
    may read the whole table instead.
    """
    sql = (
        "SELECT 1 FROM messages INDEXED BY idx_messages_platform_msg_id WHERE platform_message_id = ?1 "
        "AND NOT COALESCE(CASE WHEN json_valid(display_metadata) "
        "THEN json_extract(display_metadata, '$.' || ?2) END, 0) "
        "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id = messages.session_id "
        "AND (?3 IS NULL OR s.transport_profile = ?3)) LIMIT 1")
    asked = (platform_message_id, unless_flag, transport_profile)
    # The rows ``state.db`` keeps of a session in a file are as they were when it was heated.
    home_sql = sql.replace("WHERE s.id = messages.session_id ", "WHERE s.id = messages.session_id AND s.file_state IS NULL ") \
        if has_files(holder) else sql
    with holder._read_ctx() as conn:
        read = set()
        for session_id, rows in each_file(holder, conn):  # before ``state.db``: one folded meanwhile is read there
            read.add(session_id)
            if rows.execute(sql, asked).fetchone() is not None:
                return True
        if conn.execute(home_sql, asked).fetchone() is not None:
            return True
        return any(rows.execute(sql, asked).fetchone() is not None for _sid, rows in each_file(holder, conn, but=read))


def person_message_rows(holder: ReadHolder, session_id: str) -> list[dict[str, Any]]:
    """The session's user rows that a person wrote and that name a platform message, oldest first: by
    ``platform_message_id``, or by a steer's origin envelope in the content or, on a steer row, in ``api_content``.
    Compaction-archived rows count, rewound ones do not. Keys: ``content`` (decoded), ``api_content`` (steer rows
    only), ``timestamp``, ``platform_message_id``, ``display_metadata`` (the stored text), ``origin``."""
    rows = holder._read_all(
        "SELECT content, CASE WHEN display_kind = ?2 THEN api_content END AS api_content, timestamp, "
        "platform_message_id, display_metadata, origin FROM messages WHERE session_id = ?1 AND role = 'user' "
        "AND (active = 1 OR compacted = 1) AND observed = 0 AND _compressed_summary = 0 "
        "AND (origin IS NULL OR origin IN ('human', 'steer')) "
        "AND (display_kind IS NULL OR display_kind IN ('', ?2, ?4)) "
        "AND (platform_message_id IS NOT NULL OR instr(content, ?3) > 0 "
        "OR (display_kind = ?2 AND instr(api_content, ?3) > 0)) "
        "ORDER BY +id",  # the + keeps the (session, role) index: the (session, id) one reads every tool result too
        (session_id, STEER_DISPLAY_KIND, STEER_ORIGIN_HEADER, CONTENT_REFUSED_DISPLAY_KIND))
    return [{**dict(row), "content": _decode_content(row["content"])} for row in rows]
