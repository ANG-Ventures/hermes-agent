"""Transcript mutations that take rows off the live view: the rewind body run inside a write transaction, one row."""


from session_rules.turns import STEER_DISPLAY_KIND
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sql_common import _placeholders
from persistence.sqlite.conversation._store.messages import (
    _active_transcript_counts, _check_transcript_write_guards, _insert_message_rows, _row_to_message_dict,
    _split_rewind_target,
)
from persistence.sqlite.conversation._store.messages_sql import _ACTIVE_IDS_SQL, _SET_COUNTERS_SQL, _tool_calls_len
from persistence.sqlite.conversation._store.uid_carry import link_legacy_display_copies, snapshot_display_links


def rewind_in_transaction(holder, conn, session_id, target_message_id, *,
                          preserve_compaction_handoff=False, expected_active_ids=None,
                          expected_target_content=None, require_user_role=True):
    """``require_user_role=False`` (fork, half-turn undo) allows a rewind to an assistant row."""
    _check_transcript_write_guards(holder,
        conn, session_id, None, reject_active_turn_lease=True, reject_active_compression_lock=True)
    if expected_active_ids is not None:
        active_rows = conn.execute(_ACTIVE_IDS_SQL, (session_id,)).fetchall()
        if [int(r[0]) for r in active_rows] != expected_active_ids:
            raise RuntimeError("active transcript changed before the rewind could be persisted")
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? AND session_id = ?", (target_message_id, session_id)).fetchone()
    if row is None:
        raise ValueError(f"message {target_message_id} not found in session {session_id}")
    target_row = dict(row)
    if require_user_role and target_row.get("role") != "user":
        raise ValueError(
            f"rewind target must be a 'user' message (got role={target_row.get('role')!r}, id={target_message_id})")
    replacement_message_id = replacement = None
    if preserve_compaction_handoff or expected_target_content is not None:
        replacement = _split_rewind_target(holder, target_row, expected_target_content, preserve_compaction_handoff)
    ids = [r[0] for r in conn.execute("SELECT id FROM messages WHERE session_id = ? AND id >= ? AND active = 1",
                                     (session_id, target_message_id)).fetchall()]
    if ids:
        links = snapshot_display_links(conn, session_id)
        # A legacy replay has a fresh UID. Retire only archived steers explicitly
        # linked to a rewound steer before the visibility trigger clears the link.
        # Equal text and clocks on independent turns are not evidence of a copy.
        conn.execute(
            "UPDATE messages SET compacted = 0 WHERE session_id = ? AND active = 0 AND compacted = 1 "
            "AND display_kind = ? AND display_order > id AND display_order IN ("
            "SELECT id FROM messages WHERE session_id = ? AND active = 1 AND display_kind = ? AND id >= ?)",
            (session_id, STEER_DISPLAY_KIND, session_id, STEER_DISPLAY_KIND, target_message_id))
        conn.execute(f"UPDATE messages SET active = 0 WHERE id IN ({_placeholders(ids)})", ids)
        # The same trigger can also reset an unrelated surviving link on this clock tick.
        for row_id in ids:
            links.pop(row_id, None)
        link_legacy_display_copies(conn, session_id, (links, []))
    if replacement is not None:
        _insert_message_rows(holder, conn, session_id, [replacement])
        replacement_message_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    conn.execute(
        "UPDATE sessions SET rewind_count = COALESCE(rewind_count, 0) + 1 WHERE id = ?", (session_id,))
    message_count, tool_call_count = _active_transcript_counts(conn, session_id)
    conn.execute(f"{_SET_COUNTERS_SQL} WHERE id = ?", (message_count, tool_call_count, session_id))
    head_id = conn.execute(
        "SELECT MAX(id) FROM messages WHERE session_id = ? AND active = 1", (session_id,)).fetchone()[0]
    return target_row, ids, head_id, replacement_message_id


def turn_follows(holder, conn, session_id, row_id, *, handoffs=True):
    """Whether a newer turn now follows the cut at *row_id*: rows taken back there would land in front of it.

    A user row that asks something is one, and a compaction handoff unless *handoffs* is false. A turn nobody typed is
    one once it was answered: a notice's own row can also be a delivery no turn ran for, so the answer tells. So can a
    cron or webhook report copied into the chat."""
    from session_rules.origin import is_copied_report
    from session_rules.turns import is_compaction_summary_message, user_originated_turn_view
    opened = False
    for row in conn.execute("SELECT * FROM messages WHERE session_id = ? AND active = 1 AND role IN ('user', 'assistant') "
                            "AND id > ? ORDER BY id", (session_id, row_id)).fetchall():
        if row["role"] == "assistant":
            if opened:
                return True
            continue
        message = _row_to_message_dict(holder, row, warn_context='restore check', summary_flag=True)
        handoff = is_compaction_summary_message(message)
        if (handoff and handoffs) or (
                not is_copied_report(message) and user_originated_turn_view(message, requests=True) is not None):
            return True
        opened = opened or not handoff
    return False


def restore_in_transaction(holder, conn, session_id, message_ids):
    """Reactivate exactly *message_ids*, all or none; returns how many rows came back.

    0 when the transcript moved on since the rewind: a row is gone, already live or was compacted, or a newer turn
    (or a rewind's replacement handoff) now follows the cut (``turn_follows``). Any viewer can add that turn, so the
    undoing client's own redo stack cannot tell.
    """
    ids = sorted(set(message_ids))
    match = f"session_id = ? AND active = 0 AND compacted = 0 AND id IN ({_placeholders(ids)})"
    if conn.execute(f"SELECT COUNT(*) FROM messages WHERE {match}", (session_id, *ids)).fetchone()[0] != len(ids):
        return 0
    if turn_follows(holder, conn, session_id, ids[0]):
        return 0
    conn.execute(f"UPDATE messages SET active = 1 WHERE {match}", (session_id, *ids))
    message_count, tool_call_count = _active_transcript_counts(conn, session_id)
    conn.execute(f"{_SET_COUNTERS_SQL}, redo_count = COALESCE(redo_count, 0) + 1 WHERE id = ?",
                 (message_count, tool_call_count, session_id))
    return len(ids)


def deactivate_message(holder: StoreHolder, session_id: str, row_id: int) -> int:
    """Deactivate ONE known row (id-addressed, idempotent; 1 when the row exists). The session's counters drop the row
    with it, once: they count active rows, and the drain's re-appended copy was counted on insert. Used by
    the queued-prompt drain: the row written at accept time sits ahead of the in-flight turn's
    assistant reply, and the drain re-appends an identical row at the transcript end — leaving the
    early row active would put two user rows before that reply and the alternation repair would
    glue the two turns into one. The durable row is preserved (inactive), never deleted."""
    if not session_id or isinstance(row_id, bool) or not isinstance(row_id, int) or row_id <= 0:
        return 0

    def _do(conn) -> int:
        row = conn.execute("SELECT active, tool_calls FROM messages WHERE id = ? AND session_id = ?",
                           (row_id, session_id)).fetchone()
        if row is None:
            return 0
        if row[0]:
            conn.execute("UPDATE messages SET active = 0 WHERE id = ?", (row_id,))
            conn.execute("UPDATE sessions SET message_count = MAX(message_count - 1, 0),"
                         " tool_call_count = MAX(tool_call_count - ?, 0) WHERE id = ?",
                         (_tool_calls_len(row[1], scalar=1), session_id))
        return 1
    return holder._execute_write(_do)
