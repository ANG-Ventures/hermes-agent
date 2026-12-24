# Slice 3, lane 49 (subagent-spawn), card t_04303a26

Base 3307790714c3, theirs 8868ca718caa, merge fingerprint cfc9b604f4d8 (matches the brief). The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `agent/subagents/spawn.py` | fork's builder, `_run_single_child` supervisor and `delegate_task`, on upstream's module layout; upstream's behaviour changes put in one by one | ruling R3-7; the fork's supervisor (late completion, steer ledger, teardown door, restart recovery) has no upstream equivalent | large file; the run-time half is only as proven as the test table says |
| `agent/subagents/child_run.py` | upstream, plus `DETACHED_FROM_PARENT_TURN`, the QoS hook, the interrupt message and the parent-row-gone fix | small fork delta | upstream's `_ChildRun` stays importable; the fork's dispatch does not run it |
| `agent/subagents/registry.py` | upstream, plus `live_subagent_agents`, `EXPLICIT_STOP_PREFIX` stamp (both stop marks are set) | small fork delta | none known |
| `agent/subagents/config.py` | upstream, plus the fork's knobs and the iteration cap | R3-2 | see OPERATOR-DECISION 2 |
| `agent/subagents/progress.py` | upstream, plus the iteration cap note | small fork delta | none known |
| `tools/openrouter_client.py` | KEPT as the fork has it | lane 50 asked for it; `tools/mixture_of_agents_tool.py` imports it and upstream has no new home | the commit shows no diff for it (the base already has the file); the assembler must not take upstream's delete |
| `tools/delegate_task_tool.py` | upstream's new file with the fork's schema and description | the model-facing schema is the fork's (`role`, group fields, #1541) | none known |
| `tools/{async_delegation_kanban,delegate_detached,delegate_pool_placement,delegate_tool_admission,delegate_tool_fork,delegate_tool_routing,delegation_unit_worker}.py` | repointed to the new modules | broken importers of this lane | `delegate_tool_fork.py` keeps the logger name `tools.delegate_tool` |
| `tests/tools/test_delegate_interrupted_partial_output.py` | deleted; the fork's one changed assertion is in `tests/agent/subagents/test_delegate_interrupted_partial_output.py` | upstream moved the file | none |
| the 7 conflicted test files | union: fork cases kept, imports and patch targets moved | brief, Tests row | see dropped tests |
| 77 more test files (`extra_edits`) | old module paths repointed; a few patch targets follow the owner module | this lane's `broken_test_importers`, plus 4 files nobody owns: `test_delegate_build_children_cleanup.py`, `test_delegate_interrupted_partial_output.py` (new path), `test_delegate_teardown_door.py`, `test_delegation_recovery_diagnostics.py` | none known |

Dropped tests (subject gone upstream): `test_env_var_honored_uncapped` and `test_env_floor_clears_every_heartbeat` (upstream removed the
`DELEGATION_MAX_CONCURRENT_CHILDREN` and `DELEGATION_CHILD_TIMEOUT_SECONDS` environment fallbacks), `test_load_config_falls_back_to_cli_config_when_persistent_load_fails`
and `test_load_config_prefers_cli_config_when_user_config_ignored` (upstream's loader has no `cli.CLI_CONFIG` fallback), and the
`batch.py` row of `test_production_callers_pass_the_bound` (batch.py leaves the bound to `background._max_async`, same config knob).
Changed expectation: a direct endpoint on another origin without a key now resolves to `no-key-required` instead of inheriting the parent's key (upstream's rule).

## Fork behaviour carried, and its guard

- Parent row gone: a detached or recovered child still runs (integration cc49becc341, from tools/delegate_tool_child_run.py). In `child_run._reserve_child_transcript`; the storage interface wraps the sqlite error, so the check reads `exc.__cause__` (measured: `PermanentStoreError` from `IntegrityError`). Guard: the case added to `tests/tools/test_delegate_transcript_readiness.py` on the integration branch, not in this base.
- The other fixes the card names (one delivery attempt per process, redaction per JSON leaf) are in lane 06's files.
- Late completion, steer ledger, `timed_out_running`: `tests/tools/test_delegate_timed_out_running.py`, `test_delegate_late_round2.py`, `test_delegate_late_join_bound.py` (green here).
- Restart recovery and durable background spec (#1104): `tests/tools/test_delegate_restart_recovery.py`, `test_delegate_detached.py` (green here).
- Tier re-gate (#1523): `tests/tools/test_delegate_tier_regate.py` (green here).
- Delegation opt-in by `role` (#1541): `tests/tools/test_delegate_leaf_default_role.py`, `test_delegate_depth_prompt.py` (green here).
- Iteration cap and its note: `tests/tools/test_delegate_child_iteration_cap_note.py` (green here).
- Prefix-cache route gate: `tests/agent/subagents/test_delegate_prefix_cache_gate.py` (green here).
- Sign grant: `tests/tools/test_delegate_sign_grant_close.py` (green here), `test_delegate_sign_grant.py` (blocked by lane 33).
- Hidden task fields and group schema: `tests/tools/test_delegate_group_schema.py` (green here).
- `_cfg()` is gone upstream: `delegate_pool_placement.mode()` imported it inside a try, so pool placement would have read `off` with no error. Now `_load_config`. Guard: `tests/tools/test_delegate_pool_placement.py` (lane 45, see FOLLOWUP).

Upstream behaviour put into the fork's dispatch: transcript paths hidden from an isolated terminal (`show_transcript_paths`; `tests/tools/test_delegation_recovery_diagnostics.py`
was red without it), a child whose post-build setup fails is released with its siblings, a refused call with a colliding id leaves the other call's manifest alone (same test file), duplicate waiting spawns refused, `request_id` receipts, `action='continue'`.

NO-GUARD: `registry.live_subagent_agents` has no test that names it.
NO-GUARD: in the fork's `_delegate_task_impl`, the release of a child whose tier pin fails. The cleanup test covers `_build_children`, not this path.
NO-GUARD: `auto_resume.refuse_waiting_duplicates` on the fork's dispatch (upstream's tests are red on the mock parent, see FOLLOWUP).

## Registry features

- Row 41, delegation `fallback_providers: auto` / pinned-child chain: kept in `agent/subagents/config.py::_resolve_child_fallback_chain`. `tests/fork_canaries/test_fork_canary_delegation_fallback_contract.py` 20 passed, `tests/agent/subagents/test_delegate_fallback_matrix.py` 29 passed.

## Moved functions

`_build_top_level_description`, `_DESCRIPTION_DELIVERY`, `_DESCRIPTION_HEAD`, `DELEGATE_TASK_SCHEMA`, `_model_background_value`: all in `tools/delegate_task_tool.py` with the fork's text. `_current_key` stays in `tools/openrouter_client.py`.

Names gone: `_build_tasks_param_description` (folded into the schema overrides), `_start_heartbeat` (upstream's `_Heartbeat`), `_cfg` (upstream's `_load_config`), and upstream's `spawn._spawn` (its body is the fork's `_delegate_task_impl`).

## Follow-ups

FOLLOWUP: `tests/tools/test_delegate_late_completion.py` (lane 06): every `monkeypatch.setattr(delegate_tool|dt, "_get_child_timeout", X)` becomes `monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", X)`. spawn.py reads its run knobs (`_get_child_timeout`, `_get_subagent_approval_callback`, `_get_worktree_isolation`, `_HEARTBEAT_*`) through child_run, where upstream's tests patch them. With this edit the file passed here.
FOLLOWUP: `tests/tools/test_delegate_sign_grant_background.py` (lane 06): `from agent.subagents.spawn import _model_background_value` becomes `from tools.delegate_task_tool import _model_background_value`. With this edit the file passed here.
FOLLOWUP: `tests/tools/test_delegate_admission_rejection.py` (lane 06): `monkeypatch.setattr(dt, "_load_config", lambda: {})` becomes `monkeypatch.setattr("agent.subagents.config._load_config", lambda: {})`. With this edit 14 of 16 passed here; the other 2 open a second `hermes_state.SessionDB` path (R3-1).
FOLLOWUP: `tests/tools/test_delegate_pool_placement.py` (lane 45): `tools.terminal_tool_lifecycle` becomes `terminal_backends.lifecycle`, `tools.delegate_tool` becomes `agent.subagents.spawn` (lines 45, 69, 244, 260, 274, 286), and the schema test at line 286 reads `tools.delegate_task_tool`. This is the only guard of `tools/delegate_pool_placement.py`.
FOLLOWUP: `run_agent.py` (lane 33) must keep `SwapOutcome` (agent/subagents/spawn.py line 2627 and agent/client_lifecycle.py import it).
FOLLOWUP: `run_agent.py` (lane 33) must keep `_close_delegated_child`, called from `_close_active_children`: it routes a delegated child to `child._owner_teardown`. Without it a parent close closes a child with a live turn: 27 cases of `tests/tools/test_delegate_child_lifecycle.py` go red (`I2: close() with 1 live turn(s)`).
FOLLOWUP: `run_agent.py::_dispatch_delegate_task` (lane 33) must forward `inherit_context`, `inherit_mode` and the other fork arguments to `delegate_task`, and pass upstream's `request_id`. `tests/tools/test_boomerang_inherit_context.py` (2 cases) names a dropped argument.
FOLLOWUP: `agent/tool_executor.py` (lane 38) must keep `_touch_heartbeat` and `_heartbeat_touch_fn`, and the activity summary its `last_progress_event_ts` key: the hung-child reaper in spawn.py reads it. Guard: `tests/tools/test_delegate_hung_child.py` (6 cases).
FOLLOWUP: `agent/route_snapshot.py` line 28 (lane 50): `tools.delegate_tool_config` becomes `agent.subagents.config` (26 failures below name it).
FOLLOWUP: `gateway/kanban_boomerang_wake.py` lines 3488, 3517, 3602, 3700 (lane 50): `tools.delegate_tool` becomes `agent.subagents.spawn`, `tools.delegate_tool_registry` becomes `agent.subagents.registry`. Lane 50 said on the card that it does this.
FOLLOWUP: Upstream tests with a bare `MagicMock()` parent (`tests/tools/test_delegate_auto_resume*.py`, `test_delegate_continue.py`, `test_delegate_resumable*.py`, `test_delegate_manual_continue_stop.py`, `tests/agent/subagents/test_delegate_resumable_sweep_storage.py`, `test_delegate_iteration_budget_default.py`; nobody owns them): 113 failures `cannot pickle '_queue.SimpleQueue'`. `_build_child_agent` deep-copies the parent's fallback chain and routing filters for the durable route (fork behaviour, kept). The mock parents need `_fallback_chain = None` and `providers_allowed`, `providers_ignored`, `providers_order`, `provider_sort`, `provider_require_parameters`, `provider_data_collection` set to None, as `tests/tools/test_delegate.py::_make_mock_parent` does. Repair wave.
FOLLOWUP: `tests/agent/subagents/test_dispatch_request_identity.py` (nobody owns it): its fixture patches `agent.subagents.batch._hand_off`, which the fork's whole-function dispatch does not call. `request_id` is wired (`delegate_task` calls `dispatch_receipts.admit`). The fixture needs to patch `agent.subagents.background.dispatch_async_delegation_batch`. Until then 13 cases are red and the receipt path is NOT proven on the fork's dispatch. Repair wave.
FOLLOWUP: `tests/tools/test_delegation_unit_worker.py::test_custom_base_url_env_on_the_parent_url_never_sends_the_config_endpoints_key` (this lane's test, left as it is): the refusal it guards still passes; only its last line, the premise that the main resolver binds endpoint A's key to URL B, is no longer true (`hermes_cli/runtime_provider.py` now answers `no-key-required`). Confirm on the assembled tree, then drop the premise lines 725 to 727.
FOLLOWUP: `docs/sync/fork-features.json`: delegation rows that name `tools/delegate_tool.py` move to `agent/subagents/spawn.py` (schema half: `tools/delegate_task_tool.py`); `tools/delegate_tool_{config,registry,child_run,progress}.py` move to `agent/subagents/{config,registry,child_run,progress}.py` (verification lane).

## Decisions for the operator

OPERATOR-DECISION: 1. The fork's whole-function dispatch stays and upstream's `_Batch` / `_run_batch` stays importable beside it (R07-delegate POLICY-DIVERGENCE). Two dispatchers in one package is a standing cost: this lane found one upstream gate missing from the fork's copy only because a test went red. Default taken: keep the fork's. Known difference: upstream stops a stale child and reports `timeout`; the fork leaves that to its hung-child reaper.
OPERATOR-DECISION: 2. An unset `delegation.max_iterations` keeps the fork's cap of 250 (R3-2). `hermes_cli/config_defaults.py` and the config migration that turns 250 into None belong to another lane; if they write an explicit value, that value wins over this default.
OPERATOR-DECISION: 3. The two `DELEGATION_*` environment fallbacks are gone with upstream. No caller in the fork's code sets them; the docs pages under `website/` still name them.

## Checks

- Conflict markers (all four tokens): 0 in 97 files. Every `.py` compiles. No data files in this lane.
- ruff F821 (undefined names) on the same files: 0, apart from `unittest` at line 322 of `test_delegate_fallback_matrix.py`, which the fork's file has too (`__main__` block).
- Every in-repo name my product files import exists in the test tree, except `run_agent.SwapOutcome` (lane 33, FOLLOWUP).
- Duplicate function or test names inside a file: 0 new.
- Function names against both sides (`names` includes module constants and methods):

```
## agent/subagents/spawn.py names 127 | upstream 20 missing: ['_spawn'] | fork 149 missing here: {'DEFAULT_MAX_ITERATIONS': ['config.py'], '_HEARTBEAT_INTERVAL': ['child_run.py'], '_HEARTBEAT_STALE_CYCLES_IDLE': ['child_run.py'], '_HEARTBEAT_STALE_CYCLES_IN_TOOL': ['child_run.py'], '_STALE_RESULT_GRACE_SECONDS': ['child_run.py'], 'check_delegate_requirements': ['delegate_task_tool.py'], '_settle_refused_transcripts': ['batch.py'], '_build_top_level_description': ['delegate_task_tool.py'], '_DESCRIPTION_DELIVERY': ['delegate_task_tool.py'], '_ONESHOT_DESCRIPTION_DELIVERY': ['delegate_task_tool.py'], '_DESCRIPTION_HEAD': ['delegate_task_tool.py'], '_DESCRIPTION_TAIL': ['delegate_task_tool.py'], '_build_tasks_param_description': 'GONE', '_ROLE_PARAM_DESCRIPTION': ['delegate_task_tool.py'], '_build_role_param_description': ['delegate_task_tool.py'], '_build_dynamic_schema_overrides': ['delegate_task_tool.py'], '_p': ['delegate_task_tool.py'], 'DELEGATE_TASK_SCHEMA': ['delegate_task_tool.py'], '_LIVE_CONTROL_PARAMS': ['delegate_task_tool.py'], 'oneshot_delegate_function': ['delegate_task_tool.py'], 'session_joins_delegation': ['delegate_task_tool.py'], 'adopt_session_delegation_mode': ['delegate_task_tool.py'], '_model_background_value': ['delegate_task_tool.py'], '_parent_receives_later_result': ['delegate_task_tool.py'], '_MODEL_HIDDEN_TASK_FIELDS': ['delegate_task_tool.py'], '_strip_model_hidden_task_fields': ['delegate_task_tool.py']}
## tools/delegate_task_tool.py names 21 | upstream 18 missing: [] | fork 149 missing here: see spawn row
## agent/subagents/child_run.py names 71 | upstream 67 missing: [] | fork 57 missing here: {'_start_heartbeat': 'GONE'}
## agent/subagents/registry.py names 38 | upstream 34 missing: [] | fork 30 missing here: {}
## agent/subagents/config.py names 58 | upstream 54 missing: [] | fork 54 missing here: {'_cfg': 'GONE'}
## agent/subagents/progress.py names 48 | upstream 45 missing: [] | fork 46 missing here: {}
deleted tests/tools/test_delegate_interrupted_partial_output.py
files 100
```

## Tests

Run once per file, one process each, on msa2-2 (32 threads), Python 3.14. The tree was NOT the assembled one: my files, the other lanes' pushed branches laid over it,
upstream's side for the rest, and 6 local stand-ins for names other lanes had not carried yet. So a green row is evidence, not proof, and the class of a red row
comes from its error text, not from a rerun on the final tree. 162 files: 85 green, 77 not green. The repair wave has to run all of them again.

Not green:

| File | Result | Class |
|---|---|---|
| `tests/agent/subagents/test_delegate_cron_sync_fallback.py` | 1 failed | import blocked by another lane's file; other lane: 33/38 (session_persistence, conversation_loop) |
| `tests/agent/subagents/test_delegate_iteration_budget_default.py` | 4 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/agent/subagents/test_delegate_named_provider_keys.py` | 3 failed, 17 passed, 1 warning | environment: optional package not installed; import blocked by another lane's file |
| `tests/agent/subagents/test_delegate_resumable_sweep_storage.py` | 4 failed, 4 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/agent/subagents/test_delegate_sibling_cache.py` | 9 failed, 2 passed, 1 warning | other lane: 33/38 (session_persistence, conversation_loop); import blocked by another lane's file |
| `tests/agent/subagents/test_delegate_stall_stop_is_failure.py` | 1 failed, 4 passed, 1 warning | policy divergence: the fork's heartbeat never stops a stale child (its hung-child reaper does), see OPERATOR-DECISION 1 |
| `tests/agent/subagents/test_dispatch_request_identity.py` | 13 failed, 3 passed, 1 warning | stale fixture on the fork dispatch, see FOLLOWUP |
| `tests/agent/subagents/test_subagent_worktree.py` | 2 failed, 14 passed | archive of a dirty worktree failed; subagent worktree module is not this lane's; cause not traced |
| `tests/agent/test_failed_turn_notice_fork_child.py` | 2 failed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/agent/test_persistent_reasoning.py` | 2 failed, 27 passed, 1 warning | other lane: `persistent` is in the effort list (reasoning config) |
| `tests/agent/test_route_note_ingest.py` | 42 failed, 25 passed, 5 warnings | import blocked by another lane's file; other lane: 33/38 (session_persistence, conversation_loop) |
| `tests/agent/test_subagent_lifecycle.py` | 2 failed, 13 passed, 1 warning | import blocked by another lane's file; other lane: 38 (agent/turn_finalizer.py) |
| `tests/agent/test_turn_log_session_tag_scope.py` | 1 failed, 5 passed, 1 warning | log line missing on the wake-fork path (gateway); cause not traced |
| `tests/gateway/test_boomerang_wake_child_detached.py` | 6 failed, 2 passed, 1 warning, 7 errors | import blocked by another lane's file; other lane: gateway session store |
| `tests/gateway/test_gateway_delegation_mode.py` | 15 failed, 5 passed, 1 warning | import blocked by another lane's file; other lane: 33/38 (session_persistence, conversation_loop) |
| `tests/gateway/test_kanban_boomerang_wake_dispatch.py` | 1 warning, 60 errors | other lane: gateway session store |
| `tests/gateway/test_kanban_wake_child_hook_pass.py` | 14 failed, 1 warning, 10 errors | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/gateway/test_kanban_wake_child_route.py` | 16 failed, 49 passed, 1 warning, 25 errors | import blocked by another lane's file; other lane: gateway session store |
| `tests/gateway/test_shutdown_abandoned_turn_blackbox.py` | 1 failed, 4 passed, 1 warning, 27 errors | stale test: old session store (R3-1); import blocked by another lane's file |
| `tests/gateway/test_steer_skips_boomerang_wake_child.py` | 4 failed, 1 warning | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/integration/test_boomerang_auto_routing.py` | 1 warning, 4 errors | other lane: 35 (agent/turn_recovery.py) |
| `tests/integration/test_boomerang_parent_routing_http.py` | 1 warning, 12 errors | other lane: 35 (agent/turn_recovery.py) |
| `tests/test_one_bound_per_limit.py` | 2 failed, 16 passed, 1 warning | 2 cases: the default async bound and the cron cap failure; upstream reads the bound inside background.py (lane 06); not traced further |
| `tests/tools/test_async_delegation_kanban_runtime.py` | 1 failed, 103 passed, 1 warning | stale test: patches a name upstream moved or an old store handle |
| `tests/tools/test_boomerang_busy_parent_fork.py` | 22 failed, 6 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_boomerang_fingerprint_routing.py` | 1 warning, 7 errors | other lane: 35 (agent/turn_recovery.py) |
| `tests/tools/test_boomerang_fork_openai_seat.py` | 48 failed, 5 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_boomerang_fork_permissions.py` | 26 failed, 8 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_boomerang_inherit_context.py` | 4 failed, 7 passed, 1 warning | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/tools/test_boomerang_parent_routing.py` | 21 failed, 13 passed, 3 warnings | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/tools/test_delegate_admission_rejection.py` | 2 passed, 14 errors | other lane: 06 owns the test, see FOLLOWUP |
| `tests/tools/test_delegate_auto_resume.py` | 5 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_auto_resume_parent_wins.py` | 13 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_auto_resume_route.py` | 8 failed, 1 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_auto_resume_silent.py` | 43 failed, 2 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_child_cwd.py` | 3 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_child_lifecycle.py` | 27 failed, 19 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_child_shell_state.py` | 12 errors | import blocked by another lane's file; other lane: 37/27/48 (shell, process registry) |
| `tests/tools/test_delegate_continue.py` | 12 failed, 6 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_detached_safety.py` | 2 failed, 45 passed, 1 skipped, 1 warning | stale test: patches a name upstream moved or an old store handle |
| `tests/tools/test_delegate_firepower_guard.py` | 4 failed, 16 passed, 1 warning | other lane: 33 (run_agent.py does not forward the fork's route arguments) |
| `tests/tools/test_delegate_gateway_inline.py` | 1 failed, 8 passed, 1 warning | dispatch refused, likely 33 (agent dispatch); not traced |
| `tests/tools/test_delegate_hung_child.py` | 6 failed, 17 passed, 1 warning | other lane: 38 (agent/tool_executor.py); import blocked by another lane's file |
| `tests/tools/test_delegate_late_completion.py` | 9 failed | other lane: 06 owns the test, see FOLLOWUP |
| `tests/tools/test_delegate_manual_continue_stop.py` | 8 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_pool_placement.py` | 2 failed, 1 passed, 13 errors | import blocked by another lane's file; other lane: 45 (test import) |
| `tests/tools/test_delegate_recovery_refuses_legacy_fold.py` | 1 failed, 4 passed, 1 warning | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/tools/test_delegate_resumable.py` | 7 failed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_resumable_claims.py` | 11 failed, 2 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_resumable_pins.py` | 4 failed, 3 passed, 1 warning | stale test: MagicMock parent, see FOLLOWUP |
| `tests/tools/test_delegate_retired_model_rewrite.py` | 1 failed, 19 passed, 1 warning | other lane: 33 (`force_model` not forwarded) |
| `tests/tools/test_delegate_round5_findings.py` | 3 failed, 4 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_round6_findings.py` | 1 failed, 6 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_round7_findings.py` | 5 failed, 9 passed, 1 warning | import blocked by another lane's file; other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_sibling_shell_isolation.py` | 50 failed, 6 passed | import blocked by another lane's file; other lane: 37/27/48 (shell, process registry) |
| `tests/tools/test_delegate_sign_grant.py` | 12 failed, 30 passed, 1 warning | other lane: 33 (run_agent.py); import blocked by another lane's file |
| `tests/tools/test_delegate_sign_grant_background.py` | 16 failed, 17 passed, 1 warning | import blocked by another lane's file; other lane: 06 owns the test, see FOLLOWUP |
| `tests/tools/test_delegate_teardown_door.py` | 2 failed, 2 passed | red on the base too; fixed on the integration branch |
| `tests/tools/test_delegate_tool_fork_entrypoint.py` | 2 failed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_tool_fork_evidence.py` | 3 failed, 1 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_tool_fork_mode.py` | 16 failed, 22 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegate_tool_fork_pin.py` | 9 failed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_delegation_backends.py` | 1 failed, 17 passed | upstream expects an automatic orchestrator toolset; the fork's is opt-in (#1541) |
| `tests/tools/test_delegation_unit_worker.py` | 1 failed, 39 passed, 1 warning | stale premise line; the guarded refusal passes, see FOLLOWUP |
| `tests/tools/test_fork_all_claude_lanes.py` | 1 failed, 55 passed, 1 skipped | refusal log line not found; cause not traced |
| `tests/tools/test_fork_bridge_lanes.py` | 11 failed, 17 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_fork_bridge_seed_refused.py` | 10 failed, 11 passed, 1 warning | other lane: 35 (agent/turn_recovery.py) |
| `tests/tools/test_fork_direct_api_lanes.py` | 49 failed, 17 passed, 1 warning | other lane: 33 (run_agent.py); environment: optional package not installed |
| `tests/tools/test_fork_elr_restart_and_apx_name.py` | 2 failed, 8 passed, 1 warning | other lane: 33 (run_agent.py) |
| `tests/tools/test_fork_pin_kept_until_served.py` | 18 failed, 1 passed, 1 warning | import blocked by another lane's file; environment: optional package not installed |
| `tests/tools/test_fork_pin_quota_next_seat.py` | 11 failed, 3 passed, 1 warning | import blocked by another lane's file; environment: optional package not installed |
| `tests/tools/test_fork_refusal_contract.py` | 1 failed, 13 passed, 1 warning | import blocked by another lane's file; other lane: 50 (route_snapshot.py, kanban_boomerang_wake.py) |
| `tests/tools/test_fork_turn_prefix.py` | 32 failed, 1 warning | stale test: old session store (R3-1); other lane: 33 (run_agent.py) |
| `tests/tools/test_subagent_process_handoff.py` | 2 failed, 2 passed, 1 warning | other lane: gateway session store |
| `tests/acp_adapter/test_acp_delegate_inline.py` | 1 error | import blocked by another lane's file |
| `tests/agent/test_model_slot_alias_contract.py` | 1 error | import blocked by another lane's file |
| `tests/golden/tool_gate/runner.py` | no tests ran | not a test module |

Green: `tests/agent/subagents/test_async_delegation_client_ledger.py` (1), `tests/agent/subagents/test_async_delegation_fd_leak.py` (3), `tests/agent/subagents/test_async_delegation_requeue.py` (4), `tests/agent/subagents/test_async_delegation_worker_routing.py` (3), `tests/agent/subagents/test_delegate_admission_failure.py` (17), `tests/agent/subagents/test_delegate_batch_tag.py` (4), `tests/agent/subagents/test_delegate_batch_validation.py` (11), `tests/agent/subagents/test_delegate_build_children_cleanup.py` (3), `tests/agent/subagents/test_delegate_capability_inheritance.py` (5), `tests/agent/subagents/test_delegate_check_receipts.py` (28), `tests/agent/subagents/test_delegate_child_cache_ttl.py` (28), `tests/agent/subagents/test_delegate_child_compression_cap.py` (3), `tests/agent/subagents/test_delegate_child_exception_log.py` (1), `tests/agent/subagents/test_delegate_child_transcript_release.py` (2), `tests/agent/subagents/test_delegate_combined_delegation_id.py` (4), `tests/agent/subagents/test_delegate_completion_model.py` (1), `tests/agent/subagents/test_delegate_cost_footer.py` (4), `tests/agent/subagents/test_delegate_external_provider.py` (2), `tests/agent/subagents/test_delegate_failure_copy.py` (3), `tests/agent/subagents/test_delegate_fallback_matrix.py` (29), `tests/agent/subagents/test_delegate_interrupted_partial_output.py` (2), `tests/agent/subagents/test_delegate_late_child_inherits_stop.py` (3), `tests/agent/subagents/test_delegate_liveness_timeout.py` (2), `tests/agent/subagents/test_delegate_parallel_interrupt_join.py` (2), `tests/agent/subagents/test_delegate_prefix_cache_gate.py` (5), `tests/agent/subagents/test_delegate_request_overrides.py` (12), `tests/agent/subagents/test_delegate_resumable_fresh_pins.py` (2), `tests/agent/subagents/test_delegate_stale_heartbeat_collect.py` (1), `tests/agent/subagents/test_delegate_stale_wait_release.py` (2), `tests/agent/subagents/test_delegate_subagent_timeout_diagnostic.py` (4), `tests/agent/subagents/test_delegate_summary_budget.py` (6), `tests/agent/subagents/test_delegate_sync_failure_echo_policy.py` (1), `tests/agent/subagents/test_delegate_tool_sessions.py` (3), `tests/agent/subagents/test_delegate_toolset_scope.py` (2), `tests/agent/subagents/test_delegate_transcript_readiness.py` (3), `tests/agent/subagents/test_delegation_live_log.py` (22), `tests/agent/subagents/test_delegation_provider_selection.py` (2), `tests/agent/subagents/test_delegation_route_fields.py` (15), `tests/agent/subagents/test_effect_occurrences.py` (2), `tests/agent/subagents/test_resume_effect_fence.py` (10), `tests/agent/subagents/test_resume_fence_owner_after_compression.py` (1), `tests/agent/subagents/test_subagent_steer.py` (27), `tests/agent/subagents/test_timeout_transport_drain.py` (3), `tests/fork_canaries/test_fork_canary_delegation_fallback_contract.py` (20), `tests/gateway/test_boomerang_cold_parent_provider_routing.py` (5), `tests/gateway/test_inflight_tool_status.py` (21), `tests/hermes_cli/test_kanban_model_override_validation.py` (17), `tests/hermes_cli/test_model_alias_entry_points.py` (27), `tests/hermes_cli/test_mythos_flagship_parity.py` (45), `tests/tools/test_cron_subagent_session.py` (5), `tests/tools/test_delegate.py` (174), `tests/tools/test_delegate_apiserver_background.py` (4), `tests/tools/test_delegate_background_admission.py` (12), `tests/tools/test_delegate_blackbox_attr.py` (2), `tests/tools/test_delegate_capacity_interrupt.py` (16), `tests/tools/test_delegate_child_iteration_cap_note.py` (5), `tests/tools/test_delegate_child_timeout_floor.py` (7), `tests/tools/test_delegate_composite_toolsets.py` (6), `tests/tools/test_delegate_control_actions.py` (34), `tests/tools/test_delegate_depth_prompt.py` (12), `tests/tools/test_delegate_detached.py` (15), `tests/tools/test_delegate_failed_return_reaps.py` (10), `tests/tools/test_delegate_forced_sync_timed_out_note.py` (2), `tests/tools/test_delegate_group_schema.py` (4), `tests/tools/test_delegate_images.py` (4), `tests/tools/test_delegate_kanban_isolation.py` (8), `tests/tools/test_delegate_late_join_bound.py` (9), `tests/tools/test_delegate_late_nudge_turn_closed.py` (1), `tests/tools/test_delegate_late_round2.py` (8), `tests/tools/test_delegate_leaf_default_role.py` (12), `tests/tools/test_delegate_lineage_log.py` (3), `tests/tools/test_delegate_native_vision.py` (2), `tests/tools/test_delegate_output_schema.py` (23), `tests/tools/test_delegate_restart_recovery.py` (51), `tests/tools/test_delegate_sign_grant_close.py` (11), `tests/tools/test_delegate_tier_regate.py` (3), `tests/tools/test_delegate_timed_out_running.py` (4), `tests/tools/test_delegate_timeout_cleanup.py` (1), `tests/tools/test_delegate_unpinned_model_lane.py` (8), `tests/tools/test_delegated_child_qos.py` (9), `tests/tools/test_delegated_output_redaction.py` (15), `tests/tools/test_delegation_profile_route.py` (21), `tests/tools/test_delegation_recovery_diagnostics.py` (7), `tests/tools/test_fork_cut_route.py` (8), `tests/tools/test_registry_unknown_args.py` (6)
