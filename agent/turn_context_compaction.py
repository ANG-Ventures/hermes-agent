"""Turn-start compaction for ``build_turn_context`` plus the small compression-attempt
helpers shared with the pre-API / post-tool sites in ``turn_preflight``.

Three passes, in order: idle-triggered compaction (opt-in, wall-clock gap), preflight
context compression (token threshold), and the uncompressed-session overflow-warning
re-arm. ``run_turn_start_compaction`` mutates ``agent`` exactly as the inline prologue
did and returns a ``CompactionOutcome``. Predicates/estimators that tests patch on
``agent.turn_context`` are imported lazily through that module so patches intercept."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from agent.context_engine.contract import (
    automatic_compaction_status_message,
    call_with_messages as _call_with_messages,
    should_compress_request as _should_compress_request,
    trigger_compare_tokens_for as _trigger_compare_tokens_for,
)
from agent.conversation_compression import (
    ENGINE_PREFLIGHT_MAINTENANCE_REASON_STATUS_TEMPLATE, ENGINE_PREFLIGHT_MAINTENANCE_STATUS_TEMPLATE,
    IDLE_COMPACTION_STATUS_TEMPLATE, PREFLIGHT_COMPRESSION_STATUS_TEMPLATE,
    compression_skipped_due_to_lock, conversation_history_after_compression,
)
from agent.stream_diag import turn_trace_compaction
from agent.turn_interrupt_exit import is_interrupt_requested

logger = logging.getLogger("agent.turn_context")


@dataclass
class CompactionOutcome:
    """Locals rebuilt by turn-start compaction (``build_turn_context`` reads them back)."""

    messages: list[dict[str, Any]]
    active_system_prompt: Optional[str]
    conversation_history: Optional[list[dict[str, Any]]]
    current_turn_user_idx: int
    # A preflight pass (threshold or engine-driven) actually rebuilt ``messages``.
    compressed: bool = False
    # Preflight proved an immediate retry ineffective (no progress / insufficient).
    blocked: bool = False


# ── Helpers shared by every compression-attempt site ──


def _clear_overflow_warn(agent: Any) -> None:
    """Re-arm the context-overflow warning dedup (test doubles may lack the method)."""
    # Compression is actually running (block cleared / was never blocked) — reset the blocked-overflow
    # warning dedup so a future blocked-over-threshold turn can warn again. Mirrors the turn-context
    # preflight reset (silent-overflow fix #62625). getattr guard: test doubles built via object.__new__
    # lack the method (gateway test-double pitfall) — treat absence as no-op.
    # Compression is actually running (block cleared / was never blocked) — reset the blocked-overflow
    # warning dedup so a future blocked-over-threshold turn can warn again (silent-overflow fix #62625).
    # getattr guard: test doubles built via object.__new__ lack the method (gateway test-double pitfall) —
    # treat absence as no-op.
    _clear_warn = getattr(agent, "_clear_context_overflow_warn", None)
    if callable(_clear_warn):
        _clear_warn()


def _reset_retry_state_after_compaction(agent: Any) -> None:
    """Give the compacted request a fresh chance: clear retry/empty-response state."""
    agent._empty_content_retries = 0
    agent._thinking_prefill_retries = 0
    agent._last_content_with_tools = None
    agent._last_content_tools_all_housekeeping = False
    agent._mute_post_response = False


def _blocked_compress_reason(
    compressor: Any, tokens: int, attempts_spent: Optional[int] = None
) -> Optional[str]:
    """Why an over-threshold request is blocked (``None`` below threshold or when the
    engine lacks ``should_compress_info`` / raises).

    ``attempts_spent``: when given and the engine says compression SHOULD run
    (``(True, None)``) yet the caller skipped it, the per-turn attempt budget is
    spent — name it ``attempts_exhausted:<n>`` instead of dropping the
    ``(True, None)`` on the floor (silent-lockout case, #101889)."""
    _info = getattr(compressor, "should_compress_info", None)
    if not callable(_info):
        return None
    try:
        _should_now, _reason = _info(tokens)
    except Exception:
        return None
    if attempts_spent is not None and _should_now and not _reason:
        return f"attempts_exhausted:{attempts_spent}"
    return _reason


def _apply_grown_window(agent: Any, compressor: Any, grown: int) -> None:
    """A managed local runtime granted a bigger window: recalibrate the compressor."""
    compressor.update_model(
        agent.model, grown, base_url=getattr(agent, "base_url", "") or "",
        api_key=getattr(agent, "api_key", "") or "",
        provider=getattr(agent, "provider", "") or "",
        api_mode=getattr(agent, "api_mode", "") or "",
    )
    agent._buffer_status(
        f"📈 Context window grown to {grown // 1024}K "
        f"(local model; conversation continues uncompressed)"
    )


def _refund_api_call(agent: Any, api_call_count: int) -> int:
    """Refund the call count and iteration budget for a pass that should not consume it:
    one that never reached the provider (preflight) or a provider-switch fallback hop."""
    # Host progress-aware timeout (#98722, salvaged from #98741): this preflight iteration never reached the
    # provider. Refund its provisional call/budget exactly like a successful pre-API compaction, then stop
    # before the unchanged oversized request reaches the provider — its overflow error would only invoke
    # compression again on the same transcript with the wait budget already spent.
    api_call_count -= 1
    agent._api_call_count = api_call_count
    agent.iteration_budget.refund()
    return api_call_count


def _reanchor(agent: Any, messages: list[Any], user_message: Any) -> int:
    """Compaction rebuilt ``messages``: re-anchor this turn's user index so the
    api_content stamp, injection site and persist-override row hit the same dict."""
    from agent.turn_context import reanchor_current_turn_user_idx

    # The staged uid is immutable: a projection without it (a context engine that rebuilt the rows) leaves the
    # turn unproven (-1), so no override lands; build_api_messages still sends the turn's context on the wire.
    idx = reanchor_current_turn_user_idx(
        messages, user_message, agent._current_turn_message_uid, getattr(agent, "session_id", None))
    agent._persist_user_message_idx = idx
    return idx


# ── Turn-start passes ──


def run_turn_start_compaction(
    agent: Any, *, messages: list[dict[str, Any]], system_message: Optional[str],
    active_system_prompt: Optional[str], conversation_history: Optional[list[dict[str, Any]]],
    current_turn_user_idx: int, user_message: Any, effective_task_id: str,
) -> CompactionOutcome:
    """Idle compaction, preflight compression (or the uncompressed guard), then the cold-cache prune."""
    out = CompactionOutcome(
        messages=messages, active_system_prompt=active_system_prompt,
        conversation_history=conversation_history, current_turn_user_idx=current_turn_user_idx,
    )
    # A Stop during the idle pass skips preflight; the loop's first iteration ends the turn interrupted.
    if _idle_compaction(agent, out, system_message, user_message, effective_task_id):
        return out
    _preflight_compression(agent, out, system_message, user_message, effective_task_id)
    from agent.turn_proactive_prune import turn_start_cold_prune

    turn_start_cold_prune(agent, out, effective_task_id)
    return out


def idle_reference_timestamp(messages: list[Any], current_turn_user_idx: Optional[int]) -> Optional[float]:
    """Newest ``timestamp`` among the transcript rows that precede this turn's user message.

    This is the idle reference for idle compaction (#79357). The in-memory ``_last_activity_ts``
    cannot serve: every turn entry re-stamps it before the idle check runs (the durable turn
    lease's ``start()``, the gateway's cached-agent reset), and a rebuilt agent (cache eviction,
    restart) starts with it set to construction time — so the measured gap was always ~0. The
    transcript's own timestamps survive all three. Returns ``None`` when no prior row carries a
    usable timestamp, so the caller can fall back to the in-memory clock.
    """
    end = current_turn_user_idx if isinstance(current_turn_user_idx, int) and current_turn_user_idx >= 0 else len(messages)
    newest: Optional[float] = None
    for msg in messages[:end]:
        if not isinstance(msg, dict):
            continue
        ts = msg.get("timestamp")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
            continue
        if newest is None or ts > newest:
            newest = float(ts)
    return newest


@dataclass(frozen=True)
class IdleAdmission:
    """What the idle gates measured when they admitted a compaction."""

    tokens: int
    floor_tokens: int
    last_compaction_tokens: int


def idle_compaction_admission(
    agent: Any, messages: list[Any], system_prompt: str, idle_gap: float,
) -> Optional[IdleAdmission]:
    """The idle gates (``_should_idle_compact``) for *messages* after *idle_gap* seconds, shared by the
    turn-start trigger and the gateway's background run: None when they refuse."""
    from agent import turn_context as _tc

    _compressor = agent.context_compressor
    # A live or restored native checkpoint must reach its issuer once so real usage,
    # rather than an opaque ciphertext estimate, decides whether local compression is
    # still needed.  Threshold and post-tool preflight honor the same latch.
    if bool(getattr(_compressor, "awaiting_real_usage_after_compression", False)):
        return None
    # Route-aware pressure: on compacted native-Codex sessions the durable figure
    # overstates the wire, so reuse the preflight estimator.
    tokens = _tc._preflight_request_tokens(agent, messages, system_prompt)
    # Don't summarise a thread already below the post-compression target size.
    # The compressor may be a ContextCompressor OR a context-engine plugin
    # (LCMEngine); only the former is guaranteed to carry ``summary_target_ratio``,
    # so read it duck-typed exactly as conversation_compression does.
    ratio = getattr(_compressor, "summary_target_ratio", None)
    if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
        ratio = getattr(getattr(_compressor, "_config", None), "target_ratio", 0.20)
    floor = int(getattr(_compressor, "threshold_tokens", 0) * float(ratio))
    cooldown = getattr(_compressor, "get_active_compression_failure_cooldown", lambda: None)()
    # What the previous pass actually produced — the honest floor versus the theoretical
    # ``floor``. Type pin: compressor doubles expose truthy non-ints here; only a real
    # int may raise the floor, anything else falls back to 0 (original semantics).
    last = getattr(_compressor, "last_compression_rough_tokens", 0)
    if not isinstance(last, int) or isinstance(last, bool):
        last = 0
    if not _tc._should_idle_compact(
        enabled=agent.compression_enabled,
        idle_after_seconds=getattr(agent, "compression_idle_compact_after_seconds", 0),
        idle_gap_seconds=idle_gap, tokens=tokens, floor_tokens=floor,
        cooldown_active=bool(cooldown), last_compaction_tokens=last,
    ):
        return None
    return IdleAdmission(tokens=tokens, floor_tokens=floor, last_compaction_tokens=last)


def _idle_compaction(
    agent: Any, out: CompactionOutcome, system_message: Optional[str], user_message: Any,
    effective_task_id: str,
) -> bool:
    """Idle-triggered compaction (opt-in; ``idle_compact_after_seconds``): fires on the
    wall-clock gap since the newest pre-turn transcript row (``idle_reference_timestamp``;
    ``_last_activity_ts`` only as a fallback); a cheap gap check gates the estimate.
    Returns True when a compaction pass ran and an interrupt is pending after it."""
    from agent import turn_context as _tc

    messages = out.messages
    # Fork: a driver that knows the gap better stamps ``_idle_gap_anchor_ts`` for this turn (the gateway:
    # its session store survives an evicted agent, and replayed rows need not carry timestamps). One-shot
    # per turn: consumed even when idle compaction is disabled, so a stale stamp cannot leak into a later turn.
    _idle_anchor = getattr(agent, "_idle_gap_anchor_ts", None)
    agent._idle_gap_anchor_ts = None
    _idle_after = getattr(agent, "compression_idle_compact_after_seconds", 0)
    if not (agent.compression_enabled and _idle_after > 0 and messages):
        return False
    # The gateway answers first: its background run (gateway/run_watchers_idle.py) compacts this chat once it
    # is quiet again. A request too big for the model is _preflight_compression's (size, not the clock).
    if agent.idle_compaction_in_background is True:
        return False
    _now = time.time()
    if isinstance(_idle_anchor, (int, float)) and not isinstance(_idle_anchor, bool) and _idle_anchor > 0:
        _idle_ref = float(_idle_anchor)
    else:
        _idle_ref = idle_reference_timestamp(messages, out.current_turn_user_idx)
    if _idle_ref is None:
        _idle_ref = getattr(agent, "_last_activity_ts", _now)
    _idle_gap = _now - _idle_ref
    if _idle_gap < _idle_after:
        return False
    admitted = idle_compaction_admission(agent, messages, out.active_system_prompt or "", _idle_gap)
    if admitted is None:
        return False
    _compressor = agent.context_compressor
    _idle_tokens = admitted.tokens
    logger.info(
        "Idle compaction: %ss idle >= %ss, ~%s tokens > %s floor (last compaction produced ~%s) (session %s)",
        int(_idle_gap), _idle_after, f"{_idle_tokens:,}", f"{admitted.floor_tokens:,}",
        f"{admitted.last_compaction_tokens:,}" if admitted.last_compaction_tokens > 0 else "n/a",
        agent.session_id or "none",
    )
    _idle_status = automatic_compaction_status_message(
        _compressor,
        phase="idle",
        default_message=IDLE_COMPACTION_STATUS_TEMPLATE.format(
            idle_seconds=int(_idle_gap), tokens=_idle_tokens
        ),
        approx_tokens=_idle_tokens,
        idle_seconds=int(_idle_gap),
        model=agent.model,
    )
    if _idle_status:
        agent._emit_status(_idle_status)
    with turn_trace_compaction():
        out.messages, out.active_system_prompt = agent._compress_context(
            messages, system_message, approx_tokens=_idle_tokens, task_id=effective_task_id, trigger="idle",
            trigger_reason="idle_resume",
        )
    # ``_compress_context`` returns the INPUT list object when it skips; only
    # re-baseline and re-anchor after a real compaction.
    if out.messages is not messages:
        out.conversation_history = conversation_history_after_compression(
            agent, out.messages, out.conversation_history
        )
        out.current_turn_user_idx = _reanchor(agent, out.messages, user_message)
        # Fork blackbox telemetry: record that idle compaction fired plus the before/after
        # request size. Pure bookkeeping — a failing estimate must never cost the turn its
        # re-derived history / re-anchored index (C5 #42).
        try:
            _comp = agent._blackbox_compaction
            _comp["idle_compaction_fired"] = True
            if _comp.get("compaction_tokens_before") is None:
                _comp["compaction_tokens_before"] = _idle_tokens
            if _comp.get("compaction_tokens_after") is None:
                _comp["compaction_tokens_after"] = _tc.estimate_request_tokens_rough(
                    out.messages, system_prompt=out.active_system_prompt or "",
                    tools=agent.tools or None,
                )
        except Exception:
            logger.debug("Idle compaction blackbox bookkeeping failed", exc_info=True)
    return is_interrupt_requested(agent)


def _codex_native_auto_compaction(agent: Any) -> bool:
    """Codex app-server threads are compacted by the codex agent itself; Hermes only
    initiates compaction in "hermes" mode."""
    return (
        # See #36801.
        getattr(agent, "api_mode", None) == "codex_app_server"
        and str(
            getattr(agent, "codex_app_server_auto_compaction", "native") or "native"
        ).lower()
        in {"native", "off"}
    )


def _preflight_compression(
    agent: Any, out: CompactionOutcome, system_message: Optional[str], user_message: Any,
    effective_task_id: str,
) -> None:
    """Preflight context compression; the cheap pre-check gates the full estimate
    (see ``_should_run_preflight_estimate`` for the OR semantics)."""
    from agent import turn_context as _tc

    agent._turn_received_provider_response = False
    agent._turn_preflight_display_snapshot = None
    agent._prior_image_invariant_warned = False
    if not agent.compression_enabled:
        _rearm_uncompressed_overflow_warn(agent, out.messages, out.active_system_prompt)
        return
    _compressor = agent.context_compressor
    # A structural no-op ("nothing eligible among N messages") is a verdict about that transcript;
    # the gateway daemon keeps this compressor across turns, so a grown transcript re-arms it.
    _lift = getattr(_compressor, "lift_structural_backoff_if_grown", None)
    if callable(_lift):
        _lift(len(out.messages))
    if _tc._review_fork_first_request_pending(agent) or not _tc._should_run_preflight_estimate(
        out.messages, _compressor.protect_first_n, _compressor.protect_last_n,
        _compressor.threshold_tokens,
    ):
        return

    messages = out.messages
    _preflight_tokens, _preflight_rough, _preflight_anchored = _tc._preflight_request_tokens_split(
        agent, messages, out.active_system_prompt or ""
    )
    # Fork P2 "compact on the truth": calibrate the ROUGH estimate by the provider's measured
    # skew before triggering. note_rough_sent pairs THIS request's rough with the real
    # prompt_tokens that come back; ``messages`` is threaded through so the calibration can
    # CLASSIFY the request (prose / tool output / media) and apply the per-class ratio. Engines
    # predating the kwarg are called with the old signature by ``_call_with_messages``. The skew
    # scales rough input only: an anchored figure is already real and is never re-scaled.
    _call_with_messages(_compressor.note_rough_sent, _preflight_rough, messages)
    if _preflight_anchored is not None:
        _calibrated = _preflight_anchored
    else:
        _calibrated = _call_with_messages(_compressor.calibrated_tokens, _preflight_rough, messages)
    # Cold-start observability: on an empty skew history the DISPLAY calibration can read
    # >= threshold while the TRIGGER decision defers on the conservative prior. Pure logging.
    try:
        _trig_cal = _trigger_compare_tokens_for(_compressor, _preflight_rough, messages, _preflight_anchored)
        _thr = _compressor.threshold_tokens
        if _calibrated >= _thr and _trig_cal < _thr:
            logger.debug(
                "Preflight compression DEFERRED (cold-start skew): display calibrated ~%s (skew %.3f) >= %s "
                "threshold, but trigger calibrated ~%s (cold-start skew %.3f) < threshold — skew history "
                "empty, using conservative prior until a real prompt_tokens pairs (model %s, ctx %s)",
                f"{_calibrated:,}", _compressor._current_skew(), f"{_thr:,}", f"{_trig_cal:,}",
                _compressor._trigger_skew(), agent.model, f"{_compressor.context_length:,}",
            )
    except Exception:
        pass
    # getattr guard: compressor doubles and plugin engines lack this method — absence
    # means no snapshot and the finalizer's rollback stays disarmed.
    _snapshot_fn = getattr(_compressor, "snapshot_preflight_display_tokens", None)
    if callable(_snapshot_fn):
        _snapshot_val = _snapshot_fn()
        # Type pin: MagicMock compressors return truthy Mock objects — only a real int
        # snapshot may arm the interrupted-turn rollback.
        if isinstance(_snapshot_val, int) and not isinstance(_snapshot_val, bool):
            agent._turn_preflight_display_snapshot = _snapshot_val
    # An anchored figure is real usage + delta: never deferred.
    _preflight_deferred = not getattr(agent, "_request_pressure_anchored", False) and getattr(
        _compressor, "should_defer_preflight_to_real_usage", lambda _tokens: False
    )(_preflight_tokens)
    _codex_native_auto = _codex_native_auto_compaction(agent)

    if not _preflight_deferred:
        # Display-only seed: a real provider reading wins and the -1 sentinel stays
        # protected. Also feeds the tool-loop gate on usage-less responses.
        _maybe_seed = getattr(_compressor, "maybe_seed_preflight_display_tokens", None)
        if callable(_maybe_seed):
            _maybe_seed(_preflight_tokens)

    _compression_cooldown = getattr(
        _compressor, "get_active_compression_failure_cooldown", lambda: None
    )()

    _should_compress_now = False
    _compress_block_reason = None
    if _preflight_deferred:
        logger.info(
            "Skipping preflight compression: rough estimate ~%s >= %s is not anchored on "
            "real usage (last real provider prompt %s); deferring to the next response",
            f"{_preflight_tokens:,}", f"{_compressor.threshold_tokens:,}",
            f"{_compressor.last_real_prompt_tokens:,}",
        )
    elif _compression_cooldown:
        logger.info(
            "Skipping preflight compression: same-session cooldown active "
            "(~%s seconds remaining, session %s)",
            int(_compression_cooldown.get("remaining_seconds", 0.0)),
            agent.session_id or "none",
        )
        if _preflight_tokens >= _compressor.threshold_tokens:
            # Over threshold but blocked by the summary-LLM cooldown — surface a warning.
            _cooldown_secs = _compression_cooldown.get("remaining_seconds", 0.0)
            _compress_block_reason = f"cooldown:{_cooldown_secs:.0f}"
    elif _codex_native_auto:
        logger.info(
            "Skipping Hermes preflight compression for codex app-server "
            "(mode=%s); Hermes will not start thread compaction here.",
            getattr(agent, "codex_app_server_auto_compaction", "native"),
        )
    else:
        # Fork P2: trigger on the skew-CALIBRATED estimate (rough x measured rough/real ratio),
        # anchored figures compared unscaled. ``should_compress_calibrated`` is fork-only, so a
        # MagicMock compressor from an upstream test returns a truthy child mock — pin the type
        # and fall back to the configured ``should_compress`` when the verdict is not a real bool.
        _calibrated_verdict = _should_compress_request(
            _compressor, _preflight_rough, messages, anchored_tokens=_preflight_anchored,
        )
        if isinstance(_calibrated_verdict, bool):
            _should_compress_now = _calibrated_verdict
        else:
            _should_compress_now = bool(_compressor.should_compress(_preflight_tokens))
        if not _should_compress_now:
            _compress_block_reason = _blocked_compress_reason(_compressor, _preflight_tokens)
    if _should_compress_now:
        # Managed local runtime: growing the window beats compressing (ladder order;
        # same seam as _maybe_grow_local_window in the loop).
        try:
            from agent.conversation_loop import _maybe_grow_local_window

            _grown = _maybe_grow_local_window(agent, _compressor, _preflight_tokens)
        except Exception:
            _grown = None
        if _grown:
            _apply_grown_window(agent, _compressor, _grown)
            _should_compress_now = _compressor.should_compress(_preflight_tokens)
    if _should_compress_now:
        _run_preflight_passes(
            agent, out, _compressor, _preflight_tokens, system_message, effective_task_id
        )
    elif _compress_block_reason:
        # Over threshold but compression blocked: surface a deduped warning so the
        # user can /new or /compress instead of a silent provider limit.
        agent._warn_context_overflow_blocked(
            _compress_block_reason, _preflight_tokens, _compressor.threshold_tokens
        )
    else:
        # Sub-threshold and unblocked — re-arm the overflow warning.
        _clear_overflow_warn(agent)
        # Engine maintenance only when NO skip-branch fired: cooldown, deferred
        # estimate, or codex-native route keep the engine hook unconsulted.
        if not (_compression_cooldown or _preflight_deferred or _codex_native_auto):
            _engine_preflight_maintenance(
                agent, out, _compressor, _preflight_tokens, system_message, effective_task_id
            )

    if out.compressed:
        # Compression rebuilt the list, so the pre-compression user index is stale.
        # Exact-content match first so a todo-snapshot can't steal it.
        out.current_turn_user_idx = _reanchor(agent, out.messages, user_message)


def _fail_closed_or_move(agent: Any, out: CompactionOutcome, request_tokens: int, *checks: Any) -> None:
    """Run the fail-closed ``checks``. On a turn that already left a refusing route, a check that stops the
    request moves it to the next fallback and asks again there, for the request as that route would get it
    (one may drop the replayed reasoning another is sent); it raises once no fallback is left."""
    from agent import turn_context as _tc
    from agent.conversation_loop import _sync_failover_system_message
    from agent.turn_context import PreflightCompressionTimedOut
    from agent.turn_overflow import leave_refusing_route, refusal_keeps_session

    while True:
        try:
            for check in checks:
                check(agent, request_tokens)
            return
        except PreflightCompressionTimedOut:
            if not refusal_keeps_session(agent) or not leave_refusing_route(agent, request_tokens):
                raise
            out.active_system_prompt = _sync_failover_system_message(agent, None, out.active_system_prompt)
            request_tokens = _tc._preflight_request_tokens(agent, out.messages, out.active_system_prompt or "")


def _run_preflight_passes(
    agent: Any, out: CompactionOutcome, _compressor: Any, _preflight_tokens: int,
    system_message: Optional[str], effective_task_id: str,
) -> None:
    """Threshold-triggered preflight passes (honor ``compression.max_attempts`` like
    the loop's sites, default 3)."""
    from agent import turn_context as _tc

    out.compressed = True
    # Compression is actually running — reset the dedup so a future blocked turn can
    # warn again.
    _clear_overflow_warn(agent)
    logger.info(
        "Preflight compression: ~%s tokens >= %s threshold (model %s, ctx %s)",
        f"{_preflight_tokens:,}", f"{_compressor.threshold_tokens:,}", agent.model,
        f"{_compressor.context_length:,}",
    )
    _preflight_status = automatic_compaction_status_message(
        _compressor,
        phase="preflight",
        default_message=PREFLIGHT_COMPRESSION_STATUS_TEMPLATE.format(
            tokens=_preflight_tokens, threshold=_compressor.threshold_tokens
        ),
        approx_tokens=_preflight_tokens,
        threshold_tokens=_compressor.threshold_tokens,
        context_length=_compressor.context_length,
        model=agent.model,
    )
    if _preflight_status:
        agent._emit_status(_preflight_status)
    _max_preflight_passes = max(1, int(getattr(agent, "max_compression_attempts", 3) or 3))
    for _pass in range(_max_preflight_passes):
        _preflight_input = out.messages
        _orig_len = len(_preflight_input)
        _orig_tokens = _preflight_tokens
        with turn_trace_compaction():
            out.messages, out.active_system_prompt = agent._compress_context(
                _preflight_input, system_message, approx_tokens=_preflight_tokens,
                task_id=effective_task_id, trigger="turn_start_threshold", trigger_reason="threshold",
            )
        if is_interrupt_requested(agent):
            # A pass that Stop cut short proves nothing; never fail closed on it.
            out.conversation_history = conversation_history_after_compression(
                agent, out.messages, out.conversation_history
            )
            break
        if out.messages is _preflight_input and compression_skipped_due_to_lock(agent):
            # Lock-skip: another path holds the lock, so this is a DEFER, not proof of
            # incompressibility — don't arm the blocker; stop passes this turn.
            logger.info(
                # That is a temporary DEFER, not proof the transcript cannot compress — do NOT arm the
                # insufficient-progress blocker (the loop's error handlers must keep their provider-proven
                # retry budget) and stop preflight passes for this turn; the lock winner is shrinking the
                # same session concurrently. See #69870.
                "Preflight compression deferred: compression lock "
                "held by another path (session %s)",
                agent.session_id or "none",
            )
            break
        # Re-estimate so size-only compression (same rows, fewer tokens) counts as
        # progress.
        messages = out.messages
        _preflight_tokens, _preflight_rough, _preflight_anchored = _tc._preflight_request_tokens_split(
            agent, messages, out.active_system_prompt or ""
        )
        if not _tc.compression_made_progress(
            _orig_len, len(out.messages), _orig_tokens, _preflight_tokens
        ):
            _fail_closed_or_move(agent, out, _preflight_tokens, _tc._fail_closed_after_preflight_timeout,
                                 _tc._fail_closed_on_insufficient_progress)
            out.blocked = True
            break  # Cannot compress further: neither rows nor tokens moved
        out.conversation_history = conversation_history_after_compression(
            agent, out.messages, out.conversation_history
        )
        _reset_retry_state_after_compaction(agent)
        # Fork P2 calibrated re-check: note this pass's rough so skew pairs correctly, then
        # re-check on the calibrated value (non-bool doubles fall back to should_compress).
        _call_with_messages(_compressor.note_rough_sent, _preflight_rough, messages)
        _recheck = _should_compress_request(
            _compressor, _preflight_rough, messages, anchored_tokens=_preflight_anchored,
        )
        if not (_recheck if isinstance(_recheck, bool) else _compressor.should_compress(_preflight_tokens)):
            break
        if not _tc._compression_warrants_another_preflight_pass(
            _orig_tokens, _preflight_tokens, _compressor.threshold_tokens
        ):
            out.blocked = True
            logger.warning(
                "Preflight compression made insufficient progress: "
                "~%s -> ~%s request tokens; skipping additional passes",
                f"{_orig_tokens:,}", f"{_preflight_tokens:,}",
            )
            # Sub-5% progress on a request still above the window: no further pass will get under it.
            _fail_closed_or_move(agent, out, _preflight_tokens, _tc._fail_closed_on_insufficient_progress)
            break


def _engine_preflight_maintenance(
    agent: Any, out: CompactionOutcome, _compressor: Any, _preflight_tokens: int,
    system_message: Optional[str], effective_task_id: str,
) -> None:
    """Engine-driven sub-threshold preflight maintenance: engines overriding
    ``should_compress_preflight()`` get exactly ONE ``compress()`` pass; a no-op never
    touches ``blocked``."""
    _engine_preflight = getattr(_compressor, "should_compress_preflight", None)
    if not callable(_engine_preflight):
        return
    try:
        _wants_engine_preflight = bool(_engine_preflight(out.messages))
    except Exception as _preflight_exc:
        # A buggy engine must never break an otherwise-healthy turn.
        logger.debug(
            "should_compress_preflight raised %s; skipping "
            "engine-driven preflight maintenance",
            _preflight_exc,
        )
        return
    if not _wants_engine_preflight:
        return
    _engine_name = getattr(_compressor, "name", type(_compressor).__name__)
    _engine_threshold = getattr(_compressor, "threshold_tokens", 0)
    logger.info(
        "Engine-driven preflight maintenance: %s requested "
        "compress() at ~%s tokens (below %s threshold)",
        _engine_name, f"{_preflight_tokens:,}", f"{_engine_threshold:,}",
    )
    # Name the ARM that fired, and WHY: every other compaction path announces itself, so a
    # below-threshold engine-driven compaction was the one event with no explanation
    # (fork 5636a8a6d5 / 89b3c1a71f). Name the trigger when the engine exposes one.
    _engine_reason = ""
    try:
        _engine_reason = str(getattr(_compressor, "last_preflight_reason", "") or "").strip()
    except Exception:
        _engine_reason = ""
    if _engine_reason:
        _engine_preflight_default = ENGINE_PREFLIGHT_MAINTENANCE_REASON_STATUS_TEMPLATE.format(
            engine=_engine_name, tokens=_preflight_tokens, threshold=_engine_threshold, reason=_engine_reason,
        )
    else:
        _engine_preflight_default = ENGINE_PREFLIGHT_MAINTENANCE_STATUS_TEMPLATE.format(
            engine=_engine_name, tokens=_preflight_tokens, threshold=_engine_threshold,
        )
    _engine_preflight_status = automatic_compaction_status_message(
        _compressor, phase="engine_preflight_maintenance", default_message=_engine_preflight_default,
        approx_tokens=_preflight_tokens, threshold_tokens=_engine_threshold, model=agent.model,
    )
    if _engine_preflight_status:
        # Ask the engine whether this pass is worth telling the user about: a sanitize-only
        # cleanup adoption RUNS but folds nothing, so announcing it emits "maintenance
        # compaction ... this may take a moment" and then no stats (fork 829d4e0f3e).
        # Absent hook => announce, so engines that never implement it are unchanged.
        _preflight_visible = True
        try:
            _visible_hook = getattr(_compressor, "preflight_is_user_visible", None)
            if callable(_visible_hook):
                _preflight_visible = bool(_visible_hook())
        except Exception:
            # A buggy engine must never silence a real compaction.
            _preflight_visible = True
        if _preflight_visible:
            agent._emit_status(_engine_preflight_status)
        else:
            logger.debug(
                "Engine preflight pass is not user-visible (sanitize-only); suppressing compaction status"
            )
    _engine_input = out.messages
    with turn_trace_compaction():
        out.messages, out.active_system_prompt = agent._compress_context(
            _engine_input, system_message, approx_tokens=_preflight_tokens, task_id=effective_task_id,
            trigger="engine_preflight", trigger_reason="engine_preflight_maintenance",
        )
    # ``_compress_context`` returns the INPUT list on every skip path and an engine
    # may no-op; re-baseline/re-anchor only after a REAL compaction.
    if out.messages is not _engine_input:
        out.compressed = True
        out.conversation_history = conversation_history_after_compression(
            agent, out.messages
        )
        _reset_retry_state_after_compaction(agent)


def _rearm_uncompressed_overflow_warn(
    agent: Any, messages: list[Any], active_system_prompt: Optional[str]
) -> None:
    """Uncompressed session guard: the warning fires from the loop's pre-API site;
    here we only RE-ARM the dedup once back under the window."""
    from agent import turn_context as _tc

    _ctx_len = getattr(getattr(agent, "context_compressor", None), "context_length", None)
    if not (isinstance(_ctx_len, int) and _ctx_len > 0):
        return
    _raw_chars = 0
    for _m in messages:
        if not isinstance(_m, dict):
            continue
        _c = _m.get("content")
        if isinstance(_c, str):
            _raw_chars += len(_c)
        elif _c:
            # Non-string, non-empty (multimodal) content defeats a char count — force
            # the real estimate. None/"" contribute nothing.
            _raw_chars = _ctx_len + 1
            break
    # Cheap gate: raw text under ~1/4 of the window (4 chars/token) cannot be over it.
    if _raw_chars <= _ctx_len:
        _clear_overflow_warn(agent)
        return
    # Re-arm with the same route-aware (checkpoint-pruned wire) figure the warn site
    # measures, else a compacted session never clears the dedup and genuine overflow
    # warnings stay suppressed.
    _uncompressed_tokens = _tc._preflight_request_tokens(
        agent, messages, active_system_prompt or ""
    )
    if _uncompressed_tokens <= _ctx_len:
        _clear_overflow_warn(agent)
