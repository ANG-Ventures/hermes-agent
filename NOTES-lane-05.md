# Parity s3 lane 05 (t_c433a423): WIP notes. Do not carry this file into parity/s3/lane-05.

State: all 14 lane files are resolved (no conflict markers, all py_compile). NO TEST HAS RUN.
`import gateway.run` has not succeeded yet in a scaffolded tree, so nothing here is proven at run time.

## Files resolved (untested)
gateway/slash_commands.py, slash_commands_session.py, slash_commands_model.py, slash_commands_status.py,
slash_commands_goals.py, slash_access.py; hermes_cli/commands.py, commands_platforms.py;
tests/gateway/test_fast_command.py, test_branch_thread_command.py, test_channel_overrides.py,
test_usage_command.py; tests/hermes_cli/test_branch_command.py, test_commands.py

## Files left to resolve
None.

## Work left
1. Get a tree that imports. The brief's scaffold (upstream's side everywhere) fails at gateway/session_execution.py:
   `provider_routing_agent_kwargs` is missing from gateway/run_config_loaders.py (lane 32, fork name).
   Filling the other conflicted gateway files with `git merge-file --ours` got further, then failed in
   gateway/response_filters.py on INTERNAL_NOTIFICATION_DISPLAY_KIND. Mixing sides per file was in progress.
2. Run the 6 lane test files, then tests naming these modules: compress, merge, undo/redo, reset, model, stop,
   status, reasoning, goals. On a 256-thread host limit runs to 16 cores (operator note).
3. Write the /stop test R3-5 asks for (background units and processes keep running), if none covers it.
4. Check the registry rows 17, 18, 19, 20, 26, 50, 57.
5. Write docs/sync/review/ledger-20261222-s3/lane-05.md and lane-05.json (resolved, deleted, extra_edits, followups).
6. One commit on 3307790714c, subject `parity s3 lane 05 (t_c433a423): ...`, pushed as parity/s3/lane-05.

## Decisions to review
- Fork copies in slash_commands.py shadow the mixins with no conflict marker. Removed there: /status, /reasoning,
  _resolve_context_figures, _cleanup_old_agent_for_reset; their fork deltas moved into the status and model mixins.
  Still shadowing on purpose: /undo, /reset, /compress inner, /usage. /model (locked) is also the fork's copy.
- /compress inner keeps the fork's reporting and now uses upstream's _persist_manual_compression, hand_over,
  codex app-server path and viewer notice.
- /usage keeps the fork's multi-subscription block and last-turn card, behind upstream's private_account_usage gate.
- /merge and /branch use self.persistence. /merge lists sessions through /resume's own listing.
- /branch stores _branch_point_len = len(copied rows) after without_projected_orphans, not len(history).
- _undo_tail_suffix reads through persistence and imports private helpers from hermes_undo.py.

## FOLLOWUP for other lanes
- persistence/ usage store (lane 44): needs async-reachable `usage.get_last_turn_usage(session_id)`. Upstream has none.
  Until then /usage silently shows no persisted last-turn card; test_usage_command.py mocks the method.
- gateway/run_config_loaders.py (lane 32): keep `provider_routing_agent_kwargs`.
- gateway/run.py (lane 32): keep _persisted_session_route_identity, _session_model_override_unavailable,
  _persist_session_model_override, _apply_session_model_override_in_memory, _reresolve_model_override_credentials,
  _set_session_model_override, _announce_switch, _resolved_effort_label, _reasoning_effort_label,
  _resolve_fixed_overhead, _resolve_live_session_route, _configured_route_identity, _session_service_tiers_path,
  _mark_user_stopped, _override_target_just_changed.
- gateway/run_agent_cache.py (lane 32): keep _inherit_branch_context_pin, _draining_turns.
- hermes_undo.py (listed in no lane): still built on SessionDB.
