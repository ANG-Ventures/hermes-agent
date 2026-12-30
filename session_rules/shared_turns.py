"""Which rows of a transcript belong to a turn that several people could write in.

``group_sessions.memory_capture: false`` keeps such turns from the memory provider, and one session can hold both kinds: a
Matrix DM whose member count failed for one message, a DM somebody joined and left. The per-turn decision is gone when a
later turn, the session's end or a compaction hands the transcript over, so it is kept on the rows.

``display_metadata.shared_turn`` is written where the answer changes, never on every row: ``True`` on the first row of a
shared stretch, ``False`` on the row that opens the next private turn. A row without it (a steer, a reply, a tool result,
a nudge) is like the row before it, so a chat of one person carries none. What cannot be told apart counts as shared.
No turn is marked while ``memory_capture`` is true, the default: a turn from then is handed over as part of the transcript.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from typing import Any, Optional

SHARED_TURN = "shared_turn"


def shared_mark(row: Any) -> Optional[bool]:
    """What *row* itself says, None when it says nothing."""
    metadata = row.get("display_metadata") if isinstance(row, Mapping) else None
    value = metadata.get(SHARED_TURN) if isinstance(metadata, Mapping) else None
    return value if isinstance(value, bool) else None


def mark_shared(row: MutableMapping[str, Any], shared: bool = True) -> None:
    metadata = row.get("display_metadata")
    row["display_metadata"] = {**(metadata if isinstance(metadata, Mapping) else {}), SHARED_TURN: shared}


def _flags(messages: Any) -> list[bool]:
    flags, shared = [], False
    for row in messages or ():
        own = shared_mark(row)
        shared = shared if own is None else own
        flags.append(shared)
    return flags


def open_turn(messages: Any, row: MutableMapping[str, Any], shared: bool) -> None:
    """*row* opens a turn behind *messages*: mark it when it is not what the row before it was."""
    before = _flags(messages)[-1:] == [True]
    if shared != before or shared_mark(row) is not None:
        mark_shared(row, shared)


def without_shared_turns(messages: Any) -> Any:
    """*messages* itself when no row is shared, else a list of the others."""
    flags = _flags(messages)
    return [row for row, shared in zip(messages, flags) if not shared] if any(flags) else messages


def each_shared_row_marked(messages: Any) -> Any:
    """*messages* with the mark on every shared row (copies), for a reader that drops or reorders rows."""
    flags = _flags(messages)
    if not any(flags):
        return messages
    out = []
    for row, shared in zip(messages, flags):
        if shared and isinstance(row, Mapping):
            row = dict(row)
            mark_shared(row)
        out.append(row)
    return out


def tail_behind(head: Any, tail: list[Any]) -> list[Any]:
    """*tail*, rows cut from a transcript whose shared rows are each marked, for a place behind *head*: a private first row
    says so when *head* ends shared."""
    if not tail or _flags(head)[-1:] != [True] or not isinstance(tail[0], Mapping) or shared_mark(tail[0]):
        return tail
    first = dict(tail[0])
    mark_shared(first, False)
    return [first, *tail[1:]]


def _said(row: Any) -> str:
    return repr([row.get(key) for key in ("role", "content", "tool_calls", "tool_call_id")]) if isinstance(row, Mapping) else ""


def private_rows(messages: Any) -> Optional[frozenset[str]]:
    """What the private rows say, for ``mark_rewritten`` after a compaction; None when no row is shared."""
    flags = _flags(messages)
    if not any(flags):
        return None
    said = [(_said(row), shared) for row, shared in zip(messages, flags)]
    return frozenset(text for text, _shared in said) - {text for text, shared in said if shared}


def mark_rewritten(messages: Any, private: Optional[frozenset[str]]) -> None:
    """Mark the rows a compaction returned: only one that says what a private row said (*private*) is private. A summary
    may quote the shared turns, and the row that carried the mark may be gone."""
    if private is None:
        return
    before = False
    for row in messages or ():
        if not isinstance(row, MutableMapping) or row.get("role") == "system":   # the system prompt is no stored row
            continue
        own, shared = shared_mark(row), _said(row) not in private
        if shared != (before if own is None else own):
            mark_shared(row, shared)
        before = shared
