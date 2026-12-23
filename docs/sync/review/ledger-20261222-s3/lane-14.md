# Lane 14, chat-completion (card t_221d1e13)

Base 3307790714c3, upstream 8868ca718caa, merge fingerprint cfc9b604f4d8 (matched on gpu-box, msa2-2 and msa2-1). All 15 files resolved, none deleted.
The commit is not buildable alone.

## Files
- agent/chat_completion_helpers.py: upstream's structure. The stale, abort and budget methods of _StreamingCall now live in the stream monitor, the reason labels in agent/fallback_notice.py, the exhausted-chain cooldown in agent/fallback_cooldown.py. Fork route, announce, pool-header, quota, refusal and usage-record code kept. Risk: medium. 24 hunks, and only the functions both sides changed were read side by side.
- agent/chat_completion_stream_monitor.py: upstream plus the fork's _poll_wall_budget and _cut_for_wall_budget, and the stream's own dispatch on the unmask probe. Risk: medium, the cut is covered only by tests that could not run here.
- agent/interrupt_control.py: upstream's split helpers plus steer references, the open/close gate of steering, late_result_nudge, and the _steer_wipe_sink call inside _drop_pending_steers. Risk: low.
- agent/status_output.py: _emit_status keeps its bool result; a damaged compaction store gets its own warning; a wait notice is liveness, not progress. Risk: low.
- agent/route_binding.py: upstream plus the down-door refusal, the service-tier re-gate, and an explicit None reasoning_config restored as None. Risk: low.
- agent/stream_delivery.py: upstream plus surrogate cleaning before any callback. Risk: low.
- agent/activity_tracking.py: upstream plus progress= and heartbeat= and the progress timestamps. Risk: low.
- agent/stream_diag.py: upstream plus is_provider_stream_parse_error and the note_upstream_failure call. Risk: low.
- agent/voice_turn_route.py: upstream plus _route_tier_explicit in the saved fields. Risk: low.
- tests/agent/test_tool_activity_heartbeat.py: upstream plus the fork's cadence and stop test.
- tests/agent/test_dropped_tool_call_recovery.py: upstream; helpers come from tests/run_agent/_run_agent_helpers.py. Upstream removed test_clean_stop_text_turn_is_unaffected; the fork had changed only its import line, so the removal is taken.
- tests/agent/test_stream_unmask_5xx.py: union, stubs accept the fork's http_status= and dispatch=.
- tests/agent/test_deadline.py: upstream's removals taken (the fork had not changed those tests); the fork's ordering checks replace the stopwatch ones.
- tests/agent/test_non_stream_stale_timeout.py: upstream's removal of test_estimator_empty_inputs taken.
- tests/agent/test_voice_turn_route.py: union.

## Extra edits
- agent/fallback_notice.py: five fork reasons added to upstream's labels: endpoint_not_found, lane_incapable, pin_refused, session_busy, relay_door_down.
- Nine test files nobody owned: _rate_limited_until is now written on hermes_time.deadline_clock(), so the lines that set or compare it use that clock. time.monotonic() differs from it on a host that has slept. The files are in lane-14.json.

## Moved and removed names
- _FALLBACK_REASON_LABELS: carried to agent/fallback_notice.py. _fallback_reason_text: agent/fallback_notice.py::fallback_reason_text.
- _fallback_chain_exhausted, _FALLBACK_EXHAUSTED_COOLDOWN_S: agent/fallback_cooldown.py.
- _StreamingCall._abort_for_interrupt, _cancel_current_stream_attempt, _count_stale_attempt, _cut_for_wall_budget (fork), _kill_stale_stream, _resolve_stale_timeout, _shutdown_stale_attempt_socket, _uncounted_stale_attempt: agent/chat_completion_stream_monitor.py.
- _anthropic_summary_attempt, _chat_summary_attempt: upstream's _planned_summary_attempt. _configured_stale_base, _REJECTION_FIELDS: unchanged by the fork, removed by upstream, no reader left.
- _IMAGE_PART_TYPES, _context_thread_target: still importable from chat_completion_helpers (upstream now imports them).
- InterruptControlMixin.clear_interrupt._wipe: inside _drop_pending_steers.

## Registry (0-based rows, as in the lane table)
Kept in code; none of the guard tests could run here.
- 3 chat model pins: chat_pin_own_fallback, format_chat_pin_notice. Guard: tests/gateway/test_route_change_turn_contract.py.
- 26, 27 route and effort announcements: _emit_switch_announce, _emit_fallback_announce, _append_route_change, _effort_label; route_binding. Guard: the same file.
- 28 Claude CLI usage cap: _quota_window_suffix and the announce path. Guard: tests/agent/test_claude_cli_usage_cap_classification.py.
- 32, 34 no-first-byte budget and its evidence: chat_completion_stream_monitor.py. Guard: tests/run_agent/test_fallback_wall_budget.py, tests/fork_canaries/test_fork_canary_fallback_recovery.py.
- 40 refusal stop_details: chat_completion_helpers.py. Guard: tests/agent/test_fallback_bridge_codes.py, tests/agent/test_content_policy_refusal_stop_details.py.
- 49 one cause per failover: chat_completion_helpers.py; the monitor flushes the held banner first. Guard: tests/agent/test_fallback_failover_cause.py, tests/fork_canaries/test_fork_canary_failover_cause.py.
- 75 tool argument key order: chat_completion_helpers.py. Lane 28's WIP passes _tool_args_sort_keys(agent) at its call, which this needs. Guard: tests/agent/test_tool_args_key_order.py, tests/agent/test_canon_args_memo_parity.py.

## Other fork behaviour and its test
- Probe recorded on the stream's dispatch: tests/agent/test_stream_unmask_5xx.py::test_stream_5xx_probe_is_ledgered_on_the_stream_dispatch.
- Voice route refused behind a down door, and effort restored as None: tests/agent/test_voice_turn_route.py.
- Steer references: tests/gateway/test_queued_followup_steer_refs.py. Steer wipe sink: tests/gateway/test_person_first_stop_hold_matrix.py. late_result_nudge: tests/tools/test_delegate_late_nudge_turn_closed.py.

## NO-GUARD
Found by searching tests/ for the text or name; not proved by removing the behaviour.
- NO-GUARD: label texts of lane_incapable, session_busy and relay_door_down in agent/fallback_notice.py.
- These name the behaviour but were not read: store_unavailable warning, tests/context_engine/test_lcm_store_damage_fallback.py; _emit_status result, tests/agent/test_compaction_announce.py; note_upstream_failure, tests/run_agent/test_fallback_wall_budget.py. Surrogate cleaning in stream_delivery.py: tests/agent/test_multimodal_interim.py, tests/agent/test_stream_surrogate_splicer.py, tests/run_agent/test_run_agent_conversation.py.

## OPERATOR-DECISION
None.

## FOLLOWUP
- FOLLOWUP: agent/fallback_wiring.py (restore_allowed): lane 33 carries it (same edit in its WIP 3da3d6d7b7). REQUIRED: compare rl_until with hermes_time.deadline_clock() instead of time.monotonic(), and add `import hermes_time`. If lane-33.json does not list the file, apply this edit.
- FOLLOWUP: agent/turn_recovery.py (the notice call that uses _fallback_reason_text (base line 1349)): lane 35, already done in its WIP db807c2709: import fallback_reason_text from agent.fallback_notice. chat_completion_helpers no longer has _fallback_reason_text.
- FOLLOWUP: tests/agent/test_error_classifier.py (endpoint_not_found label test (base lines 946 to 954)): lane 35, already done in its WIP db807c2709: import _FALLBACK_REASON_LABELS and fallback_reason_text from agent.fallback_notice.
- FOLLOWUP: docs/sync/fork-features.json (rows 32, 34 (0-based, as in the lane table)): lane 50: row 34 paths add agent/chat_completion_stream_monitor.py (the budget cut and its evidence live there now). Row 32 already lists it.

## Checks (msa2-1, on the staged merge)
- Conflict markers, all four tokens: 0 in every resolved and extra file. All compile. lane-14.json parses.
- Function names: no upstream name missing; every fork name gone is listed above or is a test upstream removed. Two nested helpers in test_tool_activity_heartbeat.py went with upstream's rewrite of their tests.
- No function, class or test defined twice in a file (the two _current_streamed_assistant_text are a property and its setter).
- Every name that clean files import from chat_completion_helpers.py and interrupt_control.py still exists.
- ruff F821 and F811: 0. F401: unused names in import lines, left alone; _pool_lane and _pool_lane_src are fork imports that nothing in the file uses.
- Imported names, by text search: all found except tui_gateway.server._runtime_model_config (test_voice_turn_route.py:152). Upstream and the base have the same import; tui_gateway/server.py is still conflicted here.

## Tests
The repo's test setup cannot load in the staged tree: tests/conftest.py and pyproject.toml (lane 02) are conflicted. Two files were tried without them (pytest --noconftest -c /dev/null, sandboxed HOME), not through the test gate.

| Test file | Result |
|---|---|
| tests/agent/test_deadline.py | partial: 40 passed, 9 failed. 8 failures are syntax errors in conflicted files (7 agent/tool_executor.py, lane 38; 1 hermes_cli/config.py, lane 03). The ninth, test_kills_descendant_in_its_own_session ("grandchild survived"), is BLOCKED-BY lane 06, from reading the code: the descendant snapshot in agent/deadline.py imports agent/delegation_context.py, which does not compile here, so no descendant is found. Re-run it after assembly. |
| tests/agent/test_non_stream_stale_timeout.py | not proven: 3 failed, 0 passed, BLOCKED-BY lane 35 (agent/error_classifier.py) |
| tests/agent/test_stream_unmask_5xx.py | not run on this tree. Earlier scaffold run: 18 passed, 53 failed at agent/turn_request_assembly.py:190 (lane 28) |
| tests/agent/test_tool_activity_heartbeat.py, test_dropped_tool_call_recovery.py, test_voice_turn_route.py | not run, BLOCKED-BY lanes 02, 33, 35, 38 |
| the nine extra-edit test files | not run, BLOCKED-BY lanes 02, 33, 35; they compile |
