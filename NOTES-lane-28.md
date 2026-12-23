# Lane 28 (turn-context, t_47e23022): parked WIP. Drop this file from the final commit.

Base 3307790714c3, theirs 8868ca718ca. Merge fingerprint matched the brief.

## Files done (all 11 resolved, no markers, compile, ruff clean)
agent/turn_context.py, turn_usage.py, turn_iteration_prep.py, turn_context_compaction.py, turn_preflight.py,
turn_facade.py, turn_facade_lease.py, turn_request_assembly.py, usage_anchor.py,
tests/agent/test_turn_facade_lease.py, tests/agent/test_codex_usage_attribution.py
New: tests/agent/test_turn_context_usage_merge.py (17 tests; 9 of 9 mutations caught)

## Left
1. Ledger docs/sync/review/ledger-20261222-s3/lane-28.md (not written; material below).
2. Use lane 44's `store.coordination.turn_lease_holder(session_id=)` in DurableTurnLease._row_owner_while_locked, or
   keep `turn_lease_expires_at(session_id, holder) is not None` (current code, upstream verb, holder-qualified).
   Lane 44 also offers wait_notice_backoff=2.0 / wait_notice_max_interval_seconds=300.0 on acquire_turn_lease_waiting;
   admit_durable_turn_lease does not pass them.
3. Final branch parity/s3/lane-28: ONE commit from 3307790714c3, subject `parity s3 lane 28 (t_47e23022): ...`, push.
4. Not run or blocked (below): rerun if the owning lanes have pushed.

## Tests: how they were run
Only in a scaffold copy, never on a real merged tree: scaffold.sh 28 (other lanes on upstream's side) PLUS my own
shims: fork-only top-level names appended to about 30 files of other lanes, fork-side 3-way merges of usage_pricing,
conversation_loop, turn_api_call, turn_response_check and others, UsageDelta fields as lane 44 described, and
`run_agent.OpenAI` patched as `agent.process_bootstrap.OpenAI` in 3 fork test files. A pass means "works against
those shims". Single files, no xdist (the suite guard refuses broad runs).

Pass: turn_facade_lease 22, turn_context_usage_merge 17, turn_context 63, replay_occurrence_uids 13, replay_cleanup 46,
api_content_sidecar 32, api_content_row_addressed_backfill 11, turn_usage_log_line 33, summed_usage_reading 9,
codex_usage_attribution 18, pre_api_steer_drain_turn_bound 9, nous_wire_auto 16, prompt_cache_clock_persistence 6,
merged_user_override 9, message_metadata 12, todo_snapshot_merged_user_turn 13, compaction_voice_transcript 2,
image_replay 9, kanban_stop 10, idle_compaction 7, idle_compaction_reference 6, preflight_compression_gate 3.

Partial (failed/passed; cause as read from the error, not proven on a merged tree):
- moa_usage_and_context 1/26: MINE, deliberate. test_usage_less_moa_response_... expects "estimated"; the merge says
  "partial" because the aggregator's own spend is unmeasured (fork UNKNOWN rule). Needs the test updated or a ruling.
- turn_usage_receipt_route 1/4 (last run before the _blank_stop shim; NOT rerun since).
- steer 3/38: tests.agent.test_run_agent is gone. history_injection_turn_bound 3/1: lane 33 apply_pending_steer...,
  and the test names _inject_steer_after_newest_tool_result (dropped here), so its lint list needs an edit.
- usageless_response_accounting 6/14: 4 SessionDB.flush_token_counts, 1 missing session_usage_unknown init,
  1 `184000 == 94000` UNEXPLAINED: its duck client never empties consume_reference_usage; the usage merge may be popping
  twice. LOOK AT THIS FIRST.
- rejected_billed_response_accounting 4/3: per-call ledger rows were empty; I read this as the upstream-side
  chat_completion_helpers never calling _record_successful_api_call. Not confirmed; one failure is `2 == 1` hook calls.
- relay_cumulative_billing 3/15, duet_receipt 13/30: mostly hermes_state._STATE_DB_GUARD_BYPASS; relay's first failure is a
  price of None and duet has 2 header failures; run before later shims, not rerun.
- redact_cards_memory 3/8: provider-side masking (memory_manager, lane 22 by reading).
- repair_reanchors 2/2, idle duck_typing 3 failed, idle lock_and_guards 1/4, usage_anchor 1/14,
  implausible_usage_preflight 7 failed, api_content_midturn_lcm 6/9, api_content_inplace_override 7 failed (old SessionDB
  API; its core rule is re-tested in the new file), api_skill_hints 5, skill_hints_worker_boilerplate 9,
  resume_confirmation_expiry 39/1: names or stores of other lanes, by error text only.
Could not start: turn_user_anchor_identity, route_note_ingest, redirect_crossed_usage, stream_final_receipts,
stream_probe_receipt, run_agent_init_memory, idle_compaction_gateway_gap, route_note_replay, sdk_events,
anchored_trigger_no_double_skew, compaction_preemption_gate, thinking_cache_prefix_stability.
Never run: usage_unknown_contract / _r6_findings / _consumers, blackbox test_moa_composite_calls, registry row 32 tests.

## Decisions for the ledger
- Turn identity: upstream's uid (`turn_row_index`, fails closed) replaces fork turn_user_row_idx. Without a uid the
  relabelled-text lookup stays and logs one line.
- Sidecar guard: fork t_1bd794a7 rule. `preflight_compressed` is accepted and not read.
- Relabel of a staged row (E11): storage interface; a failed write becomes PENDING_USER_CONTENT_REWRITE (the direct
  _read_one snapshot path is gone).
- Memory: fork start/prefetch split, plus upstream previous_message (card-masked too).
- Pre-API steer: upstream append-only tail rule; fork exceptions kept: insert before never-persisted nudges, steer refs
  commit only at injection, delegate ledger note.
- Usage: one path for replies with and without usage. accepted=False and held receipts book the ledger only; dropped
  replies get an `accepted: False` Blackbox row and no last_turn_* snapshot. Advisor-only spend latches unknown flags.
- Moved: _fold_moa_usage -> _pop_moa_for_response + _pop_moa_pricing_calls + _commit_response_totals;
  _inject_steer_after_newest_tool_result -> _deliver_pending_steer_at_tool_tail; _agent_session_source ->
  agent_session_source; _record_usage_less_response folded into record_response_usage;
  _memory_turn_start_and_prefetch -> _memory_turn_start + _memory_prefetch; drop_stale_api_content -> session_rules.turns.
  _sanitize_model_for, _append_moa_context: unchanged by the fork, removed upstream, dropped.
- Registry rows: 32 (_wall_budget reset key kept), 45 (platform_message_id stamp kept), 54 (enter_turn/exit_turn kept),
  66 (implausible_prompt_reading in _adopt_context_usage; summed_usage_reading 9/9), 75 (merged in
  turn_request_assembly; its test was NOT run).

## FOLLOWUPs for other lanes
- 38 turn_response_check: pass turn_calls, call_route, call_composition, turn_id on the accepted=False bookings too;
  unpack `finish_reason, _blank_stop`; keep `if not _ledger_only`.
- turn_api_call (no lane listed): pass turn_calls, turn_id on the redirect-crossed booking.
- 31 compression_facade._compress_context: keep `trigger_reason`. context_compressor.py:66: import
  drop_stale_api_content from session_rules.turns. context_engine/contract.py must hold call_with_messages,
  should_compress_request, trigger_compare_tokens_for (imported here from .contract).
- 33 session_persistence: keep write_user_row_content / PENDING_USER_CONTENT_REWRITE, writing through the storage
  interface (set_user_message_content takes display_metadata as a merge patch).
- 36 CanonicalUsage: both the *_unknown flags and has_tokens / cache_write_by_ttl; tier_* args on estimate_usage_cost.
- 33 agent_init: initialise session_*_unknown to False.
- 22 prompt_builder.steer_user_row(agent=) and 14 voice_turn_route.spoken_steer_row: pass agent (t_b8fbfc54).
- 22 memory_manager.on_turn_start: scrub previous_message AND return the turn handles.
- agent/replay_cleanup.py (no lane, merged clean): uses re.sub without `import re`.
