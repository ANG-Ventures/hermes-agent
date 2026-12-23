# Lane 33 (runtime-helpers), card t_35cc7b7f

Base 3307790714c3, upstream 8868ca718caa, fingerprint cfc9b604... matched. The commit is not buildable alone.

## Files

- agent/agent_runtime_helpers.py: upstream's structure, fork behaviour put back (first-429 rotation on a long reset, relay seat-quota rule, tri-state credential swap, leaf-denied tool names, spoken steer row, recovery announcements, CLI usage-cap wording). Residual risk: needs lane 38's `_current_turn_tail_tool_index`.
- agent/agent_init.py: upstream's structure. The init fallback walk and the stock compressor moved to agent/agent_init_fallback.py and agent/context_engine/host.py, so `_fallback_model_slot` and the five fork threshold and calibration arguments were carried there. The cache lifetime takes upstream's default (slice 1 ruling 5); `keep_tool_arg_order` is read after it, so a failure there cannot lose the lifetime. `prepare_ahead` reads False when unset (R6). Residual risk: low.
- agent/session_persistence.py: upstream's storage-interface path with the fork's row-id capture, superseded-turn gate, pending user rewrite, interrupt_close re-persist, stage timings, list recency and platform id. Row writes go to `store.messages` / `store.fork`, or to the session store of a managed worker. Residual risk: depends on lanes 08 and 23 (FOLLOWUP).
- run_agent.py: upstream's module moves; fork names kept (SwapOutcome, _close_delegated_child, _shutdown_context_engine, unknown-usage latch, card masking, turn_user_at, begin_tool_batch, the extra delegate_task arguments) plus upstream's request_id. A guardrail decision is metered when it is a steer, a block or a halt. The `run_agent.<name>` re-exports stay because fork tests patch them. Residual risk: `_model_background_value` must be in tools/delegate_task_tool.py (lane 49 has it).
- agent/native_compaction.py: upstream's text. An unset `codex_responses_native` reads False (R6). Residual risk: none known.
- tests/agent/conftest.py: union; the shared agent fixtures patch `tools.schemas`.
- tests/agent/test_primary_runtime_restore.py: union; two asserts compare with `SwapOutcome.SWAPPED`, the fork's return value, where upstream has `is True`.
- tests/agent/test_session_activity_persist.py: the fork's three damaged-store cases kept; the provenance case went as upstream decided (the fork never changed it).
- tests/agent/test_setup_beat_card_round.py: both imports; `_mock_response` comes from tests/run_agent/_run_agent_helpers.py.
- tests/agent/test_run_agent.py: stays deleted. Upstream's added lines are `tools.schemas` patch targets, the environment_probe import and formatting. The first are applied in the split files, the second is a FOLLOWUP.
- tests/agent/test_run_agent_interrupt_hook.py: stays deleted; the case lives in tests/run_agent/test_run_agent_tool_exec.py (FOLLOWUP, lane 48).

## Extra edits

- agent/agent_init_fallback.py, agent/context_engine/host.py: see agent_init.py.
- agent/agent_runtime_credentials.py: a SwapOutcome refusal is not read as swapped.
- agent/fallback_wiring.py: the cooldown is compared on the clock that arms it. Lane 14 gave this file to this lane and does not ship it.
- session_rules/turns.py: a merged user row rebuilds its sent bytes from each part (t_91b6a4c4, t_ae6fca17); the recalled-memory note is also stripped when it says "untrusted reference data" (lane 22 asked).
- session_rules/recovery.py: `kanban_terminal_required` is provisional; `unanswered_duplicate_calls`.
- session_rules/tool_result_order.py: duplicate call ids are counted: [X, X] with one result keeps one call, a surplus result is dropped.
- tests/agent/test_flushed_row_repersist.py: new, five cases through the real store.
- tests/run_agent/test_rate_limit_long_reset_failover.py, tests/agent/test_relay_lane_quota_state.py, tests/run_agent/test_run_agent_providers.py: calls and stubs updated for upstream's new arguments.

## Moved functions

- `_merge_consecutive_assistants`: session_rules/turns.py, no fork delta left to carry beyond the provisional finish reason in recovery.py.
- `_merge_consecutive_users`: session_rules/turns.py, the sent-bytes rebuild carried.
- `_drop_stray_tool_results`, `_prune_unanswered_tool_calls`: upstream's replacements are in session_rules/tool_result_order.py; the counting rule carried there.
- `_revert_credential_rotation`: agent/agent_runtime_credentials.py, the swap check carried.

## Changed on purpose

A flushed tool result that later gets text appended (the run-budget notice) was meant to be stored as sent. On the base the call lacks a required argument, and the statement it calls only matches user rows (read in the code, not run on the base). It now goes through `sync_rewritten_tool_rows`, and only when the new text extends the stored text, so an expired image or a prune writes nothing. Test: test_flushed_row_repersist.py.

## Fork behaviour and its test

- row ids, interrupt_close, superseded gate, pending rewrite, appended notice: tests/agent/test_flushed_row_repersist.py
- compression-tip adoption: tests/agent/test_compression_closed_adoption.py
- per-model threshold after a switch: tests/agent/test_compaction_threshold_reresolve.py
- tri-state swap: tests/agent/test_primary_runtime_restore.py
- NO-GUARD: `recompute_last_active` passed by the flush, checked by reading only (lane 44 names tests/persistence_sqlite/core/test_session_list_denorm_reland.py; not run here).
- NO-GUARD: `_fallback_model_slot` set in the init walk; tests/plugins/blackbox/test_turn_model_slot.py is blocked by lane 50.
- NO-GUARD: `untrusted reference data` strip; lane 22 names test_memory_manager_label.py, not run here.
- I did not revert each fix to watch its test fail.

## Registry features

- Rows 26, 27 (one announcement per model, provider or effort change): code kept; tests/gateway/test_reinit_recovery_announce.py green, test_route_change_turn_contract.py blocked by the gateway lanes.
- Row 28 (CLI usage cap is a quota): tests/agent/test_claude_cli_usage_cap_classification.py green.
- Row 53 (evicted agent closes its context engine): tests/context_engine/test_lcm_engine_shutdown_on_evict.py green.
- Row 75 (tool argument order on relay lanes): the init read is kept; tests/agent/test_tool_args_key_order.py is red until lane 38 lands.

## OPERATOR-DECISION

- None open.

## FOLLOWUP

- FOLLOWUP: agent/conversation_loop.py (lane 38): keep the fork names `keep_tool_arg_order_flag`, `_tool_args_sort_keys`, `_current_turn_tail_tool_index` and the second argument `sort_keys` of `_canonicalize_api_tool_calls` / `_canonicalize_tool_call_arguments`. agent/agent_init.py and agent/agent_runtime_helpers.py import the first and the third; agent/chat_completion_helpers.py:4539 and agent/turn_request_assembly.py:190 pass `sort_keys`. Without them every turn fails.
- FOLLOWUP: agent/voice_turn_route.py `spoken_steer_row` (lane 14): call `steer_user_row(steer_text, agent=agent)`; upstream made `agent` a required keyword, so today EVERY mid-turn steer raises TypeError. Further down merge instead of overwrite: `row["display_metadata"] = {**(row.get("display_metadata") or {}), VOICE_ASIDE_DISPLAY_METADATA_KEY: True}`, or the metadata the row was just given is lost. Still open on lane 14's final branch 4cd2cd536e.
- FOLLOWUP: agent/route_identity.py `_persist_note_on_fold_head` (no owner in the table; lane 31 edits another line of it): `db` is `agent._session_db`, whose stand-in no longer has `set_message_api_content`, so the fold-head note raises AttributeError. Import `_user_row_verbs` from agent.session_persistence, use `rows = _user_row_verbs(agent)` for `active_user_row_by_message_uid` and `set_message_api_content`, and wrap the write in `int(...)`: the interface answers a bool, which `_require_row` ignores.
- FOLLOWUP: persistence/sqlite/_backend.py CAPABILITY_ATTRIBUTES (lanes 08 and 49 both edit it): the assembled tuple needs both `"fork"` and `"delegation_mirror"`. With one missing, opening a store or importing the background module raises ValueError. Lane 08's final branch e57a94851e has both; lane 49's 2f3eae6893 does not change the tuple.
- FOLLOWUP: persistence/sqlite/fork.py (lane 08): `store.fork.update_message_finish_reason(session_id, row_id, finish_reason)` is called by agent/session_persistence.py; keep that name (present in e57a94851e).
- FOLLOWUP: persistence/conversation/messages.py and persistence/sqlite/conversation/messages.py (lane 23): agent/session_persistence.py passes `recompute_last_active` to `append_batch` and `display_metadata_patch` to the two user-row writers. Lane 23's branch has all three.
- FOLLOWUP: tests/run_agent/test_run_agent_tool_exec.py (lane 48), `test_keyboard_interrupt_emits_cancelled_post_tool_hook`: carries upstream c81362cc594 and beae629334d from the deleted test_run_agent_interrupt_hook.py. Patch `tools.calls.handle_function_call`; replace the last assert by `assert post_calls[0]["cancellation"] == {"issuer": "user", "phase": "in_flight"}` and `assert post_calls[0]["error_message"] == "Tool execution interrupted while running; its effects are unknown. User interrupt"`.
- FOLLOWUP: tests/run_agent/test_run_agent_api_kwargs.py (lane 45): the environment-probe cases need `from agent import environment_probe as env_probe`.
- FOLLOWUP: 26 test files owned or already edited by other lanes (list in the section Repointed tests) still patch `model_tools.get_tool_definitions` / `model_tools.check_toolset_requirements`; the agent now reads `tools.schemas`. Replace the quoted strings by `tools.schemas.<name>`.
- FOLLOWUP: tests/tools/test_delegate_child_lifecycle.py (lane 49): the `_Agent` stub needs `_release_token_memo = AIAgent._release_token_memo` (14 reds: upstream's close() calls it).
- FOLLOWUP: plugins/blackbox/store.py:88 (lane 50): reads `hermes_state._STATE_DB_GUARD_BYPASS` and `_STATE_DB_GUARD_BYPASS_ENV`, which are gone. Use persistence.sqlite._holder and persistence.sqlite._state.guard. It is why the blackbox and fallback-policy tests find no rows. Still open on lane 50's final branch f0b673ad89.

## Checks

- Markers (all four tokens): 0 in every file shipped. Python: every shipped file compiles. No data files.
- Function names against both sides: no fork-added or upstream name is missing. Duplicates: only `AIAgent.base_url`, a property and its setter.
- Every fork name that clean files import from these files exists; the two call_signature_breaks rows fit.
- Every absolute import in nine of the product files resolved in the test tree on msa2-4 (import check re-run to completion, no failure; agent/conversation_loop.py had stand-ins there).

## Tests

Host msa2-4, one file at a time, plain pytest (not the test gate), sandboxed HOME, HERMES_HOME unset, the virtualenv of another lane's clone with the same uv.lock. Tree: the brief's scaffold, my files, every other lane's branch as pushed at about 02:35 PST (38 lanes had only a wip branch), and local stand-ins: the three lane 38 functions named first in FOLLOWUP, and `delegation_mirror` in the capability tuple. These results do not cover the assembled tree. A red's class is read from its error lines; a file can hold more than one cause, and none was re-run on the base.

| File | Result | Class of the reds |
|---|---|---|
| tests/agent/test_flushed_row_repersist.py | 5 passed | green |
| tests/agent/test_session_activity_persist.py | 17 passed | green |
| tests/agent/test_primary_runtime_restore.py | 43 passed | green |
| tests/agent/test_setup_beat_card_round.py | 1 failed, 2 passed | lane 38 (sort_keys argument) |
| tests/agent/test_identity_flush.py | 6 passed | green |
| tests/agent/test_merged_user_override.py | 9 passed | green |
| tests/agent/test_compression_closed_adoption.py | 6 passed | green |
| tests/agent/test_flush_diverts_on_corrupt_state_db.py | 1 passed | green |
| tests/agent/test_message_sequence_repair.py | 70 passed | green |
| tests/agent/test_tool_result_call_order.py | 4 passed | green |
| tests/agent/test_interrupt_close_flag.py | 5 passed | green |
| tests/agent/test_per_model_compression_threshold.py | 36 passed | green |
| tests/agent/test_compaction_threshold_reresolve.py | 4 passed | green |
| tests/agent/test_session_reset_fix.py | 3 passed | green |
| tests/agent/test_memory_sync_interrupted.py | 4 passed | green |
| tests/agent/test_relay_lane_quota_state.py | 135 passed | green |
| tests/agent/test_claude_cli_usage_cap_classification.py | 24 passed | green |
| tests/agent/test_fallback_policy.py | 17 failed, 123 passed | not graded |
| tests/agent/test_route_note_ingest.py | 40 failed, 27 passed | lane 38 (sort_keys argument); lane 14 (voice_turn_route follow-up); lane 28 or 38 (build_api_messages); agent/turn_finalizer.py fork names not restored yet; old module patched, not in this lane; old store surface used by the test or by route_identity.py; another lane's name |
| tests/agent/test_tool_call_incremental_persistence.py | 27 failed, 51 passed | lane 38 (sort_keys argument) |
| tests/agent/test_tool_args_key_order.py | 42 failed | lane 38 (sort_keys argument) |
| tests/agent/test_usage_unknown_r6_findings.py | 6 failed, 20 passed | lane 50 (plugins/blackbox/store.py); old store surface used by the test or by route_identity.py |
| tests/agent/test_loop_cap_denial.py | 2 failed, 3 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_run_agent_init_memory.py | 17 passed | green |
| tests/run_agent/test_steer_persist_cross_turn_prefix.py | 1 error | stale import in the test: tests.agent.test_tool_call_incremental_persistence no longer exports it; another lane's name |
| tests/run_agent/test_fallback_fresh_restart_allowance.py | 2 failed, 2 passed | test host: the borrowed venv refuses the anthropic package |
| tests/context_engine/test_lcm_engine_shutdown_on_evict.py | 13 passed | green |
| tests/gateway/test_reinit_recovery_announce.py | 28 passed | green |
| tests/tools/test_delegate_child_lifecycle.py | 19 failed, 27 passed | lane 49 (test stub) |
| tests/agent/test_memory_provider.py | 67 passed | green |
| tests/agent/test_tool_guardrails.py | 2 failed, 42 passed | upstream's steer replaced the block at that count; not adjudicated |
| tests/agent/test_native_compaction.py | 57 passed | green |
| tests/agent/test_prepared_compaction.py | 2 failed, 51 passed | lane 38 (sort_keys argument) |
| tests/agent/test_runtime_session_store_fork_fields.py | 8 passed | green |
| tests/agent/test_fallback_reason_threading.py | 3 failed, 10 passed | not graded |
| tests/agent/test_implausible_usage_preflight.py | 8 failed | lane 38 (sort_keys argument) |
| tests/agent/test_malformed_tool_args_not_truncation.py | 4 failed | lane 38 (sort_keys argument) |
| tests/agent/test_model_slot_resolution.py | 1 failed, 22 passed | stale lambda stub |
| tests/agent/test_model_slot_swept_seats.py | 14 passed | green |
| tests/agent/test_plugin_context_engine_init.py | 5 passed | green |
| tests/agent/test_pool_affinity_call_site.py | 24 failed, 26 passed | test host: the borrowed venv refuses the anthropic package |
| tests/agent/test_pre_api_steer_drain_turn_bound.py | 7 failed, 2 passed | lane 38 (sort_keys argument) |
| tests/agent/test_preserved_thinking_route_identity.py | 2 failed, 6 passed | test host: the borrowed venv refuses the anthropic package |
| tests/agent/test_redact_cards.py | 12 failed, 99 passed, 2 skipped | lane 14 (voice_turn_route follow-up) |
| tests/agent/test_resume_interlock.py | 3 failed, 1 passed | another lane's name |
| tests/agent/test_route_notes.py | 22 failed, 21 passed | lane 38 (sort_keys argument); old store surface used by the test or by route_identity.py |
| tests/agent/test_slot_alias_fallback_and_aux.py | 11 passed | green |
| tests/agent/test_thinking_cache_prefix_stability.py | 19 passed | green |
| tests/agent/test_turn_usage_accumulator.py | 4 failed, 2 passed | lane 38 (sort_keys argument); agent/turn_finalizer.py fork names not restored yet |
| tests/cli/test_codex_service_tier_table.py | 63 passed | green |
| tests/gateway/test_control_socket_wake.py | 15 failed, 19 passed | lane 38 (sort_keys argument); lane 34 |
| tests/gateway/test_fallback_tier_bounded_overlay.py | 7 passed | green |
| tests/gateway/test_fallback_tier_cached_reuse.py | 4 passed | green |
| tests/gateway/test_fast_off_command_during_fallback.py | 5 failed | gateway lanes, not graded |
| tests/gateway/test_route_change_turn_contract.py | 60 failed, 2 passed | gateway turn lanes |
| tests/hermes_cli/test_cli_route_notes.py | 8 failed | not graded |
| tests/plugins/blackbox/test_moa_composite_calls.py | 1 error | another lane's name |
| tests/plugins/blackbox/test_provider_error_turn_row.py | 3 errors | lane 50 (plugins/blackbox/store.py) |
| tests/plugins/blackbox/test_turn_model_slot.py | 16 failed, 1 passed | lane 50 (plugins/blackbox/store.py); agent/turn_finalizer.py fork names not restored yet |
| tests/run_agent/test_cpa_transient_429_retry.py | 6 failed, 2 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_fallback_interrupt_checkpoint.py | 4 failed | lane 38 (sort_keys argument) |
| tests/run_agent/test_fallback_wall_budget.py | 6 failed, 40 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_lane_incapable_fallback_skip.py | 2 failed, 15 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_local_relay_restart_wait.py | 3 failed, 11 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_malformed_provider_stream_failover.py | 5 failed | test host: the borrowed venv refuses the anthropic package |
| tests/run_agent/test_pin_refused_503.py | 2 failed, 19 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_pool_capacity_503_retry.py | 10 failed, 12 passed | test host: the borrowed venv refuses the anthropic package |
| tests/run_agent/test_rate_limit_long_reset_failover.py | 5 failed, 20 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_rejected_billed_response_accounting.py | 1 error | another lane's name |
| tests/run_agent/test_relay_deploy_drain.py | 2 failed, 8 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_relay_door_503.py | 7 failed, 19 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_run_agent_misc.py | 1 failed, 47 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_run_agent_providers.py | 3 failed, 23 passed | stale stub: upstream's auth recovery asks the pool for the failed entry; upstream dropped these cases |
| tests/run_agent/test_same_pool_fallback.py | 5 failed, 9 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_service_tier_route_change.py | 6 passed | green |
| tests/run_agent/test_turn_calls_price_route.py | 4 failed, 4 passed | lane 38 (sort_keys argument) |
| tests/run_agent/test_unfinalized_turn_session_end.py | 1 error | agent/turn_finalizer.py fork names not restored yet; another lane's name |
| tests/run_agent/test_usageless_response_accounting.py | 19 failed, 1 passed | lane 38 (sort_keys argument) |

Not run: tests/e2e/test_413_incident_chain.py and the other test files that name these modules.

## Repointed tests

47 test files without an owner now patch `tools.schemas` instead of `model_tools`; they are in lane-33.json. Left for their lanes:

- tests/acp_adapter/test_server.py
- tests/agent/test_credential_pool_interrupt.py
- tests/agent/test_invalid_context_length_warning.py
- tests/agent/test_kanban_stop.py
- tests/agent/test_model_slot_alias_contract.py
- tests/agent/test_model_slot_seats.py
- tests/agent/test_redact_served_replies_logs.py
- tests/agent/test_route_note_ingest.py
- tests/agent/test_shell_hooks_fail_closed.py
- tests/agent/test_tool_call_guardrail_runtime.py
- tests/gateway/test_pre_agent_rung_tier.py
- tests/golden/tool_gate/runner.py
- tests/run_agent/test_run_agent_api_kwargs.py
- tests/run_agent/test_run_agent_tool_exec.py
- tests/tools/test_boomerang_fork_openai_seat.py
- tests/tools/test_boomerang_fork_permissions.py
- tests/tools/test_code_execution.py
- tests/tools/test_code_kernel.py
- tests/tools/test_delegate.py
- tests/tools/test_delegate_sign_grant.py
- tests/tools/test_delegate_tool_fork_mode.py
- tests/tools/test_delegate_tool_fork_pin.py
- tests/tools/test_fork_bridge_lanes.py
- tests/tools/test_fork_bridge_seed_refused.py
- tests/tools/test_fork_direct_api_lanes.py
- tests/tools/test_fork_turn_prefix.py
