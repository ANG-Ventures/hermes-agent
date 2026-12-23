# Lane 26 (kanban-dispatch), card t_f79c617d

Base 3307790714c3, theirs 8868ca718caa, merge base 2bd378ed1b8d. Fingerprint of the staged merge: cfc9b604..., equal to the brief's.
All 17 files are resolved. The commit does not build alone: it needs the other lanes' files.

## Files

| File | Choice | Residual risk |
|---|---|---|
| hermes_cli/kanban_db_dispatch.py | Upstream structure: respawn guard, worker log, default assignee and constants come from their new modules; `resolve_dispatch_caps`; claims pass `expect_assignee`; `ProfileConfigUnavailable` is a host fault. Fork kept: worker launch and argv, placement, native lane, delegation unit, load gate, flagship gate, cohort deaths, process cap, timed wake. Plus the outage fix below. | Largest file of the lane; the full suite has not run on the assembled tree. |
| hermes_cli/kanban_db_respawn_guard.py (extra edit) | Upstream's new home. Fork guard body moved in, with upstream's `_blocker_evidence`, tie break and infrastructure handling. `kanban_db_dispatch` re-exports the guard, its window and its PR URL pattern. | none known |
| hermes_cli/kanban_ops.py | `_cmd_dispatch` takes its caps from `resolve_dispatch_caps`; `--max` stays additive and `--max-running` stays the ceiling. | none known |
| hermes_cli/kanban_parser.py | Constants from `kanban_constants` (upstream). `schedule --until` is an alias of the fork's `--at`: one wake field. | An error names `--at` even when the user typed `--until`. |
| hermes_cli/kanban_db_notify.py | Upstream's `retarget_notify_subs`, the chat_type metadata and the shared mode constant, on the fork's one-waker code. | see NO-GUARD |
| hermes_cli/kanban_db_workspace.py | `_git` goes through upstream's `workspace_git` and `run_git`. Fork retention, binding and reader functions unchanged. | none known |
| hermes_cli/kanban_pr_acceptance.py | Upstream's narrow gh environment (login keys only) with the fork's human review lane. | none known |
| tools/kanban_tools.py | Upstream's ownership check, structured redaction, storage interface and project inheritance; fork handlers, board derivation and homing kept. `until` and the `SCHEDULED_UNTIL=` marker both become the one `wake_at`. | none known |
| tools/kanban_tools_schemas.py | Upstream's `default` and `maximum` schema fields, fork properties kept, `until` added. | see OPERATOR-DECISION 2 |
| tests/tools/test_kanban_tools.py | Union. The project test keeps both profile homes under one board root, because the fork's test sandbox ignores `HERMES_KANBAN_DB` and `HERMES_KANBAN_HOME`. | none |
| tests/hermes_cli/test_kanban_gateway_restart_handoff.py | Upstream module paths, fork cases kept. | none |
| tests/hermes_cli/test_kanban_goal_mode.py | Fork cases repointed to `kanban_goal_loop` and `goals/manager.py`. | none |
| tests/hermes_cli/test_kanban_review_lifecycle.py | Union minus one case upstream removed. | none |
| tests/hermes_cli/test_kanban_review_lifecycle_complete.py | Fork side. No difference from the base, so it is not in the commit. | needs FOLLOWUP 1 |
| tests/hermes_cli/test_kanban_worker_spawn_toolsets.py | Upstream's owner-values test, with its assertions limited to what the fork's inherited worker environment does. | see OPERATOR-DECISION 1 |
| tests/hermes_cli/test_kanban_cli_dispatch_passthrough.py | Fork cases on upstream's imports; `_reload_target` is not needed any more. | none |
| tests/hermes_cli/test_kanban_per_profile_cap.py | Fork cases on upstream's fixture. | none |
| tests/hermes_cli/test_signal_handler_kanban_worker.py | UD: kept, fork side. No difference from the base, so it is not in the commit. | none |

### Extra edits in files no lane owns (no other lane branch touches them, checked 2026-12-23)
- hermes_cli/kanban_provider_health.py: `effective_provider` returns None when the config backend is down (outage fix).
- test_kanban_worker_model_preflight.py: opens the fork's flagship gate so the card reaches the preflight, counts only worker argv, and sets the cooldown on the function because the fork's config value beats the env var.
- test_kanban_cli.py: the bad `--until` message is the fork's.
- test_kanban_admit.py, test_kanban_sendback.py, test_kanban_memory_guard_fwa.py, test_kanban_home_session.py: names repointed to their new places.
- test_kanban_respawn_guard.py: a current end time, because the fork's guard lets an old blocker expire.
- test_kanban_dispatch_claim_window.py: compares only `assignee` and `from`; fork events also carry `status_after`.
- test_kanban_tick_hotpath.py: counts `read_config_doc`, the reader the config code uses now.

### Defect the merge made, fixed here
Upstream's `ConfigBackendUnavailable` is a `SystemExit`. Three fork reads of an assignee's config did not catch it, so one
unreachable config backend ended the whole dispatcher tick: the flagship gate, `effective_provider` and the native lane
check. The card is now deferred as an infrastructure failure and the tick goes on.
Guard: test_kanban_worker_model_preflight.py `test_a_card_defers_when_its_config_plane_is_down` and the two 403 cases.
Risk: when the backend is down for the flagship gate and back before the spawn a moment later, that card starts without
the flagship check. The local file backend raises this only when an unknown backend is configured.

## Names

Against the fork, moved: `_GUARD_TIME_COLS`, `_RESPAWN_BLOCKER_RE`, `_RESPAWN_GUARD_SUCCESS_WINDOW`, `_is_handoff_event`,
`_rows_since`, `_ledger_pr_owner_stale_skips`, `check_respawn_guard`, `_RESPAWN_GUARD_PR_URL_RE` and
`_RESPAWN_GUARD_PR_WINDOW` to kanban_db_respawn_guard.py; `KANBAN_LIST_*_LIMIT` to kanban_tools_schemas.py;
`_NOTIFY_DELIVERY_MODES` is an import from kanban_constants.
Replaced: `_open_worker_log` by kanban_worker_log.open_task_worker_log (imported under the old name),
`_apply_default_assignee` by kanban_db_default_assignee, `configured_max_in_progress` by `resolve_dispatch_caps`.
Dropped: `_call_spawn_fn` (upstream removed it, the fork never changed it).
Upstream names not taken: `_dispatch_lane_task` (the fork's two lane loops carry gates it lacks) and
`_ACTIVE_CHILDREN_SQL` (the fork had replaced it with its retention code).

Fork tests dropped, each unchanged from the merge base and removed upstream: `test_loop_stops_on_worker_failed_flag_default_reason`,
`test_review_requested_event_is_claimable_for_wake`, `test_default_spawn_resolves_env_passthrough_under_multiplex`
(replaced by `test_default_spawn_hands_the_assignee_owner_only_its_own_values`).
Upstream tests not taken, the fork had already removed or replaced them: `test_loop_stops_on_judge_transport_failure` (the fork
pauses), `test_default_spawn_does_not_pass_mutable_launch_overrides` (the fork passes them in argv),
`test_cli_max_flag_overrides_config_max_spawn` (`--max` is additive), `test_block_dependency_without_open_parent_is_rekinded`
(the fork refuses).

`moved_functions`: 3 of 3 answered above. `fork_names_clean_files_import_from_your_files`: all present.
`call_signature_breaks`: none listed. Lane 21's five asks of this lane (wake call, `expect_assignee`, `resolve_dispatch_caps`,
workspace names, notify names) were checked on the final files and hold.

## Registry features
- Row 47, human review lane in the PR gate: kept. test_kanban_pr_acceptance.py, 120 passed.
- Row 63, tick hot path: kept. test_kanban_tick_hotpath.py, 15 passed.
- Row 79, worker runs its turn in its own process: kept. test_kanban_worker_real_spawn_env.py, 1 passed. Its second test,
  test_agent_host_shell_hook_coverage.py, is red here on `tools.mcp_tool_discovery` and on undeclared agent construction
  sites; lane 50's branch edits that file.

## Fork behaviour and its guard
"Fails without it" was not proved by reverting each one; these are the tests that name the behaviour.
- One timed wake (R3-6), only from `wake_due_scheduled`: test_kanban_tools.py `test_schedule_until_persists_deadline`, test_kanban_db_schedule.py `test_recompute_ready_never_wakes_a_due_park`
- `--max` additive, `--max-running` ceiling: test_kanban_cli_dispatch_passthrough.py, test_kanban_cli_dispatch_load_gate.py
- Flagship gate: test_flagship_model_guard.py, test_kanban_flagship_model_policy.py
- Cohort deaths: test_kanban_cohort_death.py. Infrastructure exits: test_kanban_infra_exit.py. Process cap: test_kanban_proc_bounds.py
- Placement record and worker pid adoption: test_kanban_placement_record_invariant.py
- One running card per PR: test_kanban_respawn_guard_pr_owner.py, test_kanban_pr_owner.py
- Native lane launch: test_kanban_native_worker.py. CPU priority and process limit prefix: test_kanban_worker_cpu_priority.py
- Route pause holds: test_kanban_pause_hold*.py, test_kanban_dispatch_pause.py
- Workspace binding and retention: test_kanban_workspace_bind.py, test_kanban_studio_pins_and_carry.py
- Goal loop pauses when the judge is unreachable: test_kanban_goal_mode.py

NO-GUARD (searched by name in the kanban test files, no hit):
- NO-GUARD: `_worker_profile_scope(bind_home=False)`, the dispatcher's own env_passthrough list decides what crosses.
- NO-GUARD: `LocalLedgerUnavailable` as a host fault.
- NO-GUARD: `retarget_notify_subs` (upstream's function).

## FOLLOWUP
1. FOLLOWUP: hermes_cli/kanban_db.py (lane 21), `_cohort_death_ids`: change `hb = row["last_heartbeat_at"] if ...` to
   `hb = _to_epoch(row["last_heartbeat_at"]) if ...`. Tried here: test_kanban_review_lifecycle_complete.py goes from 1 failed to 24 passed.
2. FOLLOWUP: tests/hermes_cli/test_kanban_db_schedule.py (on lane 21's branch), `test_dispatcher_tick_wakes_due_park`: change
   `dispatch_once(conn, dry_run=True)` to `dispatch_once(conn, max_spawn=0)`. The fork's dry run changes nothing, so it must
   not wake a card. Tried here: that case passes.
3. FOLLOWUP: hermes_cli/kanban_db.py (lane 21), `normalize_reasoning_effort`: refuse `persistent`, if OPERATOR-DECISION 2 stands.

## OPERATOR-DECISION
1. OPERATOR-DECISION: a kanban worker keeps inheriting the dispatcher's environment (fork behaviour, R3-6 "Workers keep the
   fork's launch"). Upstream's `worker_client_env` is not used. Under multiplex the dispatcher's own secrets are still removed.
2. OPERATOR-DECISION: upstream added `persistent` to `VALID_REASONING_EFFORTS`. The fork treats it as a session mode, so the
   `kanban_create` enum leaves it out and the test says so. The CLI and database still accept it until FOLLOWUP 3.

## Tests
Tree: the staged merge with the other lanes' pushed branches laid over it, upstream's side for the rest. It is NOT the assembled
tree. Host msa2-1, through the test gate, sandboxed HOME, HERMES_* unset. Passed / failed / skipped, last run of each file.

After the last code change:

| Test file | Result |
|---|---|
| test_kanban_worker_model_preflight | 71 / 0 |
| test_flagship_model_guard | 163 / 0 |
| test_kanban_review_lifecycle | 26 / 0 |
| test_kanban_review_lifecycle_complete | 24 / 0 with FOLLOWUP 1 applied; 23 / 1 without it. Red on the base too (measured in this card's run 3) |
| test_kanban_worker_spawn_toolsets | 6 / 0 |
| test_kanban_gateway_restart_handoff | 5 / 0 / 1 |
| test_kanban_native_worker | 10 / 0 |
| test_kanban_home_session | 123 / 0 |
| test_kanban_admit | 247 / 0 |
| test_kanban_dispatch_claim_window | 4 / 0 |
| test_kanban_respawn_guard, _pr_owner | 2 / 0, 34 / 0 |
| test_kanban_tick_hotpath | 15 / 0 |
| test_kanban_core_functionality | 24 / 0 |
| test_kanban_sendback | 25 / 0 |
| test_kanban_host_cap | 13 / 0 |
| test_kanban_cohort_death | 9 / 0 |
| test_kanban_infra_exit | 16 / 0 |
| test_kanban_worker_env | 4 / 0 |
| test_kanban_dispatch_pause, pause_hold, _fwa, _pinned, _soft, _stale | 52, 58, 105, 28, 17, 13 / 0 |
| test_kanban_pr_owner, config_keys | 29 / 0, 34 / 0 |
| test_kanban_cli | 18 / 0 |
| test_kanban_cli_dispatch_load_gate | 10 / 0 |
| test_kanban_placement_record_invariant, proc_bounds | 19 / 0, 45 / 0 / 1 |
| tools/test_kanban_tools | 131 / 0 (needs lane 08's final store files) |
| test_kanban_worker_real_spawn_env | 1 / 0 |
| test_kanban_memory_guard_fwa | 8 / 0 |
| test_signal_handler_kanban_worker | 1 / 0 |
| test_kanban_cli_dispatch_passthrough, per_profile_cap | 3 / 0, 2 / 0 |
| test_kanban_goal_mode | 19 / 0 |
| tools/test_registry_unknown_args | 6 / 0 |
| test_kanban_db_schedule | 19 / 1: stale upstream test, FOLLOWUP 2 |
| test_kanban_browser_lease | 9 / 3: `tools.environments` and `tools.env_passthrough` have moved. Lane 50's branch edits kanban_worker_hosts.py; the test file's own imports still need `terminal_backends.env_passthrough` |

Before the outage fix (dispatch flagship gate, native lane check, provider health), not run again after it:

| Test file | Result |
|---|---|
| test_kanban_pr_acceptance | 120 / 0 |
| test_kanban_flagship_model_policy | 12 / 0 (run after the flagship gate edit) |
| test_kanban_review_load_gates | 16 / 0 |
| test_kanban_studio_pins_and_carry, workspace_bind | 98 / 0, 37 / 0 |
| test_kanban_worker_cpu_priority | 24 / 0 / 3 |
| test_kanban_db, notify, single_waker | 204 / 0 / 1, 27 / 0, 17 / 0 |
| test_kanban_dispatch_priority, priority_starvation, verb_input_convention | 4 / 0, 9 / 0, 56 / 0 |
| test_kanban_placement_failfast | 103 / 1: `browser_navigate` on ci-box returns no `success` key. Cause not read; probably the browser lanes |
| test_agent_host_shell_hook_coverage | 0 / 1, 11 errors: see row 79 |

Not run: every other kanban test file, and the full suite.

## Checks
- Conflict markers, all four tokens, in the files of this commit: 0
- Python compiles: every file. No data files in this lane.
- No duplicated function, class or test name inside a module or class. ruff F811 and F821: all checks passed.
- Name comparison against both sides: every difference is listed under Names.
- No other lane branch changes a file of this commit.
