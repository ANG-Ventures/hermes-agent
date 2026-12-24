# Slice 3, lane 21 (kanban-db), card t_702c8a4b

Base 3307790714c3, theirs 8868ca718caa. Conflict fingerprint matched the brief (cfc9b604f4d8) in runs 1 and 2.
All 15 files are resolved, with 3 extra edits. The commit is not buildable alone: it needs lanes 26, 07, 08, 13, 34 and 36 and upstream's new modules.
**No test file of this lane has been green on a merged tree.** See the test table.

## Files

| File | Choice | Why, residual risk |
|---|---|---|
| hermes_cli/kanban_db.py | upstream's layout, fork behaviour kept | Constants come from `kanban_constants`, project lookup from `kanban_db_project_link`, `schedule_task` and `wake_due_scheduled` from `kanban_db_schedule`. `expect_assignee` added to the claim path. The fork's `recompute_ready`, `unblock_task` and `SCHEMA_SQL` stay as they were (R3-6). `_git_out`: the fork already had upstream's change. |
| hermes_cli/kanban_db_connect.py | both | Upstream's file-identity check decides whether a cached board is the same file. The fork's status-audit marker and initialization receipt stay. The identity is recorded after the last DDL because it holds the schema cookie. Upstream's index `idx_events_non_heartbeat` is taken. |
| hermes_cli/kanban_db_boards.py | both | Upstream's `project_profile` and `retarget_project_owner` in the fork's file. |
| hermes_cli/kanban.py | both | Upstream's notify-thread and caller-identity helpers, `--until`, two more judge verdicts. The session-orchestrator store read is repointed to `persistence_assembly`. |
| hermes_cli/kanban_transfer.py | upstream's import of rows only, fork's atomic slug reservation | Every table a fresh board has is copied, with that board's own triggers off during the copy. Risk: tables created on first use (`linear_*`, `kanban_capture_*`) no longer travel. |
| plugins/kanban/dashboard/plugin_api.py | both | Upstream's author attribution, socket guard, attachment path check, dispatch caps and project owner. The fork's rule of no active board stays (no `switch`, no `current`). Risk: cards and comments from the dashboard are signed with the login or the OS account, no longer `dashboard`; I did not search for code that filters on that literal. |
| tests/e2e/core/kanban/_helpers.py | both | The fork's thread-safe environment snapshot plus upstream's suite opt-outs. |
| tests/hermes_cli/test_kanban_db.py | both | Fork spawn and schedule cases kept, patches repointed to `sqlite_support` and `gateway.systemd_scope`. |
| tests/hermes_cli/test_kanban_blocked_sticky.py | fork's, equal to the base commit | Upstream deleted `test_protocol_violation_loop_is_broken`; the fork had changed it, so it stays. No diff in the commit. |
| tests/hermes_cli/test_kanban_boards.py | both | Upstream's removal of an unchanged case taken; the fork-changed path case kept. |
| tests/hermes_cli/test_kanban_board_path_priority.py | both | Three cases dropped: `test_none_board_falls_back_to_kanban_db_env`, `test_explicit_board_does_not_mutate_env`, `test_explicit_board_works_without_any_env`. Upstream deleted them and the fork never changed them. |
| tests/hermes_cli/test_kanban_core_functionality.py | fork's | Workers keep the fork's launch. Upstream's `test_default_spawn_runs_the_worker_client_as_the_assignee` is not taken. |
| tests/plugins/test_kanban_model_override.py | fork's | The fork deleted `test_spawn_resolves_claimed_task_policy` (worker client launch). One unchanged case removed as upstream did. |
| tests/hermes_cli/test_kanban_transfer.py | both | Upstream's two schema cases adapted to the fork's tables, one case added for the board-side tables. |
| tests/plugins/test_chronos_cron.py | both sides, no body edited | Every function equals the side that changed it. |

Extra edits:

| File | What |
|---|---|
| hermes_cli/kanban_constants.py | upstream's new file; `VALID_BLOCK_KINDS` gets the fork's `deferred` |
| hermes_cli/kanban_db_schedule.py | upstream's new file; the marker grammar is upstream's, the park and the wake are the fork's |
| tests/hermes_cli/test_kanban_db_schedule.py | nobody's file, taken: upstream's new test, adapted to one wake column |

## Operator decisions (each settled so the fork's behaviour stays)

- OPERATOR-DECISION: scheduled wake (R3-6). `tasks.next_eligible_at` is the only wake column and the dispatcher tick is the only waker. `Task.scheduled_until` is a read-only property over it. Not taken: upstream's `scheduled_until` column, its upgrade backfill (`_add_scheduled_until`, `backfill_scheduled_deadlines`) and the wake inside `recompute_ready`.
- OPERATOR-DECISION: a park with no wake time and no event gate stays refused. Upstream allows it. An `until` or a `SCHEDULED_UNTIL` marker now counts as the wake time.
- OPERATOR-DECISION: board import copies rows only (upstream's safety rule), so tables created on first use do not travel.

## Moved functions

- `VALID_BLOCK_KINDS`: hermes_cli/kanban_constants.py, with `deferred`.
- `schedule_task`: hermes_cli/kanban_db_schedule.py, with the fork's home-session guard, event gate, `wake_at` and resume phase.
- `_project_from_source_task`: hermes_cli/kanban_db_project_link.py `project_from_source_task` (upstream's move). `_projects_by_id`: replaced by `_project_names` (upstream).

## Registry features

- Row 63, dispatcher tick hot path: this lane's part (git memo, board-home config cache) is unchanged against the base; the function comparison shows no deviation there. Guard: tests/hermes_cli/test_kanban_tick_hotpath.py, not run. `_pid_alive` is in lane 26's file.

## Fork behaviour carried, and the test that guards it

I named these tests from reading or searching the code. I did not run any of them with the behaviour removed.

- One deadline, one wake: test_kanban_db_schedule.py::test_recompute_ready_never_wakes_a_due_park and ::test_wake_fires_at_deadline_not_before; also tests/hermes_cli/test_kanban_deferred_wake_e2e.py.
- Live-board write guard (`_live_kanban_root`, repointed): tests/hermes_cli/test_kanban_live_board_write_guard.py.
- `home_lineage` store read (repointed): tests/hermes_cli/test_kanban_home_lineage.py. Session-orchestrator store read: tests/hermes_cli/test_kanban_session_orchestrator.py.
- Atomic slug reservation on import: test_kanban_transfer.py::test_concurrent_imports_of_the_same_slug_never_overwrite.
- Board-side tables survive an import: test_kanban_transfer.py::test_a_review_card_and_the_board_side_tables_survive_an_import.
- Fork launch of workers: test_kanban_db.py::test_default_spawn_pins_repo_root_on_module_worker_pythonpath.
- NO-GUARD: `expect_assignee` (upstream's); no test on either side names it.
- NO-GUARD: recording the file identity after the fork's last DDL.
- NO-GUARD: `_pid_create_time` taking `build_subprocess_env` from `terminal_backends.local`.

## Follow-ups

- FOLLOWUP: hermes_cli/kanban_db_dispatch.py (lane 26, dispatch tick) must keep `result.woken_scheduled = _kb.wake_due_scheduled(conn)`: it is the only waker of a timed park (R3-6), and `recompute_ready` does not wake. Pass `expect_assignee=` to `claim_task` and `claim_review_task`; define `resolve_dispatch_caps(max_spawn=None)`, which plugins/kanban/dashboard/plugin_api.py `dispatch` calls. Read on parity/s3/lane-26-wip a6677a77ec2b: all three are there; check the final branch.
- FOLLOWUP: tools/kanban_tools.py (lane 26) calls `schedule_task(..., wake_at=<epoch>)` or `until=<ISO8601>`; there is no `tasks.scheduled_until` column, `Task.scheduled_until` is a read-only property. On lane-26-wip a6677a77ec2b it passes `wake_at`: fits.
- FOLLOWUP: hermes_cli/kanban_parser.py (lane 26): `schedule` needs `--until` beside `--at` and `--now`. lane-26-wip makes `--until` an alias with dest=at: fits, `_cmd_schedule` reads `at` first and `until` only when the parser defines it.
- FOLLOWUP: hermes_cli/kanban_db_workspace.py (lane 26) must keep `_retention_defers`, `_workspace_reader_of`, `canon`, `refuse_runtime_tree_workspace`, `resolve_bind` (all five are on lane-26-wip); hermes_cli/kanban_db_notify.py (lane 26) must keep the names kanban_db.py imports (NOTIFY_WAKE_MODES, ONE_WAKER_INDEX, card_waker, card_home_chat, dedupe_notify_subs, notify_chat_is_live, _drop_notify_subs, _ensure_single_waker_index, _log_sub_kept, _notify_sub_admission, NOTIFY_SUB_OWNER_LIVE_SECONDS).
- FOLLOWUP: hermes_state.py (lane 08) must keep `_production_state_roots` and `SessionDB`; persistence/sqlite/_state/guard.py (lane 08) must keep `_real_platform_state_root`. kanban_db.py imports them for the live-board write guard. Read on parity/s3/lane-08 e57a94851e09: the two underscore names are there.
- FOLLOWUP: persistence/sqlite/_state/dbfile.py (lane 07) must define `register_live_writer` and `unregister_live_writer`, and hermes_cli/sqlite_safe_read.py (lane 07) `process_holds_open_fd` and `database_offline`. Read on parity/s3/lane-07 545adfece47d: present.
- FOLLOWUP: hermes_cli/model_switch.py (lane 36) `resolve_model_pair_for_storage`, gateway/session_context.py (lane 34) `resolve_current_session_id`, tests/conftest.py (lane 02) fixture `kanban_pins`: used by this lane's files, must survive. Present on the three lanes' wip branches.
- FOLLOWUP: agent/redact.py (lane 13) must keep the fork's `redact_sensitive_json`; kanban_db.py imports it. Not checked on lane 13's branch.
- FOLLOWUP: tests/gateway/test_kanban_auto_decompose_secret_scope.py line 64 (upstream's numbering): delete `kb.set_current_board("work")`. Upstream added the call after the base; the fork has no active board (S7 D5), so it raises AttributeError. The test passes its board through `_board_slugs`.
- FOLLOWUP: hermes_cli/kanban_boards.py, tests/hermes_cli/test_kanban_watch_banner.py, tests/plugins/test_kanban_board_lifecycle_api.py: upstream still names `set_current_board`, the fork removed it. Keep the fork's removal wherever the merge kept or restored a use.
- FOLLOWUP: apps/docs/content/en/user-guide/features/kanban.md (lane 25), near line 1075: say that `schedule` needs a wake time or an event gate, and that the dispatcher tick wakes the park. `scheduled_until` in `show --json` stays true.

## Tests

Run 3 (this commit): nothing run, by the operator's ruling of 01:20 PST. This host had no staged merge tree.
Run 2 ran the nine files once on a scaffolded tree (msa2-3, other lanes' files from wip branches or upstream). F failed, P passed, E error, S skipped:

| Test file | Run 2 | Class of the reds |
|---|---|---|
| tests/hermes_cli/test_kanban_blocked_sticky.py | 3E | A |
| tests/hermes_cli/test_kanban_board_path_priority.py | 6E | A |
| tests/hermes_cli/test_kanban_boards.py | 13F 11P 2E | errors A; failures not graded |
| tests/hermes_cli/test_kanban_core_functionality.py | 2F 5P 17E | errors A; failures not graded |
| tests/hermes_cli/test_kanban_db.py | 18F 52P 1S 134E | errors A; one failure was a missing `import os`, put back since; the rest not graded |
| tests/hermes_cli/test_kanban_db_schedule.py | 5P 15E | A |
| tests/hermes_cli/test_kanban_transfer.py | 18F 7P | one failure read: A; the rest not graded |
| tests/plugins/test_kanban_model_override.py | 1P 16E | A |
| tests/plugins/test_chronos_cron.py | 2F 20P | not diagnosed (IndexError, the two profile and root config cases); the test bodies are the two sides' own, so look at the cron code (lanes 19, 30) first |
| tests/e2e/core/kanban and every other test that names these modules | not run | |

A: lane 07's file lacked `register_live_writer` in that scaffold. That accounts for 230 error lines over all files; I did not read every error one by one. The function is on lane 07's final branch.
Three failures of the form `assert 1 == 0` were seen and not diagnosed. The repair wave should start with these nine files.

## Checks on the final files

- Conflict markers (all four tokens) in the 18 files: 0.
- Python compiles (Python 3.14.4): 18 of 18. lane-21.json parses.
- Undefined and redefined names (ruff F821, F811), per file against the base commit: the same set, nothing new. This check found `import time` missing in test_kanban_blocked_sticky.py; put back.
- Names other code takes from this lane's product modules (both sides and lane-26-wip, static read): only `set_current_board` is truly gone, see the follow-ups. The other names not defined in the files are lazy or re-exported ones, missing from the static read on the base too.
- `fork_names_clean_files_import_from_your_files`: all 26 present. `call_signature_breaks`: all 11 rows fit (every named keyword is on the function).
- Function comparison against both sides. A function changed by one side only must equal that side; every exception is listed. "BOTH" means both sides changed it. `dups` lists names defined twice in one file.

```
## hermes_cli/kanban_db.py markers [] dups [] | dups ours [] theirs []
   BOTH =ours 4 ['=SCHEMA_SQL', '_git_out', 'recompute_ready', 'unblock_task']
   DEVIATES changed-by=theirs expected=present got=absent 1 ['=Task.scheduled_until']
   BOTH gone 2 ['=VALID_BLOCK_KINDS', 'schedule_task']
   DEVIATES changed-by=theirs expected=present got==ours 1 ['=_TASK_EPOCH_COLUMNS']
   DEVIATES changed-by=none expected=absent got==other 1 ['Task.scheduled_until']
   BOTH merged 4 ['_claim_and_open_run', 'claim_review_task', 'claim_task', 'create_task']
   DEVIATES changed-by=ours expected=present got==other 4 ['_live_kanban_root', '_open_review_run', '_pid_create_time', 'home_lineage']
   DEVIATES changed-by=ours expected=present got=absent 1 ['wake_due_scheduled']

## plugins/kanban/dashboard/plugin_api.py markers [] dups [] | dups ours [] theirs []
   BOTH merged 4 ['add_comment', 'create_board_endpoint', 'create_task', 'list_boards']

## tests/hermes_cli/test_kanban_db.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=theirs expected=absent got==ours 1 ['i:os']
   BOTH =ours 4 ['test_default_spawn_pins_repo_root_on_module_worker_pythonpath', 'test_resolve_hermes_argv_module_actually_runs', 'test_resolve_hermes_argv_prefers_module_form_over_path_shim', 'test_schedule_task_parks_time_delay_without_dispatching']
   BOTH merged 1 ['test_infrastructure_spawn_refusal_never_charges_the_card']

## hermes_cli/kanban_db_connect.py markers [] dups [] | dups ours [] theirs []
   BOTH =ours 1 ['=_LATER_TASK_COLUMNS']
   DEVIATES changed-by=theirs expected=present got=absent 2 ['_add_scheduled_until', 'i:backfill_scheduled_deadlines']
   BOTH merged 3 ['_migrate_add_optional_columns', '_open_configured', 'connect']

## hermes_cli/kanban.py markers [] dups [] | dups ours [] theirs []
   BOTH merged 4 ['=_SLASH_KANBAN_HELP', '_cmd_notify_subscribe', '_cmd_schedule', '_goal_gate_error']
   DEVIATES changed-by=ours expected=present got==other 1 ['_cmd_session_orchestrator']

## hermes_cli/kanban_transfer.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=none expected=absent got==other 1 ['=_NEVER_IMPORTED_TABLES']
   BOTH merged 3 ['_available_slug', '_relocate_imported_rows', 'import_board']
   DEVIATES changed-by=theirs expected=present got==other 1 ['_copy_archive_rows']
   DEVIATES changed-by=ours expected=present got==other 1 ['_reserve_slug']

## tests/e2e/core/kanban/_helpers.py markers [] dups [] | dups ours [] theirs []
   BOTH merged 1 ['Board.env']
   DEVIATES changed-by=none expected=absent got==other 1 ['i:SUITE_OPT_OUTS']
   DEVIATES changed-by=theirs expected=present got=absent 1 ['i:hermes_child_env']

## tests/hermes_cli/test_kanban_blocked_sticky.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=theirs expected=absent got==ours 1 ['i:time']
   BOTH =ours 1 ['test_protocol_violation_loop_is_broken']

## tests/hermes_cli/test_kanban_boards.py markers [] dups [] | dups ours [] theirs []
   BOTH =ours 1 ['TestPathResolution.test_env_var_db_override_wins_when_board_not_passed']

## tests/plugins/test_kanban_model_override.py markers [] dups [] | dups ours [] theirs []
   BOTH gone 1 ['test_spawn_resolves_claimed_task_policy']

## hermes_cli/kanban_db_boards.py markers [] dups [] | dups ours [] theirs []
   BOTH merged 3 ['read_board_metadata', 'remove_board', 'write_board_metadata']

## tests/hermes_cli/test_kanban_board_path_priority.py markers [] dups [] | dups ours [] theirs []

## tests/hermes_cli/test_kanban_core_functionality.py markers [] dups [] | dups ours [] theirs []
   BOTH merged 1 ['test_default_spawn_does_not_auto_load_any_skill']
   DEVIATES changed-by=theirs expected=present got=absent 1 ['test_default_spawn_runs_the_worker_client_as_the_assignee']

## tests/hermes_cli/test_kanban_transfer.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=none expected=absent got==other 1 ['test_a_review_card_and_the_board_side_tables_survive_an_import']
   DEVIATES changed-by=theirs expected=present got==other 2 ['test_an_older_archive_schema_is_still_migrated_on_import', 'test_archive_schema_objects_do_not_reach_the_imported_board']

## tests/plugins/test_chronos_cron.py markers [] dups [] | dups ours [] theirs []

## hermes_cli/kanban_constants.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=theirs expected=present got==other 1 ['=VALID_BLOCK_KINDS']

## hermes_cli/kanban_db_schedule.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=none expected=absent got==other 3 ['_home_session_guarded', 'i:functools', 'i:time']
   DEVIATES changed-by=theirs expected=present got=absent 2 ['backfill_scheduled_deadlines', 'i:json']
   DEVIATES changed-by=theirs expected=present got==other 2 ['schedule_task', 'wake_due_scheduled']

## tests/hermes_cli/test_kanban_db_schedule.py markers [] dups [] | dups ours [] theirs []
   DEVIATES changed-by=none expected=absent got==other 3 ['=ONE_WAKE', 'test_recompute_ready_never_wakes_a_due_park', 'test_unblock_then_event_repark_clears_deadline']
   DEVIATES changed-by=theirs expected=present got==other 6 ['_woken_events', 'test_dispatcher_tick_wakes_due_park', 'test_reason_marker_sets_deadline', 'test_wake_fires_at_deadline_not_before', 'test_wake_reclaims_dangling_open_run', 'test_wake_with_open_parent_lands_todo_then_promotes']
   DEVIATES changed-by=theirs expected=present got=absent 5 ['test_interrupted_upgrade_backfill_retries_on_next_open', 'test_markerless_park_is_not_woken', 'test_parks_from_before_the_timer_are_armed_on_upgrade', 'test_unblock_then_markerless_repark_clears_deadline', 'test_upgrade_backfill_reads_the_latest_park_on_text_event_ids']
```
