"""Fork: the store half of half-turn undo and redo, and the guard against orphaned or doubled tool rows."""

from __future__ import annotations

import json

from persistence.core.errors import RewindWouldOrphanError
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.mutation_transcript import turn_follows


def _active_duplicate_tool_result_ids(conn, session_id: str) -> dict:
    """``{tool_call_id: count}`` for ids with more than one ACTIVE ``role='tool'``
    row in *session_id*. A count, not a set: a THIRD copy of an id that was
    already duplicated is still an introduced duplicate (FleetReview #1054)."""
    return {
        row[0]: int(row[1])
        for row in conn.execute(
            "SELECT tool_call_id, COUNT(*) FROM messages "
            "WHERE session_id = ? AND active = 1 AND role = 'tool' "
            "AND tool_call_id IS NOT NULL AND tool_call_id != '' "
            "GROUP BY tool_call_id HAVING COUNT(*) > 1",
            (session_id,),
        ).fetchall()
    }


def _raise_if_rewind_would_orphan_tool(
    holder: StoreHolder, session_id: str, target_message_id: int, conn=None
) -> None:
    """Fail before an id-range rewind can leave a tool row without owner.

    ``conn``: when supplied, the read runs on the caller's live write
    connection. rewind_to_message now calls this from INSIDE
    ``_execute_write``, which already holds ``holder._lock``; re-acquiring
    that non-reentrant lock here would deadlock.
    """
    if conn is not None:
        rows = conn.execute(
            "SELECT id, role, tool_call_id, tool_calls FROM messages "
            "WHERE session_id = ? AND active = 1 ORDER BY id",
            (session_id,),
        ).fetchall()
    else:
        with holder._read_ctx() as read_conn:
            rows = read_conn.execute(
                "SELECT id, role, tool_call_id, tool_calls FROM messages "
                "WHERE session_id = ? AND active = 1 ORDER BY id",
                (session_id,),
            ).fetchall()

    assistant_call_ids: set[str] = set()
    for row in rows:
        if row["id"] < target_message_id or row["role"] != "assistant":
            continue
        raw = row["tool_calls"]
        if not raw:
            continue
        try:
            calls = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            calls = []
        if isinstance(calls, dict):
            calls = [calls]
        if not isinstance(calls, list):
            continue
        for call in calls:
            if isinstance(call, dict) and call.get("id"):
                assistant_call_ids.add(str(call["id"]))

    if not assistant_call_ids:
        return

    for row in rows:
        if row["id"] >= target_message_id or row["role"] != "tool":
            continue
        call_id = row["tool_call_id"]
        if call_id and str(call_id) in assistant_call_ids:
            raise RewindWouldOrphanError(
                "rewind would orphan active tool row "
                f"id={row['id']} by deactivating its assistant owner "
                f"at or after target id={target_message_id}"
            )


def restore_ids(holder: StoreHolder, session_id: str, ids: list[int]) -> int:
    """Reactivate the inactive rows in ``ids`` for ``session_id``.

    Idempotent: rows that are already active, from another session, or
    absent are skipped. ``redo_count`` is intentionally not bumped here;
    the shared undo/redo core owns that single command-level counter.

    0 when a newer turn follows the first of them (``turn_follows``): an agent writes its turn's rows
    itself, so the chat's in-memory undo stack is not told of it. The handoff a rewind left behind is no turn.
    """
    bounded_ids = [int(i) for i in ids]
    if not bounded_ids:
        return 0

    def _do(conn):
        placeholders = ",".join("?" for _ in bounded_ids)
        match = f"session_id = ? AND id IN ({placeholders}) AND active = 0"
        first = conn.execute(f"SELECT MIN(id) FROM messages WHERE {match}", (session_id, *bounded_ids)).fetchone()[0]
        if first is None or turn_follows(holder, conn, session_id, first, handoffs=False):
            return 0
        return conn.execute(f"UPDATE messages SET active = 1 WHERE {match}", (session_id, *bounded_ids)).rowcount

    return holder._execute_write(_do)


def bump_redo_count(holder: StoreHolder, session_id: str) -> None:
    """Increment ``sessions.redo_count`` by one (once per /redo command).

    Public helper so the shared undo/redo core doesn't reach into the
    private ``_execute_write``. Counter asymmetry is intentional:
    ``rewind_count`` bumps per low-level ``rewind_to_message`` call;
    ``redo_count`` bumps once per /redo command, regardless of M.
    """
    def _do(conn):
        conn.execute(
            "UPDATE sessions SET redo_count = COALESCE(redo_count, 0) + 1 "
            "WHERE id = ?",
            (session_id,),
        )

    holder._execute_write(_do)


def update_message_finish_reason(
    holder: StoreHolder, session_id: str, row_id: int, finish_reason: str
) -> None:
    """Update the ``finish_reason`` of an already-persisted message row.

    The incremental flush (:meth:`AIAgent._flush_messages_to_session_db`)
    writes each live message dict exactly once, keyed by object identity.
    A message whose ``finish_reason`` is later mutated *in place* (e.g.
    ``close_interrupted_tool_sequence`` flagging a plain-text assistant tail
    with ``interrupt_close`` when a turn is interrupted) would otherwise
    never reach the DB, silently losing the resume-discriminator. This
    targeted UPDATE re-persists just that column so the flag survives reload.
    """
    def _do(conn):
        conn.execute(
            "UPDATE messages SET finish_reason = ? WHERE id = ? AND session_id = ?",
            (finish_reason, row_id, session_id),
        )
    holder._execute_write(_do)
