"""Fork-owned pure compaction announce helpers.

These helpers are kept out of ``agent.conversation_compression`` so fork-only
announce rendering changes stay behind a stable import seam during upstream
syncs. They are pure formatters/gates: no agent mutation, no DB I/O.
"""

from __future__ import annotations

import logging
from typing import Any

from agent.notice_text import NoticeKind, NoticeText

logger = logging.getLogger(__name__)

# Allow-list gating (Invariant I8 / §5.5). Statuses that ALWAYS represent a real
# context reduction → announce unconditionally.
_ANNOUNCE_STATUS_UNCONDITIONAL = frozenset(
    {"compacted", "overflow_recovery", "degraded_fallback_compressed"}
)
# Statuses that announce ONLY when context tokens actually dropped (token
# reduction is monotonic across LCM node reassignment; message count is not).
_ANNOUNCE_STATUS_CONDITIONAL = frozenset({"degraded_fail_open", "sanitized"})
# Statuses carrying a degraded-summary caveat.
_DEGRADED_STATUSES = frozenset({"degraded_fallback_compressed", "degraded_fail_open"})


def _fmt_gross_frac(gross_tok: int, pre_tok: int) -> str:
    """Render the raw-kept-tail-vs-pre ratio TRUTHFULLY for the observability marker.

    ``gross_tok`` (``raw_tail_tokens``) is a documented UPPER BOUND on the kept-tail
    magnitude, estimated on the RAW (pre-sanitize) suffix; ``pre_tok`` is the
    pre-compaction total counted on the SANITIZED/in-context basis. The two are on
    DIFFERENT bases, so the raw bound can legitimately exceed ``pre`` — printing a bare
    ``101.3%`` reads as an impossible "kept more than existed". Cap the displayed
    fraction at 100% and mark it as a bound (``≥100%``) with a basis note when it
    exceeds pre, so the marker is honest; the underlying comparison still uses the raw
    ratio (a bound over threshold correctly triggers the two-line degrade)."""
    if pre_tok <= 0:
        return "n/a (pre=0)"
    frac = gross_tok / pre_tok
    if frac > 1.0:
        # raw upper-bound exceeds the sanitized pre-total: bases differ, not a real >100%
        return f"≥100% (raw-tail bound {gross_tok} ≥ pre {pre_tok}; raw vs sanitized basis)"
    return f"{frac:.1%}"


def _inturn_stats_render_eligible(status, pre_tokens, post_tokens) -> bool:
    """True iff the LCM announce will actually RENDER for ``status`` — the P1 gate
    for the in-turn stats block (spec 2026-07-02, D-1/§5A).

    Mirrors ``_format_compaction_announce``'s LCM gating exactly, by consuming the
    SAME module-level allow-lists (single source of truth — no copied literals):
    unconditional statuses always render; conditional statuses render only when
    the token render-condition (``post < pre``, both truthy) holds; everything
    else (noop/idle/running/bypassed/unknown) is default-denied. Building stats —
    and emitting COMPACTION_STATS_* degrade WARNINGs — for a non-rendering status
    is pure log noise: the ~100%-kept_tail APPROX_ATTRIBUTION markers on no-op
    compactions that polluted the daily watcher report (2026-07-02 #logs).
    """
    if status in _ANNOUNCE_STATUS_UNCONDITIONAL:
        return True
    if status in _ANNOUNCE_STATUS_CONDITIONAL:
        return bool(pre_tokens and post_tokens and post_tokens < pre_tokens)
    return False


def _compaction_window_label(tokens: "int | None") -> str:
    """Compact human label for a context window: 1M, 272K, 128K."""
    if not tokens or tokens <= 0:
        return ""
    if tokens >= 1_000_000:
        whole = tokens / 1_000_000
        return f"{whole:.0f}M" if whole == int(whole) else f"{whole:.1f}M"
    if tokens >= 1_000:
        return f"{tokens // 1000}K"
    return str(tokens)


def _abbrev_tokens(tokens: "int | None") -> str:
    """~323K / ~15K / ~1.2M style for the token-delta display."""
    if tokens is None or tokens <= 0:
        return "?"
    if tokens >= 1_000_000:
        whole = tokens / 1_000_000
        return f"~{whole:.0f}M" if whole == int(whole) else f"~{whole:.1f}M"
    if tokens >= 1_000:
        return f"~{tokens // 1000}K"
    return f"~{tokens}"


def _compaction_reason_clause(
    trigger_reason: "str | None", trigger_value: "int | None"
) -> str:
    """Render the parenthetical 'why this fired' clause for the announce head."""
    if not trigger_reason:
        return ""
    if trigger_reason == "hygiene_messages":
        n = trigger_value if trigger_value else "?"
        return f" (message-count safety limit: {n} messages)"
    if trigger_reason == "hygiene_tokens":
        if trigger_value:
            return f" (session-hygiene token threshold, ~{trigger_value:,} tokens)"
        return " (session-hygiene token threshold)"
    if trigger_reason == "threshold":
        if trigger_value:
            return f" (crossed the compaction threshold, ~{trigger_value:,} tokens)"
        return " (crossed the compaction threshold)"
    if trigger_reason == "overflow_413":
        return " (the API rejected an oversize request — 413)"
    if trigger_reason == "overflow_context":
        return " (context length exceeded)"
    if trigger_reason == "tier_reduction":
        return " (long-context tier window reduction)"
    if trigger_reason == "idle_resume":
        return " (deferred maintenance on idle resume)"
    if trigger_reason == "engine_preflight_maintenance":
        return " (context-engine preflight maintenance)"
    if trigger_reason == "pre_api_pressure":
        return " (context pressure before API call)"
    if trigger_reason == "session_hygiene":
        # Un-normalized inner label for the gateway hygiene valve; the gateway
        # announce passes the split hygiene_messages/hygiene_tokens above, but
        # the in-turn announce sees this raw value.
        return " (session-hygiene maintenance)"
    if trigger_reason in ("manual", "manual_compress_command"):
        # Keep in lockstep with manual_compression_feedback.MANUAL_TRIGGER_CLAUSE:
        # the word "manual" must appear literally — "(you ran /compress)" alone
        # was missed by the reader it was written for (2026-08-20).
        # "manual_compress_command" is what the live producers actually pass;
        # "manual" is kept for compatibility.
        return " (manual — you ran /compress)"
    # Class guard (2026-08-20 audit): an unrecognized reason must NEVER render
    # as an empty clause — that recreates the "no reason stated" bug for the
    # next new trigger. Render the raw label instead of silence.
    return f" (trigger: {trigger_reason})"


def _is_no_change_pass(
    pre_messages: "int | None",
    post_messages: "int | None",
    pre_tokens: "int | None",
    post_tokens: "int | None",
) -> bool:
    """Whether this pass folded nothing worth calling a compaction.

    Fail-safe by construction: returns True ONLY when both axes are KNOWN and
    both are flat. Anything unknown, ambiguous, or moving falls through to the
    normal renderer — mislabeling real work as "nothing happened" is a worse
    error than leaving the old headline in place.

    Both axes are required. A pass can hold (or even grow) the message count
    while genuinely shrinking tokens — folding N messages into one summary row
    adds a row while removing most of the content — and that IS real work.
    Only when neither axis moved is the "Context compacted" headline a lie.

    The token side uses a 1% floor rather than strict equality because the
    measured specimen shed 407 of 164,784 tokens (0.2%) purely from placeholder
    substitution — nominal drift, not compaction.
    """
    try:
        pre_m = int(pre_messages or 0)
        post_m = int(post_messages or 0)
        pre_t = int(pre_tokens or 0)
        post_t = int(post_tokens or 0)
    except (TypeError, ValueError):
        return False
    # Unknown on either axis => do not guess.
    if pre_m <= 0 or post_m <= 0 or pre_t <= 0 or post_t <= 0:
        return False
    if post_m != pre_m:
        # ANY change in the message count means the pass restructured the
        # transcript: removal is obvious work, and growth is the summary-row
        # signature (N messages folded into one summary appends a row). Only a
        # byte-for-byte identical count can be a no-op. Being strict here also
        # protects against call sites that pass the same post-compaction
        # estimate for both token values, where the token axis reads flat for
        # a pass that genuinely reduced context.
        return False
    if (pre_t - post_t) / pre_t > 0.01:
        return False  # tokens dropped meaningfully — real work
    return True


def _format_no_change_close(
    *,
    engine_name: str,
    pre_messages: "int | None",
    post_messages: "int | None",
    pre_tokens: "int | None",
    post_tokens: "int | None",
    status: "str | None" = None,
) -> str:
    """Close an ANNOUNCED pass that turned out to change nothing.

    The pre-compaction banner fires before the work, so the user knows why the
    turn paused. When the pass then produces no meaningful reduction the normal
    stats renderer has nothing to report and returns None — which is honest
    about not claiming a compaction, but leaves a "this may take a moment"
    banner with no closing line. Measured 2026-08-08: 214 -> 214 messages in
    171ms, and 4 of 21 compressions removed nothing.

    Say so plainly instead. Announcing and then going silent is the confusing
    outcome; announcing and then reporting "nothing to compact" is not.
    """
    try:
        pre_m = int(pre_messages or 0)
        post_m = int(post_messages or 0)
    except (TypeError, ValueError):
        pre_m = post_m = 0
    engine = engine_name or "engine"
    head = f"🗜️ {engine}: nothing to compact this pass"
    if pre_m and post_m:
        head += f"   ({pre_m} messages unchanged)" if pre_m == post_m else (
            f"   ({pre_m} → {post_m} messages)"
        )
    detail = (
        "   The pass ran and found no eligible backlog to fold, so context is "
        "unchanged. No summary was generated and nothing was removed."
    )
    if status == "sanitized":
        detail = (
            "   The pass adopted a sanitized replay (an oversized payload was "
            "moved to external storage) but folded no messages, so context is "
            "otherwise unchanged."
        )
    return NoticeText(f"{head}\n{detail}", NoticeKind.COMPACTION)


def _format_compaction_announce(
    engine_name: "str | None",
    status: "str | None",
    *,
    old_session_id: "str | None",
    new_session_id: "str | None",
    old_messages: int,
    new_messages: int,
    pre_tokens: "int | None",
    post_tokens: "int | None",
    model: "str | None",
    provider: "str | None",
    window_from: "int | None" = None,
    window_to: "int | None" = None,
    summary_snippet: "str | None" = None,
    raw_store_count: "int | None" = None,
    after_fallback: bool = False,
    trigger_reason: "str | None" = None,
    trigger_value: "int | None" = None,
    reasoning: "str | None" = None,
    stats: "Any | None" = None,
    recovery_hint: "str | None" = None,
    in_place: bool = False,
    real_prompt_tokens: "int | None" = None,
    wire_before: "int | None" = None,
    wire_after: "int | None" = None,
) -> "str | None":
    """Build the engine-aware announce line, or ``None`` if gating says skip."""
    is_lcm = engine_name == "lcm"

    if is_lcm:
        if status in _ANNOUNCE_STATUS_UNCONDITIONAL:
            pass
        elif status in _ANNOUNCE_STATUS_CONDITIONAL:
            if not (pre_tokens and post_tokens and post_tokens < pre_tokens):
                return None
        else:
            return None
    else:
        if not new_session_id:
            return None
        if not in_place and (not old_session_id or old_session_id == new_session_id):
            return None

    # A pass that folded NOTHING must not claim "Context compacted". Measured
    # 2026-08-08: a sanitize-only pass rendered
    #   "🗜️ Context compacted: 214→214 messages · ~164K→~164K tokens"
    # for a 171ms bookkeeping adoption that removed nothing — a false claim, and
    # the repeat passes were then swallowed by the announce dedupe key, so the
    # user saw a "this may take a moment" banner and never a closing line.
    # Report the truth instead; the caller still gets exactly one line.
    #
    # AUTOMATIC passes only. Manual /compress has its own deliberate feedback
    # path (manual_compression_feedback.py) and its own downstream contract —
    # apps/desktop/e2e/session-compression-and-queue-stop.spec.ts asserts
    # /Compressed|No changes from compression/ — so it is out of scope here.
    # The reported bug was automatic maintenance passes narrating themselves
    # dishonestly; widening past that would bend an unrelated contract.
    if trigger_reason != "manual" and _is_no_change_pass(
        old_messages, new_messages, pre_tokens, post_tokens
    ):
        return _format_no_change_close(
            engine_name=engine_name or "engine",
            pre_messages=old_messages,
            post_messages=new_messages,
            pre_tokens=pre_tokens,
            post_tokens=post_tokens,
            status=status,
        )

    degraded = status in _DEGRADED_STATUSES

    if stats is not None:
        try:
            _ok, _reason = stats.validate()
        except Exception as _verr:  # pragma: no cover - defensive
            _ok, _reason = False, f"validate() raised: {_verr}"
        if not _ok:
            logger.warning("COMPACTION_STATS_RECONCILE_FAILED %s", _reason)
            stats = None

    head = "🗜️ Context compacted"
    head += _compaction_reason_clause(trigger_reason, trigger_value)
    if after_fallback:
        head += " after model fallback"
    if degraded:
        head += " (degraded)"

    from agent.provider_model_util import format_provider_model

    model_part = format_provider_model(provider, model) if model else ""
    _r = (reasoning or "").strip().lower()
    if _r and _r not in {"default", "none"}:
        model_part = f"{model_part} · r:{_r}" if model_part else f"r:{_r}"
    if is_lcm and model_part:
        model_part = f"{model_part} · engine: lcm"
    elif is_lcm:
        model_part = "engine: lcm"

    if stats is not None:
        line = _format_granular_announce(
            head, stats, model_part, after_fallback, window_from, window_to,
            real_prompt_tokens=real_prompt_tokens,
            wire_before=wire_before,
            wire_after=wire_after,
        )
    else:
        parts = [f"{head}: {old_messages}→{new_messages} messages"]
        parts.append(f"{_abbrev_tokens(pre_tokens)}→{_abbrev_tokens(post_tokens)} tokens")
        if model:
            parts.append(format_provider_model(provider, model))
            if _r and _r not in {"default", "none"}:
                parts.append(f"r:{_r}")
        if after_fallback:
            wf, wt = _compaction_window_label(window_from), _compaction_window_label(window_to)
            if wf and wt and wf != wt:
                parts.append(f"window {wf}→{wt}")
        if is_lcm:
            parts.append("engine: lcm")
        line = " · ".join(parts)

    if recovery_hint:
        ref = recovery_hint
    elif is_lcm:
        if raw_store_count and raw_store_count > 0:
            ref = (
                f"↩ nothing lost — {raw_store_count:,} raw turns from this session "
                "preserved in lcm.db · recover with lcm_grep / lcm_expand"
            )
        else:
            ref = (
                "↩ nothing lost — raw turns preserved in lcm.db · "
                "recover with lcm_grep / lcm_expand"
            )
    else:
        ref = f"↩ previous: {old_session_id} → current: {new_session_id}"
    line += "\n" + ref

    if summary_snippet:
        line += f"\nSummary: {summary_snippet}"
    elif degraded:
        line += "\nSummary: unavailable — summarizer degraded this pass; raw store is intact."

    return NoticeText(line, NoticeKind.COMPACTION)


def _append_subsplit_lines(lines, *, tool_count, tool_tokens, other_count, other_tokens, other_desc):
    """Append tool/other sub-split lines for a bucket."""
    if tool_count > 0:
        lines.append(
            f"     • {tool_count} tool-result messages  →  {_abbrev_tokens(tool_tokens)} reclaimed"
            f"   (raw tool output)"
        )
    if other_count > 0:
        lines.append(
            f"     • {other_count} other messages  →  {_abbrev_tokens(other_tokens)} reclaimed"
            f"   ({other_desc})"
        )


def _counter_divergence_line(
    estimated_tokens: "int | None",
    real_prompt_tokens: "int | None",
    *,
    tolerance: float = 0.15,
) -> "str | None":
    """Render a 'the two counters disagree' line, or None when they agree.

    🔴 SAMPLING RULE (2026-09-12): the two inputs must describe the SAME
    message list. They frequently do not, and the old wording turned that into
    a false accusation against the estimator.

    ``estimated_tokens`` (``stats.pre_tokens``) estimates the messages being
    compacted. ``real_prompt_tokens`` is the provider's last full-request
    reading, sampled mid-tool-loop — and within ONE agentic turn the context
    GROWS with every appended tool result (measured 2026-09-12 from the
    Blackbox ledger: 372K → 427K across four turns, 22 API calls on the
    compaction turn). So the provider figure routinely covers MORE messages
    than the estimate, and the gap is a sampling offset, not estimator skew.

    Measured that day: banner 369K vs provider 554K rendered "local estimate
    reads 1.50x under" — yet the estimator scores 1.03x against a real
    tokenizer over identical wire-shaped objects, and per-class density is
    3.48 chars/token against the 3.50 assumed. The estimator was never wrong;
    the comparison was, and that false claim cost three rounds of
    investigation.

    Therefore this line NEVER blames the estimator. It reports the two
    readings and names the reason they differ. Prefer the measured-before
    renderer (``wire_mode``) instead, which matches the runtime footer; this
    line is only a fallback for when no measured pair is available.
    """
    try:
        est = int(estimated_tokens or 0)
        real = int(real_prompt_tokens or 0)
    except (TypeError, ValueError):
        return None
    if est <= 0 or real <= 0:
        return None
    ratio = real / est
    if abs(ratio - 1.0) <= tolerance:
        return None
    return (
        f"   ⓘ Provider measured {_abbrev_tokens(real)} for its last request"
        f" vs ~{_abbrev_tokens(est)} estimated for the compacted set"
        f"   (different message sets — the turn grew between the two readings)"
    )


def _format_granular_announce(
    head: str, stats: "Any", model_part: str,
    after_fallback: bool, window_from: "int | None", window_to: "int | None",
    *, basis: str = "live",
    wire_before: "int | None" = None,
    wire_after: "int | None" = None,
    real_prompt_tokens: "int | None" = None,
) -> str:
    """Render the multi-line single-unit breakdown from validated stats.

    ``real_prompt_tokens`` is the provider's own ``prompt_tokens`` from the last
    completed call. When it is present AND materially disagrees with the local
    estimate, the Context line shows BOTH numbers. Rationale: the estimate and
    the provider's accounting are different counters over different scopes, and
    a silent disagreement between them reads as an unexplained compaction —
    "it says ~503K but my footer said 733.5k" costs hours to diagnose. Showing
    the divergence inline makes that class of question self-answering.
    """
    stored = basis == "stored"
    # Footer parity (2026-09-12): wire_mode is the MEASURED-before renderer.
    # It was originally reachable only on the stored basis (manual /compress),
    # which left the automatic announce rendering an estimate headline that
    # could silently disagree with the runtime footer Ace reads after every
    # message. The measured-before presentation is correct on EITHER basis —
    # it only requires that both wire numbers are present — so gate it on the
    # data being available, not on which surface asked. `basis="live"` with no
    # wire kwargs stays byte-identical (auto-announce back-compat).
    wire_mode = bool((wire_before or 0) > 0 and (wire_after or 0) > 0)
    ctx_label = "Stored transcript:" if (stored and not wire_mode) else "Context:  "
    freed_verb = "reclaimed" if (stored and not wire_mode) else "freed"
    removed_hdr = "stored transcript" if stored else "live context"
    kept_where = "transcript" if stored else "context"
    lines: list[str] = []
    kept_bits = [f"kept {stats.kept_messages} recent chat"]
    if stats.summary_messages:
        kept_bits.append(f"{stats.summary_messages} summary")
    if stats.anchor_messages:
        kept_bits.append(f"{stats.anchor_messages} anchor{'s' if stats.anchor_messages != 1 else ''}")
    lines.append(f"{head}")
    lines.append(f"   Messages:  {stats.pre_messages} → {stats.post_messages}   ({' + '.join(kept_bits)})")

    if wire_mode:
        _wb, _wa = int(wire_before or 0), int(wire_after or 0)
        _wfreed = _wb - _wa
        if _wfreed > 0:
            _wpct = round(_wfreed * 100 / _wb) if _wb else 0
            lines.append(
                f"   Context:   {_wb:,} → ~{_wa:,} tokens"
                f"   (freed {_abbrev_tokens(_wfreed)}, {_wpct}% smaller"
                f" · before measured, after next-request estimate)"
            )
        else:
            lines.append(
                f"   Context:   {_wb:,} → ~{_wa:,} tokens"
                f"   (no net reduction expected"
                f" · before measured, after next-request estimate)"
            )
    elif stats.freed_tokens > 0 and stats.freed_pct is not None:
        lines.append(
            f"   {ctx_label} {_abbrev_tokens(stats.pre_tokens)} → {_abbrev_tokens(stats.post_tokens)} tokens"
            f"   ({freed_verb} {_abbrev_tokens(stats.freed_tokens)}, {stats.freed_pct}% smaller)"
        )
        _div = _counter_divergence_line(stats.pre_tokens, real_prompt_tokens)
        if _div:
            lines.append(_div)
    else:
        lines.append(
            f"   {ctx_label} {_abbrev_tokens(stats.pre_tokens)} → {_abbrev_tokens(stats.post_tokens)} tokens"
            f"   (no net token reduction this pass)"
        )
        _div = _counter_divergence_line(stats.pre_tokens, real_prompt_tokens)
        if _div:
            lines.append(_div)

    removed = stats.cleared_count + stats.folded_count
    if removed > 0:
        if wire_mode:
            _arch_freed = max(int(stats.freed_tokens or 0), 0)
            lines.append(
                f"   Removed from {removed_hdr} ({removed} messages,"
                f" {_abbrev_tokens(_arch_freed)} token-est reclaimed from archive):"
            )
        else:
            lines.append(f"   Removed from {removed_hdr} ({removed} messages):")
        if stats.cleared_count > 0:
            if stats.cleared_tool_count is not None:
                _append_subsplit_lines(
                    lines,
                    tool_count=stats.cleared_tool_count or 0,
                    tool_tokens=stats.cleared_tool_tokens or 0,
                    other_count=stats.cleared_other_count or 0,
                    other_tokens=stats.cleared_other_tokens or 0,
                    other_desc="system + tool-call turns, cleared",
                )
            else:
                lines.append(
                    f"     • {stats.cleared_count} cleared messages  →  {_abbrev_tokens(stats.cleared_tokens)} reclaimed"
                    f"   (tool results + system + tool-call-only turns)"
                )
        if stats.folded_count > 0:
            if stats.folded_tool_count is not None:
                _append_subsplit_lines(
                    lines,
                    tool_count=stats.folded_tool_count or 0,
                    tool_tokens=stats.folded_tool_tokens or 0,
                    other_count=stats.folded_other_count or 0,
                    other_tokens=stats.folded_other_tokens or 0,
                    other_desc=f"chat + tool-call turns + system, folded into {stats.summary_messages or 1} summary",
                )
            else:
                lines.append(
                    f"     • {stats.folded_count} folded messages   →  {_abbrev_tokens(stats.folded_tokens)} reclaimed"
                    f"   (older chat condensed into {stats.summary_messages or 1} summary)"
                )
        replacement = stats.summary_tokens + stats.anchor_tokens
        if replacement > 0:
            lines.append(
                f"   Replacement cost: {_abbrev_tokens(replacement)} kept in {kept_where} (summary + anchors)"
            )

    if after_fallback:
        wf, wt = _compaction_window_label(window_from), _compaction_window_label(window_to)
        if wf and wt and wf != wt:
            lines.append(f"   Window: {wf} → {wt}")

    if model_part:
        lines.append(f"   Model: {model_part}")

    return "\n".join(lines)
