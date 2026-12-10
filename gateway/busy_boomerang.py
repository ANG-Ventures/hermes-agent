"""``/boomerang <task>`` typed while the session is mid-turn (t_26333472, owner 2026-12-09).

The idle command is a skill turn whose model calls delegate_task; mid-turn there is no turn to spare,
so this handler is the caller. It cuts the busy parent at its last finished turn with the wake's cut
(``kanban_boomerang_wake._busy_fork_parent``, hermes-agent#793/#816) and dispatches ONE background
fork from that view, exactly as the model's call would: the child is an ordinary async delegation and
its result returns through the same completion queue as every background result. The running turn
is never touched, nothing waits, and a parent that cannot be forked gets one refusal line.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)

_STARTED = "/boomerang started from the last finished turn{hidden}; its result returns here when it finishes. delegation {did}"
_HIDDEN = " (the turn in flight is not visible to it)"
_NEEDS_APPROVAL = "needs approval; send /boomerang when the turn has ended"
_NO_DELEGATE = "this session cannot call delegate_task"


def refusal(why: str) -> str:
    return f"/boomerang: not started; {str(why).rstrip('.')}. The running turn is unchanged."


def _dispatch(runner: Any, parent: Any, task: str, event: Any, source: Any, quick_key: str) -> tuple:
    """``(raw_result | None, refusal_reason | None)``. Blocking; runs off the turn pool (asyncio.to_thread,
    which copies the context) with the same session binding a turn makes, so delegate_task routes the
    result to this session."""
    from agent.agent_runtime_helpers import invoke_tool
    from gateway.session_context import clear_session_vars, session_history_delivery_supported
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from tools.async_delegation import _current_origin_session_id
    from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN
    from tools.delegate_tool_dispatch import _resolve_async_wake_sid
    from tools.delegate_tool_fork import FORK_REFUSAL
    from hermes_cli.plugins import NO_HUMAN_WAIT_CALL

    tokens = runner._set_session_vars_for_source(  # noqa: SLF001
        source=source, session_key=quick_key, session_id=getattr(parent, "session_id", None),
        message_id=getattr(event, "message_id", None))
    key_token = set_current_session_key(quick_key)
    try:
        # The predicate delegate_task itself reads, in this same context: with no async delivery it
        # would join the child inline and hold this reply for the child's whole run. Refuse instead.
        if _resolve_async_wake_sid(_current_origin_session_id(), session_history_delivery_supported()) is None:
            return None, "this chat cannot receive a background result"
        refused: list = []
        detached = DETACHED_FROM_PARENT_TURN.set(parent)   # never one of the running turn's children
        holder = FORK_REFUSAL.set(refused)
        call_id = f"busy-boomerang-{uuid.uuid4().hex[:12]}"
        # A hook's approve directive on this call is a refusal line, never a wait on a person:
        # the busy handler holds the platform's update handler (Telegram) while it runs.
        no_wait = NO_HUMAN_WAIT_CALL.set((call_id, _NEEDS_APPROVAL))
        try:
            with runner._profile_scope_for_source(source):  # noqa: SLF001
                # The model's own dispatch (t_a0ad6529): tool_request middleware, every pre_tool_call
                # hook (a refusal returns {"error": <its line>} and no child), then the same
                # _dispatch_delegate_task a model-issued call reaches (top level: background).
                raw = invoke_tool(parent, "delegate_task",
                                  {"goal": task, "inherit_context": True, "inherit_mode": "fork"},
                                  str(uuid.uuid4()), call_id)
        finally:
            NO_HUMAN_WAIT_CALL.reset(no_wait)
            FORK_REFUSAL.reset(holder)
            DETACHED_FROM_PARENT_TURN.reset(detached)
        return raw, (refused[0] if refused else None)
    finally:
        reset_current_session_key(key_token)
        clear_session_vars(tokens)


async def busy_boomerang(runner: Any, event: Any, quick_key: str, source: Any) -> str:
    from agent.turn_tool_validation import executable_tool_names
    from gateway.kanban_boomerang_wake import _busy_fork_parent, _live_agent
    from tools.delegate_tool_fork import REFUSAL_REASONS
    from hermes_cli.boomerang_command import USAGE, parse_boomerang_args

    try:
        _, task = parse_boomerang_args(event.get_command_args())
    except ValueError as exc:
        return str(exc)
    if not task:
        return USAGE
    no_turn = REFUSAL_REASONS["turn_complete"]
    agent, busy = _live_agent(runner, quick_key)
    if agent is None:   # the pending sentinel: the turn is still starting
        return refusal(no_turn)
    # The child starts only if this session's model could call delegate_task right now: the LIVE
    # agent's executable names (the model path's check), not the cut view copied from it.
    if "delegate_task" not in executable_tool_names(agent):
        return refusal(_NO_DELEGATE)
    parent = await asyncio.to_thread(_busy_fork_parent, agent) if busy else agent
    if parent is None:
        return refusal(no_turn)
    try:
        # Off the turn pool: a capped turn pool full of running turns must not hold this reply.
        raw, reason = await asyncio.to_thread(_dispatch, runner, parent, task, event, source, quick_key)
    except Exception:
        # The exception text can name local paths; it goes to the log, never to the chat.
        logger.exception("busy /boomerang dispatch failed (session %s)", quick_key)
        return refusal("the dispatch failed")
    if reason:
        return refusal(REFUSAL_REASONS.get(str(reason).split(":", 1)[0], reason))
    try:
        data = json.loads(raw) if isinstance(raw, str) else {}
    except ValueError:
        data = {}
    if data.get("status") != "dispatched":
        return refusal(str(data.get("error") or "the background pool did not take it"))
    hidden = _HIDDEN if getattr(parent, "_fork_turn_in_flight", False) is True else ""
    return _STARTED.format(hidden=hidden, did=data.get("delegation_id") or "-")
