"""``/boomerang <task>`` typed while the session is mid-turn (t_26333472, owner 2026-12-09; rebuilt t_3ad2af5a).

The idle command is a skill turn whose model calls delegate_task; mid-turn there is no turn to spare,
so this handler is the caller. It cuts the busy parent at its last finished turn with the wake's cut
(``kanban_boomerang_wake._busy_fork_parent``, hermes-agent#793/#816) and starts ONE background fork
from that view. The shape (hermes-agent#858's direct call, t_3ad2af5a), in this order:

1. tool grant: the live agent's model could call delegate_task right now;
2. the turn gates: every gate the same message meets on its way to a turn when the session is idle
   and that the busy fast path skips (``_turn_gates``), each called, each able only to refuse;
3. ONE pre_tool_call hook pass that can only block: a block or an approve directive is a refusal
   line; modified arguments are never read; nothing here can wait on a person;
4. the grant, the turn state and the turn gates are read again after the hooks returned, and the
   turn the hooks judged must still be the live one;
5. the DIRECT delegate_task call with the inheritance fixed here (fork, background), never through
   the model's tool dispatch, so no tool_request middleware and no result transform touch it;
6. the reply is written from the raw dispatch result.

The child is an ordinary async delegation: its result returns through the same completion queue as
every background result. The running turn is never touched and nothing waits. A redelivery of a
message that already started (or may have started) a child gets that first reply and starts nothing.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import uuid
from collections import OrderedDict
from typing import Any, Optional

logger = logging.getLogger(__name__)

_STARTED = ("/boomerang started as a fork from the last finished turn{hidden}; its result returns here "
            "when it finishes. delegation {did}")
_HIDDEN = " (the turn in flight is not visible to it)"
_NEEDS_APPROVAL = "needs approval; send /boomerang when the turn has ended"
_NO_DELEGATE = "this session cannot call delegate_task"
_DRAINING = "the gateway is paused for maintenance and is not starting new work"
_HOOKS_FAILED = "the pre_tool_call hook pass failed"
_TURN_CHANGED = "the turn changed before the child could start; send it again"
_COMMAND_HOOK = "a command:boomerang hook handled it"
# (session key, platform message id) -> the first reply's future; per runner, oldest dropped past this.
_SEEN_MAX = 256
# Written when we cannot tell from the dispatch whether a child started: never "not started".
_UNKNOWN = ("/boomerang: the dispatch {what}; a child may have started. Check the running "
            "delegations before you send it again. The running turn is unchanged.")


def refusal(why: str) -> str:
    return f"/boomerang: not started; {str(why).rstrip('.')}. The running turn is unchanged."


def _admission_refusal(runner: Any) -> Optional[str]:
    """The two checks other new work meets at gateway/run_inbound.py (the external drain flag and the
    checkout admission gate), read here, not copied. None = admitted."""
    if getattr(runner, "_external_drain_active", False):
        return _DRAINING
    gate_fn = getattr(runner, "_checkout_admission_gate", None)
    gate = gate_fn() if callable(gate_fn) else None
    if gate is not None and gate.check(internal=False) is not None:
        return _DRAINING
    return None


async def _turn_gates(runner: Any, event: Any, source: Any, quick_key: str, *, command_hooks: bool) -> Optional[str]:
    """The gates the busy fast path skips and the same message meets on its way to a turn when the
    session is idle (gateway/run_inbound.py), in the idle order, each one CALLED and able only to
    refuse. None = every gate admits. Ingress, authorisation and slash access run before the busy
    split and are not repeated here.

    ``command_hooks``: the ``command:boomerang`` hooks run on the first call only; a second pass
    would show one message to the hooks twice. A hook's ``deny`` or ``handled`` refuses (at idle
    neither starts a turn); a ``rewrite`` is ignored. They get a copy of the event, so a rewrite
    never reaches the real one.
    """
    from agent.estop import paused_reply
    from agent.i18n import t

    notice = paused_reply()   # the emergency pause, without the gate's control-verb exemption
    if notice is not None:
        return notice
    if command_hooks:
        command = event.get_command() or "boomerang"
        handled, result, _ = await runner._hm_command_hooks(  # noqa: SLF001
            copy.copy(event), source, quick_key, command, "boomerang")
        if handled:
            return result or _COMMAND_HOOK
    if getattr(runner, "_draining", False):   # the restart drain, as idle meets it
        return t("gateway.busy.drain_rejected_new_work", action=runner._status_action_gerund())  # noqa: SLF001
    # The boomerang skill disabled on this platform: idle replies and starts no turn. Off the turn pool.
    skill_reply = await asyncio.to_thread(
        runner._hm_skill_slash_rewrite, copy.copy(event), source, quick_key, "boomerang")  # noqa: SLF001
    if skill_reply:
        return skill_reply
    if await asyncio.to_thread(runner._is_telegram_topic_root_lobby, source):  # noqa: SLF001
        return runner._telegram_topic_root_lobby_message()  # noqa: SLF001
    return _admission_refusal(runner)


def _turn_binding(runner: Any, agent: Any, quick_key: str) -> tuple:
    """What identifies the turn a hook pass judged: the live agent, its turn id, the run generation."""
    gen_fn = getattr(runner, "_current_session_run_generation", None)
    return agent, getattr(agent, "_current_turn_id", None), gen_fn(quick_key) if callable(gen_fn) else None


def _same_turn(now: tuple, judged: tuple) -> bool:
    return now[0] is judged[0] and now[1:] == judged[1:]


def _grant_refusal(agent: Any) -> Optional[str]:
    """The model path's own check: the LIVE agent's executable names (not the cut view copied from it)."""
    from agent.turn_tool_validation import executable_tool_names

    return None if "delegate_task" in executable_tool_names(agent) else _NO_DELEGATE


def _hook_pass(agent: Any, task: str, call_id: str) -> Optional[str]:
    """ONE pre_tool_call pass that can only block. Returns the refusal reason or None.

    Reads only the directive's action and message: ``block`` -> its line, ``approve`` -> the
    needs-approval line. ``modified_args`` is never read, and the approval gate
    (``_resolve_block_from_details`` -> ``request_tool_approval``) is never reached, so an approve
    directive cannot hold this handler on a person. A raise is a refusal (no child)."""
    from hermes_cli.plugins import _get_pre_tool_call_directive_details

    seen = {"goal": task, "inherit_context": True, "inherit_mode": "fork"}
    try:
        details = _get_pre_tool_call_directive_details(
            "delegate_task", seen, task_id="", session_id=getattr(agent, "session_id", "") or "",
            tool_call_id=call_id, turn_id=getattr(agent, "_current_turn_id", "") or "",
            api_request_id=getattr(agent, "_current_api_request_id", "") or "", middleware_trace=[])
    except Exception:
        logger.exception("busy /boomerang hook pass failed (call %s)", call_id)
        return _HOOKS_FAILED
    if details.action == "block":
        return str(details.message or "a pre_tool_call hook refused it")
    if details.action == "approve":
        return _NEEDS_APPROVAL
    return None


def _dispatch(runner: Any, parent: Any, task: str, event: Any, source: Any, quick_key: str) -> tuple:
    """``(raw_result | None, refusal_reason | None)``. Blocking; runs off the turn pool (asyncio.to_thread,
    which copies the context) with the same session binding a turn makes, so delegate_task routes the
    result to this session."""
    from gateway.session_context import clear_session_vars, session_history_delivery_supported
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from tools.async_delegation import _current_origin_session_id
    from tools.delegate_tool import delegate_task
    from tools.delegate_tool_child_run import DETACHED_FROM_PARENT_TURN
    from tools.delegate_tool_dispatch import _resolve_async_wake_sid
    from tools.delegate_tool_fork import FORK_REFUSAL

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
        try:
            with runner._profile_scope_for_source(source):  # noqa: SLF001
                # Direct call; the inheritance is fixed here, never taken from a hook or middleware.
                raw = delegate_task(goal=task, parent_agent=parent, inherit_context=True,
                                    inherit_mode="fork", background=True)
        finally:
            FORK_REFUSAL.reset(holder)
            DETACHED_FROM_PARENT_TURN.reset(detached)
        return raw, (refused[0] if refused else None)
    finally:
        reset_current_session_key(key_token)
        clear_session_vars(tokens)


def _live(runner: Any, quick_key: str) -> tuple:
    """``(agent, busy, refusal_reason)`` for the session right now: turn state, then the grant."""
    from gateway.kanban_boomerang_wake import _live_agent
    from tools.delegate_tool_fork import REFUSAL_REASONS

    agent, busy = _live_agent(runner, quick_key)
    if agent is None:   # the pending sentinel: the turn is still starting
        return None, busy, REFUSAL_REASONS["turn_complete"]
    return agent, busy, _grant_refusal(agent)


async def busy_boomerang(runner: Any, event: Any, quick_key: str, source: Any) -> str:
    from hermes_cli.boomerang_command import USAGE, parse_boomerang_args

    try:
        _, task = parse_boomerang_args(event.get_command_args())
    except ValueError as exc:
        return str(exc)
    if not task:
        return USAGE
    mid = getattr(event, "message_id", None)
    if not mid:
        return (await _start(runner, event, quick_key, source, task))[0]
    # One platform message starts at most one child: a redelivery (or a concurrent duplicate) of a
    # message already handled here gets the first reply. Only a refusal is forgotten, so a later
    # redelivery of a refused message is judged afresh.
    seen = getattr(runner, "_busy_boomerang_seen", None)
    if seen is None:
        seen = runner._busy_boomerang_seen = OrderedDict()
    key = (quick_key, str(mid))
    prior = seen.get(key)
    if prior is not None:
        return await asyncio.shield(prior)
    first = asyncio.get_running_loop().create_future()
    seen[key] = first
    while len(seen) > _SEEN_MAX:
        seen.popitem(last=False)
    reply, keep = _UNKNOWN.format(what="was interrupted"), True
    try:
        reply, keep = await _start(runner, event, quick_key, source, task)
        return reply
    finally:
        first.set_result(reply)
        if not keep and seen.get(key) is first:
            del seen[key]


async def _start(runner: Any, event: Any, quick_key: str, source: Any, task: str) -> tuple:
    """``(reply, keep)``: keep = a child started or may have started (the reply is remembered)."""
    from gateway.kanban_boomerang_wake import _busy_fork_parent
    from tools.delegate_tool_fork import REFUSAL_REASONS

    # 1 + 2: grant and the turn gates, before anything else runs.
    agent, _, why = _live(runner, quick_key)
    why = why or await _turn_gates(runner, event, source, quick_key, command_hooks=True)
    if why:
        return refusal(why), False
    # 3: one hook pass, off the loop (a hook may be a subprocess), never a wait on a person.
    judged = _turn_binding(runner, agent, quick_key)
    call_id = f"busy-boomerang-{uuid.uuid4().hex[:12]}"
    why = await asyncio.to_thread(_hook_pass, agent, task, call_id)
    if why:
        return refusal(why), False
    # 4: the hooks took time; the turn gates again (without the command hooks), then, with no await
    # in between, the turn state and the grant, and the turn the hooks judged must be the live one.
    why = await _turn_gates(runner, event, source, quick_key, command_hooks=False)
    if why:
        return refusal(why), False
    agent, busy, why = _live(runner, quick_key)
    if not why and not _same_turn(_turn_binding(runner, agent, quick_key), judged):
        why = _TURN_CHANGED
    if why:
        return refusal(why), False
    parent = await asyncio.to_thread(_busy_fork_parent, agent) if busy else agent
    if parent is None:
        return refusal(REFUSAL_REASONS["turn_complete"]), False
    live, _, _ = _live(runner, quick_key)   # the cut took time too
    if not _same_turn(_turn_binding(runner, live, quick_key), judged):
        return refusal(_TURN_CHANGED), False
    # 5: the direct call, off the turn pool: a capped turn pool full of running turns must not hold it.
    try:
        raw, reason = await asyncio.to_thread(_dispatch, runner, parent, task, event, source, quick_key)
    except Exception:
        # The exception text can name local paths; it goes to the log, never to the chat. It may have
        # been raised after the child was registered, so the line does not say nothing started.
        logger.exception("busy /boomerang dispatch failed (session %s)", quick_key)
        return _UNKNOWN.format(what="failed with an error (logged)"), True
    # 6: the reply from the raw result.
    if reason:   # the fork was refused before any child was built (FORK_REFUSAL)
        return refusal(REFUSAL_REASONS.get(str(reason).split(":", 1)[0], reason)), False
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        data = None
    if isinstance(data, dict) and data.get("status") == "dispatched":
        hidden = _HIDDEN if getattr(parent, "_fork_turn_in_flight", False) is True else ""
        return _STARTED.format(hidden=hidden, did=data.get("delegation_id") or "-"), True
    if isinstance(data, dict) and data.get("error") and not data.get("delegation_id"):
        return refusal(str(data["error"])), False   # delegate_task's own refusal (pool full, admission)
    logger.warning("busy /boomerang: unexpected dispatch result (session %s): %.300r", quick_key, raw)
    return _UNKNOWN.format(what="returned an unexpected result (logged)"), True
