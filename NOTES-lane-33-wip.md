# Lane 33 WIP (t_35cc7b7f). Delete this file and lane-33-wip-tools/ before the final commit on parity/s3/lane-33.

Base 3307790714c3, upstream 8868ca718caa, conflict fingerprint matched (cfc9b604...).
Plain commit on the base; it does not import on its own (upstream's side arrives with the merge).

## Tests run: NONE
No test venv was built. Only py_compile on the six files below. Nothing here is proven by a test.

## Done (1 of the 11 lane files)
- agent/agent_runtime_helpers.py: all conflicts resolved, compiles. Read as a diff against upstream only.

## Edited outside the conflict list
session_rules/turns.py is in this lane's extra_edits. The other four were UNOWNED in the manifest when checked: list
them as extra edits in the handoff.
- session_rules/turns.py: merged user rows rebuild api_content from each part's sent bytes (fork t_91b6a4c4, t_ae6fca17)
- session_rules/recovery.py: kanban_terminal_required is a provisional finish reason; new unanswered_duplicate_calls
- session_rules/tool_result_order.py: count-based duplicate ids ([X, X] with one result keeps one call; surplus result dropped)
- agent/agent_runtime_credentials.py: uses _swap_installed, so a SwapOutcome refusal is not read as swapped
- agent/fallback_wiring.py: restore_allowed compares _rate_limited_until on hermes_time.deadline_clock().
  Lane 14's wip makes the same edit (different import position): keep one.

## Left (10 files, all still conflicted)
agent/agent_init.py, agent/session_persistence.py, run_agent.py, agent/native_compaction.py, tests/agent/conftest.py,
tests/agent/test_primary_runtime_restore.py, tests/agent/test_run_agent.py, tests/agent/test_run_agent_interrupt_hook.py,
tests/agent/test_session_activity_persist.py, tests/agent/test_setup_beat_card_round.py
(test_run_agent.py and test_run_agent_interrupt_hook.py have two index stages: read their manifest notes.)
Then: re-read the full card body, manifest entry lanes[32] and brief (lines 28-607 not read), run tests, one commit.

## Findings for session_persistence.py (read, not written)
- Keep upstream's store path (agent_interface -> store.messages.append_batch) and carry the fork's row-id capture,
  superseded-turn gate, pending user rewrite, interrupt_close re-persist, timed() laps and platform id override into it.
- Row ids: upstream's outcomes carry _row_id per row, which replaces row_ids_out on the store path.
- Lane 23 wip adds recompute_last_active to append_batch, and display_metadata_patch to set_message_api_content and
  set_user_message_content. Lane 08 wip adds store.fork (update_message_finish_reason, active_user_row_by_message_uid).
  Both are wip: re-check the names on their final branches.
- Fork _db_flush_repersist_in_place calls set_message_api_content(session, row_id, sent) with no api_content argument,
  but the method requires it, and its SQL only matches role='user'. So the tool-row write looks like it raises
  TypeError and is only logged. Not run. tests/run_agent/test_steer_persist_cross_turn_prefix.py covers the area.
- _db_flush_store_uids became _db_flush_uid_sets (returns two sets); no caller outside the file.
- agent/route_identity.py imports write_user_row_content, _persisted_content_projection, _persist_lock and
  durable_user_row_content from this file: keep those names.

## Findings for run_agent.py (read, not written)
- Keep SwapOutcome, _close_delegated_child, _shutdown_context_engine (registry row 53), the usage-unknown latch reset,
  card masking, turn_user_at, begin_tool_batch and the extra delegate_task arguments; take upstream's module moves.
- Tests patch run_agent.OpenAI (46 hits), cleanup_vm, cleanup_browser, _set_interrupt, jittered_backoff.
- _set_tool_guardrail_halt: the fork records on `not decision.allows_execution`; upstream adds action "steer".

## native_compaction.py
One docstring hunk. The merged code follows upstream (official Codex OAuth tries every model), so take upstream's text.

## Tools
lane-33-wip-tools/: res.py (hunk resolver), r_arh.py (the 21 choices for agent_runtime_helpers.py; it reads a diff3
copy at d3/<file>), r_rules.py (edits to the other files; does not include the tool_result_order.py and
unanswered_duplicate_calls edits, take those from this commit), who.py (file -> lane).
