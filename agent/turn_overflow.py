"""Overflow recovery for the conversation turn loop: 413 payload-too-large and
context-length errors after ``classify_api_error``.

Each path either compresses and signals a restart, defers softly (compression lock /
transient block), or ends the turn with a typed result. Nothing here imports
``agent.conversation_loop`` at module level (cycle); loop-internal helpers and the token
estimators that tests patch on the loop module are imported lazily inside the handlers.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Tuple
from urllib.parse import urlsplit

from agent.conversation_compression import (
    COMPRESSION_RETRY_MESSAGES_STATUS_TEMPLATE, COMPRESSION_RETRY_TOKENS_STATUS_TEMPLATE,
    COMPRESSION_RETRY_TOO_LARGE_STATUS_TEMPLATE, compression_blocked_transiently,
    compression_skipped_due_to_lock, context_compression_timed_out,
)
from agent.conversation_compression_image_shrink import (
    apply_cached_image_shrinks, compute_payload_image_target_bytes,
    has_cached_image_shrinks, parse_payload_limit_bytes,
    shrink_and_cache_image_parts,
)
from agent.error_classifier import FailoverReason
from agent.message_sanitization import serialized_messages_bytes
from agent.model_metadata import (
    get_context_length_from_provider_error, is_output_cap_error,
    parse_available_output_tokens_from_error,
)
from agent.process_transport import is_local_server
from agent.turn_failure_copy import site_copy, stamp_failure
from agent.turn_interrupt_exit import (
    end_turn_on_compression_interrupt, is_interrupt_requested, restart_after_compression,
    save_unfinalized_turn, unfinalized_result,
)
from agent.turn_retry_state import TurnRetryState

logger = logging.getLogger("agent.conversation_loop")

_RETRY_HINT = "   💡 Try /new to start a fresh conversation, or /compress to retry compression."

_AttemptKind = Literal["payload_too_large", "context_overflow"]
_ATTEMPT_EXHAUSTED: dict[_AttemptKind, tuple[str, str]] = {
    "payload_too_large": (
        "❌ Max compression attempts ({cap}) reached for payload-too-large error.",
        "%s413 compression failed after %d attempts.",
    ),
    "context_overflow": ("❌ Max compression attempts ({cap}) reached.", "%sContext compression failed after %d attempts."),
}

# A provider "context exceeded" whose request (incl. the output reservation) is under this share
# of the known window is not explained by the transcript; the rough estimator is ±30%, so a real
# overflow (request ≈ window) never lands below half.
_UNEXPLAINED_REJECTION_FRACTION = 0.5
# The provider measured the overflow itself only when it quotes a token count ("233153 tokens")
# or the comparison form ("233153 > 200000"). Any other digit run (request id, timestamp, port)
# is not a measurement and must not turn an unexplained rejection into a session reset.
_PROVIDER_MEASURED_COUNT_RE = re.compile(r"\d[\d,]{3,}\s*(?:input\s+)?tokens?\b|\d{4,}\s*>\s*\d{4,}", re.IGNORECASE)

_MINIMAX_ANTHROPIC_URLS = ("https://api.minimax.io/anthropic", "https://api.minimaxi.com/anthropic")


def _pass_proved_nothing(agent: Any) -> bool:
    """The last compaction pass aborted (summariser failure, configured abort, overload) or hit the
    host timeout, so it did not show the history cannot shrink. Plugin ContextEngines may not
    declare the flag, hence getattr."""
    return (
        getattr(agent.context_compressor, "_last_compress_aborted", False) is True
        or context_compression_timed_out(agent)
    )


def _payload_too_large_verdict(user_dominates: bool) -> dict[str, Any]:
    """``fail_turn`` kwargs for a 413 that compaction could not fix (#167519): a fresh session only
    when prior turns are most of the bytes."""
    return {
        "compression_exhausted": not user_dominates,
        "reason": (FailoverReason.payload_too_large if user_dominates else FailoverReason.context_overflow).value,
    }


def _summary_server_failure_aborted(agent: Any, *, correlated_only: bool = False) -> bool:
    """True when THIS compression pass aborted on a transient summary-route server error
    (``correlated_only``: only when attempt telemetry proves it)."""
    compressor = getattr(agent, "context_compressor", None)
    if (
        getattr(compressor, "_last_compress_aborted", False) is not True
        or getattr(compressor, "_last_summary_server_failure", False) is not True
    ):
        return False
    attempt_id = getattr(agent, "_compression_attempt_id", None)
    telemetry = getattr(compressor, "_last_compression_telemetry", None)
    if isinstance(attempt_id, str) and isinstance(telemetry, dict):
        return telemetry.get("attempt_id") == attempt_id and telemetry.get("failure_class") == "summary_server_failure"
    return not correlated_only


@dataclass
class OverflowVerdict:
    """Outcome of ``recover_from_overflow``.

    ``action`` is one of ``"return"`` (end the turn with ``result``), ``"break"``
    (restart the API call — a ``_retry.restart_with_*`` flag is set), ``"continue"``
    (retry the call immediately) or ``"fallthrough"`` (not an overflow error, or
    overflow recovery declined — continue generic error handling). The remaining
    fields are the loop locals the handler may have rebound."""

    action: str
    result: Optional[dict[str, Any]]
    messages: list[dict[str, Any]]
    active_system_prompt: Any
    conversation_history: Any
    approx_tokens: int
    compression_attempts: int
    provider_overflow_recovery_pending: bool
    is_context_length_error: bool


@dataclass(kw_only=True)
class _Recovery(OverflowVerdict):
    """Working state shared by the overflow sub-handlers — the verdict itself, plus the
    read-only call context; handlers mutate the loop-local fields and ``done()`` stamps
    the action."""

    agent: Any
    api_messages: Any
    system_message: Any
    effective_task_id: Any
    api_call_count: int
    max_compression_attempts: int
    overflow_reason: Optional[str] = None  # the classifier's reason, recorded on each compression attempt
    action: str = "fallthrough"
    result: Optional[dict[str, Any]] = None
    provider_overflow_recovery_pending: bool = False
    is_context_length_error: bool = False

    def done(self, action: str, result: Optional[dict[str, Any]] = None) -> OverflowVerdict:
        self.action, self.result = action, result
        return self

    def fail_turn(
        self, final_response: str, *, notices: tuple = (), log: Optional[tuple] = None,
        compression_exhausted: bool = False, reason: str = "context_overflow",
        retryable: bool = False, **extra: Any,
    ) -> OverflowVerdict:
        """End the turn as failed/partial. ``notices`` flush the buffered retry trace
        first so the user sees what compression attempts were made. Within overflow
        recovery, only an overflow of the session's own history (a context overflow, or a 413
        whose bytes are mostly prior turns) passes ``compression_exhausted``; the gateway then
        moves future input off the session. It is dropped when the last compaction pass proved
        nothing (aborted or timed out), and every other failure keeps the session."""
        agent = self.agent
        if notices:
            agent._flush_status_buffer()
            for line in notices:
                agent._vprint(f"{agent.log_prefix}{line}", force=True, diagnostic=True)
        if log:
            logger.error(*log)
        save_unfinalized_turn(agent, self.messages, self.conversation_history)
        result = stamp_failure({  # steer-exit: exempt -- recovery may drop this verdict; _settled takes the final one
            "final_response": final_response,
            "messages": self.messages,
            "completed": False,
            "api_calls": self.api_call_count,
            "error": final_response,
            "partial": True,
            "failed": True,
        }, reason, retryable)
        if compression_exhausted and not _pass_proved_nothing(agent):
            result["compression_exhausted"] = True
        result.update(extra)
        return self.done("return", result)

    def count_attempt(self, kind: _AttemptKind, *, compression_exhausted: bool, **verdict: Any) -> Optional[OverflowVerdict]:
        """Bump ``compression_attempts``; once the cap is exceeded, return the terminal verdict with
        the caller's ``compression_exhausted`` (and any other ``fail_turn`` kwargs in ``verdict``)."""
        self.compression_attempts += 1
        cap = self.max_compression_attempts
        if self.compression_attempts <= cap:
            return None
        notice_tpl, log_tpl = _ATTEMPT_EXHAUSTED[kind]
        return self.fail_turn(
            site_copy(kind, model=self.agent.model),
            notices=(notice_tpl.format(cap=cap), _RETRY_HINT),
            log=(log_tpl, self.agent.log_prefix, cap),
            compression_exhausted=compression_exhausted, **verdict,
        )

    def stopped(self, _retry: TurnRetryState) -> OverflowVerdict:
        """End the turn for a Stop that landed during compaction or a request shrink."""
        stopped = end_turn_on_compression_interrupt(
            self.agent, _retry, messages=self.messages, conversation_history=self.conversation_history,
            api_call_count=self.api_call_count,
        )
        return self.done("break") if stopped is None else self.done("return", stopped)

    def compress(
        self, request_tokens: int, _retry: TurnRetryState, *, fail_on_timeout: bool = False,
        trigger_reason: str = "overflow_context",
    ) -> Optional[OverflowVerdict]:
        """One compression pass with the summary-failure cooldown bypassed (the
        provider proved the request doesn't fit). Returns ``None`` when history was
        compressed, or a soft-defer verdict when another path holds the compression
        lock or a timed guard no-oped the pass: the attempt is refunded and the turn
        ends WITHOUT ``compression_exhausted`` so the gateway does not auto-reset. With
        ``fail_on_timeout`` a host timeout (recovery spent its wait budget with no
        committed summary) ends the turn failed, since re-sending would hit the same
        overflow. A Stop that arrived during the pass wins over every verdict here."""
        from agent.conversation_compression import conversation_history_after_compression
        from agent.conversation_loop import _COMPRESSION_TIMEOUT_FINAL_RESPONSE, _compression_deferred_result

        agent = self.agent
        before = self.messages
        self.messages, self.active_system_prompt = agent._compress_context(
            before, self.system_message, approx_tokens=request_tokens,
            task_id=self.effective_task_id, bypass_cooldown=True, trigger="overflow",
            trigger_reason=trigger_reason, overflow_reason=self.overflow_reason,
        )
        if is_interrupt_requested(agent):
            self.conversation_history = conversation_history_after_compression(
                agent, self.messages, self.conversation_history
            )
            return self.stopped(_retry)
        # Rotation may abort with an adopted (grown, fully durable) parent: only correlated 5xx telemetry defers it.
        same, deferred = self.messages is before, None
        if same and compression_skipped_due_to_lock(agent):
            deferred = _compression_deferred_result(agent, self.messages, self.api_call_count)  # steer-exit: exempt -- as in fail_turn
        elif (same and compression_blocked_transiently(agent)) or _summary_server_failure_aborted(
            agent, correlated_only=not same,
        ):
            deferred = _compression_deferred_result(  # steer-exit: exempt -- as in fail_turn
                agent, self.messages, self.api_call_count, reason="transient_block",
            )
        if deferred is not None:
            self.compression_attempts -= 1
            save_unfinalized_turn(agent, self.messages, self.conversation_history if same else self.messages)
            return self.done("return", deferred)
        if fail_on_timeout and context_compression_timed_out(agent):
            return self.fail_turn(
                _COMPRESSION_TIMEOUT_FINAL_RESPONSE, turn_exit_reason="context_compression_timeout"
            )
        self.conversation_history = conversation_history_after_compression(
            agent, self.messages, self.conversation_history
        )
        return None

    def compress_scored_by_tokens(
        self, request_tokens: int, _retry: TurnRetryState, *, fail_on_timeout: bool = False,
        trigger_reason: str = "overflow_context",
    ) -> tuple[Optional[OverflowVerdict], bool, int]:
        """``compress`` scored in message count / tokens (context-overflow errors ARE
        token-budget errors). Same-message-count compression (tool-result pruning,
        in-place summarization) can shrink the request, so re-estimate rather than trust
        the array length. Returns ``(deferred_verdict, shrank, new_tokens)``."""
        from agent.model_metadata import estimate_messages_tokens_rough

        original_len = len(self.messages)
        original_tokens = estimate_messages_tokens_rough(self.messages)
        deferred = self.compress(
            request_tokens, _retry, fail_on_timeout=fail_on_timeout, trigger_reason=trigger_reason)
        if deferred is not None:
            return deferred, False, original_tokens
        messages = self.messages
        # Re-measure after compression. Same-message-count compression (tool-result pruning, in-place
        # summarization) can materially reduce request size without reducing the message array (#39550), and
        # — the image-dominated case — compaction's historical-media aging (#97160) can free megabytes of
        # base64 that the token estimate never counted. Bytes are the yardstick for a 413; tokens are kept
        # only for status display.
        # Re-estimate tokens after compression. Same-message-count compression (tool-result pruning,
        # in-place summarization) can materially reduce request size without reducing the message array.
        # (#39550)
        new_tokens = estimate_messages_tokens_rough(messages)
        shrank_tokens = new_tokens > 0 and new_tokens < original_tokens * 0.95
        if len(messages) < original_len:
            self.agent._buffer_diagnostic_status(COMPRESSION_RETRY_MESSAGES_STATUS_TEMPLATE.format(before=original_len, after=len(messages)))
        elif shrank_tokens:
            self.agent._buffer_diagnostic_status(COMPRESSION_RETRY_TOKENS_STATUS_TEMPLATE.format(before=original_tokens, after=new_tokens))
        return None, len(messages) < original_len or shrank_tokens, new_tokens

    def request_tokens(self) -> int:
        """Overhead-aware request size (msgs + tools + system) so LCM forced-overflow
        recovery arms on the TRUE request, not the tool-blind message count."""
        from agent.model_metadata import estimate_request_tokens_rough

        return estimate_request_tokens_rough(self.api_messages, tools=self.agent.tools or None)


def _reject_oversized_user_prompt(agent, messages, api_messages, current_turn_user_idx, error_msg, *, no_progress=False):
    """Quarantine a rejected text ask, not old history or a tool result.

    A reported byte cap gives a hard bound. At no progress, allow for relay-side
    framing not counted in our request: the ask must dominate the conversational
    text and already occupy most of the reported cap. Without a limit, a 413 on
    a mixed request cannot identify which row was too large.
    """
    if current_turn_user_idx is None or not messages or current_turn_user_idx != len(messages) - 1:
        return None
    # Temporary per-call limits lack this verified cap and keep the ordinary recovery path.
    limit = re.search(r"\bverified safe limit of ([1-9][0-9]{0,11})\s+bytes\b", error_msg, re.IGNORECASE)
    if limit is None:
        return None

    from session_rules.turns import split_user_originated_turn
    from agent.message_metadata import MERGED_TURN_PREFIX
    from agent.turn_context import quarantine_oversized_user_prompt

    row = messages[-1]
    handoff, user = split_user_originated_turn(row, requests=True)
    if user is None or not isinstance(user.get("content"), str):
        return None
    content = user["content"]
    # Do not count a compaction handoff or absorbed unanswered history as this ask.
    prefix = row.get(MERGED_TURN_PREFIX)
    if isinstance(prefix, str) and prefix:
        content = content.removeprefix(prefix + "\n\n") if content != prefix else ""
    cap = int(limit[1])
    size = len(content.encode("utf-8", errors="replace"))
    if size < cap:
        if not no_progress or size < cap * 0.8:
            return None
        history = [m for m in api_messages if m.get("role") != "system"]
        if serialized_messages_bytes(history) >= size * 1.25:
            return None
    typed = getattr(agent, "_persist_user_message_override", None)
    if not quarantine_oversized_user_prompt(agent, row, typed if isinstance(typed, str) else content, handoff):
        return None
    # Leave the failed API attempt in the log but deliver only the actionable turn reply.
    agent._clear_status_buffer()
    return site_copy("oversized_user_message", model=agent.model)


_MAX_413_IMAGE_SHRINK_ATTEMPTS = 2


def _last_user_message_bytes(messages: Any) -> int:
    """Serialized byte size of the newest ``user`` message in ``messages``, or 0."""
    if not isinstance(messages, list):
        return 0
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return serialized_messages_bytes([msg])
    return 0


def _effective_wire_messages(api_messages: Any, messages: Any) -> Any:
    """Prefer ``api_messages`` (which carries replayed/shrunk wire bytes); fall back to ``messages``."""
    return api_messages if isinstance(api_messages, list) and api_messages else messages


def _wire_equivalent_bytes(agent: Any, messages: Any) -> int:
    """Serialized bytes of ``messages`` reflecting any cached route-scoped image shrinks.

    Canonical ``messages`` stays copy-on-write untouched when 413 image shrink runs, so scoring
    post-compaction byte progress against raw canonical blobs would undercount text savings on
    a hybrid (large history + shrunk image) turn.
    """
    if not isinstance(messages, list) or not messages:
        return 0
    if not has_cached_image_shrinks(agent):
        return serialized_messages_bytes(messages)
    wire_copy = [dict(m) if isinstance(m, dict) else m for m in messages]
    apply_cached_image_shrinks(agent, wire_copy)
    return serialized_messages_bytes(wire_copy)


def _current_user_exceeds_declared_limit(api_messages: Any, messages: Any, error_msg: str) -> bool:
    """True when the server reported a byte cap and the single newest user turn alone reaches it."""
    limit_bytes = parse_payload_limit_bytes(error_msg)
    if limit_bytes is None:
        return False
    wire = _effective_wire_messages(api_messages, messages)
    return _last_user_message_bytes(wire) >= limit_bytes


def _user_turn_dominates_payload(api_messages: Any, messages: Any) -> bool:
    """True when the newest user turn accounts for at least half of the request bytes.

    Used to distinguish an oversized single turn (e.g. giant pasted text or unshrinkable image)
    from a genuinely bloated multi-turn conversation so gateway recovery does not auto-reset a
    healthy session over one rejected message.
    """
    wire = _effective_wire_messages(api_messages, messages)
    total_bytes = serialized_messages_bytes(wire)
    if total_bytes <= 0:
        return False
    return _last_user_message_bytes(wire) >= total_bytes * 0.5


def _try_shrink_413_images(st: _Recovery, _retry: TurnRetryState, error_msg: str) -> Optional[OverflowVerdict]:
    """Shrink inline image data URLs before touching history compression on HTTP 413."""
    if _retry.payload_image_shrink_attempts >= _MAX_413_IMAGE_SHRINK_ATTEMPTS:
        return None
    total_api_bytes = serialized_messages_bytes(st.api_messages)
    target_bytes = compute_payload_image_target_bytes(
        st.api_messages,
        total_serialized_bytes=total_api_bytes,
        error_msg=error_msg,
        aggressive=(_retry.payload_image_shrink_attempts > 0),
    )
    if target_bytes is None:
        return None
    _retry.payload_image_shrink_attempts += 1
    shrank = shrink_and_cache_image_parts(
        st.agent,
        st.api_messages,
        target_bytes=target_bytes,
        force_jpeg=True,
        allow_partial=True,
    )
    if is_interrupt_requested(st.agent):
        return st.stopped(_retry)
    if not shrank:
        return None
    new_api_bytes = serialized_messages_bytes(st.api_messages)
    st.agent._buffer_diagnostic_status(
        f"📐 Request payload too large — shrank inline images "
        f"({total_api_bytes:,} → {new_api_bytes:,} bytes), retrying..."
    )
    return st.done("continue")


def _recover_payload_too_large(
    st: _Recovery, _retry: TurnRetryState, error_msg: str = "", *, current_turn_user_idx: Any = None,
) -> OverflowVerdict:
    """413: shrink inline images first, then compress and retry. A 413 is a BYTE-size error, so
    progress is scored strictly in payload bytes — never message count or token estimates — and an
    oversized single user turn fails without triggering gateway session auto-reset.
    ``current_turn_user_idx`` lets a verified cap quarantine the one ask that broke it (fork)."""
    from agent.model_metadata import estimate_messages_tokens_rough

    agent = st.agent
    # First: a text ask over the relay's verified cap cannot be saved by shrinking images or history.
    if message := _reject_oversized_user_prompt(agent, st.messages, st.api_messages, current_turn_user_idx, error_msg):
        return st.fail_turn(message, compression_exhausted=False, reason="oversized_user_message")
    shrunk_verdict = _try_shrink_413_images(st, _retry, error_msg)
    if shrunk_verdict is not None:
        return shrunk_verdict

    # A single user turn that already reaches the server's declared body cap cannot be rescued by
    # compressing prior turns; fail cleanly without wiping the healthy session.
    if _current_user_exceeds_declared_limit(st.api_messages, st.messages, error_msg):
        # Counted with its JSON framing the ask reaches the cap: quarantine it when it is this turn's
        # own text, or it would be re-sent (and refused) with every later message.
        if message := _reject_oversized_user_prompt(
            agent, st.messages, st.api_messages, current_turn_user_idx, error_msg, no_progress=True,
        ):
            return st.fail_turn(message, compression_exhausted=False, reason="oversized_user_message")
        return st.fail_turn(
            site_copy("payload_too_large", model=agent.model),
            notices=("❌ This message alone exceeds the provider's request size limit — not compressing history.",),
            log=("%s413 payload too large: current user turn exceeds declared limit (%s).",
                 agent.log_prefix, error_msg[:200]),
            reason=FailoverReason.payload_too_large.value,
        )

    user_dominates = _user_turn_dominates_payload(st.api_messages, st.messages)
    exhausted = st.count_attempt("payload_too_large", **_payload_too_large_verdict(user_dominates))
    if exhausted is not None:
        return exhausted
    agent._buffer_diagnostic_status(
        f"⚠️  Request payload too large — compression attempt "
        f"{st.compression_attempts}/{st.max_compression_attempts}..."
    )

    before_compression = messages = st.messages
    original_len = len(messages)
    # A 413 is a BYTE-size error, so this branch scores progress in BYTES of the serialized messages payload
    # — exact and free — never the token estimate. The estimator prices every image at a flat per-image
    # token cost (see estimate_messages_tokens_rough) so screenshots don't trigger premature compaction;
    # that deliberate byte-blindness means compaction can free megabytes of base64 (real case: two vision
    # results = 96.6% of the request body but ~3.7% of the estimate) while the token delta stays under any
    # threshold. Token-scored progress here burned all attempts on "no progress" and wedged the session
    # permanently. (#88960 / #47339)
    original_bytes = _wire_equivalent_bytes(agent, messages)
    deferred = st.compress(st.request_tokens(), _retry, trigger_reason="overflow_413")
    if deferred is not None:
        return deferred

    # Re-measure: require a real byte drop (>= 5%) on 413, or a compaction that actually moves
    # a borderline request below the provider's declared byte cap. Dropping small prior turns
    # while an unshrinkable current payload stays over the cap must not loop and wipe the chat.
    messages = st.messages
    st.approx_tokens = estimate_messages_tokens_rough(messages)
    new_bytes = _wire_equivalent_bytes(agent, messages)
    limit_bytes = parse_payload_limit_bytes(error_msg)
    fits_declared_cap = limit_bytes is not None and 0 < new_bytes < original_bytes and new_bytes < limit_bytes
    if fits_declared_cap or (0 < new_bytes < original_bytes * 0.95):
        if len(messages) < original_len:
            agent._buffer_diagnostic_status(COMPRESSION_RETRY_MESSAGES_STATUS_TEMPLATE.format(before=original_len, after=len(messages)))
        else:
            agent._buffer_diagnostic_status(
                f"🗜️ Compressed {original_bytes:,} → {new_bytes:,} " f"payload bytes, retrying..."
            )
        stopped = restart_after_compression(
            agent, _retry, messages=messages, conversation_history=st.conversation_history,
            api_call_count=st.api_call_count,
        )
        return st.done("break") if stopped is None else st.done("return", stopped)

    stripped = agent._try_strip_image_parts_from_tool_messages(st.api_messages, remember_model=False)
    if is_interrupt_requested(agent):
        return st.stopped(_retry)
    if stripped:
        agent._buffer_diagnostic_status(
            "📐 Compression could not reduce the request further — "
            "removed retained vision payloads and retrying..."
        )
        return st.done("continue")

    if messages is before_compression:
        if message := _reject_oversized_user_prompt(
            agent, messages, st.api_messages, current_turn_user_idx, error_msg, no_progress=True,
        ):
            return st.fail_turn(message, compression_exhausted=False, reason="oversized_user_message")
    user_dominates = _user_turn_dominates_payload(st.api_messages, st.messages)
    return st.fail_turn(
        site_copy("payload_too_large", model=agent.model),
        notices=("❌ Payload too large and cannot compress further.", _RETRY_HINT),
        log=("%s413 payload too large. Cannot compress further.", agent.log_prefix),
        **_payload_too_large_verdict(user_dominates),
    )


def _clamp_output_cap(st: _Recovery, _retry: TurnRetryState, available_out: int, old_ctx: int) -> OverflowVerdict:
    """Output-cap error ("max_tokens too large": input fits but input + max_tokens >
    window). The provider's available_tokens is the authoritative bound; also estimate
    the real request shape (API-only content) and use the smaller minus a margin."""
    agent = st.agent
    request_input_estimate = st.request_tokens()
    local_available_out = old_ctx - request_input_estimate
    if local_available_out > 0:
        safe_out = max(1, min(available_out, local_available_out) - 64)
    else:
        # Local estimate can overshoot; fall back to the provider-reported budget.
        safe_out = max(1, available_out - 64)
    agent._ephemeral_max_output_tokens = safe_out
    agent._buffer_vprint(
        f"⚠️  Output cap too large for current prompt — retrying with max_tokens={safe_out:,} "
        f"(provider_available={available_out:,}, estimated_request_tokens={request_input_estimate:,}; "
        f"context_length unchanged at {old_ctx:,})"
    )
    # Still count against compression_attempts so a recurring error can't loop forever.
    exhausted = st.count_attempt("context_overflow", compression_exhausted=False)
    if exhausted is not None:
        return exhausted
    # Also compress history so the retry doesn't spin on max_tokens alone; dropping the
    # middle window makes the total fit. Compression must never turn an output-cap error
    # fatal — on error, fall through and retry on max_tokens alone.
    try:
        deferred, _shrank, _new_tokens = st.compress_scored_by_tokens(
            request_input_estimate, _retry, trigger_reason="overflow_context")
        if deferred is not None:
            return deferred
    except Exception:
        logger.warning(
            "%sOutput-cap compression hit an error; retrying on max_tokens only.", agent.log_prefix
        )
    _retry.restart_with_compressed_messages = True
    return st.done("break")


def _adopt_provider_context_limit(st: _Recovery, error_msg: str, old_ctx: int) -> Optional[int]:
    """Shrink context_length only when the provider reports the real limit; else keep
    the window and compress. Guessed probe tiers can turn a configured 1M window into
    256K/128K/64K. Returns the provider-reported limit, or ``None``."""
    from agent.model_metadata import save_provider_context_length

    agent = st.agent
    compressor = agent.context_compressor
    new_ctx = get_context_length_from_provider_error(error_msg, old_ctx)
    if new_ctx is not None:
        agent._buffer_vprint(f"Context limit detected from API: {new_ctx:,} tokens (was {old_ctx:,})")
        compressor.update_model(
            model=agent.model, context_length=new_ctx, base_url=agent.base_url,
            api_key=getattr(agent, "api_key", ""), provider=agent.provider, api_mode=agent.api_mode,
        )
        # Persist the provider-reported limit BEFORE compression/retry: rate limit,
        # missing usage, or restart must not lose confirmed metadata. Probe flags
        # remain a fallback if this write fails.
        save_provider_context_length(agent.model, agent.base_url, new_ctx, agent.provider)
        # Probe flags only on the built-in compressor (plugin engines manage their
        # own); provider-sourced value, so safe to cache.
        if hasattr(compressor, "_context_probed"):
            compressor._context_probed = True
            compressor._context_probe_persistable = True
        agent._buffer_vprint(f"⚠️  Context length exceeded — using provider limit: {old_ctx:,} → {new_ctx:,} tokens")
        return new_ctx

    is_minimax_provider = (
        (getattr(agent, "provider", "") or "").lower() in {"minimax", "minimax-cn"}
        or (getattr(agent, "base_url", "") or "").rstrip("/").lower().startswith(_MINIMAX_ANTHROPIC_URLS)
    )
    if is_minimax_provider and "context window exceeds limit (" in error_msg:
        agent._buffer_vprint(
            f"Provider reported overflow amount only; "
            f"keeping context_length at {old_ctx:,} tokens."
        )
    else:
        agent._buffer_vprint(
            f"⚠️  Context length exceeded, but provider did not report a max context length; "
            f"keeping context_length at {old_ctx:,} tokens."
        )
    return None


def _endpoint_for_log(base_url: Any) -> str:
    """scheme://host[:port] only: userinfo, path and query can carry credentials."""
    try:
        parts = urlsplit(str(base_url or ""))
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable>"
    return f"{parts.scheme}://{host}{port}" if parts.scheme and host else "<unset>"


def _unexplained_rejection_kept(st: _Recovery, request_tokens: int, window: int, basis: str) -> OverflowVerdict:
    """End a turn whose explicit context rejection sits far below the known window, keeping the
    session: no ``compression_exhausted`` (``gateway/run_turn.py::_hmwa_compression_exhaustion_reset``
    would wipe it), retryable. The provider's limit may not live in this transcript at all."""
    agent = st.agent
    below = request_tokens < window  # false for a fallback that took the turn over and is really too small
    return st.fail_turn(
        site_copy("provider_context_rejection", model=agent.model, tokens=request_tokens, window=window,
                  basis=_BASIS_COPY[basis]) if below else site_copy("context_overflow", model=agent.model),
        log=(
            "%sProvider context rejection below the window persisted (~%s %s of %s tokens, %d compression "
            "attempts); keeping the session", agent.log_prefix, f"{request_tokens:,}", basis, f"{window:,}",
            st.compression_attempts,
        ),
        compression_exhausted=False, reason=FailoverReason.server_error.value, retryable=True,
        context_overflow=False,
    )


# How the request size was known (t_5188f4ed): ``measured`` = the provider's last reported
# usage (prompt + completion) plus a rough count of the messages added since; ``estimate`` =
# the local rough estimator alone, which read 244,603 for a request the provider counted at
# 346,615 (2026-11-17 08:06, raw_ratio 1.435).
_BASIS_COPY = {"measured": "counted by the provider", "estimate": "estimate"}


def _rejected_request_tokens(st: _Recovery) -> tuple[int, str]:
    """``(tokens, basis)`` for the request the provider just rejected, output reservation included."""
    from agent.usage_anchor import anchored_context_tokens

    agent = st.agent
    out = max(0, int(getattr(agent, "max_tokens", 0) or 0))
    try:
        anchored = anchored_context_tokens(st.messages, getattr(agent, "_usage_anchor", None))
    except Exception:
        anchored = None
    if anchored:
        return int(anchored) + out, "measured"
    return st.request_tokens() + out, "estimate"


def _return_to_pinned_route(agent: Any) -> bool:
    """Put the session back on its pinned route unless that route is benched by a stated rate
    limit or its relay says it cannot serve the model. A sticky hold is not consulted: it keeps
    the session off a primary that failed, but this lane cannot take the request at all, and
    the sticky policy's own ``fallback_failed`` return is the same move (spec §4.3)."""
    from agent import fallback_policy as fp
    from agent.fallback_wiring import _primary_capacity_hold, restore_allowed

    gate = restore_allowed(agent, probe=False)  # no network; the cooldown is read here only
    if not gate.allowed and gate.reason == "cooldown":
        return False
    if _primary_capacity_hold(agent):
        return False
    return bool(agent._restore_primary_runtime(
        _policy_decision=fp.Decision(True, "fallback_failed", "fallback lane context ceiling")))


def _active_entry_base_url(agent: Any) -> Optional[str]:
    """The DECLARED ``base_url`` of the fallback entry now serving (the walk keys ceilings on
    it before it resolves a client). The walk advanced ``_fallback_index`` past that entry."""
    chain = getattr(agent, "_fallback_chain", None) or []
    idx = int(getattr(agent, "_fallback_index", 0) or 0) - 1
    fb = chain[idx] if 0 <= idx < len(chain) and isinstance(chain[idx], dict) else {}
    same = (str(fb.get("provider") or "").strip().lower() == str(agent.provider or "").strip().lower()
            and str(fb.get("model") or "").strip() == str(agent.model or "").strip())
    return fb.get("base_url") if same else None


def _leave_fallback_rung(st: _Recovery, _retry: TurnRetryState, request_tokens: int) -> Optional[OverflowVerdict]:
    """A FALLBACK rung rejected the request below the window (t_5188f4ed): its own ceiling, not
    the transcript. Record the ceiling, then go back to the pinned route if it may serve, else to
    the next rung; never compress for it. ``None`` when neither is available."""
    from agent.context_ceilings import record

    agent = st.agent
    record(agent.provider, agent.model, _active_entry_base_url(agent), request_tokens)
    agent._context_rejected_tokens = max(int(getattr(agent, "_context_rejected_tokens", 0) or 0), request_tokens)
    rung = f"{agent.provider}/{agent.model}"
    moved = _return_to_pinned_route(agent) or bool(
        agent._try_activate_fallback(reason=FailoverReason.context_overflow))
    if not moved:
        return None
    logger.warning("%sFallback %s rejected ~%s tokens as too long; moving to %s/%s without compressing",
                   agent.log_prefix, rung, f"{request_tokens:,}", agent.provider, agent.model)
    from agent.conversation_loop import _arm_fallback_restart

    st.active_system_prompt = _arm_fallback_restart(agent, st.api_messages, st.active_system_prompt, _retry)
    st.compression_attempts = 0
    return st.done("break")


def _tried_compression_this_turn(st: _Recovery) -> bool:
    """One pass per turn for an unexplained rejection, counted across the routes the turn moved to
    (a move zeroes ``compression_attempts`` for the new route)."""
    return st.compression_attempts >= 1 or st.agent._context_refusal_route is not None


def refusal_keeps_session(agent: Any) -> bool:
    """The turn left a route that refused it as too large, or started on the fallback chosen when that
    happened earlier: what does not fit goes to the next fallback, never to a session reset."""
    return agent._pinned_route_refused or agent._context_refusal_route is not None


def leave_refusing_route(agent: Any, request_tokens: int) -> bool:
    """The route cannot take this request and compression did not help (t_8a1c8709): move the turn to the
    next fallback, and remember a refusing PINNED route for this conversation so its later turns start on
    the fallback. False when no fallback can take it."""
    from agent.fallback_wiring import context_rejection_fallback_enabled

    if not agent._fallback_chain or not context_rejection_fallback_enabled():
        return False
    route, pinned = (agent.provider, agent.model), not agent._fallback_activated
    # The walk skips a lane already known to refuse this size.
    agent._context_rejected_tokens = max(agent._context_rejected_tokens, request_tokens)
    if not agent._try_activate_fallback(reason=FailoverReason.context_overflow):
        return False
    if pinned:
        from agent.context_ceilings import remember_refusal
        from agent.fallback_sticky_store import lineage_root_for_agent

        remember_refusal(lineage_root_for_agent(agent), *route)
    agent._context_refusal_route = agent._context_refusal_route or route
    logger.warning("%s%s/%s cannot take ~%s tokens (too long) and compression did not help; moving to %s/%s",
                   agent.log_prefix, *route, f"{request_tokens:,}", agent.provider, agent.model)
    return True


def kept_unsent_result(agent: Any, messages: list[dict[str, Any]], api_call_count: int) -> dict[str, Any]:
    """The turn's result when the request was stopped before any call, no fallback is left and
    ``refusal_keeps_session``: worded and stamped like ``_unexplained_rejection_kept``."""
    text = site_copy("context_overflow", model=agent.model)
    logger.error("%sNo fallback can take this conversation; keeping the session", agent.log_prefix)
    return stamp_failure({  # steer-exit: builder -- the preflight gate's _done settles its own results
        "final_response": text, "messages": messages, "completed": False, "api_calls": api_call_count,
        "error": text, "partial": True, "failed": True, "context_overflow": False,
    }, FailoverReason.server_error.value, True)


def preflight_timeout_result(agent: Any, exc: Exception, conversation_history: Any) -> dict[str, Any]:
    """Typed recovery result when turn-start preflight compression timed out (#98424): no
    provider call was sent, and surfaces would otherwise hide the actionable guidance."""
    from agent.agent_runtime_helpers import note_turn_persisted
    from agent.conversation_loop import _partial_turn_result

    logger.warning(
        "Turn-start preflight compression timed out — ending turn with typed recovery result: %s", exc,
    )
    # Clear the tripwire slot note_turn_start registered (the early return skips the persist
    # funnel). The user row is deliberately NOT persisted (#7100).
    note_turn_persisted(agent)
    if refusal_keeps_session(agent):
        return unfinalized_result(agent, [], kept_unsent_result(agent, list(conversation_history or []), 0))
    # Not _COMPRESSION_TIMEOUT_FINAL_RESPONSE — that describes a different state
    # (compression ran, could not reduce); the exception text carries the guidance.
    return unfinalized_result(agent, [], _partial_turn_result(
        str(exc), list(conversation_history or []), 0,
        failed=True, compression_exhausted=True, turn_exit_reason="context_compression_timeout",
        failure_reason="context_overflow", failure_retryable=False,
    ))


def _leave_refusing_route(st: _Recovery, _retry: TurnRetryState, request_tokens: int) -> Optional[OverflowVerdict]:
    """``leave_refusing_route`` for a request the provider rejected; ``None`` when no fallback can take it."""
    agent = st.agent
    if not leave_refusing_route(agent, request_tokens):
        return None
    from agent.conversation_loop import _arm_fallback_restart

    st.active_system_prompt = _arm_fallback_restart(agent, st.api_messages, st.active_system_prompt, _retry)
    st.compression_attempts = 0
    return st.done("break")


def _one_pass_rejection(agent: Any, explicit: bool, unexplained: bool) -> bool:
    """An unexplained rejection that gets one compression, then the fallback. A vaguely worded one from
    a local server is shared-slot contention, and with the switch off only the explicit code counts."""
    if explicit or not unexplained:
        return unexplained
    from agent.fallback_wiring import context_rejection_fallback_enabled

    return not is_local_server(agent.base_url, agent.provider) and context_rejection_fallback_enabled()


def _recover_context_length(st: _Recovery, _retry: TurnRetryState, error_msg: str) -> OverflowVerdict:
    """Context-length error. Two shapes: "prompt too long" = INPUT overflows the window
    (shrink context_length + compress); "max_tokens too large" = input fits but
    input + max_tokens > window (shrink the OUTPUT cap only)."""
    agent = st.agent
    old_ctx = agent.context_compressor.context_length

    available_out = parse_available_output_tokens_from_error(error_msg)
    if available_out is not None:
        return _clamp_output_cap(st, _retry, available_out, old_ctx)

    # Output-cap error with unparseable budget: compression can't help (input already
    # fits) and would death-loop on the same 400. Fail fast.
    if is_output_cap_error(error_msg):
        return st.fail_turn(
            "The requested output length exceeds the provider's output cap for this model, "
            "and the error did not state the allowed limit.",
            notices=(
                "❌ The provider rejected the request because the requested output length exceeds its "
                "output cap for this model, and the error did not state the allowed limit.",
                "   💡 Hermes has no user setting for the output cap — check the endpoint's default max output "
                "(completion) tokens for this model on the server or proxy. "
                "(This is an output-cap error, not a context overflow — compression cannot fix it.)",
            ),
            log=(
                f"{agent.log_prefix}Output-cap error not routed into compression "
                f"(max_tokens over provider cap): {error_msg[:200]}",
            ),
            # A request-parameter rejection, not a full conversation: the gateway keeps the turn (#134261).
            reason=FailoverReason.format_error.value,
        )

    new_ctx = _adopt_provider_context_limit(st, error_msg, old_ctx)

    # Ambiguous generic failures on local single-slot servers can mean another
    # request holds their context. An explicit context_length_exceeded is different:
    # loopback may be a relay to a hosted provider, so trust that rejection and
    # compress once rather than classifying it as local contention.
    window = agent.context_compressor.context_length
    request_tokens, basis = _rejected_request_tokens(st)
    explicit_context_rejection = "context_length_exceeded" in error_msg.lower()
    # A provider that quotes its own count ("1200000 tokens > 1000000") measured a real overflow.
    unexplained = (
        new_ctx is None and isinstance(window, int) and window > 0
        and request_tokens < window * _UNEXPLAINED_REJECTION_FRACTION
        and not _PROVIDER_MEASURED_COUNT_RE.search(error_msg)
    )
    keep_session = _one_pass_rejection(agent, explicit_context_rejection, unexplained)
    if keep_session:
        # A rejected request is an upper bound, not a measured model window. Keep
        # the observation in telemetry; never poison the authoritative metadata cache.
        logger.warning(
            "%sProvider context ceiling observation provider=%s model=%s endpoint=%s "
            "observed_rejected_request_tokens=%d token_basis=%s believed_window=%d compression_attempts=%d",
            agent.log_prefix, agent.provider, agent.model, _endpoint_for_log(agent.base_url),
            request_tokens, basis, window, st.compression_attempts,
        )
        if explicit_context_rejection and getattr(agent, "_fallback_activated", False) is True:
            moved = _leave_fallback_rung(st, _retry, request_tokens)
            if moved is not None:
                return moved
        if _tried_compression_this_turn(st):
            return (_leave_refusing_route(st, _retry, request_tokens)
                    or _unexplained_rejection_kept(st, request_tokens, window, basis))
    if (
        is_local_server(agent.base_url, agent.provider)
        and not explicit_context_rejection
        and not _PROVIDER_MEASURED_COUNT_RE.search(error_msg)
        and isinstance(window, int) and window > 0
        and request_tokens < window * _UNEXPLAINED_REJECTION_FRACTION
    ):
        return st.fail_turn(
            site_copy("server_context_rejection", model=agent.model, tokens=request_tokens, window=window,
                      basis=_BASIS_COPY[basis]),
            notices=(
                f"❌ The server rejected the request as too large, but it is only ~{request_tokens:,} "
                f"tokens ({_BASIS_COPY[basis]}) against a {window:,}-token window — not compressing.",
                "   💡 Wait a moment and /retry; another request on the same server (e.g. a background "
                "review) may have been holding its context.",
            ),
            log=(
                "%sProvider context rejection not explained by request size (~%s of %s tokens); "
                "skipping compression: %s", agent.log_prefix, f"{request_tokens:,}", f"{window:,}", error_msg[:200],
            ),
            reason=FailoverReason.server_error.value, retryable=True, context_overflow=False,
        )

    # A fallback that took over from a refusing route may really be too small: it compresses like any overflow.
    keep_session = keep_session or refusal_keeps_session(agent)

    def _leave_or_keep() -> OverflowVerdict:
        return (_leave_refusing_route(st, _retry, request_tokens)
                or _unexplained_rejection_kept(st, request_tokens, window, basis))

    exhausted = st.count_attempt("context_overflow", compression_exhausted=True)
    if exhausted is not None:
        return _leave_or_keep() if keep_session else exhausted
    agent._buffer_diagnostic_status(COMPRESSION_RETRY_TOO_LARGE_STATUS_TEMPLATE.format(
        tokens=st.approx_tokens, attempt=st.compression_attempts, cap=st.max_compression_attempts,
    ))

    # keep_session: a summary timeout falls through to the session-keeping exit below instead of
    # the compression_exhausted timeout contract.
    deferred, shrank, new_tokens = st.compress_scored_by_tokens(
        st.request_tokens(), _retry, fail_on_timeout=not keep_session, trigger_reason="overflow_context")
    if deferred is not None:
        # A pass that failed or is cooling down removed nothing either. A held lock is another pass at
        # work on this history, and a Stop ends the turn: both keep their verdict.
        if keep_session and (deferred.result or {}).get("compression_deferred") and not compression_skipped_due_to_lock(agent):
            return _leave_or_keep()
        return deferred
    st.approx_tokens = new_tokens
    if shrank or (new_ctx and new_ctx < old_ctx):
        stopped = restart_after_compression(
            agent, _retry, messages=st.messages, conversation_history=st.conversation_history,
            api_call_count=st.api_call_count,
        )
        if stopped is not None:
            return st.done("return", stopped)
        # Rebuild the full request and force normal preflight to honor it; message
        # count alone doesn't prove system/tool-inclusive pressure fell.
        # Not for a kept session: that gate judges by the local threshold, which the refusal says nothing
        # about, and it ends the turn with a session reset before the retry or a fallback is tried.
        st.provider_overflow_recovery_pending = not keep_session
        return st.done("break")

    if keep_session:
        return _leave_or_keep()
    # Can't compress further and already at minimum tier.
    return st.fail_turn(
        site_copy("context_overflow", model=agent.model),
        notices=(
            f"❌ The conversation is too long for the model ({new_tokens:,} tokens) and cannot be shrunk further.",
            _RETRY_HINT,
        ),
        log=("%sContext length exceeded: %s tokens. Cannot compress further.", agent.log_prefix, f"{new_tokens:,}"),
        compression_exhausted=True,
    )


def _request_rejection_hint(status_code: Optional[int], base_url: str) -> tuple[str, ...]:
    """Every registered profile's ``request_rejection_hint`` for this endpoint, whatever route reached
    it (a free tier is commonly reached as ``custom``)."""
    from providers import list_providers
    return tuple(line for profile in list_providers()
                 for line in profile.request_rejection_hint(status_code=status_code, base_url=base_url))


def _settled(st: _Recovery, verdict: OverflowVerdict) -> OverflowVerdict:
    """Hand an unread steer back on the verdict that ends the turn. Not where a result is built:
    ``_recover_context_length`` drops one it can still avoid, and the steer would go with it."""
    if verdict.action == "return" and verdict.result is not None:
        unfinalized_result(st.agent, verdict.messages, verdict.result)
    return verdict


def recover_from_overflow(
    agent: Any, api_error: Exception, classified: Any, _retry: TurnRetryState, *,
    status_code: Optional[int], error_msg: str, wrapped_output_cap_budget: Optional[int],
    messages: list[dict[str, Any]], api_messages: Any, system_message: Any,
    active_system_prompt: Any, conversation_history: Any, approx_tokens: int,
    compression_attempts: int, max_compression_attempts: int, api_call_count: int,
    effective_task_id: Any, current_turn_user_idx: Any = None,
) -> OverflowVerdict:
    """413 payload-too-large and context-length recovery (compress + retry, output-cap
    clamp, provider-reported context limit, endpoint hard-cap hints). Order is
    load-bearing: 413 is checked BEFORE the generic 4xx handler, and context-length
    errors (incl. relay-wrapped output-cap 429s) BEFORE non-retryable client errors.
    Compression progress is scored in payload BYTES for 413 (never the byte-blind token
    estimate) and in tokens/message count for context overflow."""
    st = _Recovery(
        agent=agent, api_messages=api_messages, system_message=system_message,
        effective_task_id=effective_task_id, api_call_count=api_call_count,
        max_compression_attempts=max_compression_attempts, messages=messages,
        active_system_prompt=active_system_prompt, conversation_history=conversation_history,
        approx_tokens=approx_tokens, compression_attempts=compression_attempts,
        overflow_reason=getattr(classified.reason, "value", None),
    )

    # An endpoint whose hard cap no recovery can meet (a provider profile's
    # ``request_rejection_hint``, whatever route reached it): say so.
    if isinstance(agent.base_url, str):
        for line in _request_rejection_hint(status_code, agent.base_url):
            agent._vprint(f"{agent.log_prefix}{line}", force=True, diagnostic=True)

    if classified.reason == FailoverReason.payload_too_large:
        return _settled(st, _recover_payload_too_large(st, _retry, error_msg, current_turn_user_idx=current_turn_user_idx))

    # Relay-wrapped output-cap 429s (parsed by the caller) go to the clamp, not
    # failover or generic retries. The classifier also covers 400/disconnect +
    # large-session heuristics.
    st.is_context_length_error = (
        # Check for context-length errors BEFORE generic 4xx handler. The classifier detects context
        # overflow from: explicit error messages, generic 400 + large session heuristic (#1630), and server
        # disconnect + large session pattern (#2153).
        classified.reason == FailoverReason.context_overflow
        or wrapped_output_cap_budget is not None
    )
    if st.is_context_length_error:
        return _settled(st, _recover_context_length(st, _retry, error_msg))
    return st.done("fallthrough")
