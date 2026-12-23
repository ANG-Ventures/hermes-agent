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
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from agent.duet_receipt import receipt_for_response
from agent.image_token_cost import calibrate_from_usage
from agent.usage_anchor import implausible_prompt_reading, set_usage_anchor
from agent.usage_pricing import (
    USAGE_UNKNOWN_FIELDS, billing_provider_with_requested, cache_stats_line, estimate_usage_cost, prompt_tokens_unknown,
    verbose_token_usage_log_args, with_served_service_tier,
)
from agent.usage_pricing_relay import _count as _relay_count
from agent.usage_pricing_relay import _relay_field, relay_billed_usage

logger = logging.getLogger("agent.conversation_loop")


def _agent_session_source(agent: Any) -> str:
    """The surface the agent's own row create would stamp (``_ensure_db_session``), so an
    accounting guard that wins the row-creation race never mints an anonymous session."""
    from agent.session_source import session_source_for
    return session_source_for(getattr(agent, "platform", None))


@dataclass
class ResponseUsageOutcome:
    """The updated budget and whether the loop must clear its preflight-block latch."""

    compression_attempts: int
    rearmed: bool = False


def _loop_mod():
    """Lazy ``agent.conversation_loop`` import (avoids an import cycle)."""
    import agent.conversation_loop as _cl

    return _cl


def _fold_moa_usage(agent, canonical_usage):
    """MoA: fold advisor fan-out usage into REPORTED token counts (only aggregator usage is
    returned, so advisor spend would be invisible) and flush the full-turn trace when
    ``moa.save_traces`` is on. Returns ``(client, canonical_usage, advisor_cost, advisor_pricing_calls)``;
    the pricing calls ledger each physical advisor call under the composite row (card t_02323499).
    The advisors' own usage (or None) is returned last so billing can fold it onto a relay-adjusted
    aggregator bill (t_9f190074)."""
    _moa_ref_cost = None
    _ref_usage = None
    _moa_ref_pricing_calls: list[dict[str, Any]] = []
    _moa_client = getattr(agent, "client", None)
    if _moa_client is not None and hasattr(_moa_client, "consume_reference_usage"):
        try:
            _ref_usage, _moa_ref_cost = _moa_client.consume_reference_usage()
            if _ref_usage is not None:
                canonical_usage = canonical_usage + _ref_usage
        except Exception as _moa_acct_exc:  # pragma: no cover - defensive
            logger.debug("MoA reference usage accounting failed: %s", _moa_acct_exc)
    if _moa_client is not None and hasattr(_moa_client, "consume_reference_pricing_calls"):
        try:
            _moa_ref_pricing_calls = _moa_client.consume_reference_pricing_calls() or []
        except Exception as _moa_pricing_exc:  # pragma: no cover - defensive
            logger.debug("MoA reference pricing-call accounting failed: %s", _moa_pricing_exc)
    if _moa_client is not None and hasattr(_moa_client, "consume_and_save_trace"):
        try:
            # Streaming path: pass the streamed acting text so the trace is self-contained.
            _agg_streamed_text = getattr(agent, "_current_streamed_assistant_text", "") or ""
            _moa_client.consume_and_save_trace(
                agent.session_id, aggregator_output_fallback=_agg_streamed_text or None
            )
        except Exception as _moa_trace_exc:  # pragma: no cover - defensive
            logger.debug("MoA trace flush failed: %s", _moa_trace_exc)
    return _moa_client, canonical_usage, _moa_ref_cost, _moa_ref_pricing_calls, _ref_usage


def record_response_usage(
    agent: Any, response: Any, *, messages: list[dict[str, Any]], api_call_count: int,
    api_duration: float, compression_attempts: int, max_compression_attempts: int,
    turn_calls: Optional[list[dict[str, Any]]] = None, call_route: Optional[dict[str, str]] = None,
    call_composition: Any = None, turn_id: Any = None, dispatched_pressure: int = 0,
) -> ResponseUsageOutcome:
    """Fold ``response.usage`` into compressor, anchors, session counters, state.db
    and the API-call log line (see module docstring). No-usage responses only
    consume a pending compaction verdict. Returns the loop-visible outcome.

    Fork (Blackbox): ``turn_calls`` is the loop's per-turn accumulator (``_LoopState._turn_calls``);
    every successful usage commit appends one dict priced at ``call_route`` — the route captured at
    DISPATCH (turn_api_call), so a mid-turn switch cannot misprice the call (t_0c5c3822).
    ``call_composition`` is the per-call request breakdown from turn_request_assembly. UNKNOWN != 0:
    the ``*_unknown`` flags ride beside the canonical ints so no persistence/display site presents an
    unmeasured 0 as a measurement (token-stats honesty)."""
    rearmed = False
    compressor = agent.context_compressor
    _loop = _loop_mod()
    _route = dict(call_route) if isinstance(call_route, dict) else {}
    _route.setdefault("provider", str(agent.provider or ""))
    _route.setdefault("model", str(agent.model or ""))
    _route.setdefault("base_url", str(agent.base_url or ""))
    # Taken BEFORE the increment: ``merge_session_cost_status`` must tell an UNSTARTED session (fresh
    # agent, zero calls) from an INCOMPLETE one, else the first priced call pins it to ``partial``.
    _prior_api_calls = agent.session_api_calls
    # Count every completed provider attempt, including providers that omit usage.
    agent.session_api_calls += 1
    # Consume this response's billed-response entry (accounted right below) and settle any OLDER
    # entry from this attempt the loop did not accept (a refused/malformed 200 is still spend).
    _loop._settle_unaccepted_billed_responses(agent, turn_calls, turn_id, committing=True)
    has_usage = bool(getattr(response, "usage", None))
    if not has_usage:
        if getattr(compressor, "awaiting_real_usage_after_compression", False):
            # No usage -> cannot adjudicate the prior compaction; consume the
            # pending verdict so later readings aren't charged to it and
            # preflight deferral isn't latched indefinitely.
            compressor.update_from_response({})
        _note_usage_less = getattr(compressor, "note_usage_less_response", None)
        if callable(_note_usage_less):
            _note_usage_less()
        # t_dd918516: a summing relay folds this request's prompt into the NEXT measured reading.
        agent._usage_gap_pending = True

    # Commit per-call accounting for EVERY successful response, including one without a usage
    # payload: ``_canonical_usage_from_response`` yields an aggregate UNKNOWN (zeros + every flag),
    # so counters / ledger / persistence record that the call happened without presenting the zeros
    # as measurements. Compressor + anchor math below stays gated on REAL usage.
    canonical_usage = _loop._canonical_usage_from_response(
        response, provider=agent.provider, api_mode=agent.api_mode)
    if has_usage:
        canonical_usage = with_served_service_tier(canonical_usage, response)
    # Aggregator-only usage kept for pricing: advisor tokens are priced at each advisor's
    # OWN model rate and added as dollars below.
    aggregator_usage = canonical_usage
    _moa_client, canonical_usage, _moa_ref_cost, _moa_ref_pricing_calls, _moa_ref_usage = (
        _fold_moa_usage(agent, canonical_usage))
    # t_9f190074: a multi-request relay payload bills every request's prompt; a deferred one bills
    # zero (its tokens ride the next response). Context consumers below keep ``canonical_usage``.
    # The relay adjustment applies to the aggregator, then the advisors' usage folds on top.
    billed_aggregator = relay_billed_usage(getattr(response, "usage", None), aggregator_usage)
    billed_usage = billed_aggregator if _moa_ref_usage is None else billed_aggregator + _moa_ref_usage
    billed_flags = {key: bool(getattr(billed_usage, key)) for key in USAGE_UNKNOWN_FIELDS}
    # A multi-request bill sums several prompts; a context-tiered price is chosen per request, so the
    # tier basis is the last request's own prompt (t_caa85ee7). None = the bill is one request.
    # The last request's buckets and N let pricing split a bill whose requests straddle the tier,
    # or refuse it as unknown when the payload cannot say which request was above (t_044f701c).
    _tier_prompt_tokens = (
        None if billed_aggregator is aggregator_usage else int(aggregator_usage.prompt_tokens or 0)
    )
    _tier_last_usage = None if _tier_prompt_tokens is None else {
        "input_tokens": aggregator_usage.input_tokens,
        "cache_read_tokens": aggregator_usage.cache_read_tokens,
        "cache_write_tokens": aggregator_usage.cache_write_tokens,
        # An unmeasured last prompt is zeros + flags; pricing must see the flags, not the zeros.
        **{key: bool(getattr(aggregator_usage, key)) for key in USAGE_UNKNOWN_FIELDS},
    }
    _tier_requests = (
        None if _tier_prompt_tokens is None
        else _relay_count(_relay_field(getattr(response, "usage", None), "upstream_requests"))
    )
    prompt_tokens = canonical_usage.prompt_tokens
    completion_tokens = canonical_usage.output_tokens
    total_tokens = canonical_usage.total_tokens
    # UNKNOWN != 0: the provider explicitly declined to measure (CanonicalUsage.*_unknown). The ints
    # stay 0 so arithmetic consumers keep working; the flags ride alongside.
    output_unknown = bool(canonical_usage.output_tokens_unknown)
    usage_flags = {key: bool(getattr(canonical_usage, key)) for key in USAGE_UNKNOWN_FIELDS}
    # Gemini long decode sums every hop's re-sent prefix into prompt_tokens (billing, session totals);
    # the context actually in the window is the first hop's prompt: compaction and the meter read that.
    _raw_usage = getattr(response, "usage", None)
    _initial_prompt = getattr(_raw_usage, "initial_prompt_tokens", None)
    context_prompt_tokens = _initial_prompt if isinstance(_initial_prompt, int) and _initial_prompt > 0 else None
    # The canonical buckets follow the same split, so engines reading them never see cache_read > prompt.
    _initial_cached = getattr(_raw_usage, "initial_cached_tokens", 0) if context_prompt_tokens else None
    context_cache_read = _initial_cached if isinstance(_initial_cached, int) else None
    # Canonical token + cache buckets for context engines; legacy keys stay for back-compat.
    usage_dict = {
        **usage_flags,
        "prompt_tokens": context_prompt_tokens or prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": (context_prompt_tokens + completion_tokens) if context_prompt_tokens else total_tokens,
        "input_tokens": (context_prompt_tokens - context_cache_read) if context_cache_read is not None else canonical_usage.input_tokens,
        "output_tokens": canonical_usage.output_tokens,
        "cache_read_tokens": canonical_usage.cache_read_tokens if context_cache_read is None else context_cache_read,
        "cache_write_tokens": canonical_usage.cache_write_tokens,
        "reasoning_tokens": canonical_usage.reasoning_tokens,
    }
    # t_dd918516: a relay that sums several upstream requests' prompts into one usage payload
    # reports N x the context. Bills keep the figure; context consumers (compressor, anchor, meter,
    # hygiene, rearm) must not adopt it.
    _implausible_context_reading = None
    if has_usage:
        _implausible_context_reading = implausible_prompt_reading(
            context_prompt_tokens or aggregator_usage.prompt_tokens, messages, getattr(agent, "_usage_anchor", None),
            context_length=getattr(compressor, "context_length", 0),
            after_usage_gap=bool(getattr(agent, "_usage_gap_pending", False)),
        )
        if _implausible_context_reading:
            # With no usage gap, an earlier anchor may also be a sum that was small
            # enough to pass the window bound. Discard it and its progress verdict.
            if (
                _implausible_context_reading.startswith("exceeds_window")
                and not getattr(agent, "_usage_gap_pending", False)
                and getattr(agent, "_usage_anchor", None) is not None
            ):
                set_usage_anchor(agent, None)
                rearmed = True
            logger.warning(
                "Usage reading is not one request's context size; kept for billing, ignored for "
                "context accounting (%s provider=%s model=%s)",
                _implausible_context_reading, agent.provider, agent.model,
            )
    # Capture the boundary latch before update_from_response() consumes it: only the
    # first response after a completed compaction can rearm the budget.
    _completed_compaction_pending = bool(
        getattr(compressor, "_verify_compaction_cleared_threshold", False)
    )
    if has_usage:
        # UNKNOWN is not a context measurement: ``update_from_response`` assigns last_prompt_tokens
        # unconditionally, so a payload carrying ``prompt_tokens: null`` would stamp the previous
        # REAL occupancy reading to a measured-looking 0 (status-bar meter, Blackbox context_used,
        # persisted session entry). Gate on a MEASURED prompt count (r6 finding 7), read from the
        # PRE-FOLD aggregator usage: advisor fan-out tokens were never part of this prompt and an
        # advisor with no payload makes every fold flag absorbing (r6 round-4 finding 2).
        _prompt_measured = not prompt_tokens_unknown(aggregator_usage)
        # A measured reading (summed or not) closes the gap; an UNKNOWN prompt opens one, exactly
        # like a reply with no usage payload at all.
        agent._usage_gap_pending = not _prompt_measured
        if _prompt_measured and _implausible_context_reading:
            # A summed multi-request figure (t_dd918516) is a bill, not a context size: never
            # stamp it as occupancy. Consume a pending compaction verdict like a usage-less reply.
            if getattr(compressor, "awaiting_real_usage_after_compression", False):
                compressor.update_from_response({})
            # A discarded reading is no reading: until a plausible one arrives the local estimate
            # decides, else preflight defers to a figure that is discarded every time (t_9bf08779).
            _note_usage_less = getattr(compressor, "note_usage_less_response", None)
            if callable(_note_usage_less):
                _note_usage_less()
        elif _prompt_measured:
            _occupancy = usage_dict
            if aggregator_usage is not canonical_usage:
                _occupancy = _loop._compressor_usage_dict(aggregator_usage)
                if context_prompt_tokens:  # the first hop's prompt, as in ``usage_dict``
                    _occupancy.update(prompt_tokens=context_prompt_tokens,
                                      total_tokens=context_prompt_tokens + aggregator_usage.output_tokens)
            compressor.update_from_response(_occupancy)
            # Display-only, once per session: first large-window Codex prompt above the 272K
            # price tier (t_a56d83c1).
            from agent.codex_tier_notice import maybe_emit_codex_tier_notice
            maybe_emit_codex_tier_notice(agent, getattr(compressor, "last_prompt_tokens", 0))
        elif getattr(compressor, "awaiting_real_usage_after_compression", False):
            # Still consume the pending compaction verdict so preflight deferral cannot stay latched.
            compressor.update_from_response({})
    # Usage-anchored accounting: snapshot exact provider usage against the durable
    # transcript (main-loop ONLY; MoA uses pre-fold aggregator usage). The display meter
    # anchors on the turn's FIRST response: later same-turn responses inflate
    # prompt_tokens with replayed thinking. Display-only; compression math uses real usage.
    # The provider just priced this request exactly: if the delta since the previous anchor
    # introduced images, the residual is their real per-image cost (learned before re-anchoring).
    if has_usage and not _implausible_context_reading:
        calibrate_from_usage(agent, messages, context_prompt_tokens or aggregator_usage.prompt_tokens)
    # An anchor is exact only when BOTH prompt and completion are measured: installing an UNKNOWN
    # placeholder as zero would make anchored_context_tokens skip the reply as "already counted".
    _new_anchor = (
        None if _implausible_context_reading
        else _loop._capture_measured_usage_anchor(
            aggregator_usage, messages, context_prompt_tokens=context_prompt_tokens)
    )
    if _new_anchor is not None:
        set_usage_anchor(agent, _new_anchor, turn_base=api_call_count == 1)
    _compression_threshold = int(getattr(compressor, "threshold_tokens", 0) or 0)
    # A rejected count can only rearm from the calibrated estimate of the dispatch
    # that produced this response. No estimate (e.g. cached reply) means no refund.
    _rearm_tokens = dispatched_pressure if _implausible_context_reading else usage_dict["prompt_tokens"]
    if has_usage and _loop._should_rearm_compression_budget(
        compression_attempts, completed_compaction_pending=_completed_compaction_pending,
        prompt_tokens=_rearm_tokens, threshold_tokens=_compression_threshold,
    ):
        logger.info(
            "Compression budget rearmed after recovery: %s=%s < threshold=%s (attempts were %s/%s)",
            "local estimate" if _implausible_context_reading else "provider prompt",
            f"{_rearm_tokens:,}",
            f"{_compression_threshold:,}",
            compression_attempts,
            max_compression_attempts,
        )
        compression_attempts = 0
        # Confirmed recovery also clears the loop's stale insufficient-progress verdict
        # (``_preflight_compression_blocked``), else a later pressure spike grows unchecked.
        rearmed = True

    # Stash canonical usage for on_turn_complete(); keep the latest call's.
    agent._last_turn_usage = dict(usage_dict)
    # The parent's CURRENT prompt size for headroom math (delegate summary budgets): the
    # aggregator's own prompt, never the MoA-folded total (advisor prompts are not in this context).
    if not _implausible_context_reading:
        agent._last_prompt_size_tokens = int(context_prompt_tokens or aggregator_usage.prompt_tokens or 0)

    # Persist only provider-confirmed context lengths, not probe tiers.
    if has_usage and getattr(compressor, "_context_probed", False):
        ctx = compressor.context_length
        if getattr(compressor, "_context_probe_persistable", False):
            from agent.model_metadata import save_provider_context_length

            save_provider_context_length(agent.model, agent.base_url, ctx, agent.provider)
            agent._safe_print(f"{agent.log_prefix}💾 Cached context length: {ctx:,} tokens for {agent.model}")
        compressor._context_probed = False
        compressor._context_probe_persistable = False

    _loop._record_served_service_tier(agent, response)
    agent.session_prompt_tokens += billed_usage.prompt_tokens
    agent.session_completion_tokens += billed_usage.output_tokens
    agent.session_total_tokens += billed_usage.total_tokens
    agent.session_input_tokens += billed_usage.input_tokens
    agent.session_output_tokens += billed_usage.output_tokens
    agent.session_cache_read_tokens += billed_usage.cache_read_tokens
    agent.session_cache_write_tokens += billed_usage.cache_write_tokens
    agent.session_reasoning_tokens += billed_usage.reasoning_tokens
    # ABSORBING per-bucket session unknown latches, in lockstep with the counters above: a plain int
    # total leaves no trace of an unmeasured call; once a session has missed a measurement no later
    # call restores it (cleared with the counters in reset_session_state).
    for _flag, _set in billed_flags.items():
        if _set:
            setattr(agent, f"session_{_flag}", True)
    # Last successful provider-call snapshot for /context, /usage (cumulative counters above).
    agent.last_turn_usage = {
        **usage_dict,
        "last_composition": call_composition,
        "output_tokens_unknown": output_unknown,
    }
    # Blackbox per-TURN accumulator. INVARIANT: this append lives INSIDE the successful-usage commit
    # block — the same place that mutates session_*_tokens — never in a retry/exception branch, or a
    # retried 5xx double-counts. ``turn_calls`` is the loop's LOCAL list, never an agent attribute,
    # so concurrent subagent frames cannot stomp each other.
    _turn_call = None
    if turn_calls is not None:
        try:
            turn_calls.append({
                **usage_dict,
                **billed_flags,
                # Every token field of the row is the bill, so prompt/total agree with the buckets.
                "prompt_tokens": billed_usage.prompt_tokens,
                "completion_tokens": billed_usage.output_tokens,
                "total_tokens": billed_usage.total_tokens,
                "reasoning_tokens": billed_usage.reasoning_tokens,
                "input_tokens": billed_usage.input_tokens,
                "output_tokens": billed_usage.output_tokens,
                "cache_read_tokens": billed_usage.cache_read_tokens,
                "cache_write_tokens": billed_usage.cache_write_tokens,
                # The last request's own split: the finalizer's /context window decomposition
                # reads these, never the multi-request bill above. Pre-fold aggregator usage, like
                # context_used: MoA advisor prompts are not in this window (t_caa85ee7).
                "context_input_tokens": aggregator_usage.input_tokens,
                "context_cache_read_tokens": aggregator_usage.cache_read_tokens,
                "context_cache_write_tokens": aggregator_usage.cache_write_tokens,
                "tier_prompt_tokens": _tier_prompt_tokens,
                "tier_last_usage": _tier_last_usage,
                "tier_requests": _tier_requests,
                "latency_s": api_duration,
                "composition": call_composition,
                "provider": _route["provider"],
                # Pricing identity only; `provider` stays the dispatch provider. Set only when
                # it differs, so a row on any other route is byte-identical to before.
                **({"billing_provider": _bp} if (_bp := billing_provider_with_requested(
                    _route["provider"], getattr(agent, "requested_provider", None),
                )) != _route["provider"] else {}),
                "model": _route["model"],
                "base_url": _route["base_url"],
                # provider claude-duet only, any model (t_2fd76742, t_6c5b3efc): the call's x-duet-spent-usd
                # receipt, which Blackbox prices instead of the estimated tokens. Absent on every other route.
                **({"duet_receipt": _receipt} if (_receipt := receipt_for_response(
                    response, _route["provider"], _route["model"])) is not None else {}),
            })
            _turn_call = turn_calls[-1]
        except Exception:
            pass  # telemetry must never break the conversation loop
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
        "API call #%d: model=%s provider=%s in=%s out=%s total=%s latency=%.1fs%s%s",
        agent.session_api_calls, _route["model"], _route["provider"] or "unknown",
        "unknown" if _prompt_unknown else prompt_tokens,
        "unknown" if output_unknown else completion_tokens,
        "unknown" if canonical_usage.total_tokens_unknown else total_tokens,
        api_duration, _cache_pct, _ident,
    )
    # nous.anthropic_wire=auto: the session's wire is decided once, from this first response.
    if agent.session_api_calls == 1 and (agent.provider or "") == "nous":
        with suppress(Exception):
            from agent.nous_wire import maybe_switch_wire_after_first_response
            maybe_switch_wire_after_first_response(agent, response, agent.session_api_calls)

    # MoA: agent.model/provider are the virtual preset/"moa" with no pricing entry, silently
    # dropping aggregator spend. Price at the REAL model/provider from the aggregator slot.
    _agg_cost_model = _route["model"]
    _agg_cost_provider = billing_provider_with_requested(
        _route["provider"], getattr(agent, "requested_provider", None),
    ) or None
    _agg_cost_base_url = _route["base_url"] or None
    # Only the real MoA client carries a resolved aggregator slot (a plain dict); a MagicMock
    # synthesizes every attribute, so gate on the slot actually being a dict.
    _agg_slot_raw = getattr(_moa_client, "last_aggregator_slot", None) if _moa_client is not None else None
    _agg_slot = _agg_slot_raw if isinstance(_agg_slot_raw, dict) else None
    if _agg_slot and _agg_slot.get("model"):
        _agg_cost_model = _agg_slot["model"]
        _agg_cost_provider = _agg_slot.get("provider") or _route["provider"] or None
        _agg_cost_base_url = _agg_slot.get("base_url") or _route["base_url"] or None
        try:
            if _turn_call is not None:
                # The physical aggregator row carries the relay bill: Blackbox prices these calls
                # and sums them into the composite parent (t_9f190074).
                _turn_call["pricing_calls"] = _loop._build_moa_pricing_calls(
                    _moa_ref_pricing_calls, billed_aggregator, aggregator_model=_agg_cost_model,
                    aggregator_provider=_agg_cost_provider, aggregator_base_url=_agg_cost_base_url,
                    aggregator_tier_prompt_tokens=_tier_prompt_tokens,
                    aggregator_tier_last_usage=_tier_last_usage,
                    aggregator_tier_requests=_tier_requests,
                )
                # Ledger each physical advisor/aggregator call as a child of this composite call's
                # virtual turn_api_calls row (card t_02323499).
                from agent.chat_completion_helpers import _emit_composite_api_call_records

                _moa_preset = getattr(
                    getattr(getattr(_moa_client, "chat", None), "completions", None), "preset_name", None,
                )
                _emit_composite_api_call_records(
                    agent, _turn_call["pricing_calls"],
                    sub_harness=f"moa:{_moa_preset if isinstance(_moa_preset, str) and _moa_preset else _route['model']}",
                )
        except Exception:
            pass  # telemetry must never break the conversation loop
    cost_result = estimate_usage_cost(
        _agg_cost_model, billed_aggregator, provider=_agg_cost_provider,
        base_url=_agg_cost_base_url, api_key=getattr(agent, "api_key", ""),
        tier_prompt_tokens=_tier_prompt_tokens,
        tier_last_usage=None if _tier_prompt_tokens is None else aggregator_usage,
        tier_requests=_tier_requests,
    )
    _cost_status = _loop._session_cost_status_with_known_spend(
        _loop._moa_session_cost_status(cost_result, _moa_ref_pricing_calls, _moa_ref_cost),
        session_cost_usd=agent.session_estimated_cost_usd,
    )
    # Cost delta = aggregator + MoA advisor cost (already priced per-advisor at each
    # advisor's own model rate), so state.db's estimated_cost_usd matches the folded
    # token counts.
    _cost_delta = None
    if cost_result.amount_usd is not None:
        _cost_delta = float(cost_result.amount_usd)
        agent.session_estimated_cost_usd += _cost_delta
    if _moa_ref_cost is not None:
        try:
            _moa_cost = float(_moa_ref_cost)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            _moa_cost = None
        if _moa_cost is not None:
            agent.session_estimated_cost_usd += _moa_cost
            _cost_delta = (_cost_delta or 0.0) + _moa_cost
    agent.session_cost_status = _loop.merge_session_cost_status(
        getattr(agent, "session_cost_status", None), _cost_status, prior_api_calls=_prior_api_calls,
    )
    agent.session_cost_source = cost_result.source

    # Persist per-call token deltas for any session_id so non-CLI runs can't lose
    # accounting; gateway/session-store writes use absolute totals and safely overwrite
    # these deltas. Enqueued, not written (a cold state.db UPDATE here stalled the tool
    # loop); drained at finalize via _persist_session.
    if agent._session_db and agent.session_id:
        try:
            # Ensure the row exists: under concurrent SQLite load the initial
            # _ensure_db_session() may fail, and UPDATE on a missing row affects 0 rows.
            if not agent._session_db_created:
                agent._ensure_db_session()
            agent._session_db.queue_token_counts(
                agent.session_id,
                source=_agent_session_source(agent),
                input_tokens=billed_usage.input_tokens,
                output_tokens=billed_usage.output_tokens,
                cache_read_tokens=billed_usage.cache_read_tokens,
                cache_write_tokens=billed_usage.cache_write_tokens,
                reasoning_tokens=billed_usage.reasoning_tokens,
                estimated_cost_usd=_cost_delta,
                cost_status=_cost_status,
                cost_source=cost_result.source,
                billing_provider=_route["provider"] or None,
                billing_base_url=_route["base_url"] or None,
                billing_mode="subscription_included"
                if cost_result.status == "included" else None,
                model=_route["model"],
                api_call_count=1,
                **_loop._last_turn_snapshot_kwargs(canonical_usage),
                # UNKNOWN != 0: the cumulative flags are ABSORBING in the store; the last_turn_* ones
                # move WITH the snapshot they qualify (withheld -> None -> COALESCE keeps the prior split).
                **billed_flags,
                **{
                    f"last_turn_{key}": (None if bool(canonical_usage.total_tokens_unknown) else value)
                    for key, value in usage_flags.items()
                },
                task=getattr(agent, "_turn_route_task", "") or "",
            )
        except Exception as e:  # silent loss here undercounts analytics
            logger.debug(
                "Token persistence failed (session=%s, tokens=%d): %s",
                agent.session_id, total_tokens, e,
            )

    if agent.verbose_logging:
        logging.debug(
            "Token usage: prompt=%s, completion=%s, total=%s",
            *verbose_token_usage_log_args(canonical_usage, prompt_tokens, completion_tokens, total_tokens),
        )

    # Report cache stats for any provider that returns ``prompt_tokens_details.cached_tokens``,
    # not only when we inject cache_control markers (UNKNOWN-aware rendering).
    cache_line = cache_stats_line(canonical_usage, usage_dict["prompt_tokens"])
    if cache_line and not agent.quiet_mode:
        agent._vprint(f"{agent.log_prefix}   {cache_line}")
    return ResponseUsageOutcome(compression_attempts=compression_attempts, rearmed=rearmed)
