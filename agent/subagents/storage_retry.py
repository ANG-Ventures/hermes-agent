"""Retry a delegated child's turn in place when it ended on a busy session database (``delegation.storage_retry``,
off by default: a child's turn is then one plain ``run_conversation``).

A kanban worker already does this (``agent/kanban_turn_recovery.py``) and shares its delays and its save step with
this module. Its loop does not fit a child: it proves a board claim before each attempt, and a child has none.

A turn is retried only when the retry loses nothing the failed turn left behind. What it can leave:

- a stop: the turn's end clears its flags (``child._late_interrupt``). The child is not run again.
- a steer: the turn's end drains it into ``result["pending_steer"]``. The retry's message carries it.
- a transferred (ticketed) steer: it stays in the agent's buffer, and the retry's first tool result delivers it.
- a correction (redirect): accepted only during a model request, it is a transcript row before any write can fail.
- a tool call and its result, saved or not: rows of ``result["messages"]``, saved first and then the retry's history.

Known to be lost, so the switch stays off: native images of the failed turn (history keeps only their text), and the
stop record of a child whose store is still locked when it ends (its row stays ``running``).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from agent.agent_runtime_helpers import note_steer_injected
from agent.kanban_turn_recovery import (
    RECOVERY_DELAYS_SECONDS, is_storage_busy, persist_pending_transcript, recovery_delay_seconds,
)
from agent.prompt_builder import steer_user_row
from agent.subagents.config import _get_storage_retry

logger = logging.getLogger("agent.subagents.spawn")  # log-record parity with the caller

_POLL_S = 0.5
_PROGRESS_S = 15.0


def _nudge(child: Any, attempt: int, steer: Any) -> str:
    """The retry's user message. *steer* is text the child accepted and the failed turn never showed its model."""
    nudge = (
        "[System: your previous turn was stopped because session storage was busy (the state database write lock was "
        f"held). This is retry {attempt}/{len(RECOVERY_DELAYS_SECONDS)} in the SAME session, with your full context. "
        "Do NOT start over.\n"
        "If the turn stopped in the middle of a tool call, check whether that call took effect before you run it "
        "again. Then continue the task from where it stopped and finish with your final answer.]"
    )
    if not (isinstance(steer, str) and steer.strip()):
        return nudge
    note_steer_injected(child, steer)  # delivered once a model reads it; until then it still counts as missed
    return (f"{nudge}\n\n[System: this message arrived while that turn was stopping. You have not seen it before.]\n"
            f"{steer_user_row(steer, agent=child)['content']}")


def _stopped(child: Any) -> bool:
    return getattr(child, "_interrupt_requested", False) is True


def _late_stop(child: Any) -> Optional[dict[str, Any]]:
    """The stop that landed during the turn that just ended, which its end cleared (``_settle_leftover_steer``)."""
    late = getattr(child, "_late_interrupt", None)
    return late if isinstance(late, dict) else None


def _busy_but_stopped(child: Any, result: Any) -> bool:
    """A busy turn whose child was stopped: since that turn ended, or during it."""
    return is_storage_busy(result) and (_late_stop(child) is not None or _stopped(child))


def _wait(child: Any, delay: float) -> None:
    """Sleep *delay* seconds, or until the child is stopped. The wait is deliberate, so it reports progress: the
    hung-child detector must not reap a child for it."""
    deadline = time.monotonic() + delay
    next_tick = 0.0
    while not _stopped(child) and (now := time.monotonic()) < deadline:
        if now >= next_tick:
            next_tick = now + _PROGRESS_S
            child._touch_activity("waiting for the session database before a retry", persist=False)
        time.sleep(min(_POLL_S, max(deadline - now, 0.0)))


def _interrupted(child: Any, result: dict[str, Any]) -> dict[str, Any]:
    """The child was stopped while its turn failed or before the retry: the run is interrupted, not failed, so
    nothing resumes it."""
    from agent.interrupt_control import interrupt_result_fields
    late = _late_stop(child)
    return {**result, "interrupted": True, **(interrupt_result_fields(child) if late is None else late)}


def _joined(earlier: dict[str, Any], latest: Any) -> Any:
    """The retry's result, with the failed turn's work counted: its model calls, and its rows as this run's own."""
    if not isinstance(latest, dict):
        return latest
    joined = {**latest, "api_calls": int(earlier.get("api_calls") or 0) + int(latest.get("api_calls") or 0)}
    start, before, after = earlier.get("current_turn_user_idx"), earlier.get("messages"), latest.get("messages")
    if (isinstance(start, int) and isinstance(before, list) and isinstance(after, list)
            and 0 <= start < min(len(before), len(after)) and after[start].get("role") == "user"
            and after[start].get("content") == before[start].get("content")):  # moved by a compaction: keep the retry's
        joined["current_turn_user_idx"] = start
    return joined


def run_child_turn(child: Any, user_message: Any, *, conversation_history: Optional[list] = None, **turn: Any) -> Any:
    """``child.run_conversation``; with ``delegation.storage_retry`` on, run again up to three times while it ends on
    a busy session database.

    Before each retry the failed turn's unsaved rows are written; when that write is refused too, the attempt is
    spent without a model call. The last failed result is returned as it is, and the child stays resumable. The
    module docstring lists what a retry must not lose.
    """
    history = {} if conversation_history is None else {"conversation_history": conversation_history}
    result = child.run_conversation(user_message=user_message, **turn, **history)
    if not _get_storage_retry():
        return result
    for attempt in range(1, len(RECOVERY_DELAYS_SECONDS) + 1):
        if _busy_but_stopped(child, result):
            return _interrupted(child, result)
        if not is_storage_busy(result) or result.get("interrupted") or not result.get("messages"):
            return result
        delay = recovery_delay_seconds(attempt)
        logger.warning("Subagent %s: session storage busy; retrying the turn in place (attempt %d/%d) after %ds",
                       getattr(child, "session_id", None), attempt, len(RECOVERY_DELAYS_SECONDS), int(delay))
        _wait(child, delay)
        if _stopped(child):
            return _interrupted(child, result)
        if not persist_pending_transcript(child, result["messages"], conversation_history):
            logger.warning("Subagent %s: the stopped turn could not be saved (attempt %d/%d); no model call made",
                           getattr(child, "session_id", None), attempt, len(RECOVERY_DELAYS_SECONDS))
            continue
        if _stopped(child):  # that write can wait out a held lock for minutes
            return _interrupted(child, result)
        nudge = _nudge(child, attempt, result.get("pending_steer"))
        result = _joined(result, child.run_conversation(
            user_message=nudge, **turn, conversation_history=result["messages"]))
    return _interrupted(child, result) if _busy_but_stopped(child, result) else result
