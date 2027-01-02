"""What ``/retry`` must not take away with the answer it replaces: notices that arrived on their own. Pure."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from session_rules.display_kinds import MACHINERY_DISPLAY_KINDS
from session_rules.turns import ABSORBED_MESSAGE_UIDS, message_uid_or_none, uid_list, user_originated_turn_view

Row = dict[str, Any]


def _is_notice(row: Mapping[str, Any]) -> bool:
    return row.get("role") == "user" and row.get("display_kind") in MACHINERY_DISPLAY_KINDS


def _follows_a_finished_answer(rows: Sequence[Row], i: int) -> bool:
    """The gateway writes its ``session_meta`` row behind a new chat's first answer; it is no part of the turn."""
    prev = next((row for row in reversed(rows[:i]) if row.get("role") not in ("session_meta", "system")), {})
    return prev.get("role") == "assistant" and not prev.get("tool_calls")


def _uids(row: Mapping[str, Any]) -> set[str | None]:
    return {message_uid_or_none(row), *uid_list(row.get(ABSORBED_MESSAGE_UIDS))} - {None}


def _last_typed(history: Sequence[Row], rows: Sequence[Row]) -> tuple[int | None, int | None]:
    """``(index in history, index in rows)`` of the last typed message. Read from the stored rows: in the repaired
    replay a notice joined in front of it can make the whole row read as machinery."""
    for at in range(len(rows) - 1, -1, -1):
        if (uid := message_uid_or_none(rows[at])) and user_originated_turn_view(rows[at], requests=True) is not None:
            index = next((i for i, row in enumerate(history) if uid in _uids(row)), None)
            if index is not None:
                return index, at
    return next((i for i in range(len(history) - 1, -1, -1)
                 if user_originated_turn_view(history[i], requests=True) is not None), None), None


def plan_retry(history: Sequence[Row], rows: Sequence[Row]) -> tuple[list[Row], int, list[Row]] | None:
    """``(history, index, kept)``: a retry re-sends ``history[index]``, the last typed message; None without one.

    ``history`` is the repaired replay, ``rows`` the same transcript with one dict per database row.
    ``kept`` are the later ``rows`` that do not belong to the retried answer, in order.
    A notice after a finished answer starts an exchange of its own: it stays with everything behind it, since the
    model may have acted on it. A notice inside an unfinished answer stays alone: what follows answers both.

    The repair joins a notice and a typed message that stand side by side into one user row. Such a target is
    returned as its stored rows again, or the notice would be sent once more as the person's own words."""
    index, at = _last_typed(history, rows)
    if index is None:
        return None
    if at is None:
        return list(history), index, []
    target = history[index]
    uids = _uids(target)
    joined = [i for i, row in enumerate(rows) if message_uid_or_none(row) in uids]
    if user_originated_turn_view(target, requests=True) is None or any(_is_notice(rows[i]) for i in joined):
        history = [*history[:index], *(rows[i] for i in joined if i < at), rows[at]]
        index = len(history) - 1
    kept: list[Row] = []
    for i in range(at + 1, len(rows)):
        if _is_notice(rows[i]):
            if _follows_a_finished_answer(rows, i):
                return list(history), index, [*kept, *rows[i:]]
            kept.append(rows[i])
    return list(history), index, kept
