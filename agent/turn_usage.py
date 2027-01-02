"""Per-response usage accounting for the conversation turn loop.

After every successful model API call, ``record_response_usage`` folds ``response.usage``
into: the context compressor (``update_from_response`` + the compression-budget rearm
latch), the usage anchor for display/compression math, per-session token/cost counters,
the state.db token-delta queue, and the observability log line. MoA sessions additionally
fold advisor fan-out usage into the reported counts and price the aggregator at its REAL
model/provider. Logger name stays ``agent.conversation_loop`` for caplog parity.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Any, Optional

from agent.dispatch_route import billing_provider_with_requested
from agent.duet_receipt import receipt_for_response
from agent.image_token_cost import calibrate_from_usage
from agent.message_metadata import take_answered_call_id
from agent.stream_diag import api_timing_field
from agent.usage_anchor import implausible_prompt_reading, set_usage_anchor
from agent.usage_pricing import (
    CanonicalUsage, CostResult, USAGE_UNKNOWN_FIELDS, cache_stats_line,
    estimate_usage_cost, normalize_usage, positive_finite_usd, prompt_tokens_unknown, verbose_token_usage_log_args,
    with_served_service_tier,
)
from agent.usage_pricing_relay import _count as _relay_count
from agent.usage_pricing_relay import _relay_field, relay_billed_usage
from hermes_constants import PARTIAL_STREAM_STUB_ID

logger = logging.getLogger("agent.conversation_loop")
_USAGE_ALREADY_SETTLED_SENTINEL = object()


def add_session_usage(agent: Any, usage: Any, *, prompt_tokens: int, completion_tokens: int,
                      total_tokens: int) -> None:
    """Fold one reply's tokens into the agent's running session totals (the caller holds
    ``session_totals_lock``): a conversation response and a cache keep-alive alike.

    The per-bucket session unknown latches are ABSORBING and move with the counters: a plain int total
    leaves no trace of an unmeasured call, and once a session has missed a measurement no later call
    restores it (cleared with the counters in reset_session_state)."""
    agent.session_prompt_tokens += prompt_tokens
    agent.session_completion_tokens += completion_tokens
    agent.session_total_tokens += total_tokens
    agent.session_input_tokens += usage.input_tokens
    agent.session_output_tokens += usage.output_tokens
    agent.session_cache_read_tokens += usage.cache_read_tokens
    agent.session_cache_write_tokens += usage.cache_write_tokens
    agent.session_reasoning_tokens += usage.reasoning_tokens
    for flag, is_set in _unknown_flags(usage).items():
        if is_set:
            setattr(agent, f"session_{flag}", True)


def _unknown_flags(usage: Any) -> dict[str, bool]:
    """UNKNOWN != 0: which buckets of *usage* the provider did not measure (their ints stay 0)."""
    return {key: bool(getattr(usage, key, False)) for key in USAGE_UNKNOWN_FIELDS}


def agent_session_source(agent: Any) -> str:
    """The surface the agent's own row create would stamp (``_ensure_db_session``), so an
    accounting guard that wins the row-creation race never mints an anonymous session."""
    from agent.session_source import session_source_for
    return session_source_for(getattr(agent, "platform", None))


def cache_clock_column(event: Any) -> dict[str, str]:
    """``prompt_cache_clock`` kwarg for the token batch: only when this response moved the clock."""
    if event is None:
        return {}
    from agent.prompt_cache_clock import event_to_json
    return {"prompt_cache_clock": event_to_json(event)}


def billing_columns(recorded: Optional[str], dispatched: Optional[str]) -> dict[str, Optional[str]]:
    """``billing_provider`` (and ``billing_name``) kwargs for the token batch. Every ``providers:`` entry
    dispatches as ``custom``, so a call on a named one is stored under the entry's name; a resume reads it
    through ``resumable_billing_provider``. Any other dispatch provider stays the route, and a different
    recorded name goes beside it in ``billing_name``."""
    if not recorded or recorded == dispatched:
        return {"billing_provider": dispatched or None}
    if dispatched == "custom":
        return {"billing_provider": recorded}
    return {"billing_provider": dispatched or None, "billing_name": recorded}


def queue_usage(agent: Any, session_id: Any = None, source: Optional[str] = None, **counts: Any) -> None:
    """Enqueue one API call's accounting (``queue_token_counts`` keywords) on the agent's store: through its
    storage interface handle when it has one, else on its own store (a worker's ``RuntimeSessionStore``).
    *session_id* / *source* default to the agent's current session and surface (a cache keep-alive passes
    the ones it captured when it was scheduled)."""
    from agent.agent_init_session import agent_interface
    session_id = agent.session_id if session_id is None else session_id
    source = agent_session_source(agent) if source is None else source
    store = agent_interface(agent)
    if store is None:
        agent._session_db.queue_token_counts(session_id, source=source, **counts)
        return
    from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
    tokens = TokenCounts(**{key: counts.pop(key, 0) for key in (
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")})
    route = {key: counts.pop(key, None) for key in ("model", "billing_provider", "billing_base_url", "billing_mode")}
    delta = UsageDelta(tokens=tokens, route=BillingRoute(**route) if route["model"] else None, source=source, **counts)
    store.usage.queue_usage(session_id, delta)


@dataclass
class ResponseUsageOutcome:
    """The updated budget and whether the loop must clear its preflight-block latch."""

    compression_attempts: int
    rearmed: bool = False


def note_response_reasoning_tokens(agent: Any, response: Any) -> None:
    """Record *response*'s own reported reasoning count; ``_build_assistant_message`` stamps it on
    every row the response becomes (the replay price of its encrypted reasoning, replayed_reasoning.py).
    Set once per response, before any row is built, so a row never carries an earlier response's count.
    ``response.usage`` is the aggregator's own usage: MoA advisors' thinking never replays. The call id of
    the attempt that answered goes the same way."""
    take_answered_call_id(agent, response)
    usage = getattr(response, "usage", None)
    agent._last_response_reasoning_tokens = (
        normalize_usage(usage, provider=agent.provider, api_mode=agent.api_mode).reasoning_tokens if usage else 0
    )


def _loop_mod():
    """Lazy ``agent.conversation_loop`` import (avoids an import cycle)."""
    import agent.conversation_loop as _cl

    return _cl


def _agent_client(agent: Any) -> Any:
    return getattr(agent, "client", None)


def _has_moa_accounting(client: Any) -> bool:
    return client is not None and hasattr(client, "consume_reference_usage")


def _pop_moa_reference_usage(moa_client: Any, *, retire: bool = False) -> tuple[Any, Optional[float]]:
    """Pop pending MoA advisor fan-out ``(CanonicalUsage, finite_positive_cost_or_None)`` once."""
    if not _has_moa_accounting(moa_client):
        return None, None
    from agent.moa_loop import MoAClient

    kw = {"retire": retire} if isinstance(moa_client, MoAClient) else {}
    try:
        result = moa_client.consume_reference_usage(**kw)
        if isinstance(result, tuple) and len(result) == 2:
            return result[0], positive_finite_usd(result[1])
    except Exception as _moa_acct_exc:  # pragma: no cover - defensive
        logger.debug("MoA reference usage accounting failed: %s", _moa_acct_exc, exc_info=True)
    return None, None


def _is_current_origin(
    agent: Any, session_id: Any, reset_epoch: Any, task: Optional[str] = None,
    *, current_session_id: Any = None, current_task: Optional[str] = None,
) -> bool:
    """True when an advisor spend entry's captured origin matches the agent's live session/epoch/task.
    Caller must hold ``session_totals_lock(agent)`` when using this to gate live counter writes."""
    live_sid = agent.session_id if current_session_id is None else current_session_id
    live_epoch = vars(agent).get("_session_reset_epoch", 0)
    if session_id is not None and session_id != live_sid:
        return False
    if reset_epoch is not None and reset_epoch != live_epoch:
        return False
    if task is not None and current_task is not None and task != current_task:
        return False
    return True


def _pop_moa_for_response(agent: Any, moa_client: Any) -> tuple[list[Any], Any, Optional[float]]:
    """Pop MoA advisor spend + flush MoA trace for ``record_response_usage`` WITHOUT prematurely
    folding ownership-bearing entries before the ``session_totals_lock`` commit boundary.
    ``moa_client`` is None for a held stream receipt, which owns no advisor spend.
    Returns ``(pending_entries, duck_usage, duck_cost)``."""
    entries: list[Any] = []
    duck_usage: Any = None
    duck_cost: Optional[float] = None
    if _has_moa_accounting(moa_client):
        from agent.moa_loop import MoAClient

        if isinstance(moa_client, MoAClient):
            entries = moa_client.consume_reference_entries()
        else:
            duck_usage, duck_cost = _pop_moa_reference_usage(moa_client)
    if moa_client is not None and hasattr(moa_client, "consume_and_save_trace"):
        try:
            # Streaming path: pass the streamed acting text so the trace is self-contained.
            _agg_streamed_text = getattr(agent, "_current_streamed_assistant_text", "") or ""
            moa_client.consume_and_save_trace(
                agent.session_id, aggregator_output_fallback=_agg_streamed_text or None
            )
        except Exception as _moa_trace_exc:  # pragma: no cover - defensive
            logger.debug("MoA trace flush failed: %s", _moa_trace_exc, exc_info=True)
    return entries, duck_usage, duck_cost


def _pop_moa_pricing_calls(moa_client: Any) -> list[dict[str, Any]]:
    """Pop the physical advisor calls Blackbox prices and ledgers under the composite row (t_02323499)."""
    if moa_client is None or not hasattr(moa_client, "consume_reference_pricing_calls"):
        return []
    try:
        calls = moa_client.consume_reference_pricing_calls()
        return calls if isinstance(calls, list) else []
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("MoA reference pricing-call accounting failed: %s", exc, exc_info=True)
        return []


@dataclass
class _ResponseCommit:
    """What one response committed: its bill with this turn's advisor spend folded on top."""

    billed_usage: CanonicalUsage
    ref_usage: Optional[CanonicalUsage]
    pricing_calls: list[dict[str, Any]]
    cost_delta: Optional[float]
    cost_status: str
    session_id: Any
    task: str


def _commit_response_totals(
    agent: Any, billed_usage: CanonicalUsage, cost_result: CostResult,
    moa_client: Any, moa_entries: list[Any], duck_usage: Any, duck_cost: Optional[float],
    receipt_task: Optional[str] = None, *, pricing_calls: list[dict[str, Any]], prior_api_calls: int,
) -> _ResponseCommit:
    """Validate MoA advisor entry ownership AND commit tokens + cost together under ONE
    ``session_totals_lock`` section. Settles any stale-session / different-task entries against
    their own captured origin outside the lock.

    The session's cost label is the worst of the aggregator, every physical advisor and the session so
    far (``merge_session_cost_status``): it never gets more complete over time."""
    from agent.prompt_cache_lifecycle import session_totals_lock

    _loop = _loop_mod()
    ref_usage, ref_cost = duck_usage, duck_cost
    mismatched: list[Any] = []
    with session_totals_lock(agent):
        commit_session_id = vars(agent).get("session_id")
        commit_task = _response_route_task(agent) if receipt_task is None else receipt_task
        for entry in moa_entries:
            if _is_current_origin(
                agent, entry.session_id, entry.reset_epoch, entry.task,
                current_session_id=commit_session_id, current_task=commit_task,
            ):
                ref_usage = entry.usage if ref_usage is None else ref_usage + entry.usage
                if entry.cost_usd is not None:
                    ref_cost = (ref_cost or 0.0) + entry.cost_usd
            else:
                mismatched.append(entry)
        if mismatched and ref_usage is None:
            pricing_calls = []  # the whole fan-out belongs to another session or task
        if ref_usage is not None:
            billed_usage = billed_usage + ref_usage
        add_session_usage(
            agent, billed_usage,
            prompt_tokens=billed_usage.prompt_tokens,
            completion_tokens=billed_usage.output_tokens,
            total_tokens=billed_usage.total_tokens,
        )
        cost_status = _loop._session_cost_status_with_known_spend(
            _loop._moa_session_cost_status(cost_result, pricing_calls, ref_cost),
            session_cost_usd=agent.session_estimated_cost_usd,
        )
        # Aggregator + advisor cost (each priced at its own model rate), so state.db's
        # estimated_cost_usd matches the folded token counts.
        cost_delta = float(cost_result.amount_usd) if cost_result.amount_usd is not None else None
        if ref_cost is not None:
            cost_delta = (cost_delta or 0.0) + ref_cost
        if cost_delta is not None:
            agent.session_estimated_cost_usd += cost_delta
        agent.session_cost_status = _loop.merge_session_cost_status(
            getattr(agent, "session_cost_status", None), cost_status, prior_api_calls=prior_api_calls,
        )
        agent.session_cost_source = cost_result.source

    if mismatched:
        moa_preset = moa_client.preset_name or agent.model
        for entry in mismatched:
            book_moa_advisor_usage(
                agent, entry.usage, entry.cost_usd, model=moa_preset,
                session_id=entry.session_id, task=entry.task, reset_epoch=entry.reset_epoch,
            )
    return _ResponseCommit(
        billed_usage, ref_usage, pricing_calls, cost_delta, cost_status, commit_session_id, commit_task)


def _with_declared_write_tier(usage: Any, event: Any, declared_tier: str | None = None) -> Any:
    """A route that honours the tier it was sent but reports no split (OpenRouter Claude) bills its
    writes at the requested tier: name it so pricing charges a 1h write at the 1h rate."""
    if declared_tier is not None:
        return with_write_tier(usage, declared_tier)
    if event is None:
        return usage
    from agent.prompt_cache_clock import declared_write_tier
    return with_write_tier(usage, declared_write_tier(event))


def with_write_tier(usage: Any, tier: str | None) -> Any:
    """*usage* with its unsplit cache writes named as *tier* when that is ``1h`` (priced at the 1h rate)."""
    if usage.cache_write_by_ttl or not usage.cache_write_tokens or tier != "1h":
        return usage
    return replace(usage, cache_write_by_ttl=(("1h", usage.cache_write_tokens),))


def _response_route_task(agent: Any) -> str:
    """Voice turns set a route task even when the provider omits usage."""
    return getattr(agent, "_turn_route_task", "") or ""


def book_moa_advisor_usage(
    agent: Any, ref_usage: Any, ref_cost: Any, *, model: Optional[str] = None,
    session_id: Any = None, task: Optional[str] = None, reset_epoch: Any = None,
) -> bool:
    """Book MoA advisor fan-out spend directly into the session ledger (tokens, cost, state.db)
    without touching context authority. Never raises into cleanup/interrupt control flow.
    Validates ``session_id`` and ``reset_epoch`` inside ``session_totals_lock`` so a late callback
    after a session switch/reset persists to the originating session without polluting the new one."""
    try:
        has_tokens = isinstance(ref_usage, CanonicalUsage) and ref_usage.has_tokens
    except Exception as exc:
        logger.debug("MoA pending usage inspection failed: %s", exc, exc_info=True)
        has_tokens = False
    cost_delta = positive_finite_usd(ref_cost)
    # An advisor that reported nothing measurable is still news: its flags latch, its zeros do not count.
    has_unknown = isinstance(ref_usage, CanonicalUsage) and any(_unknown_flags(ref_usage).values())
    if not has_tokens and not has_unknown and cost_delta is None:
        return False
    usage = ref_usage if has_tokens or has_unknown else CanonicalUsage()
    cost_status = "estimated" if cost_delta is not None else "unknown"
    cost_source = "moa_reference" if cost_delta is not None else "none"
    from agent.prompt_cache_lifecycle import session_totals_lock

    booked = False
    same_session = False
    current_session_id = None
    try:
        with session_totals_lock(agent):
            current_session_id = vars(agent).get("session_id")
            same_session = _is_current_origin(
                agent, session_id, reset_epoch, current_session_id=current_session_id,
            )
            if same_session:
                if has_tokens or has_unknown:
                    add_session_usage(
                        agent, usage,
                        prompt_tokens=usage.prompt_tokens,
                        completion_tokens=usage.output_tokens,
                        total_tokens=usage.total_tokens,
                    )
                if cost_delta is not None:
                    agent.session_estimated_cost_usd += cost_delta
                    agent.session_cost_status = _loop_mod().merge_session_cost_status(
                        getattr(agent, "session_cost_status", None), cost_status,
                        prior_api_calls=getattr(agent, "session_api_calls", 0),
                    )
                    agent.session_cost_source = cost_source
                booked = True
    except Exception as exc:
        logger.debug("MoA pending session total update failed: %s", exc, exc_info=True)
    try:
        target_session_id = session_id if session_id is not None else current_session_id
        if agent._session_db and target_session_id:
            if same_session and not agent._session_db_created:
                agent._ensure_db_session()
            queue_usage(
                agent,
                session_id=target_session_id,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                estimated_cost_usd=cost_delta,
                cost_status=cost_status,
                cost_source=cost_source,
                billing_provider="moa",
                billing_base_url="moa://local",
                model=model or agent.model,
                api_call_count=0,
                **_unknown_flags(usage),
                task=_response_route_task(agent) if task is None else task,
            )
            booked = True
    except Exception as exc:  # silent loss here undercounts analytics
        logger.debug("MoA pending token persistence failed: %s", exc, exc_info=True)
    return booked


def flush_pending_moa_usage(
    agent: Any, *, moa_client: Any = None, model: Optional[str] = None,
    retire: bool = False, interrupt: bool = False, session_id: Any = None,
) -> bool:
    """Drain any unconsumed MoA advisor fan-out spend into the session ledger without touching
    context authority. When ``retire=True``, retires the facade; when ``interrupt=True``, bumps
    its interrupt generation so in-flight fan-outs settle directly. Idempotent."""
    client = _agent_client(agent) if moa_client is None else moa_client
    if not _has_moa_accounting(client):
        return False
    from agent.moa_loop import MoAClient

    if isinstance(client, MoAClient):
        entries = client.consume_reference_entries(retire=retire, interrupt=interrupt)
        if not entries:
            return False
        preset = client.preset_name or model
        booked_any = False
        for entry in entries:
            if book_moa_advisor_usage(
                agent, entry.usage, entry.cost_usd, model=preset,
                session_id=entry.session_id if entry.session_id is not None else session_id,
                task=entry.task, reset_epoch=entry.reset_epoch,
            ):
                booked_any = True
        return booked_any
    ref_usage, ref_cost = _pop_moa_reference_usage(client, retire=retire)
    if ref_usage is None and ref_cost is None:
        return False
    return book_moa_advisor_usage(agent, ref_usage, ref_cost, model=model, session_id=session_id)


def retire_moa_facade(agent: Any, old_client: Any, new_client: Any = None, *, model: Optional[str] = None) -> bool:
    """Flush and retire ``old_client`` when a route/client swap replaces or drops it."""
    if old_client is None or old_client is new_client:
        return False
    return flush_pending_moa_usage(agent, moa_client=old_client, model=model, retire=True)


def unlatch_compressor_on_usage_less_response(compressor: Any, *, accepted: bool = True) -> None:
    """A response without ``usage`` cannot adjudicate a pending compaction verdict; unlatch
    preflight deferral and notify the compressor (accepted output only)."""
    if not accepted or compressor is None:
        return
    if getattr(compressor, "awaiting_real_usage_after_compression", False):
        # No usage -> cannot adjudicate the prior compaction; consume the
        # pending verdict so later readings aren't charged to it and
        # preflight deferral isn't latched indefinitely.
        compressor.update_from_response({})
    _note_usage_less = getattr(compressor, "note_usage_less_response", None)
    if callable(_note_usage_less):
        _note_usage_less()


def usage_cost_or_unknown(model: str, usage: Any, **route: Any) -> CostResult:
    """Pricing is optional: a failed lookup books the call at unknown cost, never drops it."""
    try:
        return estimate_usage_cost(model, usage, **route)
    except Exception:
        logger.warning("Cost estimation failed for %s; recording unknown cost", model, exc_info=True)
        return CostResult(amount_usd=None, status="unknown", source="none", label="n/a")


def _response_usage_already_settled(response: Any, receipt_route: tuple[str, str, str, str] | None) -> bool:
    """True only for internally stamped partial-stream stubs already settled under their dispatch route."""
    if receipt_route is not None:
        return False
    try:
        return (
            response.id == PARTIAL_STREAM_STUB_ID
            and response._usage_already_settled is _USAGE_ALREADY_SETTLED_SENTINEL
        )
    except AttributeError:
        return False


def _record_cache_event_for_response(
    agent: Any, response: Any, aggregator_usage: Any,
    receipt_route: tuple[str, str, str, str] | None,
    model: str, provider: str, base_url: str, api_mode: str,
) -> Any:
    """Fold live responses into the agent's prompt-cache clock; held/discarded receipts never
    mutate live cache-clock state (which may belong to a newly switched route or MoA client)."""
    if receipt_route is not None:
        return None
    from agent.prompt_cache_clock import record_cache_response, response_upstream
    from agent.prompt_cache_lifecycle.warmer import fold_reply
    return fold_reply(agent, lambda: record_cache_response(
        agent, aggregator_usage, model=model, provider=provider, base_url=base_url,
        api_mode=api_mode, upstream=response_upstream(response)))


def _pricing_api_key(agent: Any, receipt_route: tuple[str, str, str, str] | None) -> str:
    """Held/discarded receipts carry an immutable dispatch route and never read live agent.api_key."""
    return "" if receipt_route is not None else getattr(agent, "api_key", "")


def _resolve_aggregator_pricing_route(
    moa_client: Any, model: str, provider: Optional[str], base_url: Optional[str],
) -> tuple[str, Optional[str], Optional[str], bool]:
    """MoA virtual preset/'moa' has no pricing entry; price at the real aggregator slot. The last item
    says whether a slot was found. Only the real MoA client carries a plain dict (a MagicMock
    synthesizes every attribute)."""
    agg_slot = getattr(moa_client, "last_aggregator_slot", None) if moa_client is not None else None
    if isinstance(agg_slot, dict) and agg_slot.get("model"):
        return agg_slot["model"], agg_slot.get("provider") or provider, agg_slot.get("base_url") or base_url, True
    return model, provider, base_url, False


def _adopt_context_usage(
    agent: Any, compressor: Any, usage: CanonicalUsage, usage_dict: dict[str, Any], *,
    has_usage: bool, messages: list[dict[str, Any]], context_prompt_tokens: Optional[int], api_call_count: int,
    compression_attempts: int, max_compression_attempts: int, dispatched_pressure: int, usage_gap: bool,
) -> tuple[int, bool]:
    """Context authority of one ACCEPTED response: compressor, image calibration, anchor, budget rearm and
    the last-usage snapshots. *usage* is the aggregator's own, never the MoA fold: advisor prompts are not
    in this window. Returns ``(compression_attempts, rearmed)``."""
    _loop = _loop_mod()
    rearmed = False
    # t_dd918516: a relay that sums several upstream requests' prompts into one usage payload
    # reports N x the context. Bills keep the figure; context consumers (compressor, anchor, meter,
    # hygiene, rearm) must not adopt it.
    implausible = None
    if has_usage:
        implausible = implausible_prompt_reading(
            context_prompt_tokens or usage.prompt_tokens, messages, getattr(agent, "_usage_anchor", None),
            context_length=getattr(compressor, "context_length", 0), after_usage_gap=usage_gap,
        )
        if implausible:
            # With no usage gap, an earlier anchor may also be a sum that was small
            # enough to pass the window bound. Discard it and its progress verdict.
            if (
                implausible.startswith("exceeds_window") and not usage_gap
                and getattr(agent, "_usage_anchor", None) is not None
            ):
                set_usage_anchor(agent, None)
                rearmed = True
            logger.warning(
                "Usage reading is not one request's context size; kept for billing, ignored for "
                "context accounting (%s provider=%s model=%s)", implausible, agent.provider, agent.model,
            )
    # Capture the boundary latch before update_from_response() consumes it: only the
    # first response after a completed compaction can rearm the budget.
    completed_compaction_pending = bool(getattr(compressor, "_verify_compaction_cleared_threshold", False))
    # UNKNOWN is not a context measurement: ``update_from_response`` assigns last_prompt_tokens
    # unconditionally, so a payload carrying ``prompt_tokens: null`` would stamp the previous
    # REAL occupancy reading to a measured-looking 0 (status-bar meter, Blackbox context_used,
    # persisted session entry). Gate on a MEASURED prompt count (r6 finding 7).
    if not has_usage or (implausible and not prompt_tokens_unknown(usage)):
        # No reading, or a summed multi-request figure (t_dd918516) that is a bill, not a context size.
        # Until a plausible one arrives the local estimate decides, else preflight defers to a figure
        # that is discarded every time (t_9bf08779).
        unlatch_compressor_on_usage_less_response(compressor)
    elif not prompt_tokens_unknown(usage):
        compressor.update_from_response(usage_dict)
        # Display-only, once per session: first large-window Codex prompt above the 272K
        # price tier (t_a56d83c1).
        from agent.codex_tier_notice import maybe_emit_codex_tier_notice
        maybe_emit_codex_tier_notice(agent, getattr(compressor, "last_prompt_tokens", 0))
    elif getattr(compressor, "awaiting_real_usage_after_compression", False):
        # Still consume the pending compaction verdict so preflight deferral cannot stay latched.
        compressor.update_from_response({})
    # Usage-anchored accounting: snapshot exact provider usage against the durable transcript
    # (main-loop ONLY). The display meter anchors on the turn's FIRST response: later same-turn
    # responses inflate prompt_tokens with replayed thinking. Display-only; compression math uses real usage.
    # The provider just priced this request exactly: if the delta since the previous anchor
    # introduced images, the residual is their real per-image cost (learned before re-anchoring).
    if has_usage and not implausible:
        calibrate_from_usage(agent, messages, context_prompt_tokens or usage.prompt_tokens)
    # An anchor is exact only when BOTH prompt and completion are measured: installing an UNKNOWN
    # placeholder as zero would make anchored_context_tokens skip the reply as "already counted".
    new_anchor = None if implausible else _loop._capture_measured_usage_anchor(
        usage, messages, context_prompt_tokens=context_prompt_tokens)
    if new_anchor is not None:
        set_usage_anchor(agent, new_anchor, turn_base=api_call_count == 1)
        agent._current_response_anchor = new_anchor
    threshold = int(getattr(compressor, "threshold_tokens", 0) or 0)
    # A rejected count can only rearm from the calibrated estimate of the dispatch
    # that produced this response. No estimate (e.g. cached reply) means no refund.
    rearm_tokens = dispatched_pressure if implausible else usage_dict["prompt_tokens"]
    if has_usage and _loop._should_rearm_compression_budget(
        compression_attempts, completed_compaction_pending=completed_compaction_pending,
        prompt_tokens=rearm_tokens, threshold_tokens=threshold,
    ):
        logger.info(
            "Compression budget rearmed after recovery: %s=%s < threshold=%s (attempts were %s/%s)",
            "local estimate" if implausible else "provider prompt",
            f"{rearm_tokens:,}", f"{threshold:,}", compression_attempts, max_compression_attempts,
        )
        compression_attempts = 0
        # Confirmed recovery also clears the loop's stale insufficient-progress verdict
        # (``_preflight_compression_blocked``), else a later pressure spike grows unchecked.
        rearmed = True

    # Stash canonical usage for on_turn_complete(); keep the latest call's.
    agent._last_turn_usage = dict(usage_dict)
    # The parent's CURRENT prompt size for headroom math (delegate summary budgets).
    if not implausible:
        agent._last_prompt_size_tokens = int(context_prompt_tokens or usage.prompt_tokens or 0)

    # Persist only provider-confirmed context lengths, not probe tiers.
    if has_usage and getattr(compressor, "_context_probed", False):
        ctx = compressor.context_length
        if getattr(compressor, "_context_probe_persistable", False):
            from agent.model_metadata import save_provider_context_length

            save_provider_context_length(agent.model, agent.base_url, ctx, agent.provider)
            agent._safe_print(f"{agent.log_prefix}💾 Cached context length: {ctx:,} tokens for {agent.model}")
        compressor._context_probed = False
        compressor._context_probe_persistable = False
    return compression_attempts, rearmed


def _billing_provider(agent: Any, route: dict[str, str]) -> Optional[str]:
    """The provider a live call is priced as: the named custom entry it was dispatched on, else as before."""
    return route.get("billing_provider") or billing_provider_with_requested(
        route["provider"], getattr(agent, "requested_provider", None))


def _append_turn_call(
    agent: Any, response: Any, turn_calls: list[dict[str, Any]], *, usage: CanonicalUsage,
    usage_dict: dict[str, Any], commit: _ResponseCommit, route: dict[str, str], tier: dict[str, Any],
    api_duration: float, call_composition: Any, accepted: bool,
) -> Optional[dict[str, Any]]:
    """Append this call's Blackbox row to the loop's per-turn list; None when it could not be built."""
    billed = commit.billed_usage
    try:
        turn_calls.append({
            **usage_dict,
            **_unknown_flags(billed),
            # Every token field of the row is the bill, so prompt/total agree with the buckets.
            "prompt_tokens": billed.prompt_tokens,
            "completion_tokens": billed.output_tokens,
            "total_tokens": billed.total_tokens,
            "reasoning_tokens": billed.reasoning_tokens,
            "input_tokens": billed.input_tokens,
            "output_tokens": billed.output_tokens,
            "cache_read_tokens": billed.cache_read_tokens,
            "cache_write_tokens": billed.cache_write_tokens,
            # The last request's own split: the finalizer's /context window decomposition
            # reads these, never the multi-request bill above. Pre-fold aggregator usage, like
            # context_used: MoA advisor prompts are not in this window (t_caa85ee7). A dropped
            # reply is spend, not the window: marked and without a split, as
            # ``_account_unaccepted_billed_call`` writes it.
            **({
                "context_input_tokens": usage.input_tokens,
                "context_cache_read_tokens": usage.cache_read_tokens,
                "context_cache_write_tokens": usage.cache_write_tokens,
                "route": dict(route),  # what the turn row is recorded under (``turn_route``)
            } if accepted else {
                "accepted": False,
                # ``turn_route``: the effort of a turn that ends on the one-shot continuing this reply.
                **{key: route[key] for key in ("reasoning_effort", "live_model") if key in route},
            }),
            **tier,
            "latency_s": api_duration,
            "composition": call_composition,
            "provider": route["provider"],
            # Pricing identity only; `provider` stays the dispatch provider. Set only when
            # it differs, so a row on any other route is byte-identical to before.
            **({"billing_provider": _bp} if (_bp := _billing_provider(agent, route)) != route["provider"] else {}),
            "model": route["model"],
            "base_url": route["base_url"],
            # provider claude-duet only, any model (t_2fd76742, t_6c5b3efc): the call's x-duet-spent-usd
            # receipt, which Blackbox prices instead of the estimated tokens. Absent on every other route.
            **({"duet_receipt": _receipt} if (_receipt := receipt_for_response(
                response, route["provider"], route["model"])) is not None else {}),
        })
        return turn_calls[-1]
    except Exception:
        logger.debug("Per-turn call row failed", exc_info=True)  # telemetry must never break the loop
        return None


def _attach_moa_pricing_calls(
    agent: Any, turn_call: dict[str, Any], moa_client: Any, commit: _ResponseCommit, billed_aggregator: Any,
    *, model: str, provider: Optional[str], base_url: Optional[str], tier: dict[str, Any], preset_fallback: str,
) -> None:
    """The physical aggregator row carries the relay bill: Blackbox prices these calls and sums them into
    the composite parent (t_9f190074); each one is also ledgered as a child of this composite call's
    virtual turn_api_calls row (card t_02323499)."""
    try:
        turn_call["pricing_calls"] = _loop_mod()._build_moa_pricing_calls(
            commit.pricing_calls, billed_aggregator, aggregator_model=model,
            aggregator_provider=provider, aggregator_base_url=base_url,
            **{f"aggregator_{key}": value for key, value in tier.items()},
        )
        from agent.chat_completion_helpers import _emit_composite_api_call_records

        preset = getattr(getattr(getattr(moa_client, "chat", None), "completions", None), "preset_name", None)
        _emit_composite_api_call_records(
            agent, turn_call["pricing_calls"],
            sub_harness=f"moa:{preset if isinstance(preset, str) and preset else preset_fallback}",
        )
    except Exception:
        logger.debug("MoA pricing-call rows failed", exc_info=True)  # telemetry must never break the loop


def _relay_tier_basis(response: Any, billed: CanonicalUsage, usage: CanonicalUsage) -> dict[str, Any]:
    """A multi-request bill sums several prompts; a context-tiered price is chosen per request, so the
    tier basis is the last request's own prompt (t_caa85ee7). All None = the bill is one request.
    The last request's buckets and N let pricing split a bill whose requests straddle the tier,
    or refuse it as unknown when the payload cannot say which request was above (t_044f701c)."""
    if billed is usage:
        return {"tier_prompt_tokens": None, "tier_last_usage": None, "tier_requests": None}
    return {
        "tier_prompt_tokens": int(usage.prompt_tokens or 0),
        "tier_last_usage": {
            "input_tokens": usage.input_tokens,
            "cache_read_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            # An unmeasured last prompt is zeros + flags; pricing must see the flags, not the zeros.
            **_unknown_flags(usage),
        },
        "tier_requests": _relay_count(_relay_field(getattr(response, "usage", None), "upstream_requests")),
    }


def _drop_settled_billed_entry(agent: Any, response: Any) -> None:
    """A stub its stream owner already booked is parked as billed too: drop exactly that entry, or turn
    end settles the same spend again."""
    pending = getattr(agent, "_billed_unaccounted", None)
    if isinstance(pending, list) and pending and pending[-1].get("response") is response:
        pending.pop()


def record_response_usage(
    agent: Any, response: Any, *, messages: list[dict[str, Any]], api_call_count: int,
    api_duration: float, compression_attempts: int, max_compression_attempts: int,
    turn_calls: Optional[list[dict[str, Any]]] = None, call_route: Optional[dict[str, str]] = None,
    call_composition: Any = None, turn_id: Any = None, dispatched_pressure: int = 0,
    accepted: bool = True, receipt_route: tuple[str, str, str, str] | None = None,
    receipt_task: str | None = None, receipt_write_tier: str | None = None,
    receipt_billing_provider: str | None = None,
) -> ResponseUsageOutcome:
    """Fold ``response.usage`` into compressor, anchors, session counters, state.db
    and the API-call log line (see module docstring). Responses without usage still count as calls,
    recorded as UNKNOWN, never as measured zeros. Returns the loop-visible outcome.

    ``accepted=False`` (a refused or length-stopped response, whose output is dropped or
    reworked) books only the ledger (counters, cost, cache clock, state.db, log line): its
    output never joins the transcript as priced, so it must not become the context anchor
    or touch the compressor. ``receipt_route`` books a held stream receipt under the route it was
    dispatched on: it reads no live route state and folds no MoA spend.

    Fork (Blackbox): ``turn_calls`` is the loop's per-turn accumulator (``_LoopState._turn_calls``);
    every usage commit appends one dict priced at ``call_route`` — the route captured at
    DISPATCH (turn_api_call), so a mid-turn switch cannot misprice the call (t_0c5c3822).
    ``call_composition`` is the per-call request breakdown from turn_request_assembly. UNKNOWN != 0:
    the ``*_unknown`` flags ride beside the canonical ints so no persistence/display site presents an
    unmeasured 0 as a measurement (token-stats honesty)."""
    rearmed = False
    if _response_usage_already_settled(response, receipt_route):
        _drop_settled_billed_entry(agent, response)
        return ResponseUsageOutcome(compression_attempts=compression_attempts, rearmed=rearmed)
    live = receipt_route is None
    compressor = agent.context_compressor
    _loop = _loop_mod()
    # Preserve the dispatch identity across a concurrent /model, including during pricing.
    if receipt_route is not None:
        _route = dict(zip(("model", "provider", "base_url"), (str(part or "") for part in receipt_route)))
        usage_provider, api_mode = receipt_route[1], receipt_route[3]
    else:
        _route = dict(call_route) if isinstance(call_route, dict) else {}
        _route.setdefault("provider", str(agent.provider or ""))
        _route.setdefault("model", str(agent.model or ""))
        _route.setdefault("base_url", str(agent.base_url or ""))
        usage_provider, api_mode = agent.provider, agent.api_mode
    # Taken BEFORE the increment: ``merge_session_cost_status`` must tell an UNSTARTED session (fresh
    # agent, zero calls) from an INCOMPLETE one, else the first priced call pins it to ``partial``.
    _prior_api_calls = agent.session_api_calls
    # Count every completed provider attempt, including providers that omit usage.
    agent.session_api_calls += 1
    agent._current_response_anchor = None
    if live:
        # Consume this response's billed-response entry (accounted right below) and settle any OLDER
        # entry from this attempt the loop did not accept (a refused/malformed 200 is still spend).
        _loop._settle_unaccepted_billed_responses(agent, turn_calls, turn_id, committing=True)
    has_usage = bool(getattr(response, "usage", None))

    # Commit per-call accounting for EVERY response, including one without a usage payload:
    # ``_canonical_usage_from_response`` yields an aggregate UNKNOWN (zeros + every flag), so
    # counters / ledger / persistence record that the call happened without presenting the zeros
    # as measurements. Compressor + anchor math stays gated on REAL usage.
    # Aggregator-only usage kept for context authority and pricing; defer destructive MoA
    # consumption until right before ``_commit_response_totals`` so an exception in context
    # engine, calibration, cache accounting or pricing cannot lose unconsumed advisor spend.
    aggregator_usage = _loop._canonical_usage_from_response(response, provider=usage_provider, api_mode=api_mode)
    if has_usage:
        aggregator_usage = with_served_service_tier(aggregator_usage, response)
    # A held stream receipt is booked off the dispatch route: MoA advisor spend is not its to fold.
    _moa_client = _agent_client(agent) if live else None
    # Gemini long decode sums every hop's re-sent prefix into prompt_tokens (billing, session totals);
    # the context actually in the window is the first hop's prompt: compaction and the meter read that.
    _raw_usage = getattr(response, "usage", None)
    _initial_prompt = getattr(_raw_usage, "initial_prompt_tokens", None)
    context_prompt_tokens = _initial_prompt if isinstance(_initial_prompt, int) and _initial_prompt > 0 else None
    # The canonical buckets follow the same split, so engines reading them never see cache_read > prompt.
    _initial_cached = getattr(_raw_usage, "initial_cached_tokens", 0) if context_prompt_tokens else None
    context_cache_read = _initial_cached if isinstance(_initial_cached, int) else None
    # Context authority (compressor, budget rearm, _last_turn_usage) tracks only what is in this
    # conversation's context window (the aggregator's own usage for MoA, never advisor fan-out prompts).
    # Canonical token + cache buckets for context engines; legacy keys stay for back-compat.
    usage_dict = {
        **_unknown_flags(aggregator_usage),
        "prompt_tokens": context_prompt_tokens or aggregator_usage.prompt_tokens,
        "completion_tokens": aggregator_usage.output_tokens,
        "total_tokens": (context_prompt_tokens + aggregator_usage.output_tokens) if context_prompt_tokens else aggregator_usage.total_tokens,
        "input_tokens": (context_prompt_tokens - context_cache_read) if context_cache_read is not None and context_prompt_tokens is not None else aggregator_usage.input_tokens,
        "output_tokens": aggregator_usage.output_tokens,
        "cache_read_tokens": aggregator_usage.cache_read_tokens if context_cache_read is None else context_cache_read,
        "cache_write_tokens": aggregator_usage.cache_write_tokens,
        "reasoning_tokens": aggregator_usage.reasoning_tokens,
    }
    if live:
        # t_dd918516: a summing relay folds an unmeasured request's prompt into the NEXT measured reading.
        # A measured reading (summed or not) closes the gap; no payload or an UNKNOWN prompt opens one.
        usage_gap = bool(getattr(agent, "_usage_gap_pending", False))
        agent._usage_gap_pending = not has_usage or prompt_tokens_unknown(aggregator_usage)
        if accepted:
            compression_attempts, rearmed = _adopt_context_usage(
                agent, compressor, aggregator_usage, usage_dict, has_usage=has_usage, messages=messages,
                context_prompt_tokens=context_prompt_tokens, api_call_count=api_call_count,
                compression_attempts=compression_attempts, max_compression_attempts=max_compression_attempts,
                dispatched_pressure=dispatched_pressure, usage_gap=usage_gap,
            )
            # Last accepted provider-call snapshot for /context, /usage (cumulative counters below).
            agent.last_turn_usage = {**usage_dict, "last_composition": call_composition}
        _loop._record_served_service_tier(agent, response)

    # t_9f190074: a multi-request relay payload bills every request's prompt; a deferred one bills
    # zero (its tokens ride the next response). The relay adjustment applies to the aggregator, then
    # the advisors' usage folds on top.
    billed_aggregator = relay_billed_usage(_raw_usage, aggregator_usage)
    _tier = _relay_tier_basis(response, billed_aggregator, aggregator_usage)
    _cost_provider = (receipt_billing_provider or _route["provider"]) if receipt_route is not None else _billing_provider(agent, _route)
    _agg_cost_model, _agg_cost_provider, _agg_cost_base_url, _is_moa = _resolve_aggregator_pricing_route(
        _moa_client, _route["model"], _cost_provider or None, _route["base_url"] or None,
    )
    _cache_event = _record_cache_event_for_response(
        agent, response, aggregator_usage, receipt_route,
        _route["model"], _route["provider"], _route["base_url"], api_mode,
    ) if has_usage else None
    cost_result = usage_cost_or_unknown(
        _agg_cost_model, _with_declared_write_tier(billed_aggregator, _cache_event, receipt_write_tier),
        provider=_agg_cost_provider,
        base_url=_agg_cost_base_url, api_key=_pricing_api_key(agent, receipt_route),
        **{**_tier, "tier_last_usage": None if _tier["tier_last_usage"] is None else aggregator_usage},
    )
    # A reply without usage never absorbs advisor spend: it is flushed as its own row below.
    _moa_entries, _duck_usage, _duck_cost = _pop_moa_for_response(agent, _moa_client) if has_usage else ([], None, None)
    commit = _commit_response_totals(
        agent, billed_aggregator, cost_result, _moa_client, _moa_entries, _duck_usage, _duck_cost, receipt_task,
        pricing_calls=_pop_moa_pricing_calls(_moa_client), prior_api_calls=_prior_api_calls,
    )
    billed_usage = commit.billed_usage
    # What the call reported, advisors included: the log line, the console and the last-turn snapshot.
    canonical_usage = aggregator_usage if commit.ref_usage is None else aggregator_usage + commit.ref_usage
    prompt_tokens = canonical_usage.prompt_tokens
    completion_tokens = canonical_usage.output_tokens
    total_tokens = canonical_usage.total_tokens
    output_unknown = bool(canonical_usage.output_tokens_unknown)

    # Blackbox per-TURN accumulator. INVARIANT: one row per usage commit (the call that mutates
    # session_*_tokens), never from a retry/exception branch, or a retried 5xx double-counts.
    # ``turn_calls`` is the loop's LOCAL list, never an agent attribute, so concurrent subagent
    # frames cannot stomp each other.
    if turn_calls is not None:
        _turn_call = _append_turn_call(
            agent, response, turn_calls, usage=aggregator_usage, usage_dict=usage_dict, commit=commit,
            route=_route, tier=_tier, api_duration=api_duration, call_composition=call_composition, accepted=accepted,
        )
        if _turn_call is not None and _is_moa:
            _attach_moa_pricing_calls(
                agent, _turn_call, _moa_client, commit, billed_aggregator, model=_agg_cost_model,
                provider=_agg_cost_provider, base_url=_agg_cost_base_url, tier=_tier, preset_fallback=_route["model"],
            )
    # Rolling history for status-bar averages (last 10). An unmeasured output is not 0 tok/s: the two
    # deques are divided sum/sum with no UNKNOWN discriminator, so skip the pair for an unmeasured call.
    with suppress(Exception):
        if not (output_unknown or canonical_usage.usage_unknown):
            hist = getattr(agent, "_api_latency_history", None)
            if hist is not None:
                hist.append(float(api_duration))
            ohist = getattr(agent, "_api_output_history", None)
            if ohist is not None:
                ohist.append(int(canonical_usage.output_tokens or 0))

    _prompt_unknown = prompt_tokens_unknown(canonical_usage)
    _cache_pct = ""
    if canonical_usage.cache_read_tokens and prompt_tokens and not _prompt_unknown:
        _cache_pct = f" cache={canonical_usage.cache_read_tokens}/{prompt_tokens} ({100*canonical_usage.cache_read_tokens/prompt_tokens:.0f}%)"
    # write= is the money (cache writes cost 50x a read); id= is what a provider needs to look the
    # request up; upstream= is who actually served it when the route reports that (OpenRouter's
    # `provider`). Diagnosing the 1,393-agent run's cache misses took a DB join and a live probe
    # because none of the three were on this line.
    if canonical_usage.cache_write_tokens:
        _cache_pct += f" write={canonical_usage.cache_write_tokens}"
    _rid = getattr(response, "id", None)
    _ident = f" id={_rid}" if isinstance(_rid, str) and _rid else ""
    _upstream = getattr(response, "provider", None)
    if isinstance(_upstream, str) and _upstream:
        _ident += f" upstream={_upstream}"
    # UNKNOWN != 0: ``out=0`` reads as a dead round-trip; say ``out=unknown``.
    logger.info(
        "API call #%d: model=%s provider=%s in=%s out=%s total=%s latency=%.1fs%s%s%s",
        agent.session_api_calls, _route["model"], _route["provider"] or "unknown",
        "unknown" if _prompt_unknown else prompt_tokens,
        "unknown" if output_unknown else completion_tokens,
        "unknown" if canonical_usage.total_tokens_unknown else total_tokens,
        api_duration, _cache_pct, _ident, api_timing_field(agent),
    )
    # nous.anthropic_wire=auto: the session's wire is decided once, from a live first response (never historical receipts).
    if live and agent.session_api_calls == 1 and (agent.provider or "") == "nous":
        with suppress(Exception):
            from agent.nous_wire import maybe_switch_wire_after_first_response
            maybe_switch_wire_after_first_response(agent, response, agent.session_api_calls)

    # Persist per-call token deltas for any session_id so non-CLI runs can't lose
    # accounting; gateway/session-store writes use absolute totals and safely overwrite
    # these deltas. Enqueued, not written (a cold state.db UPDATE here stalled the tool
    # loop); drained at finalize via _persist_session.
    if agent._session_db and commit.session_id:
        try:
            # Ensure the row exists: under concurrent SQLite load the initial
            # _ensure_db_session() may fail, and UPDATE on a missing row affects 0 rows.
            if not agent._session_db_created:
                agent._ensure_db_session()
            queue_usage(
                agent,
                session_id=commit.session_id,
                input_tokens=billed_usage.input_tokens,
                output_tokens=billed_usage.output_tokens,
                cache_read_tokens=billed_usage.cache_read_tokens,
                cache_write_tokens=billed_usage.cache_write_tokens,
                reasoning_tokens=billed_usage.reasoning_tokens,
                estimated_cost_usd=commit.cost_delta,
                cost_status=commit.cost_status,
                cost_source=cost_result.source,
                **billing_columns(_cost_provider, _route["provider"]),
                billing_base_url=_route["base_url"] or None,
                billing_mode="subscription_included"
                if cost_result.status == "included" else None,
                model=_route["model"],
                api_call_count=1,
                # UNKNOWN != 0: the cumulative flags are ABSORBING in the store; the last_turn_* ones
                # move WITH the snapshot they qualify (withheld -> None -> COALESCE keeps the prior split).
                **_unknown_flags(billed_usage),
                # The snapshot is the conversation's latest call: a dropped reply or a held receipt is not it.
                **({
                    **_loop._last_turn_snapshot_kwargs(canonical_usage),
                    **{
                        f"last_turn_{key}": (None if bool(canonical_usage.total_tokens_unknown) else value)
                        for key, value in _unknown_flags(canonical_usage).items()
                    },
                } if accepted else {}),
                task=commit.task,
                **cache_clock_column(_cache_event),
            )
        except Exception as e:  # silent loss here undercounts analytics
            logger.debug(
                "Token persistence failed (session=%s, tokens=%d): %s",
                commit.session_id, total_tokens, e, exc_info=True,
            )
    if not has_usage and live:
        # MoA: advisor fan-out spend must not leak into a later call when the aggregator omitted usage.
        flush_pending_moa_usage(agent)

    if agent.verbose_logging:
        logging.debug(
            "Token usage: prompt=%s, completion=%s, total=%s",
            *verbose_token_usage_log_args(canonical_usage, prompt_tokens, completion_tokens, total_tokens),
        )

    # Report cache stats for any provider that returns ``prompt_tokens_details.cached_tokens``,
    # not only when we inject cache_control markers (UNKNOWN-aware rendering). Both halves are the
    # aggregator's own window: a MoA fold over one prompt reads as an 810% hit.
    cache_line = cache_stats_line(
        replace(aggregator_usage, cache_read_tokens=usage_dict["cache_read_tokens"]), usage_dict["prompt_tokens"])
    if cache_line and not agent.quiet_mode:
        agent._vprint(f"{agent.log_prefix}   {cache_line}")
    return ResponseUsageOutcome(compression_attempts=compression_attempts, rearmed=rearmed)
