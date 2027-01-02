"""The provider call for the conversation turn's retry loop: ``nous_rate_limit_guard`` (skip
the attempt while another session's Nous Portal rate limit is active), ``perform_api_call``
(streaming decision, MoA prepared-request handshake, LLM execution middleware wrapper, the
redirect ``_model_request_active`` bracket and the response-vs-redirect crossing check) and
``handle_api_interrupt`` (``InterruptedError`` mid-call). Nothing here imports
``agent.conversation_loop`` at module level (cycle).
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import logging
import time
from typing import Any, Dict, Optional

from agent.error_classifier import FailoverReason
from agent.interrupt_control import note_model_dispatch
from agent.agent_runtime_helpers_placeholders import hidden_interrupt_placeholder_row
from agent.message_metadata import append_message
from agent.repetition_guard import REPETITION_LOOP_INTERRUPTED, is_runaway_repetition
from agent.stream_diag import bind_turn_trace, note_model_call_started
from agent.turn_failure_copy import site_copy, stamp_failure
from agent.turn_interrupt_exit import save_unfinalized_turn, unfinalized_result
from agent.turn_usage import flush_pending_moa_usage, record_response_usage

logger = logging.getLogger("agent.conversation_loop")


def stop_thinking_spinner(agent: Any, thinking_spinner: Any) -> None:
    """Stop the spinner silently and clear the thinking callback; returns ``None`` so
    callers can rebind ``thinking_spinner = stop_thinking_spinner(agent, thinking_spinner)``."""
    if thinking_spinner:
        thinking_spinner.stop("")
    if agent.thinking_callback:
        agent.thinking_callback("")


@dataclass
class ApiCallVerdict:
    """``action``: ``"fallthrough"`` (``response`` is ready for verification) or ``"break"``
    (a redirect crossed the response — rebuild armed on ``_retry`` or ``interrupted``)."""

    action: str
    response: Any
    thinking_spinner: Any
    interrupted: Any
    # Fork (Blackbox): the route that served this call, captured at dispatch (t_0c5c3822).
    _call_route: Any = None
    _dispatched_pressure: int = 0


def _dispatched_prompt_pressure(agent: Any, request: dict) -> int:
    """Local trigger pressure for the provider payload, not the pre-middleware transcript."""
    from agent.context_engine import trigger_compare_tokens_for
    from agent.model_metadata import estimate_request_tokens_rough

    try:
        # SDK extra_body overrides typed request fields on the wire.
        extra = request.get("extra_body")
        if isinstance(extra, dict):
            request = {**request, **extra}
        if agent.api_mode == "codex_responses":
            messages = request.get("input")
            system = request.get("instructions")
        elif agent.api_mode in ("chat_completions", "anthropic_messages"):
            messages = request.get("messages")
            system = request.get("system")
        else:
            return 0  # no comparable estimate for this wire shape
        if not isinstance(messages, list):
            return 0
        if isinstance(system, list):
            messages = [{"role": "system", "content": system}, *messages]
            system = None
        rough = estimate_request_tokens_rough(
            messages, system_prompt=system or "", tools=request.get("tools"),
        )
        return trigger_compare_tokens_for(agent.context_compressor, rough, messages)
    except Exception:
        logger.debug("Dispatched prompt estimate unavailable", exc_info=True)
        return 0


def _should_stream(agent: Any) -> bool:
    """Prefer streaming for liveness even without display consumers. Process providers
    must opt in; ACP transports and explicit session/provider disables stay non-streaming."""
    if getattr(agent, "_disable_streaming", False):
        return False
    _base = str(agent.base_url or "").lower()
    if _base.startswith(("acp://", "acp+tcp://")):
        return False
    from providers import get_provider_profile
    from hermes_cli.runtime_provider_backends import _is_external_process_provider

    profile = get_provider_profile(agent.provider)
    streaming = getattr(profile, "supports_streaming", None)
    if streaming is False:
        return False
    if _is_external_process_provider(agent.provider) and streaming is not True:
        return False
    if not agent._has_stream_consumers():
        if agent.provider == "moa":
            return False
        from unittest.mock import Mock
        if isinstance(getattr(agent, "client", None), Mock):
            return False
    return True


def perform_api_call(
    agent: Any, *, api_kwargs: Any, _original_api_kwargs: Any, _llm_middleware_trace: Any,
    _moa_prepared_request: Any, _retry: Any, thinking_spinner: Any, retry_count: Any,
    api_call_count: Any, api_request_id: Any, effective_task_id: Any, turn_id: Any,
    interrupted: Any, _turn_calls: Any = None, messages: Any = None, conversation_history: Any = None,
) -> ApiCallVerdict:
    """Issue the request (see ``_should_stream`` for the streaming decision)."""
    response = None
    from agent.chat_completion_helpers import _dispatch_route_snapshot
    from agent.dispatch_route import built_request, sent_route
    from agent.conversation_loop import _settle_unaccepted_billed_responses

    # Price at the route that SERVES this call: captured at dispatch, never read back from the
    # agent after the call returns (a mid-turn switch would misprice it, t_0c5c3822). The sent
    # ``model`` wins over the agent's when the request carries one.
    _built = built_request(agent, _original_api_kwargs)
    _call_route = sent_route(agent, api_kwargs, _built)
    # A response this dispatch edge does not serve (middleware short-circuit, a cached reply, a raised
    # dispatch) leaves no model a sign grant could bind: never an earlier call's (Prism e306c1d110a0).
    agent._dispatched_model = agent._answered_call = None
    _dispatch_record: dict = {}
    _dispatched_pressure = 0

    def _verdict(action: str) -> ApiCallVerdict:
        return ApiCallVerdict(
            action=action, response=response, thinking_spinner=thinking_spinner,
            interrupted=interrupted, _call_route=_call_route, _dispatched_pressure=_dispatched_pressure,
        )

    # Read here: the wires stamp their first output (``note_first_output``) on worker threads.
    agent._api_turn_trace = bind_turn_trace(agent)  # None for a child conversation

    def _stop_spinner():
        nonlocal thinking_spinner
        thinking_spinner = stop_thinking_spinner(agent, thinking_spinner)

    _use_streaming = _should_stream(agent)
    compressor = getattr(agent, "context_compressor", None)
    verify_compaction = getattr(compressor, "_verify_compaction_cleared_threshold", False) is True

    def _perform_api_call(next_api_kwargs):
        # Execution middleware may replace the payload after the regular request preflight:
        # re-check the byte cap at the terminal edge so the measured object is exactly what the
        # SDK receives (fork request-body budget; raises RequestBodyBudgetExceeded).
        from agent.turn_body_budget import terminal_request_body

        next_api_kwargs = terminal_request_body(agent, next_api_kwargs)
        if agent.api_mode == "codex_responses":
            from agent.codex_responses_adapter import drops_replay_item_ids

            next_api_kwargs = agent._get_transport().preflight_kwargs(
                next_api_kwargs, allow_stream=False, drop_replay_item_ids=drops_replay_item_ids(agent.base_url),
                sanitize_harmony_tokens=agent._is_codex_backend(),
            )
        # Execution middleware may have re-routed; re-read at the terminal edge.
        _call_route.clear()  # a named entry's billing_provider must not outlive its route
        _call_route.update(sent_route(agent, next_api_kwargs, _built))
        if "_held_sign_grants" in getattr(agent, "__dict__", {}):
            # A signing grant is bound to the model it was minted for: any call on another model
            # revokes it first (t_19c567a8, Prism 6b322f502e4d).
            from tools.delegate_tool_sign_grant import revoke_on_model_drift

            revoke_on_model_drift(agent, _call_route["model"])
        # A ``pre_api_request`` hook can stop the turn. Only the streaming call looks before it sends.
        if agent._interrupt_requested:
            raise InterruptedError("Agent interrupted before API call")
        agent._inflight_request_route = _dispatch_route_snapshot(agent, _call_route)
        # Past here the request may reach the provider: no steer row it carries can be handed back.
        # Not before the byte check above: a request it refuses was never sent.
        note_model_dispatch(agent, messages, conversation_history)
        dispatch_pressure = 0
        if _use_streaming:
            # A managed Relay stream can rewrite the payload inside the transport.
            # In that case the terminal middleware kwargs do not prove headroom.
            if verify_compaction:
                from agent.relay_runtime import get_runtime

                runtime = get_runtime(create=False)
                if runtime is None or not runtime.managed_execution_enabled():
                    dispatch_pressure = _dispatched_prompt_pressure(agent, next_api_kwargs)
            served = agent._interruptible_streaming_api_call(
                next_api_kwargs, on_first_delta=_stop_spinner
            )
        else:
            dispatched_response = None

            def _dispatch(request):
                nonlocal dispatch_pressure, dispatched_response
                pressure = _dispatched_prompt_pressure(agent, request)
                dispatched_response = agent._interruptible_api_call(request)
                dispatch_pressure = pressure
                return dispatched_response

            served = _relay_execute(next_api_kwargs, _dispatch if verify_compaction else agent._interruptible_api_call)
            if served is not dispatched_response:
                dispatch_pressure = 0
        # The model this call was actually served on (middleware may differ from agent.model): a
        # delegation this response produces mints its sign grant against it (Prism c37b9eed0ae3).
        # Recorded with the response it produced; published only if the middleware returns that same
        # object (Prism e306c1d110a0, 30358ce63550).
        _dispatch_record.update(response=served, model=_call_route["model"], pressure=dispatch_pressure)
        return served

    def _relay_execute(next_api_kwargs, dispatch):
        from agent import relay_llm

        return relay_llm.execute(
            next_api_kwargs,
            dispatch,
            session_id=str(agent.session_id or ""),
            name=str(agent.provider or "provider"),
            model_name=str(agent.model or ""),
            metadata={
                "api_mode": agent.api_mode,
                "api_request_id": api_request_id,
                "call_role": relay_llm.model_call_role(agent),
                "retry_count": retry_count,
            },
            defer_logical_completion=True,
        )

    from hermes_cli.middleware import run_llm_execution_middleware

    # A 200 the loop refused/failed over (malformed, refused) was still billed: settle it into the
    # turn ledger before the next dispatch so a retry cannot double-count or drop it.
    if _turn_calls is not None:
        _settle_unaccepted_billed_responses(agent, _turn_calls, turn_id)
    # The ``_model_request_active`` bracket is taken under the redirect lock when one exists,
    # so redirect() can't observe a half-toggled flag.
    _model_request_active = getattr(agent, "_model_request_active", None)
    _redirect_lock = getattr(agent, "_pending_redirect_lock", None)
    _bracket = nullcontext() if _redirect_lock is None else _redirect_lock
    with _bracket:
        if _model_request_active is not None:
            _model_request_active.set()
    _call_start = time.monotonic()
    try:
        response = run_llm_execution_middleware(
            api_kwargs, _perform_api_call, original_request=_original_api_kwargs,
            task_id=effective_task_id, turn_id=turn_id, api_request_id=api_request_id,
            session_id=agent.session_id or "", platform=agent.platform or "", model=agent.model,
            provider=agent.provider, base_url=agent.base_url, api_mode=agent.api_mode,
            api_call_count=api_call_count, middleware_trace=list(_llm_middleware_trace),
        )
        note_model_dispatch(agent)  # a middleware's own reply (no dispatch above) answers the steer rows too
        note_model_call_started(agent)  # ... and the child has its answer: it is not stuck before its first call
    finally:
        agent._inflight_request_route = None
        with _bracket:
            if _model_request_active is not None:
                _model_request_active.clear()
            _redirect_crossed_response = (
                bool(agent._pending_redirect) if _redirect_lock is not None
                else agent._has_pending_redirect()
            )
    if _redirect_crossed_response:
        # Response and redirect can cross threads: stop the spinner first, then book the
        # completed attempt in the session ledger (without mutating context) before
        # discarding it; billing failures must never drop the pending redirect.
        thinking_spinner = stop_thinking_spinner(agent, thinking_spinner)
        if response is not None:
            from agent.interrupt_control import note_model_response
            note_model_response(agent)
            try:
                record_response_usage(
                    agent, response, messages=[], api_call_count=api_call_count,
                    api_duration=time.monotonic() - _call_start,
                    compression_attempts=0, max_compression_attempts=0, accepted=False,
                    # Fork: the rejected call stays in the turn rollup, priced at its dispatch route.
                    turn_calls=_turn_calls, call_route=_call_route, turn_id=turn_id,
                )
            except Exception:
                logger.debug("Redirected response usage accounting failed", exc_info=True)
        if agent.clear_interrupt(preserve_redirect=True):
            _retry.restart_with_redirected_messages = True
        else:
            interrupted = True
        return _verdict("break")
    # A cached/replacement response the middleware returned in place of the dispatched one has no
    # known model, so it stays None and a mint from it is refused (Prism 30358ce63550).
    if _dispatch_record and response is _dispatch_record["response"]:
        agent._dispatched_model = _dispatch_record["model"]
        _dispatched_pressure = _dispatch_record["pressure"]
    # The model answered a request carrying every steer injected so far: only now are they delivered
    # (fork #1585/#1595, I1). An interrupt that ends the turn before this point leaves them missed.
    from agent.agent_runtime_helpers import note_steer_consumed
    note_steer_consumed(agent)
    return _verdict("fallthrough")


@dataclass
class ApiInterruptVerdict:
    """Always ``action == "break"`` (leave the retry loop): either a redirect restart was
    armed on ``_retry`` or the turn is ``interrupted`` with ``final_response`` set."""

    action: str
    thinking_spinner: Any
    interrupted: Any
    final_response: Any


def handle_api_interrupt(
    agent: Any, *, _retry: Any, thinking_spinner: Any, messages: Any, conversation_history: Any,
    api_start_time: Any, interrupted: Any, final_response: Any,
) -> ApiInterruptVerdict:
    """``InterruptedError`` during the provider call: a pending redirect keeps its correction
    queued for the outer-loop rebuild; otherwise keep any streamed partial text so the next
    turn has a record of the half-finished reply."""
    from agent.conversation_loop import INTERRUPT_WAITING_FOR_MODEL_PREFIX

    thinking_spinner = stop_thinking_spinner(agent, thinking_spinner)
    flush_pending_moa_usage(agent, interrupt=True)
    # redirect() cancelled only this request: keep the correction queued, clear the
    # cancellation bit, let the outer loop rebuild. Never materialize incomplete
    # signed/encrypted reasoning items.
    if agent._has_pending_redirect() and agent.clear_interrupt(preserve_redirect=True):
        _retry.restart_with_redirected_messages = True
        return ApiInterruptVerdict("break", thinking_spinner, interrupted, final_response)
    api_elapsed = time.time() - api_start_time
    agent._vprint(f"{agent.log_prefix}⚡ Interrupted during API call.", force=True)
    interrupted = True
    # A Stop during the empty-response nudge request leaves the synthetic assistant+nudge
    # pair after an executed tool result; strip it so the row appended below follows the tool
    # row (the finalizer then closes the tail with this exit's own reason).
    agent._drop_trailing_empty_response_scaffolding(messages)
    _partial = agent._strip_think_blocks(
        getattr(agent, "_current_streamed_assistant_text", "") or ""
    ).strip()
    if _partial and is_runaway_repetition(_partial):
        # The interrupted row is replayed next turn; looped bytes there re-seed the loop
        # (#112764). Same hidden shape as the redirect placeholder: nothing visible in the
        # transcript, a neutral api_content so the pre-call sanitizer does not re-heal it.
        append_message(messages, {**hidden_interrupt_placeholder_row(), "finish_reason": "interrupted"})
        final_response = REPETITION_LOOP_INTERRUPTED
    elif _partial:
        append_message(messages, {
            "role": "assistant", "content": _partial, "finish_reason": "interrupted",
            "display_metadata": {"interrupted": True},
        })
        final_response = _partial
    else:
        final_response = f"{INTERRUPT_WAITING_FOR_MODEL_PREFIX}{api_elapsed:.1f}s elapsed)."
    agent._persist_session(messages, conversation_history)
    return ApiInterruptVerdict("break", thinking_spinner, interrupted, final_response)


@dataclass
class NousRateGuardVerdict:
    """``action``: ``"fallthrough"`` (no active limit — make the call), ``"break"``
    (fallback armed on ``_retry``) or ``"return"`` (``result``: no fallback available)."""

    action: str
    active_system_prompt: Any
    retry_count: Any
    compression_attempts: Any
    result: Optional[dict[str, Any]] = None


def nous_rate_limit_guard(
    agent: Any, *, _retry: Any, api_messages: Any, messages: Any, conversation_history: Any,
    active_system_prompt: Any, retry_count: Any, compression_attempts: Any, api_call_count: Any,
) -> NousRateGuardVerdict:
    """Skip the call if another session recorded a Nous Portal rate limit: every attempt (incl.
    SDK retries) counts against RPH. Never lets the guard itself break the agent loop."""
    from agent.conversation_loop import _arm_fallback_restart

    def _verdict(action: str, result: Optional[dict[str, Any]] = None) -> NousRateGuardVerdict:
        return NousRateGuardVerdict(
            action=action, active_system_prompt=active_system_prompt, retry_count=retry_count,
            compression_attempts=compression_attempts, result=result,
        )

    if agent.provider == "nous":
        # A gateway ``x-nous-model-switch`` recorded on the previous response moves this session
        # (and the config default, when it still names the free tier's model) before the next call.
        try:
            from hermes_cli.anon_auth import apply_model_switch
            apply_model_switch(agent)
        except Exception:
            pass
        try:
            from agent.nous_rate_guard import (
                active_nous_cooldown, format_remaining as _fmt_nous_remaining
            )
            from hermes_cli import anon_auth
            _anonymous = anon_auth.is_anonymous_agent(agent)
            cooldown = active_nous_cooldown(anonymous=_anonymous)
            if cooldown is not None:
                _nous_remaining = cooldown.reset_at - time.time()
                reset = _fmt_nous_remaining(_nous_remaining)
                if _anonymous and cooldown.trial_used:  # never refills: the sign-in card, no Retry
                    _nous_msg = anon_auth.welcome_refusal_copy({"reason": "free_trial_used"}, in_chat=True)
                    _free_tier = {"kind": "refused", "message": anon_auth.FREE_TRIAL_USED_COPY}
                elif _anonymous:
                    _nous_msg = anon_auth.free_tier_rate_limit_chat()
                    _free_tier = {"kind": "rate_limited", "message": anon_auth.FREE_TIER_RATE_LIMIT_CARD}
                else:
                    _nous_msg = f"Your Nous account has hit its rate limit; it resets in {reset}."
                agent._buffer_vprint(f"⏳ {_nous_msg} Trying fallback...")
                agent._buffer_diagnostic_status(f"⏳ {_nous_msg}")
                # Thread the known reason so the announce says WHY (fork 2026-07-12 reason sweep).
                if agent._try_activate_fallback(reason=FailoverReason.rate_limit):
                    logger.warning("%sNous rate limit recorded (resets in %s) — switched to fallback", agent.log_prefix, reset)
                    active_system_prompt = _arm_fallback_restart(
                        agent, api_messages, active_system_prompt, _retry)
                    retry_count = 0
                    compression_attempts = 0
                    return _verdict("break")
                # No fallback — surface the buffered rate-limit context that led here.
                agent._flush_status_buffer()
                save_unfinalized_turn(agent, messages, conversation_history)
                # The free tier's sentence already says what to do (wait, or sign in); the
                # fallback-provider advice is for an install that runs its own providers.
                return _verdict("return", unfinalized_result(agent, messages, stamp_failure({
                    "final_response": (f"⏳ {_nous_msg}" if _anonymous
                                       else f"⏳ {_nous_msg}\n\n{site_copy('nous_rate_limit')}"),
                    "messages": messages,
                    "api_calls": api_call_count,
                    "completed": False,
                    "failed": True,
                    "error": _nous_msg,
                    # The free tier's card body and its sign-in door (agent/error_surface.py).
                    **({"free_tier": _free_tier} if _anonymous else cooldown.free_plan_fields(agent)),
                }, FailoverReason.rate_limit.value, True)))
        except Exception:
            pass  # Never let rate guard break the agent loop
    return _verdict("fallthrough")


@dataclass
class RefusalBreakerVerdict:
    """``action``: ``"fallthrough"`` (make the call) or ``"return"`` (``result``: the local notice)."""

    action: str
    result: Optional[Dict[str, Any]] = None
    # This turn was let through at half-open: every later call of the same turn goes upstream,
    # so a turn that was sent is never told it was not (Prism a3e314f25b5a).
    refusal_breaker_pass: bool = False


def refusal_breaker_guard(
    agent: Any, *, conversation_history: Any, messages: Any, api_call_count: Any,
    refusal_breaker_pass: bool = False,
) -> RefusalBreakerVerdict:
    """No upstream call once this provider/model refused this session's history twice
    (``agent/refusal_breaker.py``, t_fd224746). Never falls back; never breaks the loop on error."""
    if refusal_breaker_pass:
        return RefusalBreakerVerdict("fallthrough", refusal_breaker_pass=True)
    try:
        from agent import refusal_breaker

        state = refusal_breaker.check(
            getattr(agent, "session_id", None), getattr(agent, "provider", None),
            getattr(agent, "model", None), conversation_history,
        )
        if state != refusal_breaker.BLOCK:
            return RefusalBreakerVerdict("fallthrough", refusal_breaker_pass=state == refusal_breaker.PASS)
        logger.warning(
            "%srefusal breaker: %s/%s refused session %s twice; no upstream call this turn",
            getattr(agent, "log_prefix", ""), agent.provider, agent.model, agent.session_id,
        )
        # Own code (not content_policy_blocked): no request was sent, so a client must not show
        # the provider-declined copy. The notice rides ``error``, the field every surface prints.
        result = unfinalized_result(agent, messages, stamp_failure({
            "final_response": refusal_breaker.NOTICE,
            "messages": messages,
            "api_calls": api_call_count,
            "completed": False,
            "failed": True,
            "error": refusal_breaker.NOTICE,
            "error_code": refusal_breaker.ERROR_CODE,
            "refusal_breaker": True,
            "context_overflow": False,
        }, refusal_breaker.ERROR_CODE, False))
        return RefusalBreakerVerdict("return", result)
    except Exception:
        logger.debug("refusal breaker guard failed", exc_info=True)
        return RefusalBreakerVerdict("fallthrough")
