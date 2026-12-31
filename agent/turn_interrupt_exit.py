"""Shared turn-exit and interruptible-backoff helpers for the turn loop.

Leaf module every caller imports directly, so interrupt handling, and what an exit that skips
``finalize_turn`` owes an unread steer (``save_unfinalized_turn`` / ``unfinalized_result``), live in one
place without an import cycle between the recovery and overflow modules.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Optional

from agent import turn_retry_receipt
from agent.message_sanitization import close_interrupted_tool_sequence
from agent.turn_retry_state import TurnRetryState

if TYPE_CHECKING:
    from agent.interrupt_control import TurnEndSettlement

# Steer lifecycle lines share this logger so they reach gateway.log, which keeps days (fork).
_inbox_logger = logging.getLogger("gateway.inbox_log")

COMPRESSION_RETRY_PAUSE_S = 2.0
_SLEEP_SLICE_S = 0.2
_TOUCH_EVERY_SLICES = 150  # ~30 s of slices between inactivity-monitor touches


def is_interrupt_requested(agent: Any) -> bool:
    """Strict ``True`` check for the declared ``agent._interrupt_requested`` field, so a ``MagicMock``
    double's truthy auto-attribute never reads as interrupted."""
    return agent._interrupt_requested is True


def _steer_wiped_log_args(agent: Any, abort_message: str) -> Optional[tuple]:
    """Arguments of the one WARNING for an unread steer the user's Stop is about to drop, so the loss
    can be counted; ``None`` when no steer waits. Counts and length only, no text. Read before the
    settlement clears the buffer and the reason. Any error is swallowed; control flow is unchanged."""
    try:
        text = getattr(agent, "_pending_steer", None)
        if not isinstance(text, str) or not text:
            return None
        entries = getattr(agent, "_gateway_steer_entries", None)
        count = len(entries) if isinstance(entries, list) and entries else text.count("\n") + 1
        return (
            "steer_wiped_on_abort session=%s reason=%s steers=%d chars=%d where=%s",
            getattr(agent, "session_id", None), getattr(agent, "_tool_interrupt_reason", None),
            count, len(text), abort_message,
        )
    except Exception:
        return None


def save_unfinalized_turn(agent: Any, messages: list[dict[str, Any]], conversation_history: Any) -> None:
    """``_persist_session`` for an exit that skips ``finalize_turn``: a steer row no request carried goes back
    to the buffer first, or it is saved, and its ticket reads, as sent."""
    from agent.interrupt_control import take_back_undispatched_steers
    take_back_undispatched_steers(agent, messages)
    agent._persist_session(messages, conversation_history)


def unfinalized_result(agent: Any, messages: list[dict[str, Any]], result: dict[str, Any]) -> dict[str, Any]:
    """``result`` for a turn that ends without ``finalize_turn``. Every such exit builds its result through this
    (``tests/agent/test_unfinalized_turn_exits.py`` refuses one that does not): an unread steer leaves
    ``messages``, a plain one is named in ``pending_steer`` and a ticketed one stays withdrawable. Steering
    closes, so a later steer is refused and its surface queues it. With no steer waiting, a pending interrupt
    is left as it is. Call it only where the turn really ends: a result dropped later loses the steer."""
    from agent.interrupt_control import InterruptControlMixin, take_back_undispatched_steers
    take_back_undispatched_steers(agent, messages)
    if isinstance(agent, InterruptControlMixin):  # a stand-in has no steering
        agent._close_steer()
    if isinstance(vars(agent).get("_pending_steer"), str):
        from agent.turn_finalizer import _settle_leftover_steer
        _settle_leftover_steer(agent, result)
    return result


def abort_turn_on_interrupt(
    agent: Any, messages: list[dict[str, Any]], conversation_history: Any, api_call_count: int, *,
    abort_message: str, interrupt_text: str,
) -> dict[str, Any]:
    """Announce ``abort_message``, close any open tool sequence with ``interrupt_text``,
    persist, clear the interrupt and return the ``interrupted`` result dict (with a leftover
    ``pending_steer`` unless the interrupt is the user's own Stop)."""
    agent._vprint(f"{agent.log_prefix}⚡ {abort_message}", force=True, diagnostic=True)
    # Empty-response recovery can leave a synthetic assistant+nudge pair after an
    # already-executed tool result. Strip only that request-local scaffold before
    # closing, so this exit owner can persist its specific interrupt reason.
    agent._drop_trailing_empty_response_scaffolding(messages)
    from agent.interrupt_control import take_back_undispatched_steers
    take_back_undispatched_steers(agent, messages)
    close_interrupted_tool_sequence(messages, interrupt_text, stopped=True)
    from agent.turn_usage import flush_pending_moa_usage
    flush_pending_moa_usage(agent, interrupt=True)
    save_unfinalized_turn(agent, messages, conversation_history)
    result = {  # steer-exit: exempt -- settle_turn_end below, steer or not
        "final_response": interrupt_text, "messages": messages, "api_calls": api_call_count,
        "completed": False, "interrupted": True,
    }
    # Only the user's own Stop drops a pending steer (hard-cancel semantics). Any other interrupt
    # (an incoming message, a watchdog) ends the turn the way the finalizer does: a ticketless
    # steer is handed back as the next user turn and a ticketed transfer stays buffered for its
    # owner to withdraw. This exit never reaches the finalizer, so the hand-back happens here.
    _wiped = _steer_wiped_log_args(agent, abort_message)
    settlement = settle_turn_end(agent)
    if _wiped is not None and settlement.user_stop is True:
        _inbox_logger.warning(*_wiped)
    _leftover_steer = settlement.leftover
    if _leftover_steer:
        result["pending_steer"] = _leftover_steer
    return result


def settle_turn_end(agent: Any) -> TurnEndSettlement:
    """Settle a turn's interrupt and leftover steer (``settle_turn_end_steer``) at either turn-end exit (this
    module's interrupt exit, the finalizer). The person's Stop also ends the route's open provider outage."""
    from agent.interrupt_control import settle_turn_end_steer
    settlement = settle_turn_end_steer(agent)
    if settlement.user_stop:
        from agent.provider_outage_budget import close_on_user_stop
        close_on_user_stop(agent)
    return settlement


def end_turn_on_interrupt(
    agent: Any, _retry: Optional[TurnRetryState], *, messages: list[dict[str, Any]],
    conversation_history: Any, api_call_count: int, abort_message: str, interrupt_text: str,
) -> Optional[dict[str, Any]]:
    """A pending interrupt's exit: ``None`` with ``_retry.restart_with_redirected_messages`` armed
    when it carries a redirect, else the ``interrupted`` result dict."""
    if _retry is not None and agent.clear_interrupt(preserve_redirect=True):
        from agent.turn_usage import flush_pending_moa_usage
        flush_pending_moa_usage(agent, interrupt=True)
        _retry.restart_with_redirected_messages = True
        return None
    return abort_turn_on_interrupt(
        agent, messages, conversation_history, api_call_count,
        abort_message=abort_message, interrupt_text=interrupt_text,
    )


def end_turn_on_compression_interrupt(
    agent: Any, _retry: Optional[TurnRetryState], *, messages: list[dict[str, Any]],
    conversation_history: Any, api_call_count: int,
) -> Optional[dict[str, Any]]:
    """``end_turn_on_interrupt`` for a Stop that landed while overflow recovery compacted or shrank
    the request: a pass cut short proves nothing about the history, so the turn ends interrupted."""
    return end_turn_on_interrupt(
        agent, _retry, messages=messages, conversation_history=conversation_history,
        api_call_count=api_call_count,
        abort_message="Interrupt detected while reducing an oversized request, aborting.",
        interrupt_text="Operation interrupted: reducing the request after the provider rejected its size.",
    )


def interruptible_backoff_sleep(
    agent: Any, wait_time: float, _retry: Optional[TurnRetryState], *,
    messages: list[dict[str, Any]], conversation_history: Any, api_call_count: int,
    abort_message: str, interrupt_text: str, activity_label: str,
) -> Optional[dict[str, Any]]:
    """Sleep ``wait_time`` in 200 ms slices so interrupts are honoured promptly, touching
    activity every ~30 s so the gateway's inactivity monitor knows we are alive. Returns
    ``end_turn_on_interrupt``'s verdict on interrupt (a zero wait still honours a pending Stop),
    else ``None``."""
    started = time.time()
    sleep_end = started + wait_time
    _touch_counter = 0
    while True:
        if is_interrupt_requested(agent):
            turn_retry_receipt.note_attempt(agent, "provider_delay", waited_s=time.time() - started)
            stopped = end_turn_on_interrupt(
                agent, _retry, messages=messages, conversation_history=conversation_history,
                api_call_count=api_call_count, abort_message=abort_message, interrupt_text=interrupt_text,
            )
            if stopped is not None:
                turn_retry_receipt.resolve(agent, "provider_delay", turn_retry_receipt.STOPPED)
            return stopped
        if time.time() >= sleep_end:
            turn_retry_receipt.note_attempt(agent, "provider_delay", waited_s=time.time() - started)
            break
        time.sleep(_SLEEP_SLICE_S)
        _touch_counter += 1
        if _touch_counter % _TOUCH_EVERY_SLICES == 0:
            agent._touch_activity(f"{activity_label}, {int(sleep_end - time.time())}s remaining")
    # A long wait can outlive a short-lived credential (the free tier's JWT lives 15 minutes), and
    # the per-iteration pre-expiry adoption does not run between retries.
    agent._adopt_nous_key_before_expiry()
    return None


def restart_after_compression(
    agent: Any, _retry: TurnRetryState, *, messages: list[dict[str, Any]], conversation_history: Any,
    api_call_count: int,
) -> Optional[dict[str, Any]]:
    """Pause briefly, then arm the compressed-request restart. A Stop ends the pause at once with
    the ``interrupted`` result; a pending redirect arms its own restart instead."""
    stopped = interruptible_backoff_sleep(
        agent, COMPRESSION_RETRY_PAUSE_S, _retry, messages=messages,
        conversation_history=conversation_history, api_call_count=api_call_count,
        abort_message="Interrupt detected during compression retry pause, aborting.",
        interrupt_text="Operation interrupted: waiting to retry after context compression.",
        activity_label="Waiting to retry after context compression",
    )
    if stopped is not None:
        return stopped
    if not _retry.restart_with_redirected_messages:
        _retry.restart_with_compressed_messages = True
    return None
