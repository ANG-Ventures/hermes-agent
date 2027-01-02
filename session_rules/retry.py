"""What ``/retry`` sends again, and what it must not take away with the answer it replaces: notices that arrived on
their own. Pure."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from session_rules import origin, turns
from session_rules.display_kinds import AUTO_CONTINUE_DISPLAY_KIND, MACHINERY_DISPLAY_KINDS
from session_rules.turns import (
    ABSORBED_MESSAGE_UIDS, INFLIGHT_TASK_RESTATEMENT, ORIGIN, _SUMMARY_END_MARKER, _opens_with_replay_frame,
    _without_replay_frame, carrier_restates_inflight_request, is_compaction_summary_message, message_uid_or_none,
    opened_turn, restates_inflight_request, uid_list, user_originated_turn_view,
)

Row = dict[str, Any]

# ``display_metadata`` key beside ``turns.INFLIGHT_TASK_RESTATEMENT``, on a request stored as parts: how many of the
# frames in front of it were sent by the person. Each re-statement puts one more before them, so the others are the
# compressor's. It never changes, so code that does not know it cannot make it wrong.
OWN_FRAMES = "compaction_own_frames"


def as_opener(row: Row) -> Row:
    """*row* as a client's /retry reads it: without its display kind when it opened a turn (``opened_turn``). The kind of
    a gateway's wake says that nobody typed it, not that it asks nothing. The chat's own /retry does not read rows so:
    it leaves a notice where it is (``plan_retry``)."""
    if not row.get("display_kind") or not opened_turn(row):
        return row
    return {key: value for key, value in row.items() if key != "display_kind"}


def _frames_in_front(content: Any) -> int:
    count = 0
    while _opens_with_replay_frame(content):
        content, count = _without_replay_frame(content), count + 1
    return count


def own_frames(row: Mapping[str, Any]) -> int | None:
    """How many of the frames in front of the request *row* the person sent, or None when nothing tells: a request
    restated before ``OWN_FRAMES`` was written, and one stored before rows had an origin."""
    metadata, found = row.get("display_metadata") or {}, _frames_in_front(row.get("content"))
    if metadata.get(INFLIGHT_TASK_RESTATEMENT) is True:
        own = metadata.get(OWN_FRAMES)
        return own if type(own) is int and 0 <= own < found else None
    return found if not found or origin.known_origin(row.get(ORIGIN)) else None


def without_replay_frame(content: Any, row: Row) -> Any:
    """*content*, the request in the stored *row*, without the compressor's words to the model in front of a restated
    one. The same words behind them stay: the person sent those. Text gets them once however often it is restated; a
    request stored as parts (one with an image) gets them again each time, and loses every one in front when
    ``own_frames`` cannot tell. As stored unless ``records.message_origin`` is on."""
    if not origin.switched_on() or not restates_inflight_request(row):
        return content
    restated = (row.get("display_metadata") or {}).get(INFLIGHT_TASK_RESTATEMENT) is True
    if not restated and not is_compaction_summary_message(row) and own_frames(row) is not None:
        return content
    frames = 1 if isinstance(content, str) else _frames_in_front(content) - ((own_frames(row) or 0) if restated else 0)
    for _ in range(frames):
        content = _without_replay_frame(content)
    return content


def request_to_restate(row: Row) -> Any:
    """The content of the request *row*, for the compressor to state again: behind its summary, when it is joined to one,
    and without the frame of the last time."""
    _, marker, behind = turns._content_text_for_contains(row.get("content")).rpartition(_SUMMARY_END_MARKER)
    # The flag too: a summary stored before rows had an origin is not read as one once its layout names a writer.
    flagged = bool(row.get(turns.COMPRESSED_SUMMARY_METADATA_KEY)) and _opens_with_replay_frame(behind)
    if marker and (flagged or carrier_restates_inflight_request(row)):
        return _without_replay_frame(behind)
    return without_replay_frame(row.get("content"), row)


def recovery_note(target: Row, rows: Sequence[Row]) -> tuple[list[Row], Row] | None:
    """``(rows before it, the note)`` when *target* is a prompt and the note a crash recovery resumed it with, which a
    reload joined: the note repeats the prompt, so a retry sends the note alone and leaves the prompt where it is.
    *rows* are the stored ones, by ``_row_id``. None unless ``records.message_origin`` is on."""
    if not origin.switched_on():
        return None
    ids = {target.get("_row_id"), *(target.get("_absorbed_row_ids") or ())}
    joined = [row for row in rows if row.get("role") == "user" and row.get("_row_id") in ids]
    if len(joined) < 2 or joined[-1].get("display_kind") != AUTO_CONTINUE_DISPLAY_KIND:
        return None
    return joined[:-1], joined[-1]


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
    returned as its stored rows again, or the notice would be sent once more as the person's own words; so is, with
    ``records.message_origin`` on, a prompt joined to its crash-recovery note, which repeats it."""
    index, at = _last_typed(history, rows)
    if index is None:
        return None
    if at is None:
        return list(history), index, []
    target = history[index]
    uids = _uids(target)
    joined = [i for i, row in enumerate(rows) if message_uid_or_none(row) in uids]
    recovered = origin.switched_on() and len(joined) > 1 and rows[at].get("display_kind") == AUTO_CONTINUE_DISPLAY_KIND
    if recovered or user_originated_turn_view(target, requests=True) is None or any(_is_notice(rows[i]) for i in joined):
        history = [*history[:index], *(rows[i] for i in joined if i < at), rows[at]]
        index = len(history) - 1
    kept: list[Row] = []
    for i in range(at + 1, len(rows)):
        if _is_notice(rows[i]):
            if _follows_a_finished_answer(rows, i):
                return list(history), index, [*kept, *rows[i:]]
            kept.append(rows[i])
    return list(history), index, kept
