"""Rows no turn wrote (a delivery mirror), kept out of the middle of a turn that is running.

A running turn sends its transcript from memory, so a row another writer commits meanwhile is not in any request of
that turn. By id it would sit among rows the model already saw, and the next load of the transcript would replay a
changed history: the prompt cache misses from there on and every later signed thinking block is dropped
(t_eaf51086). Such a row waits in ``state_meta`` under the conversation's key and is appended by the transaction
that releases the turn lease, behind the turn's own rows. A turn that died without releasing leaves its waiting rows
to the next release, or to the next row appended here once the lease is stale."""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Optional

from persistence.conversation.sessions import AFTER_TURN_ROWS_PREFIX
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._last_active import _bump_effective_last_active_for_message
from persistence.sqlite.conversation._store.compression import _compression_tip_on, _session_turn_lease_key_on_conn
from persistence.sqlite.conversation._store.messages import (
    _bump_session_counters, _check_transcript_write_guards, _mask_served_secrets, _message_row_params,
)
from persistence.sqlite.conversation._store.messages_sql import _INSERT_MESSAGE_SQL, _TURN_LEASE_ROW_SQL, _stale_holder
from session_rules.turns import stamp_message_uid

logger = logging.getLogger("hermes_state")


def _waiting(conn, conversation_id: str) -> list[dict[str, Any]]:
    row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (AFTER_TURN_ROWS_PREFIX + conversation_id,)).fetchone()
    return json.loads(row[0]) if row else []


def _insert(holder: StoreHolder, conn, session_id: str, row: dict[str, Any]) -> int:
    msg = {"content": row["content"]}
    stamp_message_uid(msg)  # a fresh occurrence: mint its durable id
    params = _message_row_params(holder, session_id, row["role"], msg, None, row["timestamp"], keep_reasoning=True)
    msg_id = conn.execute(_INSERT_MESSAGE_SQL, params).lastrowid
    _bump_session_counters(conn, session_id, 1, 0, unit=True)
    _bump_effective_last_active_for_message(conn, session_id, row["timestamp"])
    return msg_id


def _append_waiting(holder: StoreHolder, conn, session_id: str, conversation_id: str) -> None:
    """Append the conversation's waiting rows to its live continuation. A failure undoes only itself (savepoint) and
    keeps the rows waiting: it must never keep a lease from being released."""
    conn.execute("SAVEPOINT after_turn_rows")
    try:
        rows = _waiting(conn, conversation_id)
        if rows:
            tip = _compression_tip_on(holder, conn, session_id)
            for row in rows:
                _insert(holder, conn, tip, row)
            conn.execute("DELETE FROM state_meta WHERE key = ?", (AFTER_TURN_ROWS_PREFIX + conversation_id,))
    except Exception:  # health: allow BLE001 -- the release (or the caller's own row) matters more
        conn.execute("ROLLBACK TO after_turn_rows")
        logger.warning("Rows waiting for the turn of %s to end were not appended; still waiting", session_id, exc_info=True)
    conn.execute("RELEASE after_turn_rows")


def append_outside_turn(holder: StoreHolder, session_id: str, role: str, content: str) -> Optional[int]:
    """Append one row now, or have it wait for the live turn's end (``None``)."""
    entry = {"role": role, "content": content, "timestamp": time.time()}

    def _do(conn):
        _check_transcript_write_guards(holder, conn, session_id, None)  # before either branch: a wait refuses no less
        conversation_id = _session_turn_lease_key_on_conn(holder, conn, session_id)
        lease = conn.execute(_TURN_LEASE_ROW_SQL, (conversation_id,)).fetchone()
        exists = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if exists and lease is not None and not _stale_holder(lease, time.time()):
            if role == "assistant":  # masked before it is first stored, for the session it was written to
                _mask_served_secrets(holder, session_id, entry)
            rows = [*_waiting(conn, conversation_id), entry]
            holder.set_meta(AFTER_TURN_ROWS_PREFIX + conversation_id, json.dumps(rows), cursor=conn.cursor())
            return None
        _append_waiting(holder, conn, session_id, conversation_id)
        return _insert(holder, conn, session_id, entry)

    return holder._execute_write(_do, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)


def release_turn_lease_on_conn(holder: StoreHolder, conn, session_id: str, lease_holder: str) -> None:
    """Delete the conversation's lease row if it names ``lease_holder``, then append the rows that waited for it."""
    conversation_id = _session_turn_lease_key_on_conn(holder, conn, session_id)
    released = conn.execute("DELETE FROM session_turn_leases WHERE conversation_id = ? AND holder = ?",
                            (conversation_id, lease_holder)).rowcount
    if released > 0:
        _append_waiting(holder, conn, session_id, conversation_id)
