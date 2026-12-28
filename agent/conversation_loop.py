"""The agent conversation loop — extracted from ``run_agent.AIAgent``.

``run_conversation(agent, ...)`` drives one user turn (model call, tool dispatch,
retries, fallbacks, compression, post-turn hooks). Symbols that callers patch on
``run_agent`` (``handle_function_call``, ``_set_interrupt``, ``OpenAI``) resolve via
``_ra`` so those patches keep working."""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
from typing import Any, Dict, List, Optional

from agent.agent_runtime_helpers_placeholders import hidden_interrupt_placeholder_row
from agent.codex_responses_adapter import _summarize_user_message_for_log, extract_developer_prompt
from agent.fast_mode import begin_turn as begin_fast_mode_turn
from agent.iteration_budget import allows_another_model_call
from agent.message_metadata import append_message, without_persistence_fields
from agent.message_sanitization import close_interrupted_tool_sequence, _repair_tool_call_arguments, _sanitize_surrogates
from agent.model_metadata import MINIMUM_CONTEXT_LENGTH, _estimate_tools_tokens_rough
from agent.process_bootstrap import _install_safe_stdio
from agent.prompt_builder import RUNTIME_ENVIRONMENT_END, RUNTIME_ENVIRONMENT_HEADING
from agent.prompt_refresh import rebuild_for_refresh, requested_epoch, stamp_prompt_epoch, stored_prompt_refresh_epoch
from agent.prompt_caching import (
    build_prompt_cache_plan,
    effective_cache_ttl,
    strip_anthropic_cache_control,
    strip_anthropic_tool_cache_control,
)
from agent.repetition_guard import REPETITION_LOOP_INTERRUPTED, is_runaway_repetition
from agent.runtime_cwd import resolve_agent_cwd
from agent.surface_switch import (
    identity_line_value, note_inert_pinned_tools, rewrite_identity_line, runtime_host_value,
    stage_surface_switch_note,
)
from agent.turn_context import (
    PRE_LLM_BLOCK_EXIT_REASON, PreflightCompressionTimedOut, build_turn_context, drop_stale_api_content,
)
from hermes_cli.observability.shared_metrics_efficiency import record_cache_break, record_prompt_rebuild
from hermes_cli.plugins_dispatch import held_stream_transforms
from agent import turn_retry_receipt
from agent.turn_retry_state import RouteAttemptTally, TurnRetryState
from agent.turn_scripted_prelude import Prelude, play_prelude
# Phase helpers of the turn loop, bound at import so a source-tree swap cannot load a
# skewed phase mid-turn.
from agent.turn_api_call import (
    handle_api_interrupt, nous_rate_limit_guard, perform_api_call, refusal_breaker_guard, stop_thinking_spinner,
)
from agent.turn_api_error import handle_api_error
from agent.turn_api_request import build_api_request, handle_refused_api_attempt
from agent.turn_failure_copy import failed_turn_notice, site_copy
from agent.turn_final_response import finish_text_response
from agent.turn_finalizer import finalize_turn
from agent.duet_receipt import receipt_for_response
from agent.usage_anchor import capture_usage_anchor
from agent.usage_pricing import (
    USAGE_UNKNOWN_FIELDS,
    CanonicalUsage,
    estimate_usage_cost,
    normalize_usage,
    resolve_billing_route,
)
from agent.turn_iteration_prep import announce_api_call, apply_retry_restarts, begin_iteration, prepare_iteration
from agent.turn_loop_errors import handle_outer_loop_error
from agent.turn_recovery import _SAFEGUARD_REFUSAL_RECOVERY_HINT
from agent.turn_preflight_gate import run_preflight_gate
from agent.turn_preload import preload_turn_completion_modules
from agent.turn_proactive_prune import route_change_offload
from agent.turn_request_assembly import assemble_api_request
from agent.turn_response_check import check_api_response
from agent.turn_response_intake import normalize_model_response
from agent.turn_tool_round import run_tool_round
from hermes_logging import set_session_context
from tools.skill_provenance import set_current_write_origin
from utils import base_url_host_matches
from session_rules.origin import known_origin, stamp as stamp_origin
from session_rules.turns import (
    FAILED_TURN_DISPLAY_KIND, OPEN_TURN_TAIL_ROLES,
    _CODEX_ACK_CONTINUATION_NUDGE, _CODEX_INCOMPLETE_NUDGE,
    _DEGENERATE_FINAL_NUDGE,
    _DROPPED_TOOLCALL_NUDGE_CONTENT,
    _EMPTY_TOOL_RESPONSE_NUDGE,
    _LEGACY_LENGTH_CONTINUATION_NETWORK_STUB,
    _LENGTH_CONTINUATION_DROPPED_TOOLS_PREFIX,
    _LENGTH_CONTINUATION_NETWORK_STUB,
    _LENGTH_CONTINUATION_OUTPUT_LIMIT,
)

logger = logging.getLogger(__name__)

# Must mirror _STALE_TOOL_CALL_MARKER_RE in hermes_state.py; kept local so importing
# hermes_state (module-level DEFAULT_DB_PATH) is not forced at load time.
_STALE_MARKER_RE = re.compile(r"^\[[A-Za-z_][A-Za-z0-9_.-]*\]$")

# Shared by _apply_active_turn_redirect and the api_messages ghost-row filter so both sites cannot drift.
_INTERRUPT_SCAFFOLD_MARKER = "[This response was interrupted by a user correction.]"


# One-time wrap-up notice appended when a wall-clock run budget (--run-budget) crosses 80%.
RUN_BUDGET_WRAPUP_NOTICE = (
    "[SYSTEM NOTICE — run time budget nearly exhausted] Run time budget nearly exhausted. "
    "Stop new discovery/verification work now. Produce the required final deliverable "
    "(answer/JSON/summary) from the state you already have, completing only mandatory writes."
)


def _midturn_request_pressure_tokens(
    agent: Any, api_messages: list[dict[str, Any]], effective_system: str, approx_tokens: int
) -> int:
    """Token figure the mid-turn pre-API compression guard compares: the pruned
    native-Responses estimate when native compaction eligibility is proven (the generic
    estimate overstates the wire on compacted sessions, #96995), else messages+tools.
    The system prompt is counted exactly once.

    When the upcoming request is eligible for native Responses compaction the transport will
    checkpoint-prune the payload before sending, so the generic durable-history estimate overstates the wire
    by orders of magnitude on a compacted session and fires a 600s local compression the main request never
    needed (#96995).
    """
    try:
        from agent.codex_responses_adapter import estimate_native_responses_preflight_tokens
        native = estimate_native_responses_preflight_tokens(
            agent, api_messages, system_prompt=effective_system or "",
            tools=getattr(agent, "tools", None) or None,
        )
        if isinstance(native, int) and not isinstance(native, bool) and native >= 0:
            return native
    except Exception:
        logger.debug(
            "native Responses mid-turn estimate unavailable; using generic transcript estimate",
            exc_info=True,
        )
    return approx_tokens + (_estimate_tools_tokens_rough(agent.tools) if agent.tools else 0)


def _review_input_budget_exhausted(agent: Any) -> bool:
    """True when a detached review fork has replayed its aggregate input budget.

    Only forks with an explicit ``_review_input_token_budget`` are gated (#93057). Fires
    at the top of the NEXT iteration, so the budget-crossing request completes first."""
    budget = getattr(agent, "_review_input_token_budget", None)
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        return False
    used = getattr(agent, "session_input_tokens", 0)
    return isinstance(used, int) and not isinstance(used, bool) and used >= budget


def _maybe_inject_run_budget_wrapup(
    agent: Any, messages: list[dict[str, Any]], turn_start_idx: Optional[int] = None
) -> bool:
    """Inject the one-time wall-clock wrap-up notice when past 80% of budget.

    Appends to the NEWEST ``role:"tool"`` message of the CURRENT turn (cache-safe, like /steer;
    ``turn_start_idx`` is the loop's ``current_turn_user_idx`` — anything before it belongs to a
    previous turn and may already be cached); latches ``_run_budget_wrapup_injected`` only on a
    successful append."""
    budget = getattr(agent, "run_budget_seconds", None)
    started = getattr(agent, "_run_budget_started_at", None)
    if not budget or not started or getattr(agent, "_run_budget_wrapup_injected", False) or (
        (time.time() - started) < 0.8 * float(budget)
    ):
        return False
    from agent.context_compressor import _DB_PERSISTED_MARKER
    i = _current_turn_tail_tool_index(messages, turn_start_idx)
    if i is None:
        return False
    msg = messages[i]
    # Only the current tool-result tail is mutable; an older turn may already be
    # cached (same contract as _maybe_inject_iteration_budget_warning).
    if msg.get(_DB_PERSISTED_MARKER):
        return False
    existing = msg.get("content", "")
    if isinstance(existing, str):
        msg["content"] = existing + f"\n\n{RUN_BUDGET_WRAPUP_NOTICE}"
    else:  # multimodal content blocks — append a text block
        try:
            msg["content"] = [*(existing or []), {"type": "text", "text": RUN_BUDGET_WRAPUP_NOTICE}]
        except Exception:
            return False
    drop_stale_api_content(msg)
    agent._run_budget_wrapup_injected = True
    logger.info(
        "Run budget wrap-up notice injected (budget=%.0fs, elapsed=%.0fs)",
        float(budget), time.time() - started,
    )
    return True


# The agent whose turn runs in this context: a restored ask is written by whoever wrote the turn's own row.
_TURN_AGENT: ContextVar[Any] = ContextVar("hermes_turn_agent", default=None)


def _turn_row_origin(user_message: Any) -> dict[str, str]:
    """``{"origin": ...}`` of the running turn's own user row when it holds exactly *user_message*, else ``{}``: a row
    of unknown origin is restored as unknown, which counts as a person's."""
    row = getattr(_TURN_AGENT.get(), "_current_turn_staged", None)
    if not isinstance(row, dict) or row.get("content") != user_message:
        return {}
    origin = known_origin(row.get("origin"))
    return {"origin": origin} if origin else {}


def _restore_user_after_reference_handoff(
    messages: list[dict[str, Any]], user_message: Any
) -> bool:
    """Re-append this turn's real user ask when compaction left only a handoff (#80622).
    Returns True when a restore append happened."""
    if isinstance(user_message, str):
        restorable = bool(user_message.strip())
    else:
        restorable = isinstance(user_message, list) and bool(user_message)
    if not restorable:
        return False
    last = messages[-1] if messages else None
    if isinstance(last, dict) and last.get("role") == "user" and last.get("content") == user_message:
        return False
    append_message(messages, {"role": "user", "content": user_message, **_turn_row_origin(user_message)})
    return True


def _should_skip_model_call_for_reference_handoff(
    messages: list[dict[str, Any]], user_message: Any
) -> bool:
    """Guard post-compaction continues against sole-handoff active turns (#80622)."""
    from agent.context_compressor_handoff_drive import reference_handoff_would_drive_next_model_call
    # A restored ask is an actionable non-synthetic user row appended after the
    # handoff — by construction the handoff no longer drives.
    return reference_handoff_would_drive_next_model_call(messages) and not (
        _restore_user_after_reference_handoff(messages, user_message)
    )


# Fallback final_response for the sole-handoff skip (#80622); finalize_turn appends it as a
# fresh assistant row, so it must not replay the last assistant text.
# Deliberately NOT a replay of the last assistant text: finalize_turn's non-assistant-tail chokepoint
# (#43849) appends final_response as a fresh assistant row, so recovering the previous turn's prose here
# would duplicate it in the durable transcript AND re-deliver it to the user as if it were this turn's
# answer. A short status is honest and idempotent.
_HANDOFF_SKIP_FINAL_RESPONSE = (
    "Context was compacted. The previous response is complete — awaiting your next message."
)

# Terminal final_response when compression timed out while the request was still oversized (#98722).
# Terminal final_response for a turn ended because context compression hit its host progress-aware timeout
# while the request was still oversized (#98722, salvaged from #98741). Sending the unchanged request would
# only bounce off the provider's overflow error and re-enter compression in the same turn.
_COMPRESSION_TIMEOUT_FINAL_RESPONSE = (
    "Context compression timed out without reducing this conversation. No messages were "
    "dropped. Start a fresh session with /new, or check auxiliary.compression before retrying /compress."
)


# Stable prefix ACP/TUI match on to treat the text as cancellation metadata, not assistant prose.
INTERRUPT_WAITING_FOR_MODEL_PREFIX = "Operation interrupted: waiting for model response ("

# Every ``final_response`` the loop returns for an INTERRUPTED turn (``interrupt_text=`` at each retry /
# backoff / recovery wait, and the prefix above) starts with this. It names where the turn was cut; it is
# never an answer. A chat surface that delivers it also ledgers it as the turn's final reply, and the next
# boot then treats the turn as answered and drops its resume (2026-12-19: 7 sessions cut mid-retry by a
# reboot each got "Operation interrupted: retrying API call after error" and none was resumed).
INTERRUPT_PLACEHOLDER_PREFIX = "Operation interrupted"


def is_interrupt_placeholder(text) -> bool:
    """True when ``text`` is the loop's interrupt placeholder rather than assistant prose."""
    return str(text or "").strip().startswith(INTERRUPT_PLACEHOLDER_PREFIX)


def _should_rearm_compression_budget(
    compression_attempts: int, *, completed_compaction_pending: bool, prompt_tokens: int, threshold_tokens: int
) -> bool:
    """True when a completed compaction is followed by a positive, below-threshold count.

    Callers use measured provider usage normally, and may substitute the local estimate
    for a successfully sent request when the provider count was rejected as implausible.
    """
    return bool(
        compression_attempts and completed_compaction_pending and 0 < prompt_tokens < threshold_tokens
    )


# Modules whose presence in a traceback (without any API-call module) marks a
# deterministic local bug not worth retrying. NEVER add "conversation_loop" or
# "run_agent": every exception passes through them; _hit_local would be True (#66267)
_LOCAL_PROCESSING_MODULES = frozenset({
    "agent_runtime_helpers",
    "message_content",
    "message_sanitization",
    "chat_completion_helpers",  # only local when NOT also an API-call module
})
_API_CALL_MODULES = frozenset({"chat_completion_helpers"})

# Max outer-loop exceptions per user turn before giving up; only exceptions that
# ESCAPE the inner retry/fallback machinery count, so this can be small (#92450).
_MAX_OUTER_LOOP_ERRORS = 8


def _is_interpreter_shutdown_error(exc: Exception) -> bool:
    """True for a fatal interpreter-shutdown RuntimeError. The RuntimeError type gate
    stays here: a ValueError carrying similar text must not match (#93269)."""
    if isinstance(exc, RuntimeError):
        # ── Interpreter finalization: abandon immediately ── The process is exiting (TUI quit, SIGTERM,
        # one-shot done) while this turn — typically the post-turn review fork's daemon thread — is
        # mid-flight. Retries, credential rotation, and fallbacks are all futile ("cannot schedule new
        # futures..."), and the buffered ⚠️/❌ retry trace spams the shell after the TUI already exited. End
        # the turn with a single log line: no print, no traceback, no debug dump, no retry. Same class as
        # cron delivery (#55924/#58720) and concurrent tool submission — shared predicate.
        from agent.interpreter_shutdown import interpreter_shutting_down
        return interpreter_shutting_down(exc)
    return False


def _moa_client_consumes_prepared_request(client: Any) -> bool:
    """True when ``client`` is the in-process MoA facade (only ``MoAChatCompletions`` exposes
    ``prepare()``; other clients raise TypeError on ``_moa_prepared_request`` even while
    ``agent.provider`` stays ``"moa"``)."""
    completions = getattr(getattr(client, "chat", None), "completions", None)
    return callable(getattr(completions, "prepare", None))


_MIN_CONTINUATION_OVERLAP = 32


def _continuation_overlap_length(previous: str, continuation: str) -> int:
    """Return the longest continuation prefix that repeats the previous suffix."""
    if len(previous) < _MIN_CONTINUATION_OVERLAP or len(continuation) < _MIN_CONTINUATION_OVERLAP:
        return 0

    prefix_lengths = [0] * len(continuation)
    matched = 0
    for index in range(1, len(continuation)):
        while matched and continuation[index] != continuation[matched]:
            matched = prefix_lengths[matched - 1]
        if continuation[index] == continuation[matched]:
            matched += 1
            prefix_lengths[index] = matched

    matched = 0
    last_index = len(previous) - 1
    for index, char in enumerate(previous):
        while matched and char != continuation[matched]:
            matched = prefix_lengths[matched - 1]
        if char == continuation[matched]:
            matched += 1
            if matched == len(continuation):
                if index == last_index:
                    return matched
                matched = prefix_lengths[matched - 1]
    return matched if matched >= _MIN_CONTINUATION_OVERLAP else 0


def _join_truncated_parts(parts: list[tuple[str, bool]]) -> str:
    """Join continuation fragments, deduping only interrupted-stream seams."""
    joined = ""
    previous_was_partial_stub = False
    for part, is_partial_stub in parts:
        if previous_was_partial_stub and joined and part:
            # Overlap can't exceed len(part): scan only that tail of ``joined``.
            part = part[_continuation_overlap_length(joined[-len(part):], part):]
        if joined and not joined[-1].isspace() and part and not part[0].isspace():
            joined += "\n"
        joined += part
        previous_was_partial_stub = is_partial_stub
    return joined


def _moa_reference_metrics_for_hook(agent: Any) -> list[dict[str, object]] | None:
    """Per-advisor metrics for post_api_request, or None off the MoA path (a plugin only
    sees the aggregator generation; this carries the per-slot advisor spend)."""
    client = getattr(agent, "client", None)
    getter = getattr(client, "last_reference_metrics", None)
    if not callable(getter):
        return None
    try:
        metrics = getter()
        return metrics if isinstance(metrics, list) and all(isinstance(row, dict) for row in metrics) else None
    except Exception:
        return None


def _apply_active_turn_redirect(agent: Any, messages: list[dict[str, Any]], text: str) -> None:
    """Append a provider-safe checkpoint and correction to the live turn so role alternation
    holds and cached messages stay byte-identical. INVARIANTS: raw chain-of-thought never enters
    replayable content (inlined CoT reads as a prefill jailbreak and bricks the session with
    empty-response storms); the interruption scaffold is replay text carried only in the user
    correction's ``api_content``; an on-screen-empty placeholder is ``display_kind=hidden``."""
    visible = agent._strip_think_blocks(getattr(agent, "_current_streamed_assistant_text", "") or "").strip()

    checkpoint_parts = [_INTERRUPT_SCAFFOLD_MARKER]
    if is_runaway_repetition(visible):
        # Runaway shape only (a correct batch-style partial stays replayable): the looped bytes must
        # reach neither the replayed correction nor the placeholder below (empty ``visible`` takes
        # the hidden shape).
        checkpoint_parts.append(REPETITION_LOOP_INTERRUPTED)
        visible = ""
    elif visible:
        checkpoint_parts += ["Visible response before the interruption:", visible]
    checkpoint = "\n\n".join(checkpoint_parts)
    correction = f"[Context from the interrupted assistant response]\n{checkpoint}\n\n{text}"

    # The live tail is normally user or tool, so an assistant placeholder + correction
    # keeps strict alternation; if the tail is already assistant, the checkpoint is folded
    # into the user correction instead of creating assistant→assistant. The placeholder
    # preserves alternation only — scaffold bytes must never land in it, since api_content
    # is substituted back into content on replay (#81841).
    if not (messages and messages[-1].get("role") == "assistant"):
        # Hidden row with a neutral api_content (#88955). Never _INTERRUPT_SCAFFOLD_MARKER:
        # as assistant text the model echoes it (#81841).
        append_message(messages, {"role": "assistant", "content": visible} if visible else hidden_interrupt_placeholder_row())
    # Transcript shows the user's own words; the provider replays the scaffolded form.
    row = {"role": "user", "content": text, "api_content": correction, "origin": "steer"}
    from agent.interrupt_control import stage_redirect_row
    from agent.voice_turn_route import flag_spoken_redirect
    staged_row = flag_spoken_redirect(agent, row)
    append_message(messages, staged_row)
    stage_redirect_row(agent, text, staged_row)

    # Stateful scrubber for <memory-context> spans split across stream deltas (#5719).  sanitize_context()
    # alone can't survive chunk boundaries because the block regex needs both tags in one string.
    # Stateful scrubber for reasoning/thinking tags in streamed deltas (#17924). Replaces the per-delta
    # _strip_think_blocks regex that destroyed downstream state (e.g. MiniMax-M2.7 streaming '<think>' as
    # delta1 and 'Let me check' as delta2 — the regex erased delta1, so downstream state machines never
    # learned a block was open and leaked delta2 as content).
    agent._current_streamed_assistant_text = ""
    agent._stream_needs_break = True


def _credential_refresh_profile(agent: Any) -> Any:
    """The profile owning the live credential's runtime refresh: the agent's provider by name, else
    (a ``custom`` route at a provider's host) the profile serving the base URL's host. Only profiles
    that override ``refresh_runtime_credentials`` qualify."""
    from agent.provider_route_hooks import route_profiles

    profiles = route_profiles("refresh_runtime_credentials", (getattr(agent, "provider", "") or "").strip().lower(),
                              str(getattr(agent, "base_url", "") or ""))
    return profiles[0] if profiles else None


def _pressure_with_real_floor(compressor: Any, rough_tokens: int) -> int:
    """Floor the ROUGH pre-API pressure estimate at the last REAL prompt size.

    Applied only on the fallback path -- when ``anchored_context_tokens`` has
    no valid anchor (first request, transcript rewritten under the anchor,
    provider never reported usage). A valid anchor is provider-exact and is
    used as-is; in particular on MoA turns the anchor deliberately uses the
    pre-fold aggregator usage while ``last_real_prompt_tokens`` holds the
    folded figure, so flooring an anchored value would re-add fan-out tokens
    the anchor exists to exclude.

    On the rough path, non-ASCII text (Cyrillic, Greek, Polish, ...)
    under-counts by up to ~2x, so a session can sit at the provider's real
    context ceiling while the rough figure stays under the compaction
    threshold -- on silent-clip providers (ollama /v1) that is a truncation
    death spiral the reactive overflow handler never sees (observed live:
    real prompts 64,842->64,995 against a 55,705 threshold). The provider's
    last reported prompt_tokens is authoritative; never let the rough figure
    fall below it. Skipped for exactly one turn after a compaction, when
    last_real_prompt_tokens still holds the stale pre-compression value
    (#36718's awaiting_real_usage_after_compression window).
    """
    last_real = int(getattr(compressor, "last_real_prompt_tokens", 0) or 0)
    if last_real > rough_tokens and not getattr(
        compressor, "awaiting_real_usage_after_compression", False
    ):
        return last_real
    return rough_tokens


def _ollama_context_limit_error(agent: Any, request_tokens: int) -> Optional[str]:
    """Return a user-facing error when Ollama is loaded with too little context."""
    runtime_ctx = getattr(agent, "_ollama_num_ctx", None)
    if (
        not getattr(agent, "tools", None)
        or not isinstance(runtime_ctx, int)
        or not 0 < runtime_ctx < MINIMUM_CONTEXT_LENGTH
    ):
        return None

    model = getattr(agent, "model", "") or "the selected model"
    logger.warning(
        "Ollama runtime context too small for Hermes tool use: model=%s provider=%s base_url=%s "
        "runtime_context=%d minimum_context=%d estimated_request_tokens=%d tool_count=%d session=%s",
        model, getattr(agent, "provider", "") or "unknown",
        getattr(agent, "base_url", "") or "unknown base URL", runtime_ctx, MINIMUM_CONTEXT_LENGTH,
        request_tokens, len(getattr(agent, "tools", None) or []),
        getattr(agent, "session_id", None) or "none",
    )
    return (
        f"Ollama loaded `{model}` with only {runtime_ctx:,} tokens of runtime context, but Hermes "
        f"needs at least {MINIMUM_CONTEXT_LENGTH:,} tokens for reliable tool use.\n\n"
        "Increase the Ollama context for this model and restart/reload the model before trying "
        "again. A known-good starting point is 65,536 tokens. In Hermes config, set "
        "`model.ollama_num_ctx: 65536` (and `model.context_length: 65536` if you also override the "
        "displayed model context). If you manage the model through an Ollama Modelfile, set "
        "`PARAMETER num_ctx 65536` there instead."
    )


def _maybe_grow_local_window(agent: Any, compressor: Any,
                             request_tokens: int) -> Optional[int]:
    """Grow a managed local model's context window before compressing; returns the new
    window when the ladder granted one, else None."""
    provider = (getattr(agent, "provider", "") or "").strip().lower()
    base_url = getattr(agent, "base_url", "") or ""
    if provider not in ("llamacpp", "llama.cpp", "llama-cpp", "custom") or not (
        "127.0.0.1" in base_url or "localhost" in base_url
    ):
        return None
    try:
        from hermes_cli.local_runtime.growth import maybe_grow_window
        current_window = int(getattr(compressor, "context_length", 0) or 0)
        if current_window <= 0:
            return None
        return maybe_grow_window(
            getattr(agent, "model", "") or "", base_url=base_url,
            session_tokens=int(request_tokens), current_window=current_window,
        )
    except Exception as exc:
        logger.debug("local window growth check failed: %s", exc)
        return None


def _ra():
    """Lazy ``run_agent`` reference so patches on ``run_agent.*`` reach this code path."""
    import run_agent
    return run_agent


def _nous_entitlement_message(capability: str, *, billing: bool = False) -> str:
    """``billing``: the request hit a billing wall. A usage-window account then gets its own next
    step (top-up link); its plan is still live, so the entitlement copy alone would say nothing."""
    try:
        from hermes_cli.nous_account import (
            format_nous_portal_entitlement_message,
            format_usage_window_block_guidance,
            get_nous_portal_account_info,
        )
        account_info = get_nous_portal_account_info(force_fresh=True)
        if billing and (window_guidance := format_usage_window_block_guidance(account_info)):
            return window_guidance
        return format_nous_portal_entitlement_message(
            account_info, capability=capability, in_chat=True
        ) or ""
    except Exception:
        return ""


def _print_guidance(agent, message: str) -> bool:
    """Print each line of ``message`` as a 💡 hint; False when there is nothing to print."""
    if not message:
        return False
    for line in message.splitlines():
        agent._vprint(f"{agent.log_prefix}   💡 {line}", force=True, diagnostic=True)
    return True


def _print_nous_entitlement_guidance(agent, capability: str) -> bool:
    return _print_guidance(agent, _nous_entitlement_message(capability))


def _system_prompt_for_hooks(api_kwargs: Any, request_messages: Any) -> Any:
    """System prompt as sent to the provider (``system`` / ``developer`` / ``instructions`` / ``messages[0]``)
    for observability hooks; None when the request carries none."""
    system_prompt = api_kwargs.get("system")
    if system_prompt is None:
        system_prompt = extract_developer_prompt(request_messages)
    if system_prompt is None:
        system_prompt = api_kwargs.get("instructions")
    if system_prompt is None and isinstance(request_messages, list) and request_messages:
        first = request_messages[0]
        if isinstance(first, dict) and first.get("role") == "system":
            system_prompt = first.get("content")
    return system_prompt


def _is_nous_inference_route(provider: str, base_url: str) -> bool:
    return (provider or "").strip().lower() == "nous" or base_url_host_matches(
        str(base_url or ""), "inference-api.nousresearch.com"
    )


def _billing_or_entitlement_message(
    *, capability: str, provider: str, base_url: str, model: str, unverified: bool = False
) -> str:
    if _is_nous_inference_route(provider, base_url):
        return _nous_entitlement_message(capability, billing=True)

    provider_label = (provider or "").strip() or "the selected provider"
    model_label = (model or "").strip() or "the selected model"

    # Anthropic Pro/Max OAuth surfaces "extra usage" exhaustion as a hard 400 — "add credits"
    # does not apply. ``unverified`` (#82154): the same 400 is returned for a server-side
    # content-filter rejection, so hedge and name the other cause.
    if (provider or "").strip().lower() == "anthropic":
        switch = (
            "You can also switch to an Anthropic API key or another provider with "
            "/model <model> --provider <provider>."
        )
        if unverified:
            return "\n".join([
                f"{provider_label} reported that your Claude subscription usage may be exhausted for "
                f"{model_label} (included quota + extra-usage credits) — but this specific error is "
                "not proof of a billing problem.",
                "If https://claude.ai/settings/usage still shows quota remaining, this is probably NOT "
                "a billing problem: on a Claude subscription (OAuth) token Anthropic returns this same "
                "message when its content filter rejects part of the request — typically a phrase in "
                "the system prompt.",
                "If usage really is exhausted: wait for the billing cycle to reset, or add extra usage "
                "at https://claude.ai/settings/usage",
                switch,
                # The exhaustion latch replays the stored error without a request.
                "Retry with a fresh credential state: `hermes auth reset anthropic`. Until that "
                "cooldown clears, this error can be replayed from cache without contacting the API.",
            ])
        return "\n".join([
            f"{provider_label} reported that your Claude subscription usage is exhausted for "
            f"{model_label} (included quota + extra-usage credits).",
            "Options: wait for the billing cycle to reset, or add extra usage at https://claude.ai/settings/usage",
            switch,
        ])

    # Provider-agnostic billing URL so every text surface shows the same actionable link.
    from agent.billing_links import format_provider_billing_guidance
    return format_provider_billing_guidance(provider=provider, base_url=base_url, model=model)


def _billing_block_dict(provider, base_url, model, message="", *, unverified: bool = False) -> Optional[dict]:
    """Best-effort structured billing descriptor (None if billing_links is unavailable)."""
    try:
        from agent.billing_links import build_billing_block
        block = build_billing_block(
            provider=provider, base_url=str(base_url), model=model, message=message
        ).to_dict()
    except Exception:
        return None
    if block is not None and unverified:
        block["unverified"] = True  # every surface rendering the block can hedge too (#82154)
    return block


def _billing_terminal_label(summary: str, unverified: bool) -> str:
    """Terminal-failure prefix for a billing-classified error; ``unverified`` (#82154) must
    not assert exhaustion as fact."""
    if unverified:
        return (
            "Provider reported usage/credit exhaustion (unverified — the same "
            f"error can be a content-filter rejection, not billing): {summary}"
        )
    return f"Billing or credits exhausted: {summary}"


def _usage_window_refusal(agent, classified, api_messages=None) -> tuple[str, Optional[float], Optional[dict]]:
    """A usage-window 402 in the words of the credits limit line ("You've hit your daily limit · resets
    15:56 · /billing topup to add credits") plus when that allowance frees up (epoch
    seconds), so the chat and the error card say exactly what the notice says and the card can offer
    a retry at the reset. The third item is the structured limit (:class:`agent.plan_limits.LimitHit`
    payload: what ran out, the recommended models that still work, the credits option) every surface
    renders as buttons or a sentence. ``("", None, None)`` for every other billing failure."""
    context = getattr(classified, "error_context", None) or {}
    if not context.get("usage_window"):
        return "", None, None
    try:
        from agent.credits_tracker import _window_hard_stop, window_stop_resets_at_ms
        state = getattr(agent, "_credits_state", None)
        # A full all-scope allowance explains the refusal, and a full top-tier allowance only when none is
        # (``_stop_gauge``).
        stop = _window_hard_stop(state, model_is_free=False) if state is not None else None
        # The server may word the refusal itself (``display_message`` on the 402): shown verbatim, so a
        # reword ships with the API. Without it, the stop line Hermes builds from the gauges.
        display = context.get("display_message")
        server_message = str(getattr(classified, "message", "") or "").strip()
        if isinstance(display, str) and display.strip():
            message = display.strip()
        elif stop:
            message = stop.removeprefix("✕ ").strip()
        elif server_message:
            # Local state says nothing is spent (stale snapshot, or it thinks credits will pay) but the
            # server refused with the window code: its own sentence still beats the generic "out of
            # credits" wall, and keeps the turn on the window card (one place, Open billing) instead of
            # a billing toast + banner + Switch provider card.
            message = server_message
        else:
            return "", None, None
        resets_ms = window_stop_resets_at_ms(state) if state is not None else None
        limit = None
        try:
            from agent.model_metadata import estimate_messages_tokens_rough
            from agent.plan_limits import limit_hit
            hit = limit_hit(agent, message=message,
                            needed_tokens=estimate_messages_tokens_rough(api_messages or []) if api_messages else None)
            limit = hit.to_payload() if hit is not None else None
        except Exception:
            logger.debug("Usage-window limit payload unavailable", exc_info=True)
            limit = None
        return (message, resets_ms / 1000 if isinstance(resets_ms, int) and resets_ms > 0 else None, limit)
    except Exception:
        logger.debug("Usage-window refusal parse failed", exc_info=True)
        return "", None, None


def _billing_failure_result(
    *, classified, summary: str, messages, api_call_count: int, provider: str, base_url, model: str,
    guidance: Optional[str] = None,
    usage_window: tuple[str, Optional[float], Optional[dict]] = ("", None, None),
) -> dict:
    """Structured terminal result for a billing-classified failure — the single construction
    point for the non-retryable abort and max-retries paths (#82154). A usage-window refusal
    reads as its one stop-line sentence instead of the generic "billing exhausted" text."""
    unverified = bool(getattr(classified, "billing_unverified", False))
    if guidance is None and not (tuple(usage_window) + ("",))[0]:  # a window refusal is its own message: no portal fetch
        guidance = _billing_or_entitlement_message(
            capability="model access", provider=provider, base_url=str(base_url), model=model,
            unverified=unverified,
        )
    usage_window_message, usage_window_resets_at, usage_limit = (tuple(usage_window) + (None, None, None))[:3]
    final = usage_window_message or (
        _billing_terminal_label(summary, unverified) + (f"\n\n{guidance}" if guidance else ""))
    extra: dict = {}
    if usage_window_message:
        extra["usage_window_message"] = usage_window_message
        if usage_window_resets_at is not None:
            extra["failure_resets_at"] = usage_window_resets_at
        if usage_limit:
            # Structured: the CLI and the messaging gateway read it off the result; the error surface
            # carries it to the TUI and the desktop card.
            extra["usage_limit"] = usage_limit
    return {
        **extra,
        "final_response": final, "messages": messages, "api_calls": api_call_count,
        "completed": False, "failed": True, "error": summary,
        "failure_reason": classified.reason.value,
        # Classifier's own retry verdict so the UI shows Retry only when a re-run can differ.
        "failure_retryable": bool(classified.retryable),
        "billing_unverified": unverified,
        "billing_block": _billing_block_dict(provider, base_url, model, guidance, unverified=unverified),
    }


def _print_billing_or_entitlement_guidance(
    agent, *, capability: str, provider: str, base_url: str, model: str, unverified: bool = False
) -> bool:
    return _print_guidance(agent, _billing_or_entitlement_message(
        capability=capability, provider=provider, base_url=base_url, model=model,
        unverified=unverified,
    ))


def _bot_prompt_belongs_here(agent, prompt: str) -> bool:
    """A branch copies its parent's prompt, not its Bot Chat identity or permissions."""
    from bots.roster_probe import has_bot_chat_epoch

    if not has_bot_chat_epoch(prompt):
        return True
    from agent.system_prompt import is_bot_chat
    try:
        return is_bot_chat(agent)
    except Exception:
        logger.debug("Cannot verify Bot Chat membership; rebuilding", exc_info=True)
        return False


def _bot_chat_prompt_stale(agent, stored_prompt: str | None) -> bool:
    """Bot Chat capability epoch check for a stored prompt.

    The stored prompt embeds a capability fingerprint; a mismatch is a deliberate
    once-per-change rebuild. Unstamped prompts never match; probe failures fail closed
    to "reuse" so the cache is kept. Legacy upgrade: a Bot Chat prompt predating the
    epoch mechanism gets ONE title-gated migration rebuild; the stamped result cannot
    re-fire. A NULL or empty stored prompt already rebuilds every turn, so this probe
    is not a gate there and must not run.
    """
    if not stored_prompt:
        return False
    try:
        from bots.roster_probe import (
            stored_bot_chat_prompt_needs_upgrade,
            stored_prompt_capability_stale,
        )
        home = None
        try:
            from agent.system_prompt import _agent_home
            home = _agent_home(agent)
        except Exception:
            pass
        if stored_prompt_capability_stale(stored_prompt, home):
            return True
        if not getattr(agent, "_bot_mode_protocol", True):
            return False
        from agent.system_prompt import is_bot_chat
        agent._bot_chat_prompt_owner = is_bot_chat(agent)
        return agent._bot_chat_prompt_owner and bool(stored_bot_chat_prompt_needs_upgrade(stored_prompt, home))
    except Exception:
        return False


def _persist_system_prompt(agent, failure_message: str, *, persist_tools: bool = False) -> None:
    """Persist ``agent._cached_system_prompt`` to the session row; failures log at WARNING
    (with ``failure_message``) because the gateway path (fresh AIAgent per turn) reads
    this row every turn, so a silent failure breaks prefix-cache reuse."""
    if not agent._session_db:
        return
    try:
        from agent.agent_init_session import agent_interface
        from agent.system_prompt import static_prefix_kwargs
        store = agent_interface(agent)
        (store.sessions if store is not None else agent._session_db).update_system_prompt(
            agent.session_id, agent._cached_system_prompt,
            **static_prefix_kwargs(agent, agent._cached_system_prompt))
        if persist_tools:
            from agent.tool_snapshot import persist_agent_tool_names
            persist_agent_tool_names(agent)
    except Exception as exc:
        logger.warning(failure_message, agent.session_id, exc)


def _restore_pinned_tools(agent, session_row) -> list:
    """Pin ``agent.tools`` to the session's persisted array (tools freeze); returns the names
    this surface built BEFORE the pin merged a previous surface's tools back in."""
    from agent.tool_snapshot import agent_tool_names, persist_agent_tool_names, restore_agent_tool_prefix
    built_for_this_surface = agent_tool_names(agent)
    saved_tools = session_row.get("tool_names") if session_row else None
    try:
        pin = json.loads(saved_tools) if saved_tools else None
    except ValueError:
        pin = None  # a pin hash whose row an older build's cleanup swept resolves to itself
    try:
        if pin:
            restore_agent_tool_prefix(agent, pin)
        elif session_row is not None and not getattr(agent, "_persist_disabled", False):
            # No usable pin (swept row, a session from before pins): pin what this turn sends,
            # or every later hop re-derives tools[] until the next compaction.
            persist_agent_tool_names(agent)
    except Exception:
        logger.debug("tool prefix restore skipped", exc_info=True)
    return built_for_this_surface


def _refresh_bot_chat_tools(agent) -> None:
    """Rebuild ``agent.tools`` for a Bot Chat capability refresh through the builder that
    created the session, so the refreshed set is what a fresh desktop/TUI session gets
    (#124211). A canonical Bot Chat never forks, so its tools[] is otherwise a fossil of
    session creation: ``hermes tools enable/disable`` writes ``platform_toolsets`` and the
    automatic between-turns refresh reuses the build-time selection. Only the desktop/TUI
    gateway keeps agents alive across turns; every other surface builds a fresh agent whose
    tools[] already reflects config. No prefix preservation: a disabled toolset must drop,
    and the prompt rebuild this rides on already breaks the cache."""
    from gateway.session_policy import active_policy
    policy = active_policy()
    platform = getattr(agent, "platform", None)
    if policy is None and platform not in ("desktop", "tui"):
        return
    try:
        from agent.tool_snapshot import refresh_agent_mcp_tools
        if policy is not None:
            # Gateway-owned session (managed worker / owner turn): toolsets are frozen in its
            # launch policy, so live config edits never widen or narrow a running session.
            refresh_agent_mcp_tools(agent, enabled_override=list(policy.toolsets),
                                    quiet_mode=True, content_aware=True)
            return
        from tui_gateway.server import _load_disabled_toolsets, _load_enabled_toolsets
        refresh_agent_mcp_tools(
            agent, enabled_override=_load_enabled_toolsets(platform),
            disabled_override=_load_disabled_toolsets(), quiet_mode=True, content_aware=True)
    except Exception as exc:
        logger.warning("Bot Chat capability refresh kept the previous tools for session %s: %s",
                       agent.session_id, exc)


def _restore_or_build_system_prompt(agent, system_message, conversation_history):
    """Restore the cached system prompt from the session DB or build it fresh.

    Mutates ``agent._cached_system_prompt`` and persists a freshly-built prompt on first
    build. Row states ``missing``/``null``/``empty``/``present`` are logged and DB
    failures log at WARNING so silent prefix-cache misses show in ``agent.log``."""
    stored_prompt = None
    stored_state = "missing"
    session_row = None
    if conversation_history and agent._session_db:
        try:
            from agent.agent_init_session import agent_interface
            store = agent_interface(agent)
            if store is not None:
                record = store.sessions.get(agent.session_id)
                session_row = None if record is None else {
                    "system_prompt": record.system_prompt,
                    "tool_names": None if record.tool_pin is None else json.dumps(record.tool_pin),
                    "model_config": record.model_config,
                    "system_prompt_static_len": getattr(record, "system_prompt_static_len", None),
                }
            else:
                session_row = agent._session_db.get_session(agent.session_id)
            if session_row is not None:
                raw_prompt = session_row.get("system_prompt")
                stored_state = "null" if raw_prompt is None else ("empty" if raw_prompt == "" else "present")
                stored_prompt = raw_prompt or None
        except Exception as exc:
            logger.warning(
                "Session DB get_session failed for system-prompt restore (session=%s): %s. "
                "Falling back to fresh build — prefix cache will miss for this turn.",
                agent.session_id, exc,
            )

    stale_field = _stored_prompt_runtime_mismatch(agent, stored_prompt) if stored_prompt else None
    if stored_prompt and stale_field is not None:
        rewritten = _provider_identity_rewrite(agent, stored_prompt, stale_field)
        if rewritten is not None:
            logger.info(
                "Stored system prompt for session %s names provider %r; runtime is %r. Rewrote the "
                "Provider line in place (no rebuild, rest of the prompt byte-identical).",
                agent.session_id, stale_field[1], stale_field[2],
            )
            stored_prompt, stale_field = rewritten, None
    if stored_prompt and stale_field is None and not _bot_prompt_belongs_here(agent, stored_prompt):
        stale_field = ("Bot Chat identity", "Bot Chat", "ordinary session")
    if stored_prompt and stale_field is None:
        # NULL/empty rows never reach this probe: they already rebuild below.
        if _bot_chat_prompt_stale(agent, stored_prompt):
            logger.info(
                "Bot Chat capability epoch changed for session %s; rebuilding system prompt to "
                "adopt the new capability surface (one-time prefix-cache break).",
                agent.session_id,
            )
            # Read BEFORE the build: this rebuild also satisfies any pending prompt refresh.
            refresh_request = requested_epoch(agent)
            # The skills index cache (LRU + disk snapshot) does not watch the skills
            # dir; a capability refresh must rebuild THROUGH it or new skills are lost.
            try:
                from agent.prompt_builder import clear_skills_system_prompt_cache
                clear_skills_system_prompt_cache(clear_snapshot=True)
            except Exception:
                pass
            _refresh_bot_chat_tools(agent)
            agent._cached_system_prompt = agent._build_system_prompt(system_message)
            record_cache_break(agent, "toolset_change")
            stage_surface_switch_note(agent, agent._cached_system_prompt, conversation_history)
            # Persist so the NEXT turn restores the new bytes verbatim (cache break is
            # once per capability change). Tools re-pin too: without it the next
            # turn's pin-restore would resurrect the pre-refresh toolset (#124211).
            # on_session_start not re-fired: continuation.
            _persist_system_prompt(
                agent,
                "Session DB update_system_prompt failed after Bot Chat capability refresh "
                "(session=%s): %s. The refresh will re-fire next turn.",
                persist_tools=True,
            )
            stamp_prompt_epoch(agent, refresh_request)
            return
        refresh_epoch = stored_prompt_refresh_epoch(agent, session_row)
        if refresh_epoch:
            # `hermes sessions refresh-prompts` ran after this prompt was built. Pin tools[] first
            # (the refresh is about instructions; the frozen tool array stays), then rebuild once.
            _restore_pinned_tools(agent, session_row)
            rebuild_for_refresh(agent, system_message, conversation_history, refresh_epoch)
            return
        # Continuing session — reuse the exact system prompt from the
        # previous turn so the Anthropic cache prefix matches.
        agent._cached_system_prompt = stored_prompt
        # The reused bytes may describe the surface this conversation STARTED on; correct that
        # at the tail of the request instead of rebuilding the prompt in front of it (#104414).
        announced_switch = stage_surface_switch_note(agent, stored_prompt, conversation_history)
        # Same contract for tools[]: pin the array to the order this session already
        # sent (tools freeze) instead of re-probing every check_fn on a fresh AIAgent.
        # The pin holds ON the announcing turn too.  tools[] is serialized AHEAD of the system
        # prompt this branch just preserved, so dropping the previous surface's toolset would
        # change the request at token 0 and re-prefill everything behind it — the exact cost
        # #104414 is about, paid on the exact turn we are here to make cheap.  The merge still
        # ADDS what the new surface brought (a tui -> desktop switch pays a break no freeze can
        # avoid), and what it carries FORWARD is named in the note instead, so a tool that can
        # only answer ``tool_error("desktop only")`` here does not read as a live capability.
        built_for_this_surface = _restore_pinned_tools(agent, session_row)
        if announced_switch:
            note_inert_pinned_tools(agent, built_for_this_surface)
        # Prompt-section callbacks are new-session-only; recover their frozen bytes
        # from the persisted prompt so a compression rebuild keeps them. The static
        # prefix is not persisted either; rebuild it for the early cache breakpoint or
        # fresh-per-turn gateway agents fall back to the single-breakpoint layout
        # (reconstruct_static_prefix gates on _use_prompt_caching, fails open to legacy).
        from agent.system_prompt import (
            reconstruct_static_prefix, restore_plugin_prompt_sections, restore_static_prefix,
        )
        restore_plugin_prompt_sections(agent, stored_prompt)
        restore_static_prefix(agent, stored_prompt, (session_row or {}).get("system_prompt_static_len"))
        reconstruct_static_prefix(agent, system_message=system_message)
        return
    if stored_prompt:
        stored_state = "stale_runtime"
        field, stored_value, runtime_value = stale_field
        logger.info(
            "Stored system prompt for session %s has stale runtime identity "
            "(%s: stored=%r runtime=%r); rebuilding for model=%s provider=%s.",
            agent.session_id, field, stored_value, runtime_value,
            getattr(agent, "model", "") or "", getattr(agent, "provider", "") or "",
        )

    if conversation_history and stored_state in ("null", "empty"):
        # Continuing session with an unusable stored prompt: every turn now rebuilds
        # and the prefix cache misses every time.
        logger.warning(
            "Stored system prompt for session %s is %s; rebuilding from scratch this turn. Prefix "
            "cache will miss until the rebuild persists. Investigate the previous turn's "
            "update_system_prompt write path.",
            agent.session_id, stored_state,
        )

    # First turn of a new session (or recovering from a broken stored prompt). Rebuilding an
    # EXISTING session's prompt (cwd drift, model switch) still keeps its pinned tools[]: this
    # surface's own build (the -q footprint, its tool_search catalog) would otherwise be
    # persisted over the pin below. Pinned first, so the prompt describes the tools sent.
    built_for_this_surface = _restore_pinned_tools(agent, session_row)
    # Read before the build: a refresh request landing mid-build still fires next turn.
    refresh_epoch = requested_epoch(agent)
    agent._cached_system_prompt = agent._build_system_prompt(system_message)
    if conversation_history:
        record_prompt_rebuild(agent, stored_prompt, stored_state, agent._cached_system_prompt)

    # The rebuilt prompt describes the CURRENT surface, but a surface note left in the
    # transcript by an earlier switch does not — retire it here too, or a rebuild for an
    # unrelated reason (a model switch) would leave the newest interface statement in the
    # request naming a surface the conversation has left (#104414).
    stage_surface_switch_note(agent, agent._cached_system_prompt, conversation_history)
    note_inert_pinned_tools(agent, built_for_this_surface)

    # Persistence-disabled forks share their parent's session ID and are not real sessions.
    if not getattr(agent, "_persist_disabled", False):
        try:
            from hermes_cli.lifecycle import invoke_hook as _invoke_hook
            _invoke_hook(
                "on_session_start", session_id=agent.session_id, model=agent.model,
                platform=getattr(agent, "platform", None) or "",
            )
        except Exception as exc:
            logger.warning("on_session_start hook failed: %s", exc)

    # Cold-start credits seed (L3) fallback for the first-turn path; TUI/desktop seed at
    # session open, so this is idempotent (skips when _credits_state exists). Fail-open.
    try:
        from agent.credits_tracker import seed_credits_at_session_start
        seed_credits_at_session_start(agent)
    except Exception:
        logger.debug("cold-start credits seed failed (fail-open)", exc_info=True)

    _persist_system_prompt(
        agent,
        "Session DB update_system_prompt failed for session %s: %s. Subsequent turns will "
        "rebuild the system prompt and miss the prefix cache.",
        persist_tools=True,
    )
    stamp_prompt_epoch(agent, refresh_epoch)


def _stored_prompt_matches_runtime(agent, prompt: str) -> bool:
    """Return False when the persisted runtime-identity lines are stale."""
    return _stored_prompt_runtime_mismatch(agent, prompt) is None


def _stored_prompt_runtime_mismatch(agent, prompt: str):
    """Return ``(field, stored, runtime)`` for the first stale identity field; ``None`` when the
    stored prompt matches the runtime and may be reused (the rebuild log names the field).

    Model/provider identity, then cwd drift.  A cwd change is a real content change (context
    files, the workspace snapshot and the coding posture are all resolved from it), so it
    still rebuilds; the runtime surface does not (agent/surface_switch.py).
    The builder omits an empty trailer line, so stored-but-now-empty is a route change too;
    the rebuilt prompt then carries no line and matches from the next turn on.  Stored-empty
    (pre-trailer prompts) keeps reusing."""
    for label, attr in (("Model", "model"), ("Provider", "provider")):
        stored = identity_line_value(prompt, label)
        current = str(getattr(agent, attr, "") or "").strip()
        if stored and stored != current:
            return (label, stored, current)
    # A prompt stamped for another session (a /branch child copies its parent's bytes) must not
    # tell the model a foreign Session ID.  Checked only when the trailer is on: with it off, a
    # "Session ID:" line in project text would read as a mismatch and rebuild every turn.
    stored_sid = identity_line_value(prompt, "Session ID")
    if stored_sid and getattr(agent, "pass_session_id", False) and stored_sid != agent.session_id:
        return ("Session ID", stored_sid, agent.session_id)
    # Compare against resolve_agent_cwd() — the SAME resolver used to build the
    # prompt — so TERMINAL_CWD sessions are not falsely rejected.
    stored_cwd = runtime_host_value(prompt, "Current working directory")
    if stored_cwd:
        current_cwd = str(resolve_agent_cwd())
        if stored_cwd != current_cwd:
            return ("Current working directory", stored_cwd, current_cwd)
    from agent.user_device_prompt import stored_prompt_matches_device
    if not stored_prompt_matches_device(agent, prompt):  # the user's computer was turned on/off or changed
        return ("User device", "stored section", "current devices")
    # Platform is deliberately NOT an identity field: a surface switch does not invalidate the
    # stored bytes, it only makes their interface section out of date, and that is corrected by
    # agent.surface_switch.stage_surface_switch_note without touching the cached prefix (#104414).
    return None


def _provider_identity_rewrite(agent, prompt: str, stale_field):
    """The stored prompt with its ``Provider:`` trailer set to the runtime's, when that line is
    the ONLY stale identity; else ``None`` (rebuild).

    A turn can start on another relay face for the same model (claude-alr <-> claude-dtlr when
    the first-choice pool sheds).  A full rebuild then re-renders every dynamic section, the
    system bytes drift by hundreds of bytes and the whole transcript re-prefills; flipping back
    rebuilds again (t_d1f61f76).  The builder renders the provider only in that line (alibaba
    adds an identity paragraph, so it still rebuilds), and the mid-turn fallback already rewrites
    just these lines (``rewrite_prompt_model_identity``), so a fallback hop lands on the same
    bytes the previous turn sent there."""
    field, stored, current = stale_field
    if field != "Provider" or not current or "alibaba" in (stored, current):
        return None
    rewritten = rewrite_identity_line(prompt, "Provider", current)
    return rewritten if _stored_prompt_runtime_mismatch(agent, rewritten) is None else None


def _get_continuation_prompt(is_partial_stub: bool, dropped_tools: Optional[list[str]] = None) -> str:
    if is_partial_stub and dropped_tools:
        tool_list = ", ".join(dropped_tools[:3])
        return (
            f"{_LENGTH_CONTINUATION_DROPPED_TOOLS_PREFIX}({tool_list}) was too large and "
            "the stream timed out before it could be delivered. Do NOT retry the same tool call "
            "with the same large content. Instead, break the content into multiple smaller tool "
            "calls (e.g. use multiple patch calls or write smaller files). Each tool call's "
            "arguments must be under ~8K tokens to avoid stream timeouts. The cut was a transport "
            "interruption, not a capability change — your tools remain fully available.]"
        )
    return _LENGTH_CONTINUATION_NETWORK_STUB if is_partial_stub else _LENGTH_CONTINUATION_OUTPUT_LIMIT


# Memo for send-path tool-call argument canonicalization (re-run on every historical call
# each iteration). Sound because canonicalization is pure; malformed strings raise before
# being stored, so the repair fallback is never memoized. The byte budget exists because
# argument strings can run 100KB+, so a count bound alone does not bound memory.
_CANON_ARGS_CACHE: dict[str, str] = {}
_CANON_ARGS_CACHE_MAX = 4096
_CANON_ARGS_CACHE_MAX_BYTES = 32 * 1024 * 1024
_canon_args_cache_bytes = 0


def _canonicalize_tool_call_arguments(arg_str: str, sort_keys: bool = True) -> str:
    """Canonical wire form of a tool-call arguments JSON string; raises on malformed input
    (the caller falls back to ``_repair_tool_call_arguments``). ``sort_keys=False`` keeps the
    stored (provider-generated) key order; json.loads preserves it, so the form is still a pure
    function of the stored string."""
    global _canon_args_cache_bytes
    key = arg_str if sort_keys else ("keep", arg_str)
    cached = _CANON_ARGS_CACHE.get(key)
    if cached is not None:
        return cached
    canonical = json.dumps(json.loads(arg_str), separators=(",", ":"), sort_keys=sort_keys)
    _CANON_ARGS_CACHE[key] = canonical
    _canon_args_cache_bytes += len(arg_str) + len(canonical)
    while len(_CANON_ARGS_CACHE) > _CANON_ARGS_CACHE_MAX or (
        _canon_args_cache_bytes > _CANON_ARGS_CACHE_MAX_BYTES and len(_CANON_ARGS_CACHE) > 1
    ):
        try:
            evicted_key = next(iter(_CANON_ARGS_CACHE))
            evicted_len = len(evicted_key if isinstance(evicted_key, str) else evicted_key[1])
            _canon_args_cache_bytes -= evicted_len + len(_CANON_ARGS_CACHE.pop(evicted_key))
        except (StopIteration, KeyError, RuntimeError):
            break
    return canonical


def _clone_message_for_send(msg):
    """Structural clone (dicts/lists recursively, immutable leaves shared) of a history
    message for the per-call API copy, so send-path rewrites never reach the persisted
    transcript (#80498). Cheaper than deepcopy: messages are JSON-shaped and acyclic."""
    if isinstance(msg, dict):
        return {k: _clone_message_for_send(v) if isinstance(v, (dict, list)) else v for k, v in msg.items()}
    if isinstance(msg, list):
        return [_clone_message_for_send(v) if isinstance(v, (dict, list)) else v for v in msg]
    return msg


def keep_tool_arg_order_flag(value) -> bool:
    """``prompt_caching.keep_tool_arg_order`` as read from the merged config: a bool as is, a
    string false/no/off/0 (any case; quoted or from an env var) is off, anything else the default."""
    if isinstance(value, bool):
        return value
    return not (isinstance(value, str) and value.strip().lower() in {"false", "no", "off", "0"})


def _tool_args_sort_keys(agent) -> bool:
    """Sorted keys (upstream bytes) except on Claude relay lanes, which replay the generated key
    order: a seat's proxy splices the generated bytes only on the instance holding the record, so a
    sorted caller split the prompt cache across a seat's instances (t_3b409d8a). The switch
    (``prompt_caching.keep_tool_arg_order``) is read once at agent init; the lane per send."""
    from agent.relay_lanes import is_relay_backed
    return not (getattr(agent, "_keep_tool_arg_order", True) and is_relay_backed(getattr(agent, "provider", None)))


def _canonicalize_api_tool_calls(api_messages, sort_keys: bool = True) -> None:
    """Canonicalize tool-call argument JSON on the send-path copy (copy-on-write for the
    dicts it touches; persisted history untouched)."""
    for am in api_messages:
        tcs = am.get("tool_calls")
        if not tcs:
            continue
        new_tcs = []
        for tc in tcs:
            if isinstance(tc, dict) and "function" in tc:
                fn = tc["function"]
                try:
                    args = _canonicalize_tool_call_arguments(fn["arguments"], sort_keys)
                except Exception:
                    args = _repair_tool_call_arguments(fn["arguments"], fn.get("name", "?"))
                # Copy-on-write as defense in depth: callers may pass shallow copies, and
                # writing into a shared tc["function"] rewrote the stored turn with "{}"
                # on the unrepairable path (#80498).
                tc = {**tc, "function": {**fn, "arguments": args}}
            new_tcs.append(tc)
        am["tool_calls"] = new_tcs


def _fold_tool_name(name: str) -> str:
    """``name`` as ``repair_tool_call`` first reads it: the XML-attribute leak trimmed (a quote or
    angle bracket past index 0), lowercased, ``-`` and space folded to ``_``."""
    return (re.split(r"[\"'<>]", name, maxsplit=1)[0] or name).lower().replace("-", "_").replace(" ", "_")


def _suggest_tool_name(name: str, valid_tool_names, registered_tool_names=()) -> Optional[str]:
    """Available tool to hint at for a name that did not normalize to any, else None. This only
    feeds a hint: a merely similar name can be a different (even opposite) operation, so the
    model must issue the call itself instead of having it run on a guess.

    A tool with the same ``_``-separated words in another order wins (``search_web`` ->
    ``web_search``) when exactly one matches. Otherwise the closest name is taken from the
    available AND the registered tools, and returned only if it is available: a typo of a tool
    this session withholds gets no hint instead of a sibling that does something else. Two names
    tied for closest get no hint either: picking one would steer the model arbitrarily."""
    from difflib import SequenceMatcher
    cleaned = _fold_tool_name(name)
    words = sorted(cleaned.split("_"))
    reordered = [t for t in valid_tool_names if t != cleaned and sorted(t.split("_")) == words]
    if len(reordered) == 1:
        return reordered[0]
    scored = sorted(((SequenceMatcher(None, cleaned, t).ratio(), t)
                     for t in {*valid_tool_names, *registered_tool_names}), reverse=True)
    scored = [s for s in scored if s[0] >= 0.7]
    if not scored or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return None
    return scored[0][1] if scored[0][1] in valid_tool_names else None


def _invalid_tool_name_error_content(name: str, valid_tool_names, denied_tool_names=()) -> str:
    """Error content for an unknown tool name. A blank name is a model echoing tool-call
    syntax seen in data (#47967) — dumping the catalog feeds that loop, so it gets a terse
    error; a nonempty wrong name still gets the catalog to self-correct. A name this session
    withholds (registered, but not among the available tools) is reported missing from this session, with
    no hint; any other name gets a "Did you mean" hint when one available tool is a close match."""
    if not (name or "").strip():
        return (
            "Tool call rejected: the tool name was empty. If tool-call XML or JSON appeared in file "
            "contents or tool output, that is data — do not re-emit it as a tool call. To call a "
            "tool, use a valid name from your tool list; otherwise reply in plain text."
        )
    from tools.registry import registry
    available = ", ".join(sorted(valid_tool_names))
    if name in denied_tool_names:
        # t_91e37407: a fork carries the parent's tool schemas for the prompt cache only.
        return (f"Tool '{name}' is not available to this forked child (its schema comes from the parent "
                f"for the prompt cache only); the call did not run. Available tools: {available}")
    registered = set(registry.get_all_tool_names())
    if _fold_tool_name(name) in registered - set(valid_tool_names):
        return f"Tool '{name}' does not exist in this session. Available tools: {available}"
    suggestion = _suggest_tool_name(name, valid_tool_names, registered)
    hint = f" Did you mean `{suggestion}`?" if suggestion else ""
    return f"Tool '{name}' does not exist.{hint} Available tools: {available}"


def _content_policy_blocked_result(
    messages: list[dict], api_call_count: int, *, final_response: str, error_detail: str,
    boundary_row_id: Optional[int] = None,
) -> dict[str, Any]:
    """Terminal turn result for a content-policy block (deterministic for the unchanged
    prompt, so no retry); shared by the HTTP-200 and exception paths. ``messages`` is the
    CLEAN pre-refusal history (the refused turn is dropped from it). ``boundary_row_id`` is
    the durable row that started the refused run, so the owner drops the exact turn."""
    result = {
        "final_response": final_response, "messages": messages, "api_calls": api_call_count,
        "completed": False, "failed": True, "error": f"content_policy_blocked: {error_detail}",
        "failure_reason": "content_policy_blocked", "failure_retryable": False,
    }
    if boundary_row_id is not None:
        result["refused_turn_boundary_row_id"] = boundary_row_id
    return result


def _partial_turn_result(
    final_response: str, messages: list[dict], api_call_count: int, **flags: Any
) -> dict[str, Any]:
    """Incomplete-turn result whose ``error`` mirrors ``final_response``; ``flags`` add the
    recovery-contract keys (``failed``, ``compression_deferred``, ...)."""
    return {
        "final_response": final_response, "messages": messages, "completed": False,
        "api_calls": api_call_count, "error": final_response, "partial": True, **flags,
    }


def _compression_deferred_result(agent, messages: list[dict], api_call_count: int, reason: str = "lock") -> dict[str, Any]:
    """Soft turn result for a transiently-deferred compression. Both reasons must end as
    ``compression_deferred``, never ``compression_exhausted`` — the gateway wipes the
    session on exhaustion (#9893/#35809). ``failed`` stays False; the turn persists."""
    session = agent.session_id or "none"
    if reason == "transient_block":
        block = getattr(agent, "_compression_blocked_transient", None)
        logger.info(
            "turn deferred: compression transiently blocked (%s) (session=%s) — not counting as "
            "compression exhaustion", block if isinstance(block, str) else "unknown guard", session,
        )
        _final = (
            "Context compression is temporarily paused after a recent failed attempt. Please retry "
            "in a moment — compression will resume automatically (or run /compress to force a retry now)."
        )
    else:
        holder = getattr(agent, "_compression_skipped_due_to_lock", None)
        logger.info(
            "turn deferred: compression lock held by another path (session=%s holder=%s) — not "
            "counting as compression exhaustion", session, holder if isinstance(holder, str) else "unconfirmed",
        )
        _final = (
            "Context compression is already running for this session. Please retry in a moment — "
            "your next message will be processed once the concurrent compression finishes."
        )
    try:
        agent._flush_status_buffer()
    except Exception:
        pass
    return _partial_turn_result(
        _final, messages, api_call_count,
        failed=False, compression_deferred=True, session_id=agent.session_id,
    )


def _provider_overflow_exhausted_result(
    agent, messages: list[dict], conversation_history, api_call_count: int,
    request_pressure_tokens: int, max_compression_attempts: int,
) -> dict[str, Any]:
    """Fail closed when a rebuilt request is still too large after recovery."""
    agent._flush_status_buffer()
    logger.error(
        "%sContext compression failed after %d attempts; rebuilt request "
        "remains over threshold at ~%s tokens.",
        agent.log_prefix, max_compression_attempts, f"{request_pressure_tokens:,}",
    )
    # Host progress-aware timeout (#98722, salvaged from #98741): the provider proved the request does not
    # fit, but this recovery pass spent the full wait budget without a committed summary. Re-sending the
    # unchanged request would bounce off the same overflow error and re-enter compression in the same turn.
    # End the turn with the typed recovery contract instead — transcript intact, no further doomed provider
    # sends.
    # Prior <3 retries (or an earlier successful tool batch) leave a tool-result tail. Closing it here
    # matches interrupt aborts (#48879 / #52592) so the next user turn is not tool→user for strict
    # providers.
    agent._persist_session(messages, conversation_history)
    return _partial_turn_result(
        site_copy("context_overflow", model=agent.model),
        messages, api_call_count, failed=True, compression_exhausted=True,
        turn_exit_reason="context_compression_exhausted",
        failure_reason="context_overflow", failure_retryable=False,
    )


def _rewrite_system_content_blocks(system_message: dict, effective: str) -> bool:
    """Rewrite a cache-decorated system message in place, keeping its blocks (a bare string
    over the ``[static prefix, volatile tail]`` list would drop both cache_control
    breakpoints). Returns False when the shape cannot be safely patched."""
    content = system_message.get("content")
    if not isinstance(content, list) or not content or not all(
        isinstance(part, dict) and part.get("type") == "text" for part in content
    ):
        return False
    if len(content) == 1:
        content[0]["text"] = effective
        return True
    if len(content) in (2, 3):  # [static, volatile] or [static, session rest, ephemeral tail]
        head = "".join(part.get("text") or "" for part in content[:-1])
        if all(part.get("text") for part in content[:-1]) and effective.startswith(head) and effective[len(head):]:
            content[-1]["text"] = effective[len(head):]
            return True
    return False


def _sync_failover_system_message(agent, api_messages, active_system_prompt):
    """Refresh the in-flight system message after a provider failover: ``api_messages`` were
    built pre-failover and are reused each retry. Returns the new ``active_system_prompt``."""
    sp = getattr(agent, "_cached_system_prompt", None)
    if not isinstance(sp, str) or not sp:
        return active_system_prompt
    if api_messages and api_messages[0].get("role") == "system":
        effective = (sp + "\n\n" + agent.ephemeral_system_prompt).strip() if agent.ephemeral_system_prompt else sp
        if not _rewrite_system_content_blocks(api_messages[0], effective):
            api_messages[0]["content"] = effective
    return sp


def _arm_fallback_restart(agent, api_messages, active_system_prompt, _retry):
    """After a successful fallback activation: sync the system message and arm
    ``restart_with_rebuilt_messages``. Callers also zero ``retry_count`` /
    ``compression_attempts`` and ``break`` the retry loop."""
    active_system_prompt = _sync_failover_system_message(
        agent, api_messages, active_system_prompt)
    _retry.primary_recovery_attempted = False
    _retry.restart_with_rebuilt_messages = True
    return active_system_prompt


def _ensure_cached_system_prompt_static(agent, system_message=None) -> None:
    """Rebuild ``_cached_system_prompt_static`` when caching becomes active (#72626): sessions
    restored under a cache-off primary would otherwise fall back to the legacy layout after
    failover to a cache-on provider."""
    from agent.system_prompt import reconstruct_static_prefix
    reconstruct_static_prefix(agent, system_message=system_message, log_label="failover redecoration")


def _peel_moa_guidance(messages: list[dict[str, Any]], guidance: Any) -> list[dict[str, Any]]:
    """Remove MoA reference guidance attached by ``_attach_reference_guidance``."""
    from agent.moa_loop import peel_reference_guidance
    return peel_reference_guidance(messages, guidance)


def _redecorate_prompt_cache_for_provider(
    agent, api_messages: list[dict[str, Any]], *, system_message=None,
    moa_prepared: Optional[dict[str, Any]] = None, tools_for_api: Optional[list[dict[str, Any]]] = None,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]], list[dict[str, Any]]]:
    """Strip and re-apply cache_control for the *current* provider policy — failover
    ``continue`` paths reuse ``api_messages`` (#72626). MoA guidance is peeled and rebased."""
    messages: list[dict[str, Any]] = [dict(m) if isinstance(m, dict) else m for m in (api_messages or [])]
    prepared = moa_prepared
    guidance = prepared.get("guidance") if isinstance(prepared, dict) else None
    if guidance:
        messages = _peel_moa_guidance(messages, guidance)

    strip_anthropic_cache_control(messages)
    planned_tools = strip_anthropic_tool_cache_control(
        tools_for_api if tools_for_api is not None else getattr(agent, "tools", [])
    )
    if prepared is not None and getattr(agent, "provider", None) == "moa":
        # Prepared MoA state is canonical: the synchronous acting-aggregator
        # sender owns its destination-local cache plan after it resolves the slot.
        completions = getattr(getattr(agent.client, "chat", None), "completions", None)
        rebase = getattr(completions, "rebase_prepared_request", None)
        if callable(rebase):
            prepared = rebase(prepared, messages)
            messages = prepared["messages"]
    # Direct attribute access, not getattr: the flags are always initialized on
    # AIAgent, and a default would mask a real init bug as silent cache-off.
    elif agent._use_prompt_caching:
        _ensure_cached_system_prompt_static(agent, system_message=system_message)
        static = getattr(agent, "_cached_system_prompt_static", None)
        from agent.prompt_caching import envelope_tool_part_cache_markers_supported, session_tail_split_prompt
        plan = build_prompt_cache_plan(
            messages,
            planned_tools,
            # Clamp per-destination: a configured 1h regresses to 5m on
            # Qwen/Alibaba routes, whose context cache is 5m-only (#84733).
            cache_ttl=effective_cache_ttl(agent._cache_ttl, provider=agent.provider, model=agent.model,
                                          base_url=getattr(agent, "base_url", "") or "",
                                          auto=getattr(agent, "_cache_ttl_auto", False)),
            native_anthropic=agent._use_native_cache_layout, anchor=agent._fork_cut_row,
            static_system_prefix=static if isinstance(static, str) else None,
            session_system_prompt=session_tail_split_prompt(agent),
            direct_native_tool_cache=getattr(
                agent, "_direct_native_anthropic_tool_cache_capability", lambda: False
            )(),
            # LiteLLM-style envelope routes forward part-level markers into
            # tool_result.content[] → non-retryable 400 (#89886).
            tool_part_markers=envelope_tool_part_cache_markers_supported(
                getattr(agent, "provider", ""), getattr(agent, "base_url", "")
            ),
        )
        messages, planned_tools = plan.messages, plan.tools

    return messages, prepared, planned_tools


def _engine_overrides_hook(engine: Any, name: str) -> bool:
    """True when ``engine`` implements ContextEngine hook ``name`` itself.

    Non-implementing engines must pay nothing per turn; ``hasattr`` is not enough because
    the ABC defines a no-op default. Lazy import avoids a cycle with agent.context_engine."""
    hook = getattr(engine, name, None)
    if engine is None or not callable(hook):
        return False
    try:
        from agent.context_engine import ContextEngine as _CE
        return getattr(hook, "__func__", None) is not getattr(_CE, name)
    except Exception:
        return True


def _apply_context_engine_selection(
    agent: Any, api_messages: list[dict[str, Any]], conversation_messages: list[dict[str, Any]],
    incoming_message: Optional[dict[str, Any]], *, logger: Any,
) -> list[dict[str, Any]]:
    """Run the optional per-turn ``ContextEngine.select_context()`` hook, fail-open: any
    exception or invalid return yields ``api_messages`` unchanged; history is never mutated."""
    engine = getattr(agent, "context_compressor", None)
    if not _engine_overrides_hook(engine, "select_context"):
        return api_messages

    session_label = getattr(agent, "session_id", None) or "-"
    # Structural clones: the engine must not be able to write through nested
    # containers into persisted history; only the request list is acted on (#80498).
    try:
        selected = engine.select_context(
            api_messages,
            conversation_messages=(
                [_clone_message_for_send(m) for m in conversation_messages]
                if conversation_messages is not None else None
            ),
            incoming_message=(
                _clone_message_for_send(incoming_message)
                if isinstance(incoming_message, dict) else incoming_message
            ),
            budget_tokens=getattr(engine, "context_length", 0) or 0,
        )
    except Exception:
        logger.warning(
            "Context engine select_context hook failed; using unmodified request messages (session=%s)",
            session_label, exc_info=True,
        )
        return api_messages

    if selected is None:
        return api_messages
    # Require a NON-EMPTY list of dicts: ``all([])`` is ``True``, so a ``[]`` from a
    # buggy engine would otherwise replace the request instead of failing open.
    if isinstance(selected, list) and selected and all(isinstance(m, dict) for m in selected):
        # The engine may hand back the ``conversation_messages`` clones (or its own dicts) that still
        # carry persistence-only fields; the request copy was stripped BEFORE this hook, so strip the
        # selection too or those fields reach the provider. Dicts without them pass through as-is.
        stripped = [without_persistence_fields(m) for m in selected]
        return selected if all(a is b for a, b in zip(stripped, selected)) else stripped
    logger.warning(
        "Context engine select_context returned an invalid value "
        "(not a non-empty list of dicts); ignoring (session=%s)", session_label,
    )
    return api_messages


def _notify_context_engine_turn_complete(
    agent: Any, messages: list[dict[str, Any]], *, usage: Optional[dict[str, Any]] = None, logger: Any, **meta: Any
) -> None:
    """Notify the active context engine that a user turn has finished (fail-open; the engine
    gets a copy so it cannot mutate the persisted transcript)."""
    engine = getattr(agent, "context_compressor", None)
    from agent.context_engine.host import observe_turn
    observe_turn(engine, messages, usage, turn_id=meta.get("turn_id"), task_id=meta.get("task_id"),
                 api_call_count=meta.get("api_call_count", 0), interrupted=meta.get("interrupted", False),
                 failed=meta.get("failed", False), turn_exit_reason=meta.get("turn_exit_reason"))
    if not _engine_overrides_hook(engine, "on_turn_complete"):
        return
    try:
        # Structural clones: dict(m) would let a hook write into nested containers of the
        # persisted transcript (#80498).
        engine.on_turn_complete([_clone_message_for_send(m) for m in messages], usage=usage, **meta)
    except Exception:
        logger.warning(
            "Context engine on_turn_complete hook failed (session=%s)",
            getattr(agent, "session_id", None) or "-", exc_info=True,
        )


def _preflight_timeout_result(agent, exc, conversation_history) -> dict[str, Any]:
    """Typed recovery result when turn-start preflight compression timed out (#98424): no
    provider call was sent, and surfaces would otherwise hide the actionable guidance."""
    logger.warning(
        "Turn-start preflight compression timed out — ending turn with typed recovery result: %s", exc,
    )
    # Clear the tripwire slot note_turn_start registered (the early return skips the persist
    # funnel). The user row is deliberately NOT persisted (#7100).
    from agent.agent_runtime_helpers import note_turn_persisted
    note_turn_persisted(agent)
    # Not _COMPRESSION_TIMEOUT_FINAL_RESPONSE — that describes a different state
    # (compression ran, could not reduce); the exception text carries the guidance.
    return _partial_turn_result(
        str(exc), list(conversation_history or []), 0,
        failed=True, compression_exhausted=True, turn_exit_reason="context_compression_timeout",
        failure_reason="context_overflow", failure_retryable=False,
    )


@dataclass
class _LoopState:
    """Every local the turn loop threads through the phase helpers in ``agent/turn_*.py``.

    Helpers take the loop locals they need as keyword arguments named like these fields and
    return a verdict whose non-``action``/``result`` fields carry the same names;
    :func:`_run_phase` passes and copies them back by name, so a new helper input/output
    needs a field here and nothing else. Per-iteration slots are rebound by the phases
    before any later phase reads them, exactly as the former inline locals were."""

    # Fixed for the turn.
    user_message: Any
    system_message: Any
    original_user_message: Any
    conversation_history: Any
    effective_task_id: Any
    turn_id: Any
    _should_review_memory: Any
    _plugin_user_context: Any
    _ext_prefetch_cache: Any
    _spoken_reply_note: Any
    # Turn-scoped state (rebound by the phases).
    messages: Any
    active_system_prompt: Any
    current_turn_user_idx: Any
    _preflight_compression_blocked: Any
    # Compression attempt cap shared by the pre-API gate, 413 handlers and post-tool compaction:
    # a consecutive-ineffective-attempt backstop, rearmed only after a provider response
    # reports a prompt below threshold.
    max_compression_attempts: Any
    api_call_count: int = 0
    final_response: Any = None
    interrupted: bool = False
    failed: bool = False
    codex_ack_continuations: int = 0
    length_continue_retries: int = 0
    # Backstop for the refunding restarts (redirect / rebuilt-for-fallback). Unlike
    # ``retry_count`` (rebound to 0 each iteration) this survives across iterations until a
    # response arrives, so a runaway interrupt/redirect that keeps re-arming a restart flag
    # cannot refund the iteration budget forever and hold the turn lease indefinitely.
    restart_count: int = 0
    # Routes a rebuilt-for-fallback restart already moved to this turn: a new route gets a
    # fresh ``restart_count`` allowance (t_5e3d611f), a repeat keeps counting.
    restart_routes: set = field(default_factory=set)
    refusal_breaker_pass: bool = False  # let through at half-open: the rest of the turn goes up
    _outer_error_count: int = 0  # outer-loop exceptions this turn (#92450), see _MAX_OUTER_LOOP_ERRORS
    truncated_tool_call_retries: int = 0
    truncated_response_parts: list[tuple[str, bool]] = field(default_factory=list)
    compression_attempts: int = 0
    _last_preflight_pressure: Optional[int] = None
    # A provider overflow outweighs the rough-estimate calibration that defers preflight after
    # compaction: stays armed until the rebuilt request is below the threshold.
    _provider_overflow_recovery_pending: bool = False
    # A compression host-timeout ended the turn; finalize reuses the gateway context-recovery
    # contract (error/partial/compression_exhausted) (#98722).
    _compression_timeout_exhausted: bool = False
    _turn_exit_reason: str = "unknown"  # diagnostic: why the loop ended
    # Answer held back by a verification gate (best user-facing result if the continuation
    # exhausts the budget) and whether it was streamed as interim; ``_response_was_previewed``
    # is set ONLY if it becomes the final response (#65919).
    _pending_verification_response: Any = None
    _pending_verification_response_previewed: bool = False
    # Blackbox: per-turn token/cost/latency accumulator (fork). Each successful provider call
    # appends a dict at the usage-commit site (turn_usage); folded into the on_session_end
    # ``turn_usage`` kwarg by finalize_turn(_turn_calls=...). Same list object is published on
    # ``agent._blackbox_turn_calls`` for the run_agent forwarder's backstop.
    _turn_calls: list[dict[str, Any]] = field(default_factory=list)
    # MoA guidance retained across a pre-API compression, rebased next iteration (no second fan-out).
    pending_moa_prepared_request: Any = None
    # Failed requests on the current route this turn (on_session_end ``failure_attempts``).
    route_attempts: RouteAttemptTally = field(default_factory=RouteAttemptTally)
    # Per-iteration slots.
    request_logger: Any = None
    api_messages: Any = None
    tools_for_api: Any = None
    _moa_prepared_request: Any = None
    approx_tokens: Any = None
    request_pressure_tokens: Any = None
    total_chars: Any = None
    # Fork (Blackbox): the route that SERVED this call, captured at dispatch (turn_api_call) so a
    # mid-turn model switch cannot misprice the call; and the per-call request composition
    # (turn_request_assembly), attached to the per-call ``_turn_calls`` entry.
    _call_route: Any = None
    _dispatched_pressure: int = 0
    _call_composition: Any = None
    thinking_spinner: Any = None
    api_start_time: Any = None
    retry_count: int = 0
    max_retries: Any = None
    _retry: Any = None
    finish_reason: str = "stop"
    response: Any = None  # None when every retry failed
    api_kwargs: Any = None  # None until built; read by the except handlers
    api_request_id: Any = None
    _original_api_kwargs: Any = None
    _llm_middleware_trace: Any = None
    api_duration: Any = None
    assistant_message: Any = None
    # Fork (agent/confab_notice.py): out-of-band notice on this iteration's response, and
    # whether it was announced for the first time this turn (set by normalize_model_response,
    # read by finish_text_response).
    _confab_notice: Any = None
    _new_confab_notice: Any = False
    _iteration_budget_charged: bool = False


# _LoopState fields seeded from TurnContext (same name minus the leading underscore).
_CTX_FIELDS = frozenset({
    "user_message", "original_user_message", "conversation_history", "effective_task_id", "turn_id",
    "_should_review_memory", "_plugin_user_context", "_ext_prefetch_cache", "messages",
    "active_system_prompt", "current_turn_user_idx", "_preflight_compression_blocked", "_spoken_reply_note",
})
# Keyword names each phase helper takes (minus ``agent``), cached per function object.
_PHASE_PARAMS: dict[Any, tuple] = {}
# Verdict fields the loop latches (only ever sets True) instead of copying back:
# ``handle_api_error`` reports overflow recovery per call and must not clear an earlier arm.
_LATCHED_VERDICT_FIELDS = {"handle_api_error": frozenset({"_provider_overflow_recovery_pending"})}




# ── Fork-only helpers (carried from the pre-extraction conversation_loop; consumers: turn_usage,
# turn_finalizer, codex_runtime, chat_completion_helpers, agent_runtime_helpers) ─────────────────

def _record_served_service_tier(agent: Any, response: Any) -> None:
    """Stamp the response's SERVED ``service_tier`` and WARN on a downgrade.

    OpenAI reports the tier that actually served a request on the response
    (not in ``usage``). A request for ``ultrafast`` answered with ``default``
    was silently rate-limited to Standard; surface it instead of letting the
    turn look like it ran at the requested tier.
    """
    # Per call: a response without a tier leaves the latest call's served
    # tier unknown instead of inheriting an earlier call's value.
    agent._served_service_tier = None
    served = getattr(response, "service_tier", None)
    if not isinstance(served, str) or not served.strip():
        return
    served = served.strip().lower()
    agent._served_service_tier = served
    requested = (getattr(agent, "request_overrides", None) or {}).get("service_tier")
    try:
        from hermes_cli.fast_mode_contracts import (
            SERVED_TIER_ECHO_UNRELIABLE_PROVIDERS,
            service_tier_downgraded,
        )
    except Exception:
        return
    provider = str(getattr(agent, "provider", "") or "").strip().lower()
    if provider in SERVED_TIER_ECHO_UNRELIABLE_PROVIDERS:
        logger.debug(
            "service_tier requested=%s served-echo=%s on %s (echo not authoritative)",
            requested,
            served,
            provider,
        )
        return
    if service_tier_downgraded(requested, served):
        logger.warning(
            "service_tier requested=%s but served=%s (model=%s provider=%s); "
            "this call ran and bills at the served tier",
            requested,
            served,
            getattr(agent, "model", None),
            getattr(agent, "provider", None),
        )

def _current_turn_tail_tool_index(
    messages: list[dict[str, Any]], turn_start_idx: Optional[int] = None
) -> Optional[int]:
    """Index of the newest ``role:"tool"`` message of the CURRENT turn, else None.

    Anything before the current turn's user message belongs to a previous
    turn.  Appending there buries the text before the previous final reply
    and the new user message (the model ignores it) and mutates cached
    history (prompt-cache prefix break).

    ``turn_start_idx`` is the loop's ``current_turn_user_idx``.  When it
    points at a user message, the scan runs back to it and passes over the
    synthetic mid-turn user nudges (length continuation, Codex incomplete,
    verify/kanban stop guards) that follow this turn's tool results.
    Without a valid index the scan stops at the first ``role:"user"``.

    A completed ``assistant`` response (it carries ``finish_reason``: a stop-gate
    candidate or a truncation partial) newer than every tool row means that round
    was already answered and sent: inserting after its tool result rewrites
    history the provider has seen (t_3f6a01ee: a steer landed before the final
    reply after a kanban stop nudge, and the bridge reseeded on the diverged
    replay). A redirect placeholder has no ``finish_reason`` and is passed over.
    """
    bound_known = (
        isinstance(turn_start_idx, int)
        and not isinstance(turn_start_idx, bool)
        and 0 <= turn_start_idx < len(messages)
        and isinstance(messages[turn_start_idx], dict)
        and messages[turn_start_idx].get("role") == "user"
    )
    lower = turn_start_idx + 1 if bound_known else 0
    for i in range(len(messages) - 1, lower - 1, -1):
        msg = messages[i]
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "tool":
            return i
        if (role == "assistant" and msg.get("finish_reason")) or (role == "user" and not bound_known):
            return None
    return None

def _build_moa_pricing_calls(
    advisor_calls: list[dict[str, Any]],
    aggregator_usage: Any,
    *,
    aggregator_model: str,
    aggregator_provider: str | None,
    aggregator_base_url: str | None,
    aggregator_tier_prompt_tokens: int | None = None,
    aggregator_tier_last_usage: dict[str, int] | None = None,
    aggregator_tier_requests: int | None = None,
) -> list[dict[str, Any]]:
    """Return physical advisor + aggregator calls for Blackbox pricing."""
    from agent.usage_pricing import USAGE_UNKNOWN_FIELDS

    calls = [dict(call) for call in advisor_calls if isinstance(call, dict)]
    calls.append({
        **{key: bool(getattr(aggregator_usage, key, False)) for key in USAGE_UNKNOWN_FIELDS},
        "model": aggregator_model,
        "provider": aggregator_provider,
        "base_url": aggregator_base_url,
        "input_tokens": aggregator_usage.input_tokens,
        "output_tokens": aggregator_usage.output_tokens,
        "cache_read_tokens": aggregator_usage.cache_read_tokens,
        "cache_write_tokens": aggregator_usage.cache_write_tokens,
        "reasoning_tokens": aggregator_usage.reasoning_tokens,
        "tier_prompt_tokens": aggregator_tier_prompt_tokens,
        "tier_last_usage": aggregator_tier_last_usage,
        "tier_requests": aggregator_tier_requests,
    })
    return calls

def _compressor_usage_dict(usage: Any) -> dict[str, Any]:
    """The context-occupancy payload for ``update_from_response``.

    Only the three legacy aggregate keys the compressor actually reads
    (``agent/context_compressor.py::update_from_response``). Built from ONE
    usage object so the prompt/completion/total it stores cannot come from
    different sources — which is the whole point at the MoA call site, where the
    turn's REPORTED counts are the aggregator+advisor fold but the window
    occupancy is the aggregator's alone (r6 round-4 finding 2).
    """
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
    }

def _canonical_usage_from_response(
    response: Any, *, provider: str | None, api_mode: str | None
) -> CanonicalUsage:
    """Normalize a response's usage; omission is UNKNOWN, never measured zero.

    An omitted payload leaves EVERY bucket unmeasured, so every discriminator
    is set — not just the aggregate ``usage_unknown``. Consumers read these
    flags narrowly (``output_tokens_unknown`` alone gates the ``out=`` log and
    the thin card's output line; ``prompt_tokens_unknown`` ORs the three input
    flags), so an aggregate-only UNKNOWN would still let a narrow reader print
    this call's placeholder 0 as a measurement.
    """
    response_usage = getattr(response, "usage", None)
    if not response_usage:
        return CanonicalUsage.fully_unknown()
    return normalize_usage(response_usage, provider=provider, api_mode=api_mode)

def _bump_counter(agent: Any, name: str, delta: Any) -> None:
    setattr(agent, name, int(getattr(agent, name, 0) or 0) + int(delta or 0))

def _account_unaccepted_billed_call(
    agent: Any,
    entry: dict[str, Any],
    turn_calls: Optional[list[dict[str, Any]]],
    turn_id: Optional[str],
) -> None:
    """Fold ONE billed-but-unaccepted response into the session + turn totals.

    Mirrors the accept-site commit (session_* counters, absorbing UNKNOWN
    latches, cost, state.db delta, Blackbox ``_turn_calls``) but prices the
    call at the route that actually served it (captured at the transport
    chokepoint), not at the fallback the agent has since switched to. The
    ``last_turn_usage`` snapshot and the context compressor are deliberately
    NOT touched: a rejected response is spend, not the conversation's window.
    """
    provider = entry.get("provider") or None
    model = entry.get("model") or ""
    base_url = entry.get("base_url") or None
    usage = _canonical_usage_from_response(
        entry.get("response"), provider=provider, api_mode=entry.get("api_mode") or None
    )
    call_flags = {key: bool(getattr(usage, key)) for key in USAGE_UNKNOWN_FIELDS}
    prior_api_calls = int(getattr(agent, "session_api_calls", 0) or 0)
    _bump_counter(agent, "session_prompt_tokens", usage.prompt_tokens)
    _bump_counter(agent, "session_completion_tokens", usage.output_tokens)
    _bump_counter(agent, "session_total_tokens", usage.total_tokens)
    _bump_counter(agent, "session_api_calls", 1)
    _bump_counter(agent, "session_input_tokens", usage.input_tokens)
    _bump_counter(agent, "session_output_tokens", usage.output_tokens)
    _bump_counter(agent, "session_cache_read_tokens", usage.cache_read_tokens)
    _bump_counter(agent, "session_cache_write_tokens", usage.cache_write_tokens)
    _bump_counter(agent, "session_reasoning_tokens", usage.reasoning_tokens)
    for flag, is_set in call_flags.items():
        if is_set:
            setattr(agent, f"session_{flag}", True)
    if turn_calls is not None and entry.get("turn_id", "") == (turn_id or ""):
        turn_calls.append({
            **call_flags,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.total_tokens,
            "output_tokens_unknown": bool(usage.output_tokens_unknown),
            "latency_s": 0.0,
            "composition": None,
            # Price at the serving route (Blackbox cost.py reads these).
            "provider": provider or "",
            "model": model,
            "base_url": base_url or "",
            "accepted": False,
            # claude-duet/duet only (t_2fd76742): a rejected response was still billed; keep its receipt.
            **({"duet_receipt": _receipt} if (_receipt := receipt_for_response(
                entry.get("response"), provider, model)) is not None else {}),
        })
    cost_result = estimate_usage_cost(
        model, usage, provider=provider, base_url=base_url
    )
    cost_status = _session_cost_status_with_known_spend(
        _moa_session_cost_status(cost_result, [], None),
        session_cost_usd=getattr(agent, "session_estimated_cost_usd", 0.0),
    )
    if cost_result.amount_usd is not None:
        agent.session_estimated_cost_usd = float(
            getattr(agent, "session_estimated_cost_usd", 0.0) or 0.0
        ) + float(cost_result.amount_usd)
    agent.session_cost_status = merge_session_cost_status(
        getattr(agent, "session_cost_status", None),
        cost_status,
        prior_api_calls=prior_api_calls,
    )
    session_id = getattr(agent, "session_id", None)
    if getattr(agent, "_session_db", None) and session_id:
        try:
            if not getattr(agent, "_session_db_created", True):
                agent._ensure_db_session()
            from agent.turn_usage import queue_usage
            queue_usage(
                agent,
                session_id=session_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                estimated_cost_usd=(
                    float(cost_result.amount_usd)
                    if cost_result.amount_usd is not None
                    else None
                ),
                cost_status=cost_status,
                cost_source=cost_result.source,
                billing_provider=provider,
                billing_base_url=base_url,
                billing_mode="subscription_included"
                if cost_result.status == "included" else None,
                model=model,
                api_call_count=1,
                **call_flags,
            )
        except Exception as exc:
            logger.debug("Unaccepted billed-call persistence failed: %s", exc)

def _settle_unaccepted_billed_responses(
    agent: Any,
    turn_calls: Optional[list[dict[str, Any]]],
    turn_id: Optional[str],
    *,
    committing: bool = False,
) -> int:
    """Account every billed response the loop did not accept; return the count.

    ``agent._billed_unaccounted`` is filled by the transport chokepoint
    (``chat_completion_helpers._note_billed_response``) once per billed
    HTTP-200 — the same event that writes the per-call ledger row. Settling
    it here keeps ``session_api_calls`` / the turn rollup equal to the ledger:

    * ``committing=True`` (the accept site): the LATEST entry is the response
      being committed and is accounted by the normal path, so it is dropped;
      anything older was billed and rejected within this attempt.
    * ``committing=False`` (start of a model attempt, turn start, turn end):
      no response is being accepted, so every parked entry was rejected.

    Telemetry must never break the conversation loop.
    """
    pending = getattr(agent, "_billed_unaccounted", None)
    if not isinstance(pending, list) or not pending:
        return 0
    entries = list(pending)
    del pending[:]
    if committing:
        entries = entries[:-1]
    settled = 0
    for entry in entries:
        try:
            _account_unaccepted_billed_call(agent, entry, turn_calls, turn_id)
            settled += 1
        except Exception:
            logger.warning("Unaccepted billed-call accounting failed", exc_info=True)
    if settled:
        logger.info(
            "Accounted %d billed provider response(s) the loop rejected "
            "(turn=%s)", settled, turn_id or "",
        )
    return settled

def _capture_measured_usage_anchor(
    usage: Any, messages: list[dict[str, Any]], *, context_prompt_tokens: int | None = None,
) -> Any:
    """Build an exact context anchor only from fully measured usage. ``context_prompt_tokens`` replaces a
    prompt count that sums several hops (Gemini long decode) with the one actually in the window."""
    if bool(getattr(usage, "total_tokens_unknown", False)):
        return None
    return capture_usage_anchor(context_prompt_tokens or usage.prompt_tokens, usage.output_tokens, messages)

def _last_turn_snapshot_kwargs(usage: Any) -> dict[str, Any]:
    """The five ``last_turn_*`` kwargs for ``queue_token_counts``.

    These are SNAPSHOT columns, written ``COALESCE(?, existing)``
    (``hermes_state._TOKEN_DELTA_SNAPSHOT_FIELDS``), and the sessions schema
    has no per-bucket VALUE-preserving companion (the ``*_unknown`` flags record
    provenance, not the value) — so a 0 written here is
    indistinguishable from a measured 0 and, because ``COALESCE(0, existing)``
    is ``0``, it also DESTROYS the previous turn's real persisted split. An
    unmeasured call must therefore write ``None`` and leave the last real
    snapshot standing, rather than stamping an unmeasured zero over it.

    All five move together: the snapshot is one turn's coherent split, so
    mixing this call's measured buckets with a prior turn's retained ones
    would persist a blend of two different turns.
    """
    if bool(getattr(usage, "total_tokens_unknown", False)):
        return {
            "last_turn_input_tokens": None,
            "last_turn_output_tokens": None,
            "last_turn_cache_read_tokens": None,
            "last_turn_cache_write_tokens": None,
            "last_turn_reasoning_tokens": None,
        }
    return {
        "last_turn_input_tokens": usage.input_tokens,
        "last_turn_output_tokens": usage.output_tokens,
        "last_turn_cache_read_tokens": usage.cache_read_tokens,
        "last_turn_cache_write_tokens": usage.cache_write_tokens,
        "last_turn_reasoning_tokens": usage.reasoning_tokens,
    }

def _session_cost_status_with_known_spend(
    call_status: str, *, session_cost_usd: Any
) -> str:
    """Do not relabel a session that already holds priced dollars as unknown.

    ``session_cost_status`` describes the SESSION, not one call. One
    unpriceable call inside a session with real accumulated spend makes that
    session's total incomplete — which the codebase spells ``partial`` — not
    wholly unmeasured. Declaring ``unknown`` while
    ``session_estimated_cost_usd`` still carries every previously priced
    dollar both misreports the session in ``/cost`` and ``insights`` and
    permanently strands it: ``unknown`` is outside the repricing allowlist,
    so the mislabel never heals.
    """
    if call_status != "unknown":
        return call_status
    try:
        has_known_spend = float(session_cost_usd or 0) > 0
    except (TypeError, ValueError):  # pragma: no cover - defensive
        has_known_spend = False
    return "partial" if has_known_spend else "unknown"

_SESSION_STATUS_COMPLETENESS = {
    "included": 0,
    "actual": 1,
    "estimated": 1,
    "priced_zero": 1,
    "partial": 2,
    "unknown": 3,
}

def merge_session_cost_status(
    previous: Any, incoming: str, *, prior_api_calls: Any = None
) -> str:
    """Worst-of merge: a session's label can never get MORE complete over time.

    ``session_cost_status`` is a property of the whole session, but it is
    written once per provider call from that call's own verdict, which makes
    the last call's completeness the session's — in both directions.

    The priced-then-unknown direction was already handled (by
    ``_session_cost_status_with_known_spend``: an unpriceable call beside real
    accumulated dollars is ``partial``). The mirror was not (r6 round-4
    finding 13): an unpriceable call FOLLOWED by a priced one overwrote the
    session back to ``estimated`` — a label that claims a complete total — even
    though that total still omits the first call's unpriceable spend. Since
    this PR now persists usage-less calls rather than dropping them, the
    session really does know it is missing something, and must keep saying so.

    The algebra: an incomplete session cannot become complete by spending more
    money, so ``partial`` and ``unknown`` absorb. A prior ``unknown`` meeting a
    later COMPLETE label degrades to ``partial``, not back to ``unknown``: the
    session does now hold priced dollars, just not all of them. That is the
    same rule ``_session_cost_status_with_known_spend`` applies within one
    call, and it keeps the row inside the repricing allowlist instead of
    stranding it (``unknown`` is filtered out of reprice forever).

    ``prior_api_calls`` is the load-bearing discriminator, NOT a convenience.
    A fresh agent initialises to ``session_cost_status = "unknown"``
    (``agent/agent_init.py``) with zero calls accounted — that is *unstarted*,
    not *incomplete*, and treating it as incomplete would permanently pin every
    session's first priced call to ``partial``. When no call has been accounted
    yet there is no previous session state to merge with, so ``incoming`` wins
    outright. Callers pass the count taken BEFORE this call's increment.
    """
    try:
        if prior_api_calls is not None and int(prior_api_calls or 0) <= 0:
            return incoming
    except (TypeError, ValueError):  # pragma: no cover - defensive
        pass
    prev = str(previous or "").strip()
    if prev not in _SESSION_STATUS_COMPLETENESS:
        return incoming
    prev_rank = _SESSION_STATUS_COMPLETENESS[prev]
    incoming_rank = _SESSION_STATUS_COMPLETENESS.get(incoming, 3)
    if incoming_rank >= prev_rank:
        return incoming
    # Incoming claims MORE completeness than the session has earned.
    if prev == "unknown" and incoming_rank <= 1:
        return "partial"
    return prev

def _moa_session_cost_status(
    cost_result: Any,
    advisor_calls: list[dict[str, Any]],
    advisor_cost: Any = None,
) -> str:
    """Reconcile the aggregator status with every physical MoA advisor.

    A known-only advisor subtotal is not a complete cost when another advisor's
    usage was unpriceable. Blackbox already reconciles physical calls worst-of;
    the session lane must not downgrade the same turn back to ``estimated``.

    The mirror case is reconciled here too: an unpriceable AGGREGATOR beside
    priced advisors is ``partial``, not ``unknown`` — the turn really did
    spend the advisor dollars that the advisor-cost addition below adds to the
    session total. For a non-MoA turn (no advisor calls, no advisor cost)
    ``any_known`` stays False, so the existing ``unknown`` is still returned.

    UNPRICEABLE IS NOT THE SAME QUESTION AS UNMEASURED (r6 round-4 finding 1).
    An advisor is just as commonly unpriceable with fully MEASURED usage: an
    uncatalogued route makes ``estimate_usage_cost`` return
    ``amount_usd=None, status="unknown"`` with every token count real and no
    unknown FLAG set. ``moa_loop._run_reference`` already priced each advisor at
    its own route and ``MoAChatCompletions`` sums only non-None advisor costs,
    so those real dollars never enter ``advisor_cost`` — and skipping the
    flagless advisors here let the session lane report ``estimated`` (a
    COMPLETE label) for a total missing them, while ``plugins/blackbox/cost.py``
    called the same turn ``partial``. So each advisor's OWN pricing verdict is
    consulted, and the usage flags are only the fallback for an advisor that
    carries no verdict at all.
    """
    any_unpriceable = cost_result.amount_usd is None
    any_known = cost_result.amount_usd is not None or advisor_cost is not None
    for call in advisor_calls:
        if not isinstance(call, dict):
            continue
        if "cost_usd" in call or "cost_status" in call:
            # This advisor's own verdict from its own route. `cost_usd is None`
            # covers BOTH ways it can be unpriceable — unmeasured tokens and an
            # uncatalogued route — so no separate flag/route check is needed.
            # A subscription-included advisor prices at a real Decimal("0"), so
            # it lands in `any_known` here exactly as it does below.
            if call.get("cost_usd") is None or call.get("cost_status") == "unknown":
                any_unpriceable = True
            else:
                any_known = True
            continue
        usage_unknown = any(bool(call.get(key)) for key in USAGE_UNKNOWN_FIELDS)
        if not usage_unknown:
            continue
        route = resolve_billing_route(
            call.get("model") or "",
            provider=call.get("provider"),
            base_url=call.get("base_url"),
        )
        # Included-route cost is known independently of missing token counts.
        if route.billing_mode == "subscription_included":
            any_known = True
        else:
            any_unpriceable = True
    if any_unpriceable:
        return "partial" if any_known else "unknown"
    return cost_result.status

def _is_auth_resolution_error(api_error: Exception) -> bool:
    """True for the Anthropic SDK's keyless-client ``TypeError``.

    The Anthropic SDK raises ``TypeError("Could not resolve authentication
    method. Expected either api_key or auth_token to be set…")`` at REQUEST time
    when a client was constructed with no key. This happens when a credential
    pool is exhausted under a cap (a single-key relay pool marks its one key
    exhausted on a 429, then a rebuild resolves an empty ``runtime_api_key``).

    It is a *client-construction* error (WE built the client with no key), NOT a
    local programming bug and NOT an upstream auth rejection (a real 401 arrives
    in a provider response body, classified via status code). Excluding it from
    ``is_local_validation_error`` routes it through the normal error classifier
    to the defined ``auth`` terminal instead of a turn-killing "local bug" abort.
    The primary fix (``AIAgent._swap_credential`` never building a keyless client)
    means this is normally never reached; this is the backstop for any rebuild
    site that still surfaces the shape. Mirrors the ``NoneType is not iterable``
    carve-out below.
    """
    return (
        isinstance(api_error, TypeError)
        and "could not resolve authentication method" in str(api_error).lower()
    )

def _resolve_skills_prompt_text(agent) -> str:
    """Return the skill-index substring embedded in the system prompt.

    Used only by the request-composition telemetry (compose_request_breakdown)
    to split the System-prompt bucket into identity/rules vs skill catalog.
    Display-only — never affects the bytes actually sent.

    Prefers the stash set during a from-scratch prompt build
    (``agent._skills_prompt_text``).  On the gateway path a fresh AIAgent is
    constructed per turn and the system prompt is usually RESTORED verbatim
    from the session DB (see _restore_or_build_system_prompt), so the stash is
    never set and stays "".  In that case recompute it here via the cached
    ``build_skills_system_prompt`` (in-process LRU + disk snapshot, so this is
    cheap), mirroring the exact gating used in build_system_prompt_parts:
    only when the skills tools are present.  Best-effort: any failure returns
    the (possibly empty) stash so telemetry never breaks the loop.
    """
    stashed = getattr(agent, "_skills_prompt_text", "") or ""
    if stashed:
        return stashed
    try:
        valid = getattr(agent, "valid_tool_names", None) or set()
        if not any(n in valid for n in ("skills_list", "skill_view", "skill_manage")):
            return ""
        _r = _ra()
        avail_toolsets = {
            ts for ts in (_r.get_toolset_for_tool(t) for t in valid) if ts
        }
        text = _r.build_skills_system_prompt(
            available_tools=valid,
            available_toolsets=avail_toolsets,
        ) or ""
        # Memoize so subsequent calls this turn skip the recompute.
        try:
            agent._skills_prompt_text = text
        except Exception:
            pass
        return text
    except Exception:
        return stashed

_PLACEHOLDER_FINAL_TEXTS = frozenset({"No response requested."})

_BRIDGE_CLOSER_FINAL_TEXTS = frozenset({"Proceeding."})

_BRIDGE_CLOSER_PROVIDER_RE = re.compile(r"^claude-bpx-\d+$|^claude-bpr$")

_TURN_ENDED_WITHOUT_REPLY = "(turn ended without a reply)"

def classify_placeholder_final_text(text, *, prior_was_tool, already_nudged, provider=None, history=None):
    """Route a known placeholder final text.

    Returns ``"empty"`` when the placeholder should be treated as an empty
    post-tool response (the once-only nudge fires), ``"notice"`` when it must
    be replaced by :data:`_TURN_ENDED_WITHOUT_REPLY`, and ``None`` for every
    other text — including the empty string, which keeps its own ladder, and
    a real short reply such as "Done.". The bridge closer "Proceeding." is
    recognised on a bridge lane or when an earlier assistant closer survives
    in the retained transcript after a provider switch.
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if stripped not in _PLACEHOLDER_FINAL_TEXTS and not (
        stripped in _BRIDGE_CLOSER_FINAL_TEXTS
        and (
            (isinstance(provider, str) and _BRIDGE_CLOSER_PROVIDER_RE.match(provider.strip().lower()))
            or any(
                msg.get("role") == "assistant"
                and isinstance(msg.get("content"), str)
                and msg["content"].strip() == stripped
                for msg in (history or ())
            )
        )
    ):
        return None
    if prior_was_tool and not already_nudged:
        return "empty"
    return "notice"

def _return_interrupted(
    agent,
    messages: list,
    conversation_history,
    api_call_count: int,
    interrupt_text: str,
    *,
    effective_task_id=None,
    close_tail: bool = True,
):
    """Shared interrupt-unwind for the conversation loop.

    Closes any dangling tool tail into an API-valid turn, tears down any
    task-scoped resources acquired during the turn (open VMs / browser
    sessions / remote agents — otherwise a /stop that halts mid-turn leaks
    them), persists the truncated transcript, clears the cooperative interrupt
    flag, and returns the standard interrupted result dict. Used by BOTH the
    top-of-fallback-loop checkpoint and the API-error-branch interrupt handler
    so the two returns cannot drift.

    Unlike the normal loop exit (`finalize_turn`), an early interrupt `return`
    from inside the retry loop bypasses the finalizer, so cleanup must be done
    here — matching the other early returns in this loop (e.g. the
    content-policy block) that call `_cleanup_task_resources` before returning.

    ``interrupt_text`` MUST describe the actual site (the error-branch text
    names the API error; the loop-top text says "before the next model call") —
    do NOT reuse the error-branch text at loop-top, where ``error_type`` /
    ``api_error`` don't exist.
    """
    close_interrupted_tool_sequence(
        messages,
        interrupt_text,
        interrupted_assistant_tail=close_tail, stopped=True,
    )
    if effective_task_id is not None:
        try:
            agent._cleanup_task_resources(effective_task_id)
        except Exception:
            logger.debug("interrupt cleanup: _cleanup_task_resources failed", exc_info=True)
    agent._persist_session(messages, conversation_history)
    agent.clear_interrupt()
    return {
        "final_response": interrupt_text,
        "messages": messages,
        "api_calls": api_call_count,
        "completed": False,
        "interrupted": True,
    }


def _run_phase(fn, agent, state: _LoopState, **extra):
    """Call phase helper ``fn`` with the loop locals it names, copy its verdict fields back.

    ``extra`` supplies non-state arguments (the caught exception). Returns the verdict so
    the caller can act on ``.action`` / ``.result``."""
    params = _PHASE_PARAMS.get(fn)
    if params is None:
        params = _PHASE_PARAMS[fn] = tuple(p for p in inspect.signature(fn).parameters if p != "agent")
    was_grace = fn is begin_iteration and bool(agent._budget_grace_call)
    verdict = fn(agent, **{n: extra[n] if n in extra else getattr(state, n) for n in params})
    if fn is begin_iteration:
        state._iteration_budget_charged = verdict.action != "break" and not was_grace
    latched = _LATCHED_VERDICT_FIELDS.get(getattr(fn, "__name__", ""), ())
    for f in fields(verdict):
        if f.name in ("action", "result"):
            continue
        value = getattr(verdict, f.name)
        if f.name not in latched:
            setattr(state, f.name, value)
        elif value:
            setattr(state, f.name, True)
    return verdict


def _run_api_retry_loop(agent, s: _LoopState) -> Optional[dict[str, Any]]:
    """One API call with its retry/recovery loop (guard → build → call → check, error handlers).

    Returns a turn result dict when a phase ends the turn, else None once the loop is left
    (success, a restart armed on ``s._retry``, interrupt, or retries exhausted)."""
    from agent import refusal_breaker as _refusal_breaker
    from agent import route_identity as _route
    from hermes_cli.middleware import RequestBlocked, SdkMiddlewareError
    while s.retry_count < s.max_retries:
        _ng = _run_phase(nous_rate_limit_guard, agent, s)
        if _ng.action == "return":
            return _ng.result
        if _ng.action == "break":
            return None
        _rb = _run_phase(refusal_breaker_guard, agent, s)
        if _rb.action == "return":
            return _rb.result
        # Route note: computed per rung against the route about to be tried; it rides this
        # request only and is committed (transcript, then Known) only when the rung succeeds.
        _route_call = _route.prepare_call(agent, s)
        try:
            _bq = _run_phase(build_api_request, agent, s)
            if _bq.action == "return":
                return _bq.result
            if _run_phase(perform_api_call, agent, s).action == "break":
                return None
            _rc = _run_phase(check_api_response, agent, s)
            if _route.call_succeeded(s, _rc.action):  # a validated answer from this route only
                _refusal_breaker.note_upstream_answer(
                    getattr(agent, "session_id", None), getattr(agent, "provider", None),
                    getattr(agent, "model", None))
            if _route_call is not None and _route.call_succeeded(s, _rc.action):
                _route_call = _route.commit_call_safely(agent, s, _route_call)
            if _rc.action == "return":
                return _rc.result
            if _rc.action == "break":
                return None
        except (RequestBlocked, SdkMiddlewareError) as refusal:
            return handle_refused_api_attempt(agent, s, refusal)
        except InterruptedError:
            if _run_phase(handle_api_interrupt, agent, s).action == "break":
                return None
        except Exception as api_error:
            _ae = _run_phase(handle_api_error, agent, s, api_error=api_error)
            if _ae.action == "return":
                return _ae.result
            if _ae.action == "break":
                return None
        finally:
            _route.abandon_call(s, _route_call)
    return None


def _finalize_from_state(agent: Any, s: _LoopState) -> dict[str, Any]:
    """Post-loop finalization (agent/turn_finalizer.finalize_turn) fed from the loop state."""
    return finalize_turn(agent, **{
        name: getattr(s, name)
        for name in inspect.signature(finalize_turn).parameters if name != "agent"
    })


def _turn_without_loop(agent: Any, s: _LoopState, block_message: str) -> Optional[dict[str, Any]]:
    """The turn's result when it never enters the generic loop, else None. A ``pre_llm_call``
    veto finalizes with no inference request (the block message closes the transcript pair);
    the opt-in codex app-server runtime runs the whole turn in its subprocess
    (agent/transports/codex_app_server_session.py)."""
    if block_message:
        s.thinking_spinner = stop_thinking_spinner(agent, s.thinking_spinner)
        s.final_response, s._turn_exit_reason = block_message, PRE_LLM_BLOCK_EXIT_REASON
        return _finalize_from_state(agent, s)
    return _codex_app_server_turn(agent, s) if agent.api_mode == "codex_app_server" else None


def _codex_app_server_turn(agent: Any, s: Any) -> Optional[dict[str, Any]]:
    """The codex app-server's result for this turn, or None when its failure activated a fallback and the
    generic loop retries the same user turn."""
    # No loop boundary here, so ``set-model --live`` cannot apply in place: mark the run so
    # the write side stops promising it (fork: kanban worker live route).
    from hermes_cli.kanban_worker_route import mark_live_route_unsupported
    mark_live_route_unsupported(
        agent, reason="codex_app_server runtime has no in-run switch point; "
        "the route applies on the next dispatch (use --reclaim to apply now)",
    )
    # The codex thread takes no api_content sidecar and keeps every input, so only the spoken-reply
    # note rides it (the reply must be brief); per-turn pre_llm_call context would pile up there.
    user_input = s.user_message
    if isinstance(user_input, str) and s._spoken_reply_note:
        user_input = f"{user_input}\n\n{s._spoken_reply_note}"
    codex_result = agent._run_codex_app_server_turn(
        user_message=user_input, original_user_message=s.original_user_message,
        messages=s.messages, effective_task_id=s.effective_task_id,
        should_review_memory=s._should_review_memory, turn_id=s.turn_id,
    )
    from agent.turn_recovery import activate_codex_app_server_fallback
    if not activate_codex_app_server_fallback(agent, codex_result):
        return codex_result
    # Fallback activation rewrote provider/model/api_mode: retry this same user turn on the generic
    # loop below, keeping codex's projected rows and its failed API call in the turn's accounting.
    s.api_call_count = int(codex_result.get("api_calls") or 0)
    s.active_system_prompt = _sync_failover_system_message(agent, None, s.active_system_prompt)
    return None


def _run_conversation_turn(
    agent,
    user_message: Any,
    system_message: str | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
    stream_callback: Optional[callable] = None,
    persist_user_message: Optional[Any] = None,
    persist_user_timestamp: Optional[float] = None,
    persist_user_display_kind: Optional[str] = None,
    persist_user_display_metadata: Optional[dict[str, Any]] = None,
    persist_user_platform_id: Optional[str] = None,
    turn_author: Optional[dict[str, Any]] = None,
    title_user_message: Optional[str] = None,
    prelude: Optional[Prelude] = None,
) -> dict[str, Any]:
    """Run a complete conversation with tool calling until completion; returns the result dict.

    ``stream_callback``: per-text-delta callback (TTS). ``persist_user_message``: clean text to
    store when ``user_message`` carries API-only synthetic prefixes; timestamp / platform id are
    stored as metadata (platform id lets restart drain recovery dedup).
    ``title_user_message``: optional pre-injection text for titles only (None uses the
    model-facing message; an empty string suppresses titling for this turn).
    ``persist_user_display_*``:
    display-only event rendering; the model still receives the message unchanged.
    ``prelude``: scripted tool calls played before the first model call (``agent/turn_scripted_prelude.py``)."""
    # The gateway caches agents across turns; compression state is per-turn, or a stale
    # in-place boundary would make a later uncompressed result look compacted.
    agent._last_compaction_in_place = agent._last_compression_attempt_recorded = False
    agent._last_compression_attempt_in_place = None
    # Same per-turn lifetime: a compaction that ABORTED (stalled summariser / no-progress timeout)
    # on an earlier turn must not make a later, healthy turn look aborted to the gateway's
    # /compress feedback branch.
    agent._last_compaction_aborted = False
    agent._last_compaction_abort_reason = ""
    begin_fast_mode_turn(agent, conversation_history)

    # Adopt ~/.hermes/.env credential/base-url edits made since the last turn — a
    # Settings save updates .env, not this worker's client (#67821). No-op if unchanged.
    try:
        agent._try_refresh_env_client_credentials()
    except Exception:
        logger.debug("per-turn env credential refresh failed", exc_info=True)

    # A loaded ``hold_stream`` transform in this profile: the user sees only its rewritten final, made
    # by the transforms live now (a plugin reload mid-turn cannot drop them before the final). Set
    # before any exit, so an early one never reads the previous turn's hold.
    agent._held_transforms = held_stream_transforms()
    agent._hold_stream = bool(agent._held_transforms)

    # Per-turn setup: build_turn_context mutates ``agent`` and returns the locals the loop reads.
    try:
        _ctx = build_turn_context(
            agent, user_message, system_message, conversation_history, task_id,
            stream_callback, persist_user_message, persist_user_timestamp,
            persist_user_display_kind=persist_user_display_kind,
            persist_user_display_metadata=persist_user_display_metadata,
            persist_user_platform_id=persist_user_platform_id,
            turn_author=turn_author,
            restore_or_build_system_prompt=_restore_or_build_system_prompt,
            install_safe_stdio=_install_safe_stdio,
            sanitize_surrogates=_sanitize_surrogates,
            summarize_user_message_for_log=_summarize_user_message_for_log,
            set_session_context=set_session_context,
            set_current_write_origin=set_current_write_origin,
            ra=_ra,
            title_user_message=title_user_message,
        )
    except PreflightCompressionTimedOut as _preflight_timeout_exc:
        return _preflight_timeout_result(agent, _preflight_timeout_exc, conversation_history)
    _staged_row = getattr(agent, "_current_turn_staged", None)
    if getattr(agent, "_memory_write_origin", None) == "background_review" and isinstance(_staged_row, dict):
        stamp_origin(_staged_row, "review")
    # Voice turns may run on auxiliary.voice_chat: bound after the prompt/row/compaction were settled
    # against the main model, undone in finalize_turn (and run_conversation's finally on early exits).
    from agent.voice_turn_route import begin_voice_turn_route
    _ctx.active_system_prompt = begin_voice_turn_route(agent, _ctx.messages, _ctx.active_system_prompt)

    # Per-turn agent state (the gateway caches agents across turns, so none of this may
    # leak into the next message): interim-commentary dedup spans the whole turn but not
    # the next; a SessionDB append failure (and its classified cause) halts only this turn;
    # a failed compression-tip adoption is reported only against its own turn; the
    # thinking-only-truncation one-shot must not survive an interrupted turn; credential-
    # pool refresh tallies cap same-entry refreshes on a persistent 401 (#26080); usage
    # for on_turn_complete() stays None on turns that never reach a response.
    agent._delivered_interim_texts = set()
    agent._incremental_persistence_failed = False
    agent._last_persistence_error_cause = agent._last_lock_wait = None
    agent._compression_adoption_failed = False
    agent._ephemeral_reasoning_off = False
    agent._auth_pool_refresh_counts = {}
    agent._last_turn_usage = None

    s = _LoopState(
        system_message=system_message,
        max_compression_attempts=getattr(agent, "max_compression_attempts", 3),
        **{f.name: getattr(_ctx, f.name.lstrip("_")) for f in fields(_LoopState) if f.name in _CTX_FIELDS},
    )
    # Blackbox per-turn accumulator (LOCAL to this turn; re-entrant-safe across subagents).
    # Tier the provider reports it SERVED on this turn's latest call (None until a response
    # carries one); see _record_served_service_tier. The list is published so early returns and
    # raises that never reach finalize_turn still record their turn
    # (turn_finalizer.emit_unfinalized_session_end).
    agent._served_service_tier = None
    agent._blackbox_turn_calls = (s.turn_id, s._turn_calls)
    agent._turn_original_user_message = (s.turn_id, s.original_user_message)
    # A previous turn that ended through an early ``return`` can leave billed-but-unaccepted
    # responses parked. Their tokens were spent: count them in the session totals now (they carry
    # the old turn id, so they are NOT added to this turn's rollup).
    _settle_unaccepted_billed_responses(agent, s._turn_calls, s.turn_id)
    # Failing-call evidence is scoped to the turn that stashed it: a pre-call failover in THIS
    # turn would otherwise consume a previous turn's parked evidence as its own trigger and
    # corrupt the fallback ledger's classification (C6, #1211).
    try:
        from agent import fallback_events as _fbe_turn
        _fbe_turn.clear_pending(agent)
    except Exception:
        logger.debug("fallback_events.clear_pending failed", exc_info=True)
    if (early_result := _turn_without_loop(agent, s, _ctx.plugin_block_message)) is not None:
        return early_result

    _prelude_action, _prelude_result = play_prelude(agent, s, prelude)
    if _prelude_action == "return":
        return _prelude_result
    while _prelude_action != "break" and allows_another_model_call(agent, s.api_call_count):
        if _run_phase(begin_iteration, agent, s).action == "break":
            break
        _run_phase(prepare_iteration, agent, s)
        _run_phase(route_change_offload, agent, s)
        _run_phase(assemble_api_request, agent, s)
        _pg = _run_phase(run_preflight_gate, agent, s)
        if _pg.action == "return":
            return _pg.result
        if _pg.action == "break":
            break
        if _pg.action == "continue":
            continue
        _run_phase(announce_api_call, agent, s)

        s.api_start_time, s.retry_count, s.max_retries = time.time(), 0, agent._api_max_retries
        s._retry, s.finish_reason, s.response, s.api_kwargs = TurnRetryState(), "stop", None, None
        s.api_request_id = agent._current_api_request_id = f"{s.turn_id}:api:{s.api_call_count}"

        early_result = _run_api_retry_loop(agent, s)
        if early_result is not None:
            return early_result

        _rs = _run_phase(apply_retry_restarts, agent, s)
        if _rs.action == "break":
            break
        if _rs.action == "continue":
            continue

        try:
            _ri = _run_phase(normalize_model_response, agent, s)
            if _ri.action == "return":
                return _ri.result
            if _ri.action == "continue":
                continue
            _v = _run_phase(
                run_tool_round if s.assistant_message.tool_calls else finish_text_response, agent, s
            )
            if _v.action == "return":
                return _v.result
            if _v.action == "break":
                break
            if _v.action == "continue":
                continue
        except Exception as e:
            if _run_phase(handle_outer_loop_error, agent, s, e=e).action == "break":
                break

    # Turn end: a response billed after the last accepted one (e.g. rejected and then the loop
    # broke out) is spent inside THIS turn.
    _settle_unaccepted_billed_responses(agent, s._turn_calls, s.turn_id)
    result = _finalize_from_state(agent, s)
    if s._compression_timeout_exhausted:
        # Reuse the gateway's context-recovery contract: transcript stays intact while
        # future input can move to a clean session (#98722).
        result.update(error=_COMPRESSION_TIMEOUT_FINAL_RESPONSE, partial=True, compression_exhausted=True)
    return result


@turn_retry_receipt.turn_scoped
def run_conversation(
    agent,
    user_message: Any,
    system_message: str | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
    task_id: str | None = None,
    stream_callback: Optional[callable] = None,
    persist_user_message: Optional[Any] = None,
    persist_user_timestamp: Optional[float] = None,
    persist_user_display_kind: Optional[str] = None,
    persist_user_display_metadata: Optional[dict[str, Any]] = None,
    persist_user_platform_id: Optional[str] = None,
    turn_author: Optional[dict[str, Any]] = None,
    title_user_message: Optional[str] = None,
    prelude: Optional[Prelude] = None,
    *, hold_silence_reply: bool = False,
) -> dict[str, Any]:
    """Run one turn (see ``_run_conversation_turn``) and export the current-turn boundary.

    Every envelope that leaves the loop — success, partial/error, interrupt, retry-exhausted,
    tool-limit, preflight timeout, codex runtime — passes through here, so the
    ``{turn_id, current_turn_user_idx}`` pair is stamped beside the exact ``messages`` it
    addresses, after every history rewrite including post-turn micro-compaction.
    """
    from agent.turn_context import export_current_turn_boundary
    from agent.turn_finalizer import fence_result_reply, settle_held_final
    from agent.prompt_cache_lifecycle import end_turn_prompt_cache_warming
    from agent import turn_tool_tally
    from agent.interrupt_control import export_intervention, reset_intervention
    from agent.voice_turn_route import end_voice_turn_route
    from agent.turn_observer_lifecycle import observe_turn_completion
    from agent.message_metadata import turn_token_scope
    from tools.vision_tools_history_budget import native_turn_images

    preload_turn_completion_modules()
    agent._hold_silence_reply = hold_silence_reply is True
    _open_steer = getattr(agent, "_open_steer", None)   # a new turn accepts steers (t_2b16f0e6)
    if callable(_open_steer):
        _open_steer()
    # Steer / redirect / interrupt set this mid-turn; the result reports whether the turn ran untouched.
    reset_intervention(agent)
    turn_tool_tally.reset(agent)
    agent._voice_review_reasoning = None
    # Images attached natively to this user turn stay visible to vision_analyze for the turn, so
    # it does not embed the same pixels a second time into the same request (#76411).
    turn_agent = _TURN_AGENT.set(agent)
    try:   # t_b83a6cf7: the export is the anchor's last reader; the anchor never outlives the turn, raised or not
        with native_turn_images(user_message), observe_turn_completion(agent) as observation, turn_token_scope():
            try:
                result = _run_conversation_turn(
                    agent,
                    user_message,
                    system_message=system_message,
                    conversation_history=conversation_history,
                    task_id=task_id,
                    stream_callback=stream_callback,
                    persist_user_message=persist_user_message,
                    persist_user_timestamp=persist_user_timestamp,
                    persist_user_display_kind=persist_user_display_kind,
                    persist_user_display_metadata=persist_user_display_metadata,
                    persist_user_platform_id=persist_user_platform_id,
                    turn_author=turn_author,
                    title_user_message=title_user_message,
                    prelude=prelude,
                )
            finally:
                # t_e2e44436: every exit drops the turn's fork capture; a later fork takes main's path.
                agent._fork_turn_prefix = agent._fork_compacted_prefix = None
                # Exit paths that skip finalize_turn (which drains and closes) still close steering
                # (t_2b16f0e6). No drain here: anything already buffered keeps main's behaviour.
                _close_steer = getattr(agent, "_close_steer", None)
                if callable(_close_steer):
                    _close_steer()
                # t_634b4ddf: a fallback line held for same-cause collapse posts by
                # turn end at the latest (chain exhausted, terminal error, interrupt).
                from agent.fallback_cause import flush_banner
                flush_banner(agent)
                from agent.turn_usage import flush_pending_moa_usage
                flush_pending_moa_usage(agent)
                end_voice_turn_route(agent)
                # Every turn exit (early returns included): a machine session stops warming; a chat a
                # person types into keeps its budget of keep-alives while idle (prompt_cache_lifecycle).
                end_turn_prompt_cache_warming(agent)
            observation.result = result
        fence_result_reply(result)
        # Joined before settle_held_final so a held transform sees the lead, unless a collapsed partial already ran it.
        from agent.primary_auth_fallback import lead_failed_turn_with_primary_auth
        lead_failed_turn_with_primary_auth(agent, result)
        settle_held_final(agent, result)
        result = export_current_turn_boundary(agent, result, user_message)
    finally:
        agent._turn_user_row = None
        _TURN_AGENT.reset(turn_agent)
    export_intervention(agent, result)
    turn_tool_tally.export(agent, result)
    turn_retry_receipt.export(agent, result)
    _close_durable_failed_turn(agent, result)
    from agent.reply_delivery import export_pending_reply
    export_pending_reply(agent, result)
    return result


_FAILED_TURN_ERROR_MAX_CHARS = 2000


def _failed_turn_display_metadata(agent, result: dict) -> dict:
    """The error text and ``error_surface`` a client needs to redraw the failed turn's error
    card from the transcript, after the live ``message.complete`` frame is gone. Every
    string is redacted with ``force=True``: the error came from a provider/tool, so a
    secret echoed in it must not reach the durable store (the redaction e2e boundary)."""
    from agent.error_surface import build_error_surface_from_result

    try:
        surface = build_error_surface_from_result(
            result, provider=agent.provider or "", model=agent.model or ""
        )
    except Exception:
        logger.debug("failed-turn error surface unavailable", exc_info=True)
        surface = None
    error = str(result.get("error") or "").strip()[:_FAILED_TURN_ERROR_MAX_CHARS]
    metadata = {k: v for k, v in (("error", error), ("error_surface", surface)) if v}
    return _redact_display_metadata(metadata)


def _redact_display_metadata(metadata: dict) -> dict:
    """Force-redact every string in a display_metadata payload (dicts and lists included).

    display_metadata is persisted via ``SessionDB.append_message`` and re-delivered to
    clients, so it sits downstream of the turn's own content redaction: an error string
    that escaped a provider or tool would otherwise reach the 'store' and 'export' sinks
    verbatim. ``force=True`` keeps the boundary closed even when ``security.redact_secrets``
    is off, matching the compressor's persistence boundary."""
    from agent.redact import redact_sensitive_text

    def _redact(value):
        if isinstance(value, str):
            return redact_sensitive_text(value, force=True)
        if isinstance(value, dict):
            return {k: _redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_redact(v) for v in value]
        return value

    return {k: _redact(v) for k, v in metadata.items()}


def _close_durable_failed_turn(agent, result: Any) -> None:
    """Append a Hermes-authored assistant boundary when a failed turn left its durable tail open
    (``OPEN_TURN_TAIL_ROLES``: the accepted ``user`` row, or a ``tool`` row when a call ran before
    the failure), in place on ``result["messages"]`` and in SessionDB.

    The terminal-failure paths (content-policy refusal, ``_Trunc.end_turn``, retry exhaustion,
    interrupt before any assistant text) persist the accepted user row and return without
    reaching ``finalize_turn``; the next prompt then appends a second user row and
    ``repair_message_sequence`` merges the failed request into the new one. The gateway
    compensates with ``_hmwa_close_failed_turn``; CLI, TUI/Desktop and ACP hosts hand
    ``result["messages"]`` straight back as history, so the seam is here.

    Excluded: the context-pressure classes (``compression_exhausted``, ``compression_deferred``,
    ``failure_reason == "context_overflow"``) — appending to an already-oversized session is the
    #1630 growth loop; their repair is rotation or a retry. ``content_policy_blocked`` too: the
    WHOLE refused turn is erased from the conversation — the user message, any tool rounds that ran,
    and the refusal (the owner rewinds it durably: the gateway owner-side for Bot Chat, the CLI/ACP
    owner for their direct DB; in-memory surfaces return the pre-refusal history). Erasing the whole
    turn (tool rounds included) is deliberate: the user keeps SEEING the message in the chat, but the
    model is never re-sent the content that tripped the filter, so the chat is not locked. A closing
    boundary would only be written to be rewound. Idempotence
    is keyed on the DURABLE tail (``latest_conversation_role``), so a redelivery or a tail
    already closed by another writer is a no-op, and the gateway's own closer then no-ops in turn.
    """
    try:
        if not isinstance(result, dict) or result.get("completed") is True:
            return
        if (
            result.get("compression_exhausted") or result.get("compression_deferred")
            or result.get("failure_reason") in ("context_overflow", "content_policy_blocked")
        ):
            return
        messages = result.get("messages")
        db, session_id = getattr(agent, "_session_db", None), getattr(agent, "session_id", None)
        if not isinstance(messages, list) or not messages or db is None or not session_id:
            return
        from agent.agent_init_session import agent_interface
        store = agent_interface(agent)
        if getattr(agent, "_persist_disabled", False) or (
            (store.messages if store is not None else db).latest_conversation_role(session_id) not in OPEN_TURN_TAIL_ROLES
        ):
            return
        # Scope the "did a tool run" scan to this turn when its boundary is proven; otherwise
        # hedge over the whole list rather than under-report a possible side effect.
        start = result.get("current_turn_user_idx")
        turn_messages = messages[start:] if isinstance(start, int) and 0 <= start < len(messages) else messages
        notice = (result["final_response"] if result.get("failure_reason") == "oversized_user_message"
                  else failed_turn_notice(turn_messages))
        boundary = {
            "role": "assistant", "content": notice, "display_kind": FAILED_TURN_DISPLAY_KIND,
        }
        if failure := _failed_turn_display_metadata(agent, result):
            boundary["display_metadata"] = failure
        append_message(messages, boundary)
        agent._flush_messages_to_session_db(messages)
    except Exception:
        logger.debug("failed-turn boundary not written", exc_info=True)


__all__ = ["run_conversation"]
