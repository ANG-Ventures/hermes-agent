"""User-facing text for compression outcomes: manual /compress feedback and the automatic abort warning."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from agent.redact import redact_sensitive_text

# Trigger attribution for every manual-compression banner. Automatic
# compactions name their trigger in the announce head (threshold, hygiene,
# overflow, ... via _compaction_reason_clause); the manual surfaces
# historically did not, so a user-invoked /compress rendered a stats block
# indistinguishable from the system compacting on its own (reported
# 2026-08-20: "why did you compress here, there was no reason stated" about a
# compress the user ran minutes earlier). This module is the chokepoint every
# manual surface (gateway /compress, TUI session.compress RPC, TUI slash
# mirror, CLI) routes through, so the clause is appended to the headline HERE
# — callers must NOT append their own copy or the banner double-attributes.
# Wording mirrors _compaction_reason_clause's 'manual' arm.
MANUAL_TRIGGER_CLAUSE = " (manual — you ran /compress)"


def describe_compression_lock_skip(lock_signal: Any) -> str:
    """User-facing text for a manual /compress skipped by the compression lock.

    ``lock_signal`` is a holder string when another compressor CONFIRMED holds
    the lock, else ``True``/``None``. A failed acquire is NOT proof another
    compression is running (``try_acquire_compression_lock`` swallows
    ``sqlite3.Error``), so the two cases are worded differently.
    """
    if isinstance(lock_signal, str) and lock_signal.strip():
        return (
            f"⏳ Compression already in progress for this session "
            f"(holder: {lock_signal}). Please wait for it to finish."
        )
    return (
        "⏳ Compression skipped: could not acquire this session's compression lock. Another compression may "
        "still be running, or the lock check failed — try again shortly."
    )


DATA_POLICY_COMPRESSION_NOTE = (
    "The compression model may train on your data, and this chat holds a connected-app result, so "
    "nothing was summarized. Set a no-training model for compression (auxiliary.compression.model), "
    "or start a new chat with /new."
)


def summary_blocked_by_data_policy(failure_reason: Any) -> bool:
    """``ContextCompressor._on_summary_failure`` leads the stored error with the classifier's code, so the
    220-character cap on that text cannot cut the code off."""
    return isinstance(failure_reason, str) and "data_policy_denied" in failure_reason


def compression_aborted_warning(summary_error: Any) -> str:
    if summary_blocked_by_data_policy(summary_error):
        return f"⚠️ Compression skipped. {DATA_POLICY_COMPRESSION_NOTE} No messages were dropped."
    return (
        f"⚠️ Compression aborted: {summary_error or 'unknown error'}. "
        "No messages were dropped — conversation continues unchanged. "
        "Run /compress to retry, or /new to start a fresh session."
    )


def summarize_manual_compression(
    before_messages: Sequence[dict[str, Any]],
    after_messages: Sequence[dict[str, Any]],
    before_tokens: int,
    after_tokens: int,
    *,
    non_chat_count: Optional[int] = None,
    non_chat_tokens: Optional[int] = None,
    transcript_rewritten: Optional[bool] = None,
    full_before_count: Optional[int] = None,
    compression_state: Any = None,
) -> dict[str, Any]:
    """Return consistent user-facing feedback for manual compression.

    Args (enhanced mode, all-or-nothing — gateway /compress):
        non_chat_count: stored transcript rows EXCLUDED from the chat-only
            compression input (tool results, system rows, contentless turns).
            These are dropped by the transcript rewrite when it happens.
        non_chat_tokens: rough token estimate over those rows.
        transcript_rewritten: True when the stored transcript was actually
            rewritten (session rotation or in-place compaction); False when
            compression aborted/no-oped and the store is untouched.
        full_before_count: total stored rows before (chat + non-chat).
        compression_state: the ContextCompressor (or compatible) instance;
            when provided, failure telemetry (_last_compress_aborted,
            _last_summary_fallback_used, _last_summary_error) surfaces
            aborted/fallback outcomes in the feedback (upstream 1e895f4c1/
            577beeb9b, merged 2026-07-16).
    """
    before_count = len(before_messages)
    after_count = len(after_messages)
    noop_chat = list(after_messages) == list(before_messages)

    # Failure telemetry (upstream): aborted/fallback outcomes take headline
    # precedence over both enhanced and classic wording.
    aborted = (
        compression_state is not None
        and getattr(compression_state, "_last_compress_aborted", False) is True
    )
    refused_would_grow = (
        compression_state is not None
        and getattr(compression_state, "_last_compress_refused_would_grow", False)
        is True
    )
    fallback_used = (
        compression_state is not None
        and getattr(compression_state, "_last_summary_fallback_used", False) is True
    )
    failure_reason = (
        getattr(compression_state, "_last_summary_error", None)
        if compression_state is not None
        else None
    )
    if not isinstance(failure_reason, str) or not failure_reason.strip():
        failure_reason = None

    enhanced = (
        non_chat_count is not None
        and non_chat_tokens is not None
        and transcript_rewritten is not None
        and full_before_count is not None
        and non_chat_count > 0
    )

    chat_line: Optional[str] = None
    dropped_line: Optional[str] = None

    if refused_would_grow:
        # Refusal outcome (upstream): the generated summary would have grown
        # the conversation; nothing was removed. Store is untouched, so this
        # wins over enhanced/classic mode the same way `aborted` does.
        noop = True
        headline = (
            f"Compression refused (summary would grow the conversation): "
            f"{before_count} messages preserved"
        )
    elif aborted:
        # Failure outcome (upstream): nothing was removed; say so regardless
        # of enhanced/classic mode.
        noop = True
        headline = f"Compression aborted: {before_count} messages preserved"
    elif fallback_used:
        noop = noop_chat
        headline = (
            f"Compressed with fallback: {before_count} → {after_count} messages"
        )
    elif enhanced:
        _nc_tok = int(non_chat_tokens or 0)
        if not transcript_rewritten:
            # CASE C — true no-op: nothing was dropped, nothing rewritten.
            noop = True
            headline = (
                f"No changes: transcript preserved ({full_before_count} messages: "
                f"{before_count} chat + {non_chat_count} tool/system)"
            )
            chat_line = (
                f"Chat size: ~{before_tokens:,} tokens (unchanged; "
                f"excludes system, tools, tool results)"
            )
        elif noop_chat:
            # CASE A — chat already compact; the rewrite dropped stored
            # tool/system rows. This is a real, usually large, win — the
            # headline must NOT say "no changes".
            noop = False
            headline = (
                f"Compacted stored transcript: {full_before_count} → "
                f"{after_count} messages"
            )
            chat_line = (
                f"Chat: {before_count} messages (~{before_tokens:,} tokens) — "
                f"already compact, kept verbatim"
            )
            dropped_line = (
                f"Dropped: {non_chat_count} stored tool/system messages "
                f"(~{_nc_tok:,} tokens reclaimed)"
            )
        else:
            # CASE B — both axes shrank.
            noop = False
            headline = (
                f"Compressed: {full_before_count} → {after_count} stored messages"
            )
            chat_line = (
                f"Chat: {before_count} → {after_count} messages "
                f"(~{before_tokens:,} → ~{after_tokens:,} tokens; "
                f"older chat folded into a summary)"
            )
            dropped_line = (
                f"Dropped: {non_chat_count} stored tool/system messages "
                f"(~{_nc_tok:,} tokens reclaimed)"
            )
    else:
        # Classic mode — original behavior, byte-identical.
        noop = noop_chat
        if noop:
            headline = f"No changes from compression: {before_count} messages"
        else:
            headline = f"Compressed: {before_count} → {after_count} messages"

    # CASE C invariant (enhanced, no rewrite): the store is untouched, so the
    # next request resends the ORIGINAL context regardless of what the
    # compressor produced in memory. Force the unchanged token wording rather
    # than trusting every caller to pass after_tokens == before_tokens.
    # An aborted or refused (would-grow) compression preserves the store the
    # same way.
    _preserved = (
        (enhanced and not transcript_rewritten) or aborted or refused_would_grow
    )

    if noop_chat or _preserved:
        if after_tokens == before_tokens or _preserved:
            token_line = (
                f"Approx request size: ~{before_tokens:,} tokens (unchanged)"
            )
        else:
            token_line = (
                f"Approx request size: ~{before_tokens:,} → "
                f"~{after_tokens:,} tokens"
            )
    else:
        token_line = (
            f"Approx request size: ~{before_tokens:,} → "
            f"~{after_tokens:,} tokens"
        )

    blocked_by_data_policy = aborted and summary_blocked_by_data_policy(failure_reason)
    note = None
    if refused_would_grow:
        headline = f"Compression refused (summary would grow the conversation): {before_count} messages preserved"
        note = "The generated summary was larger than what it would replace; no messages were removed."
    elif blocked_by_data_policy:
        headline = f"Compression skipped: {before_count} messages preserved"
        note = DATA_POLICY_COMPRESSION_NOTE
        failure_reason = None
    elif aborted:
        headline = f"Compression aborted: {before_count} messages preserved"
        note = "Summary generation failed; no messages were removed."
    elif fallback_used:
        headline = f"Compressed with fallback: {before_count} → {after_count} messages"
        dropped_count = getattr(compression_state, "_last_summary_dropped_count", None)
        if not isinstance(dropped_count, int) or isinstance(dropped_count, bool):
            dropped_count = max(before_count - after_count, 0)
        note = (
            "Summary generation failed; Hermes used limited fallback context "
            f"and removed {dropped_count} message(s)."
        )
    elif (
        not _preserved
        and not noop_chat
        and after_count < before_count
        and after_tokens > before_tokens
    ):
        note = (
            "Note: fewer messages can still raise this estimate when "
            "compression rewrites the transcript into denser summaries."
        )

    if failure_reason and (aborted or fallback_used):
        # Crosses a user-facing UI boundary: never let a disabled global redaction
        # preference expose credentials embedded in provider exception text.
        note = f"{note} Reason: {redact_sensitive_text(failure_reason.strip(), force=True)}"

    return {
        "noop": noop,
        "aborted": aborted,
        "blocked_by_data_policy": blocked_by_data_policy,
        "refused_would_grow": refused_would_grow,
        "fallback_used": fallback_used,
        # Chokepoint attribution: every manual banner names its initiator.
        "headline": f"{headline}{MANUAL_TRIGGER_CLAUSE}",
        "token_line": token_line,
        "note": note,
        "enhanced": enhanced,
        "chat_line": chat_line,
        "dropped_line": dropped_line,
    }
