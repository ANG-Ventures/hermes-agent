# Lane 28 (turn-context), card t_47e23022

Base 3307790714c3, theirs 8868ca718ca. The staged merge's fingerprint matched the brief (cfc9b604...).
All 11 files are resolved. New file: tests/agent/test_turn_context_usage_merge.py (17 tests).
**No test ran on a real merged tree.** See "Tests" for what the results mean.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| agent/turn_context.py | merged | Upstream's layout and its uid turn identity (`turn_row_index`, fails closed) replace the fork's `turn_user_row_idx`. Without a uid, the lookup by relabelled text stays and logs one line. Fork kept: sidecar guard (t_1bd794a7), skill hints, relabel, separate memory start and prefetch (plus upstream's `previous_message`, card-masked too). | A failed relabel write now becomes PENDING_USER_CONTENT_REWRITE and needs lane 33. |
| agent/turn_usage.py | merged, largest change | One path books replies with and without usage. Fork kept: UNKNOWN flags, Blackbox rows, relay billing, tier basis, implausible readings. Upstream kept: advisor spend checked against its own session, held receipts, write tiers. | Needs lanes 31, 36, 38, 35. |
| agent/turn_iteration_prep.py | merged | Upstream's rule: a pre-API steer is added only after a live tool-result tail. Fork exceptions kept: insert before nudges that are never persisted; steer refs commit only at injection; delegate ledger note. | none known |
| agent/turn_context_compaction.py | merged | Upstream structure, fork trigger reasons and sidecar carry. | Needs `trigger_reason` (lane 31). |
| agent/turn_preflight.py | merged | Upstream structure, fork pressure and threshold logic. | Imports three names from context_engine/contract.py (lane 31). |
| agent/turn_facade.py | merged | Fork's enter_turn/exit_turn kept in upstream's flow. | none known |
| agent/turn_facade_lease.py | merged | Works on the storage interface and on the old store. Ownership under a lock is read with upstream's `turn_lease_expires_at(session_id, holder)`, read on lane 44's branch as a plain read that ignores expiry. Lane 44's `turn_lease_holder` was not needed; its wait-notice defaults apply without passing them. | none known |
| agent/turn_request_assembly.py | merged | Fork's key-order argument kept in upstream's assembly. | none known |
| agent/usage_anchor.py | merged | Fork's `implausible_prompt_reading` kept. The anchor key is now imported from persistence/workers/vocabulary.py and stays importable here. | none known |
| tests/agent/test_turn_facade_lease.py | union | Both sides' cases. | none |
| tests/agent/test_codex_usage_attribution.py | fork's side | The result equals the base commit's file, so the commit shows no diff for it. The assembler must still take it. | none |

`preflight_compressed` is accepted and not read, so lane 44's FOLLOWUP to drop it needs no edit.

## Names gone, and where they went

- `_fold_moa_usage` -> `_pop_moa_for_response`, `_pop_moa_pricing_calls`, `_commit_response_totals`
- `_inject_steer_after_newest_tool_result` -> `_deliver_pending_steer_at_tool_tail`
- `_agent_session_source` -> `agent_session_source`
- `_record_usage_less_response` (upstream) -> inside `record_response_usage`
- `_memory_turn_start_and_prefetch` (upstream) -> `_memory_turn_start` + `_memory_prefetch`
- `drop_stale_api_content` -> session_rules.turns
- `turn_user_row_idx` -> `turn_row_index`
- `_sanitize_model_for`, `_append_moa_context`: not changed by the fork, removed upstream, dropped.

All seven names that clean files import from turn_context.py, and `implausible_prompt_reading`, still exist.

## Registry features

| Row | How it survived | Evidence |
|---|---|---|
| 32 wall budget | `_wall_budget` reset key kept | NO-GUARD run: test_fallback_wall_budget.py errored at setup, fixture no_endpoint_probes is not in the scaffold (tests/conftest.py, lane 02) |
| 45 platform_message_id | stamp on the user row kept | NO-GUARD run: its test cannot import a tests/conftest.py name (lane 02) |
| 54 engine shutdown deferred | enter_turn/exit_turn kept | test_lcm_store_close_race.py 15 of 17; the two mid-turn cases, which are the ones that prove this, got no LCM engine in the scaffold |
| 66 implausible reading | in `_adopt_context_usage` | test_summed_usage_reading.py 9 of 9 |
| 75 key order | argument kept in turn_request_assembly.py | test_canon_args_memo_parity.py 12 of 12; test_tool_args_key_order.py 36 of 42, the 6 reds go through lane 14's summary path |

## Fork behaviour and its test

New file = tests/agent/test_turn_context_usage_merge.py. Nine mutations of the resolved code were tried in the first run; all nine turned it red.

- A dropped reply is one marked row and never the window: new file, `test_a_dropped_reply_is_one_marked_row_and_never_the_window`
- A reply without usage is unknown, not zero: `test_a_reply_without_usage_is_unknown_not_zero`
- A held receipt leaves live state alone: `test_a_held_receipt_leaves_live_state_alone`
- An unmeasured advisor marks the bill, not the window: `test_an_unmeasured_advisor_marks_the_bill_but_not_the_window`
- Sidecar guard: `test_in_place_compaction_guards_the_sidecar_on_the_live_bytes`
- Relabel through the storage interface: `test_relabel_rewrites_the_submit_row_through_the_storage_interface` and the one after it
- Pre-API steer placement: `test_a_pre_api_steer_lands_only_on_a_live_tool_tail`
- Lease kept through a database lock: test_turn_facade_lease.py, `test_refresh_tick_sqlite_lock_keeps_the_turn`

NO-GUARD: steer refs committing only at injection, and the delegate ledger note, inside `_deliver_pending_steer_at_tool_tail`: no test confirmed to fail without them.
NO-GUARD: card masking of upstream's `previous_message`: test_redact_cards_memory.py still has 3 reds that wait on lane 22.
NO-GUARD: advisor price rows (`_attach_moa_pricing_calls`): their tests stop at the missing MoAClient method (lane 31).

## OPERATOR-DECISION

OPERATOR-DECISION: when the aggregator reports no usage but its advisors were priced, the session cost label is "partial" (the fork's UNKNOWN rule), not upstream's "estimated". I kept the fork's behaviour. tests/agent/test_moa_usage_and_context.py line 201 is red until it expects "partial".

## Settled: the 184000 against 94000 question

It is not a double count in the product. `record_response_usage` books the advisor spend once (its log line says in=94000). Upstream's turn_finalizer.py then drains any remaining MoA spend. The real client empties its list under a lock on the first read. The test's double returns the same 90000 on every read. This comes from reading both sides, not from a run with a fixed double. FOLLOWUP below.

## FOLLOWUP

FOLLOWUP: agent/turn_response_check.py (lane 38), check_api_response: pass turn_calls, call_route, call_composition and turn_id on the accepted=False record_response_usage bookings too; unpack `finish_reason, _blank_stop`; keep the `if not _ledger_only` guard
FOLLOWUP: agent/turn_api_call.py (lane 35): pass turn_calls and turn_id to record_response_usage on the redirect-crossed booking
FOLLOWUP: agent/codex_runtime.py (lane 18): the fork's `from agent.turn_usage import _agent_session_source` and its call must become `agent_session_source`; the underscore name is gone
FOLLOWUP: agent/context_compressor.py (lane 31), line 66: delete `from agent.turn_context import drop_stale_api_content`; line 71 already imports it from session_rules.turns, and agent.turn_context no longer has the name
FOLLOWUP: agent/compression_facade.py (lane 31), _compress_context: keep the `trigger_reason` keyword; turn_context_compaction.py passes it
FOLLOWUP: agent/context_engine/contract.py (lane 31): must define call_with_messages, should_compress_request and trigger_compare_tokens_for; this lane's files import them from there
FOLLOWUP: agent/moa_loop.py (lane 31): MoAClient and its completions object must keep the fork's consume_reference_pricing_calls() next to upstream's consume_reference_entries(); turn_usage._pop_moa_pricing_calls reads it, and without it the advisor price rows vanish without an error
FOLLOWUP: agent/chat_completion_helpers.py (lane 14): (a) the summary path must call `_canonicalize_api_tool_calls(api_messages, _tool_args_sort_keys(agent))`, upstream's call drops the second argument (registry row 75, 6 reds in test_tool_args_key_order.py); (b) keep _emit_composite_api_call_records and the _record_successful_api_call call sites
FOLLOWUP: agent/voice_turn_route.py (lane 14), spoken_steer_row: accept and pass `agent` (t_b8fbfc54)
FOLLOWUP: agent/prompt_builder.py (lane 22), steer_user_row: accept `agent=` (t_b8fbfc54)
FOLLOWUP: agent/memory_manager.py (lane 22), on_turn_start: scrub `previous_message` as well as the message, and return the turn handles
FOLLOWUP: agent/session_persistence.py (lane 33): keep write_user_row_content and PENDING_USER_CONTENT_REWRITE, writing through the storage interface (set_user_message_content takes display_metadata as a merge patch)
FOLLOWUP: agent/agent_init.py (lane 33): initialise every session_*_unknown flag (USAGE_UNKNOWN_FIELDS) to False
FOLLOWUP: run_agent.py (lane 33), reset_session_state: clear every session_*_unknown flag with the counters (test_usage_unknown_r6_findings.py::test_f4_the_session_latch_is_cleared_by_reset_session_state)
FOLLOWUP: agent/usage_pricing.py (lane 36): CanonicalUsage needs both the fork's *_unknown flags and upstream's has_tokens / cache_write_by_ttl; estimate_usage_cost needs tier_prompt_tokens, tier_last_usage, tier_requests
FOLLOWUP: agent/replay_cleanup.py (no lane, merges clean): add `import re`; line 201 calls re.sub and the staged merge has no such import, so it is a NameError at run time
FOLLOWUP: tests/agent/test_history_injection_turn_bound.py (no lane): delete the assertion at line 235 naming turn_iteration_prep.py:_inject_steer_after_newest_tool_result; the replacement adds a user row and no longer appends into an existing message
FOLLOWUP: tests/run_agent/test_usageless_response_accounting.py (no lane), _moa_client: make the double empty itself like the real client, e.g. `pending = [(advisor_usage, None)]; client.consume_reference_usage = lambda: pending.pop() if pending else (None, None)`; upstream's turn_finalizer drains MoA spend again at turn end, so the current double is counted twice (184000 instead of 94000)
FOLLOWUP: tests/agent/test_moa_usage_and_context.py (no lane), line 201: expect "partial", see OPERATOR-DECISION in lane-28.md

## Tests

Run in a scaffold, not in the merged tree: other lanes' files on upstream's side, plus my own stand-ins for about 30 of them. A pass means "works against those stand-ins". Single files, sandboxed HOME, HERMES_HOME unset. None of the reds was run on the base commit.

Rerun in the last session, failed / passed:

| File | Result | Class of the reds |
|---|---|---|
| test_turn_facade_lease | 0 / 22 | |
| test_turn_context_usage_merge | 0 / 17 | |
| test_canon_args_memo_parity | 0 / 12 | |
| test_usage_unknown_fleetreview_repro | 0 / 19 | |
| test_tool_args_key_order | 6 / 36 | lane 14, summary path |
| test_turn_usage_receipt_route | 1 / 4 | lane 38: check_api_response reads `_retry`, the test passes None |
| test_usage_unknown_consumers | 5 / 27 | lane 31: consume_reference_pricing_calls |
| test_usage_unknown_contract | 11 / 40 | 1 lane 31, 1 old store, 9 "no such table: turns" (cause not traced) |
| test_usage_unknown_r6_findings | 9 / 17 | 5 old store methods, 2 lane 31, 1 `_STATE_DB_GUARD_BYPASS`, 1 session reset (lane 33) |
| test_usage_unknown_r6_round2 | 6 / 9 | 2 `_STATE_DB_GUARD_BYPASS`, 2 "no such table: turns" (not traced), 2 finalize_turn `_turn_calls` (lane 38) |
| test_usage_unknown_null_container_exports, _persisted_export | red | old SessionDB methods |
| test_usage_unknown_cache_render, _session_status (tests/cli) | 13 / 0, 2 / 1 | CLI rendering, not this lane's files |
| test_lcm_store_close_race | 2 / 15 | no LCM engine instance in the scaffold |
| test_persist_user_platform_id_threaded, test_fallback_wall_budget | errors | blocked: names and the fixture no_endpoint_probes missing from tests/conftest.py (lane 02) |

From the first session, not rerun:

Green: turn_context 63, replay_occurrence_uids 13, replay_cleanup 46, api_content_sidecar 32, api_content_row_addressed_backfill 11, turn_usage_log_line 33, summed_usage_reading 9, codex_usage_attribution 18, pre_api_steer_drain_turn_bound 9, nous_wire_auto 16, prompt_cache_clock_persistence 6, merged_user_override 9, message_metadata 12, todo_snapshot_merged_user_turn 13, compaction_voice_transcript 2, image_replay 9, kanban_stop 10, idle_compaction 7, idle_compaction_reference 6, preflight_compression_gate 3.
(replay_cleanup is green only because the scaffold copy has the missing `import re`.)

Red, failed / passed, cause read from the error text:
- moa_usage_and_context 1/26: my merge, on purpose (OPERATOR-DECISION).
- usageless_response_accounting 6/14: 4 old store, 1 missing flag init (lane 33), 1 the test double above.
- history_injection_turn_bound 3/1: steer function of another lane, `run_agent.OpenAI` gone, stale lint list.
- steer 3/38: tests.agent.test_run_agent is gone.
- rejected_billed_response_accounting 4/3: probably lane 14 no longer recording the call; NOT confirmed, one red is two hook calls instead of one. Check first after assembly.
- relay_cumulative_billing 3/15 and duet_receipt 13/30: mostly `_STATE_DB_GUARD_BYPASS`; one relay red is a price of None and two duet reds are about headers, not traced.
- redact_cards_memory 3/8: lane 22.
- repair_reanchors 2/2, idle_compaction_engine_duck_typing 3 red, idle_compaction_lock_and_guards 1/4, usage_anchor 1/14, implausible_usage_preflight 7 red, api_content_midturn_lcm 6/9, api_content_inplace_override 7 red, api_skill_hints 5 red, skill_hints_worker_boilerplate 9 red, resume_confirmation_expiry 39/1: names or stores of other lanes, by error text only.

Not run (blocked by other lanes' files): turn_user_anchor_identity, route_note_ingest, route_note_replay, redirect_crossed_usage, stream_final_receipts, stream_probe_receipt, run_agent_init_memory, idle_compaction_gateway_gap, sdk_events, anchored_trigger_no_double_skew, compaction_preemption_gate, thinking_cache_prefix_stability.
Never tried: blackbox test_moa_composite_calls, fork canary fallback_recovery (row 32).

## Checks before the push

```
agent/turn_context.py: markers 0, compiles, duplicate names 0
agent/turn_usage.py: markers 0, compiles, duplicate names 0
agent/turn_iteration_prep.py: markers 0, compiles, duplicate names 0
agent/turn_context_compaction.py: markers 0, compiles, duplicate names 0
agent/turn_preflight.py: markers 0, compiles, duplicate names 0
tests/agent/test_codex_usage_attribution.py: markers 0, compiles, duplicate names 0
agent/turn_facade_lease.py: markers 0, compiles, duplicate names 0
tests/agent/test_turn_facade_lease.py: markers 0, compiles, duplicate names 0
agent/turn_facade.py: markers 0, compiles, duplicate names 0
agent/turn_request_assembly.py: markers 0, compiles, duplicate names 0
agent/usage_anchor.py: markers 0, compiles, duplicate names 0
tests/agent/test_turn_context_usage_merge.py: markers 0, compiles, duplicate names 0
total problems: 0
lane-28.json parses, 19 followups

Function names against both sides (missing from the result):
agent/turn_context.py | fork missing: ['_sanitize_model_for', 'drop_stale_api_content', 'turn_user_row_idx'] | upstream missing: ['_memory_turn_start_and_prefetch'] | new: []
agent/turn_usage.py | fork missing: ['_agent_session_source', '_fold_moa_usage'] | upstream missing: ['_record_usage_less_response'] | new: ['_ResponseCommit', '_adopt_context_usage', '_append_turn_call', '_attach_moa_pricing_calls', '_drop_settled_billed_entry', '_pop_moa_pricing_calls', '_relay_tier_basis', '_unknown_flags']
agent/turn_iteration_prep.py | fork missing: ['_inject_steer_after_newest_tool_result'] | upstream missing: [] | new: []
agent/turn_context_compaction.py | fork missing: [] | upstream missing: [] | new: []
agent/turn_preflight.py | fork missing: [] | upstream missing: [] | new: []
tests/agent/test_codex_usage_attribution.py | fork missing: [] | upstream missing: [] | new: []
agent/turn_facade_lease.py | fork missing: [] | upstream missing: [] | new: ['DurableTurnLease._refresh_row']
tests/agent/test_turn_facade_lease.py | fork missing: [] | upstream missing: [] | new: []
agent/turn_facade.py | fork missing: [] | upstream missing: [] | new: []
agent/turn_request_assembly.py | fork missing: ['_append_moa_context'] | upstream missing: [] | new: []
agent/usage_anchor.py | fork missing: ['USAGE_ANCHOR_MODEL_CONFIG_KEY'] | upstream missing: [] | new: []
3307790714c reset keys missing set()
8868ca718ca reset keys missing set()
```
