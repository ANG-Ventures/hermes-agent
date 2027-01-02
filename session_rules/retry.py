"""What ``/retry`` sends again, and what it must not take away with the answer it replaces: notices that arrived on
their own. Pure."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from session_rules import origin
from session_rules.display_kinds import MACHINERY_DISPLAY_KINDS
from session_rules.turns import (
    ABSORBED_MESSAGE_UIDS, _opens_with_replay_frame, _without_replay_frame, message_uid_or_none, opened_turn,
    restates_inflight_request, uid_list, user_originated_turn_view,
)

Row = dict[str, Any]

# ``display_metadata`` key beside ``turns.INFLIGHT_TASK_RESTATEMENT``, on a request stored as parts: how many frames the
# compressor put in front of it, one per re-statement. A part behind them that reads the same is the person's.
RESTATEMENT_FRAMES = "compaction_restatement_frames"


def as_opener(row: Row) -> Row:
    """*row* as a client's /retry reads it: without its display kind when it opened a turn (``opened_turn``). The kind of
    a gateway's wake says that nobody typed it, not that it asks nothing. The chat's own /retry does not read rows so:
    it leaves a notice where it is (``plan_retry``)."""
    if not row.get("display_kind") or not opened_turn(row):
        return row
    return {key: value for key, value in row.items() if key != "display_kind"}


def without_replay_frame(content: Any, row: Row) -> Any:
    """*content*, which a client's /retry sends of the stored *row*, without the compressor's words to the model in front
    of a restated request: a request stored as parts (one with an image) gets them again at each restatement, and the
    row counts them, so the same words behind them stay: the person sent those. A row stored before the count existed
    loses every one in front. As stored unless ``records.message_origin`` is on."""
    if origin.switched_on() and restates_inflight_request(row):
        frames = (row.get("display_metadata") or {}).get(RESTATEMENT_FRAMES)
        while frames != 0 and _opens_with_replay_frame(content):
            content = _without_replay_frame(content)
            frames = frames - 1 if type(frames) is int else None
    return content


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
