"""What ``/retry`` must not take away with the answer it replaces: notices that arrived on their own. Pure."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from session_rules.display_kinds import MACHINERY_DISPLAY_KINDS
from session_rules.turns import ABSORBED_MESSAGE_UIDS, message_uid_or_none, uid_list, user_originated_turn_view

Row = dict[str, Any]


def _is_notice(row: Mapping[str, Any]) -> bool:
    return row.get("role") == "user" and row.get("display_kind") in MACHINERY_DISPLAY_KINDS


def _ends_a_turn(row: Mapping[str, Any]) -> bool:
    return row.get("role") == "assistant" and not row.get("tool_calls")


def keep_notices(history: Sequence[Row], index: int, rows: Sequence[Row]) -> tuple[list[Row], int, list[Row]]:
    """``(history, index, kept)`` for a retry of ``history[index]``, the last typed message of the repaired replay.

    ``kept`` are the later stored ``rows`` (one per database row) that do not belong to the retried answer, in order.
    A notice after a finished answer starts an exchange of its own: it stays with everything behind it, since the
    model may have acted on it. A notice inside an unfinished answer stays alone: what follows answers both.

    The repair joins a notice and a typed message that stand side by side into one user row. Such a target is
    returned as its stored rows again, or the notice would be sent once more as the person's own words."""
    target = history[index]
    uids = {message_uid_or_none(target), *uid_list(target.get(ABSORBED_MESSAGE_UIDS))}
    joined = [i for i, row in enumerate(rows) if message_uid_or_none(row) in uids]
    at = next((i for i in reversed(joined) if user_originated_turn_view(rows[i]) is not None), None)
    if at is None:
        return list(history), index, []
    if any(_is_notice(rows[i]) for i in joined):
        history = [*history[:index], *(rows[i] for i in joined if i < at), rows[at]]
        index = len(history) - 1
    kept: list[Row] = []
    for i in range(at + 1, len(rows)):
        if _is_notice(rows[i]):
            if _ends_a_turn(rows[i - 1]):
                return list(history), index, [*kept, *rows[i:]]
            kept.append(rows[i])
    return list(history), index, kept
