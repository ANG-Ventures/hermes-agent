# Lane 38 (turn-loop), card t_7788695a

19 files / 63 hunks resolved, 5 extra edits in files no lane owns. Staged-merge fingerprint cfc9b604... matched the brief on three hosts.
The commit is not buildable alone: these files import modules that arrive with the merge.

## Resolved files

| File | Choice and why | Residual risk |
|---|---|---|
| agent/conversation_loop.py | Both sides. Fork kept: static_prefix_len on the prompt write, provider-line rewrite, tool-argument key order, turn-bound steer index, unaccepted billed calls (now through turn_usage.queue_usage), steer close and fallback banner flush at every exit. Bot Chat and user-device checks are named stale fields. Fork-denied tool names are answered before upstream's hint. moa_config and _decode_inline_moa_turn dropped as upstream did (no caller left) | static_prefix_len is written but not read back until the lane 44 FOLLOWUP is applied |
| agent/tool_executor.py | Upstream structure. Put back: resume-summary-only block, card masks (before the spill, on the row, on the client frame), multimodal summary, call_args for trust, capability-gap hook, cron creator model binding, heartbeat=True touches, _current_tool_started_at, session-mismatch warning, dispatch_enabled_tools, surrogate repair. _append_batch_results is gone: ConcurrentBatchLanding replaces it | none known |
| agent/turn_finalizer.py | Upstream structure (render_exit_explanation, _settle_leftover_steer, review signals, _stamp_unsaved, MoA flush) inside the fork's _tail.step timers. The agent is passed to render_exit_explanation when no cause is classified, so the evidence copy still runs. emit_session_end carries upstream's failure_* fields. File-mutation footer dropped (upstream 096d817b495) | A stand-in agent without the interrupt mixin does not close steering until the lane 14 FOLLOWUP is applied |
| agent/turn_tool_round.py | Both | none known |
| agent/tool_guardrails.py | Upstream's steer plus the fork's deny action, loop-cap sets and begin_tool_batch. New field halt_identical_calls, set only for one-shot turns (t_6ff00b49). _no_progress is cleared on progress as upstream does, except skill_view entries, which clear only on a new successful step (fork) | See OPERATOR-DECISION |
| agent/turn_explainers.py | Fork evidence copy kept; holder read from persistence.sqlite._state.lockowners. is_turn_explainer_reply also recognises the evidence copy and the lock-holder suffix, else cron would deliver it. Footer helpers dropped with the footer | An exception text with a newline in it is not recognised |
| agent/turn_response_check.py | Fork accounting arguments go to all three record_response_usage calls, the accepted=False ones included | none known |
| agent/turn_failure_copy.py | FAILED_TURN_DISPLAY_KIND, OPEN_TURN_TAIL_ROLES and PARTIAL_FAILED_TURN_NOTICE live in session_rules.turns; provider_context_rejection kept | none known |
| agent/turn_final_response.py | Fork placeholder and parroted-notice checks run before upstream's handoff-echo check; the fork's confab tool-call re-prompt runs after it | none known |
| agent/turn_tool_validation.py | Fork rule kept (t_4ba331a3): no silent re-send, the parse error goes back as the tool result. Upstream's 9-response bound kept by _MAX_MALFORMED_ARGS_RECOVERIES = 8. A fork-denied name is not routed through the tool_call bridge | none known |
| agent/turn_truncation.py | Upstream order; stash_refusal / record_refusal sit just before the fallback try | none known |
| agent/turn_response_intake.py | Both; _coerce_content_text removed by upstream | none known |
| tests/agent/test_tool_call_guardrail_runtime.py | Union; one-shot halt case asserts count 5 | none |
| tests/agent/test_tool_call_incremental_persistence.py | Union | none |
| tests/agent/test_turn_finalizer_final_response_persistence.py | Union, minus test_empty_final_response_recovers_stream_buffer_into_blank_assistant_row (upstream removed it, the fork had only adapted it). New: evidence copy is an explainer reply | none |
| tests/agent/test_continuation_ceiling_wedge.py | Union, minus test_new_user_message_issues_fresh_request (same reason) | none |
| tests/agent/test_empty_response_recovery_persistence.py | Upstream's storage handle replaces _CapturingSessionDB | none |
| tests/agent/test_inline_edit_persistence.py | Union | Red until the lint-shell FOLLOWUP is applied |
| tests/agent/test_kanban_stop.py | Union | none |

## Extra edits

| File | Change |
|---|---|
| agent/turn_observer_lifecycle.py | Upstream's file. On an early return or a raise it calls the fork's emit_unfinalized_session_end when agent._current_turn_id matches, else upstream's own hook call: one on_session_end per turn, with the Blackbox payload |
| agent/tool_batch_publication.py | Upstream's file; restores _current_tool_started_at together with the batch label |
| tests/agent/test_turn_end_failure_class.py | Upstream's file. Only the failure_* fields are checked for provider text (see OPERATOR-DECISION). The fork's resolve_retry_after is patched too, else the test waits a real 90 s |
| tests/agent/test_tool_guardrails.py | Staged-merge file; two fork skill_view cases expect the steer code instead of the block code |
| tests/agent/test_loop_cap_denial.py | Patch target is tools.calls.handle_function_call (was model_tools) |

## Registry features

- Row 28 (usage caps classify as quota), conversation_loop: carried. test_claude_cli_usage_cap_classification.py 24 passed.
- Row 40 (refusal banner names seat and category), turn_truncation: carried. test_content_policy_refusal_stop_details.py 3 passed, test_fallback_bridge_codes.py 46 passed.
- Row 75 (relay lanes keep the argument key order), conversation_loop: carried. test_tool_args_key_order.py 42 passed, test_canon_args_memo_parity.py 12 passed.

## Fork behaviour and its guard

These name the test that covers the behaviour. I did not remove each behaviour to watch its test fail.

- Resume-summary-only block: tests/agent/test_resume_interlock.py
- Card mask before the spill and on the row: tests/agent/test_redact_cards.py
- Multimodal text spill: tests/agent/test_multimodal_tool_result_spill.py
- Heartbeat touches: tests/tools/test_delegate_hung_child.py
- _current_tool_started_at: tests/gateway/test_inflight_tool_status.py
- dispatch_enabled_tools and fork-denied names: tests/tools/test_boomerang_fork_permissions.py
- Loop-cap denial: tests/agent/test_loop_cap_denial.py, tests/agent/test_tool_guardrails.py
- One-shot halt on identical calls: tests/agent/test_tool_call_guardrail_runtime.py
- Unaccepted billed calls: tests/run_agent/test_rejected_billed_response_accounting.py
- One session end per turn: tests/run_agent/test_unfinalized_turn_session_end.py, tests/agent/test_turn_observer_lifecycle.py
- Session ends at shutdown: tests/gateway/test_shutdown_abandoned_turn_blackbox.py, tests/plugins/blackbox/test_orphans.py
- Stored prompt identity: tests/agent/test_compaction_fallback_prompt_identity.py
- Turn-bound steer: tests/agent/test_pre_api_steer_drain_turn_bound.py
- Interrupt placeholder: tests/gateway/test_interrupted_turn_placeholder_not_delivered.py
- Evidence copy withheld by cron: tests/agent/test_turn_finalizer_final_response_persistence.py (new case)

NO-GUARD (searched the tests by name, found none that names it): the capability-gap hook call in tool_executor; cron creator model binding in tool_executor; provider_context_rejection; the _MAX_MALFORMED_ARGS_RECOVERIES bound; the _tail.step timers.

## FOLLOWUP

- F-1, lane 44: persistence/conversation/sessions.py and persistence/sqlite/conversation/sessions.py, SessionRecord; the SessionRecord(...) build near line 152: add `system_prompt_static_len: Optional[int] = None` and fill it with row.get("system_prompt_static_len"). The value is written but never read back, so restore_static_prefix does nothing. conversation_loop reads it with getattr. Not tested.
- F-2, lane 14: agent/voice_turn_route.py, spoken_steer_row, line 174: `steer_user_row(steer_text, agent=agent)`. Upstream made agent a required keyword; without it a steer delivered between model calls raises TypeError in the turn. Tested in the overlay.
- F-3, lane 14: agent/interrupt_control.py, settle_turn_end_steer, stand-in path (line 88): drain with `_drain_leftover_steer`, else `_drain_pending_steer_and_close`, else `_drain_pending_steer`. Tested in the overlay.
- F-4, lane 50: tools/file_operations_lint_shell.py, line 19: import LintResult from tools.builtin.files.models (was tools.file_operations_common). Until then write_file and patch fail. Tested in the overlay.
- F-5, lane 35: agent/turn_overflow.py, import of split_user_originated_turn (line 306 in its wip): import it from session_rules.turns; upstream moved it there and agent/context_compressor.py no longer has it. This replaces my earlier note asking lane 31 to restore it.
- F-6, lanes 33, 16, 49: tests/agent/test_resume_interlock.py, tests/agent/test_redact_cards.py, tests/tools/test_boomerang_fork_permissions.py, every patch("model_tools.handle_function_call", ...): patch "tools.calls.handle_function_call"; the executor calls it there, so the old patch has no effect and the real tool runs. Tested in the overlay.
- F-7, lane 43: tui_gateway/session_workdir.py, _write_submit_user_row, line 828: _persistence_for is not defined there; define or import it. Seen on lane 43's wip.

Asks other lanes made of this lane, all checked: lane 07 (lock holder import), lane 28 (accounting arguments, _blank_stop, _ledger_only), lane 32 (emit_abandoned_session_ends, in_flight_turn_ids), lane 33 (four conversation_loop names and the sort_keys argument), lane 41 (is_interrupt_placeholder), lane 49 (_touch_heartbeat, _heartbeat_touch_fn).

## OPERATOR-DECISION

- One-shot turns (-z, -q, kanban workers) halt when the same call repeats past the limit; upstream only steers. Kept the fork's halt for them. Every other surface gets upstream's steer, so a repeated skill_view there is steered, no longer blocked.
- on_session_end's turn_exit_reason may hold the first line of the provider's error (the Blackbox turns row uses it); upstream wants no provider text anywhere in that payload. Kept the fork's behaviour.

## Checks (on the final content, 24 Python files)

- Conflict markers (all four tokens): 0 in every file. All compile. No data file in this lane.
- Duplicate function, class or test names in one scope: none. ruff F811, F821, E9: clean.
- Names against upstream: none missing. Names against the fork: every missing one also existed in the merge base and was removed or moved by upstream, except the stub method _CapturingSessionDB.recompute_effective_last_active, gone with its class.
- Every name in fork_names_clean_files_import_from_your_files is present.

## Tests

Tree: the staged merge with the other lanes' pushed branches laid over it (wip branches where no final one existed) and upstream's side for the 60 files left. It is not the assembled tree. One file at a time through test-gate on msa2-3, sandboxed HOME, HERMES_HOME unset. "With F-n" means red first and green after I applied that FOLLOWUP in the test tree only.

| Test file | Result |
|---|---|
| tests/agent/test_tool_call_guardrail_runtime.py | 28 passed |
| tests/agent/test_tool_call_incremental_persistence.py | 78 passed |
| tests/agent/test_turn_finalizer_final_response_persistence.py | 10 passed |
| tests/agent/test_continuation_ceiling_wedge.py | 8 passed |
| tests/agent/test_empty_response_recovery_persistence.py | 8 passed |
| tests/agent/test_inline_edit_persistence.py | 8 failed, 3 passed; with F-4: 11 passed |
| tests/agent/test_kanban_stop.py | 56 passed |
| tests/agent/test_turn_end_failure_class.py | 6 passed |
| tests/agent/test_tool_guardrails.py | 44 passed |
| tests/agent/test_loop_cap_denial.py | 5 passed |
| tests/agent/test_turn_observer_lifecycle.py | 11 passed |
| tests/run_agent/test_unfinalized_turn_session_end.py | 8 passed |
| tests/agent/test_turn_finalizer_unsaved_reply.py | 3 passed |
| tests/agent/test_parallel_tool_incremental_persistence.py | 28 passed |
| tests/agent/test_turn_completion_explainer.py | 25 passed |
| tests/agent/test_parroted_failed_turn_notice.py | 6 passed |
| tests/agent/test_steer_turn_closed.py | 2 failed, 5 passed; with F-3: 7 passed |
| tests/agent/test_pre_api_steer_drain_turn_bound.py | 4 failed, 5 passed; with F-2: 9 passed |
| tests/agent/test_resume_interlock.py | 1 failed, 3 passed; with F-6: 4 passed |
| tests/agent/test_claude_cli_usage_cap_classification.py | 24 passed |
| tests/agent/test_tool_args_key_order.py | 42 passed |
| tests/agent/test_canon_args_memo_parity.py | 12 passed |
| tests/agent/test_content_policy_refusal_stop_details.py | 3 passed |
| tests/agent/test_fallback_bridge_codes.py | 46 passed (needs the anthropic extra, 0.125.0, which `--extra all` does not install) |
| tests/run_agent/test_rejected_billed_response_accounting.py | 7 passed |
| tests/agent/test_usage_unknown_contract.py | 51 passed |
| tests/agent/test_moa_blackbox_attribution.py | 2 passed |
| tests/plugins/blackbox/test_orphans.py | 16 passed |
| tests/gateway/test_shutdown_abandoned_turn_blackbox.py | 32 passed |
| tests/gateway/test_interrupted_turn_placeholder_not_delivered.py | 15 passed |
| tests/gateway/test_inflight_tool_status.py | 21 passed |
| tests/tools/test_delegate_hung_child.py | 23 passed |
| tests/agent/test_multimodal_tool_result_spill.py | 2 passed |
| tests/agent/test_compaction_fallback_prompt_identity.py | 9 passed |
| tests/agent/test_system_prompt.py | 74 passed |
| tests/agent/test_system_prompt_restore.py | 1 failed, 33 passed. Stale test: calls SessionDB.update_session_billing_route, which the stand-in no longer has |
| tests/run_agent/test_usageless_response_accounting.py | 5 failed, 15 passed. 1 is lane 28's FOLLOWUP on the MoA double (green with it); 4 are stale: SessionDB.flush_token_counts is gone from the stand-in |
| tests/agent/test_redact_cards.py | 10 failed, 101 passed, 2 skipped; with F-6: 9 failed, 102 passed. Left: 3 steer_user_row without agent (seen in agent/voice_turn_route.py, F-2, and in test_turn_context.py's import), 2 _persistence_for undefined in tui_gateway/session_workdir.py (lane 43), 4 KeyError on vision tool names in the codex MCP cases (not diagnosed) |
| tests/tools/test_boomerang_fork_permissions.py | with F-6: 4 failed, 30 passed. Left: 3 on tool set contents, 1 on repair_tool_call("termnal"); not diagnosed |
| tests/tools/test_delegate_firepower_guard.py | 1 failed, 19 passed. Second dispatch not captured; not diagnosed |
| tests/persistence_sqlite/core/test_write_lock_holder_ledger.py | 9 failed, 12 passed. Ledger files not written; not diagnosed. The two cases lane 07 tied to turn_explainers pass |
| tests/agent/test_413_compression.py | 4 failed, 41 passed. SessionDB is used without an import; the file is lane 31's |
| tests/agent/subagents/test_dispatch_request_identity.py | 13 failed, 3 passed. Not this lane: same count with upstream's copy of all my agent files |
| tests/agent/test_concurrent_stop_phase.py | not run: imports tests/agent/test_run_agent.py, still conflicted (lane 33) |

I did not run the reds on the base 3307790714c3.
