"""The leading live rows a replacement transcript repeats, which stay in place with their ids."""

from __future__ import annotations

from typing import Any

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    _coerce_timestamp, _decode_content, _message_row_params, _row_identity,
)
from persistence.sqlite.conversation._store.messages_sql import _MESSAGE_WRITE_COLUMNS, _parse_tool_calls
from session_rules.turns import MESSAGE_UID

__all__ = ["stamp_kept_live_prefix", "unchanged_live_prefix"]

#: Columns a message that does not say them (no key, or None) leaves as they are in the row it repeats; any other counts
#: as emptied.
_KEPT_UNLESS_SAID = frozenset({"timestamp", "token_count", "finish_reason", "platform_message_id", "observed", "message_uid",
                               "tool_call_uids", "tool_call_uid"})
#: Compared elsewhere (``_row_identity``) or derived from the others.
_NOT_COMPARED = frozenset({"session_id", "role", "content", "tool_call_id", "tool_calls", "active", "display_identity"})


def unchanged_live_prefix(holder: StoreHolder, conn, session_id: str, messages: list[dict[str, Any]]) -> int:
    """How many leading *messages* would write what the leading live rows hold beside their identity: a replacement can
    change only the reasoning or the text sent to the model, and then its row has to be written. The identity ignores
    spaces around a text, so a replacement that only strips them leaves the row as it is: ``/retry``, the one caller of
    this mode, passes text that was stripped on load."""
    columns = [(at, name) for at, name in enumerate(_MESSAGE_WRITE_COLUMNS) if name not in _NOT_COMPARED]
    rows = conn.execute(f"SELECT {', '.join(_MESSAGE_WRITE_COLUMNS)} FROM messages WHERE session_id = ? AND active = 1 "
                        "ORDER BY id LIMIT ?", (session_id, len(messages)))
    for same, (row, msg) in enumerate(zip(rows, messages)):
        role = msg.get("role", "unknown")
        written = _message_row_params(holder, session_id, role, msg, _parse_tool_calls(msg.get("tool_calls")),
                                      _coerce_timestamp(msg.get("timestamp"), row["timestamp"]), keep_reasoning=role == "assistant")
        if any(written[at] != row[at] and (written[at] or name not in _KEPT_UNLESS_SAID or msg.get(name) is not None)
               for at, name in columns):
            return same
    return len(messages)


def stamp_kept_live_prefix(live: list, messages: list[dict[str, Any]]) -> int:
    """Length of the in-order prefix of *messages* already present as the leading live rows; each
    matched message gets its existing ``_row_id`` (and ``message_uid``) stamped, as a fresh insert would set them."""
    kept = 0
    for row, msg in zip(live, messages):
        role = msg.get("role", "unknown")
        # Cheap scalars first; the content compare pays decode/sanitize/encode on both sides.
        if row[1] != role or row[3] != msg.get("tool_call_id"):
            break
        identity = _row_identity(role, msg.get("content"), msg.get("tool_call_id"),
                                      _parse_tool_calls(msg.get("tool_calls")))
        if identity != _row_identity(row[1], _decode_content(row[2]), row[3], _parse_tool_calls(row[4])):
            break
        msg["_row_id"] = row[0]
        if row[5]:
            msg[MESSAGE_UID] = row[5]
        kept += 1
    return kept
