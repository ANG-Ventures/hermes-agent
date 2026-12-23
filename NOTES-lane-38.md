# Lane 38 (t_7788695a) WIP notes. Drop this file from the final commit.

Base 3307790714c3. Fingerprint cfc9b604 matched on msa2-4. Not buildable alone.

## Files done (marker-free, py_compile ok, NO test has been run)
turn_tool_round, tool_guardrails, turn_explainers, turn_response_check, turn_failure_copy,
turn_final_response, turn_tool_validation, turn_truncation, turn_response_intake (all in agent/)

## Files left
agent/turn_finalizer.py (8 hunks, analysed below), agent/tool_executor.py (10), agent/conversation_loop.py (13),
and in tests/agent: test_tool_call_guardrail_runtime, test_tool_call_incremental_persistence,
test_turn_finalizer_final_response_persistence, test_continuation_ceiling_wedge,
test_empty_response_recovery_persistence, test_inline_edit_persistence, test_kanban_stop.
Then: name comparison, scaffold.sh 38, tests, ledger lane-38.md and lane-38.json, final branch parity/s3/lane-38.

## Tests run
None.

## Choices made (carry to the ledger)
- tool_guardrails: upstream steer + fork deny action, loop-cap pending/denied sets, begin_tool_batch. _no_progress is
  cleared on progress as upstream does, except skill_view entries, which clear only on a NEW successful step (fork).
- turn_explainers: _file_mutation_identity/_file_stat_signature dropped (upstream 096d817b495 removed the footer).
  Fork evidence path kept (storage_errors.is_disk_full_error). Lock holder now from
  persistence.sqlite._state.lockowners. Signature: (reason, cause_or_agent, db_path, model, tools_may_have_run, *,
  persistence_cause).
- turn_response_check: the fork's turn_calls/call_route/call_composition/turn_id/dispatched_pressure go to all three
  record_response_usage calls, including the accepted=False ones.
- turn_tool_validation: fork rule kept (t_4ba331a3): no silent re-send, the parse error goes back as the tool result.
  Upstream's 9-response bound kept by _MAX_MALFORMED_ARGS_RECOVERIES = 8 with one response per round. A fork-denied
  tool name is not routed through the tool_call bridge.
- turn_truncation: upstream order; stash_refusal/record_refusal (registry row 40) sit just before the fallback try.
- turn_final_response: placeholder and parroted-notice checks run before upstream's handoff-echo check; the
  confab tool-call re-prompt runs after it.
- turn_failure_copy: FAILED_TURN_DISPLAY_KIND now comes from session_rules.turns; provider_context_rejection kept.

## FOLLOWUP for lane 28 (agent/turn_usage.py)
record_response_usage must accept the fork keywords together with accepted=False, append the turn_calls row with
"accepted": False, and consume the parked _billed_unaccounted entry (settle with committing=True), or a refused or
length-stopped reply is booked twice.

## Plan for agent/turn_finalizer.py (read, not applied)
- Imports: keep served_slot and upstream's review_signals.
- render_exit_explanation: put the fork's "classified cause, else the agent itself" choice in it, so evidence copy runs.
- _persist_step: upstream's logic (saved, flush_pending_moa_usage, changed cause) inside the fork's _tail.step timers.
- output_hooks: fork timer around the upstream call with the two review_due arguments, plus upstream's else branch.
- Leftover steer: take upstream's _settle_leftover_steer, drop the inline drain. OPEN: settle_turn_end_steer in
  agent/interrupt_control.py (still conflicted, not ours) must also set _steer_closed, or the fork's
  close-under-the-drain-lock (t_2b16f0e6) is lost. Its _settle_turn_end_steer was not read yet.
- on_session_end: keep emit_session_end; call mark_turn_finished first and pass turn_failure_fields through.
- OPEN, double emission: upstream's observe_turn_completion (agent/turn_observer_lifecycle.py, wraps the loop in
  conversation_loop) and the fork's emit_unfinalized_session_end (called in turn_facade) both fire on_session_end for
  an early return. Exactly one must. Idea: have the observer call the fork's emitter, which is idempotent per turn id.
  Compare tests/agent/test_turn_observer_lifecycle.py, tests/agent/test_turn_end_failure_class.py and
  tests/run_agent/test_unfinalized_turn_session_end.py first.

## Hint for agent/conversation_loop.py
Lane 44's comment on the card: update_system_prompt keeps static_prefix_len; use turn_usage.queue_usage for the
unaccepted billed call.
