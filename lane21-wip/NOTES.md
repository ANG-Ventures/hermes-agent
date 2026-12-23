# Lane 21 (t_702c8a4b) WIP: host ci-box powered down mid-run, 2026-12-23
Delete this folder before the final branch parity/s3/lane-21.

## State
Code: all 15 lane files are resolved, marker-free, and compile. NOT TESTED: no test file has gone green on the resolved tree.
Every red so far was a scaffold fault or a missing name from another lane (below), but the suites never ran far enough to grade my merge.
Extra edits: hermes_cli/kanban_constants.py, hermes_cli/kanban_db_schedule.py, tests/hermes_cli/test_kanban_db_schedule.py (unowned, adapted).

## Decisions
- R3-6: `tasks.next_eligible_at` is the only wake column. `Task.scheduled_until` is a read-only property over it. No `scheduled_until`
  column, no backfill, no wake inside `recompute_ready`. The fork's schedule_task and wake_due_scheduled (`*, now=` -> list of ids) moved to
  kanban_db_schedule.py. schedule_task takes wake_at, then until, then the SCHEDULED_UNTIL marker; with none it is refused unless the body has an event gate.
- `_home_session_guarded` in kanban_db_schedule is late-bound (kanban_db imports that module from its tail).
- expect_assignee added to claim_task, claim_review_task, _claim_and_open_run, _open_review_run.
- VALID_BLOCK_KINDS in kanban_constants includes "deferred".
- connect(): upstream's file identity check plus the fork's audit marker and init receipt; identity recorded after the last DDL.
- Import (kanban_transfer): rows only, as upstream, but every table a fresh board has, with the board's own triggers off during the copy.
  Lazily created tables (linear_*, kanban_capture_*) no longer travel. Residual risk for the ledger.
- Pin check in import runs before the slug is reserved. Fork's atomic _reserve_slug kept.
- Dashboard: upstream _dashboard_author replaces the literal "dashboard" as created_by / comment author. No `switch`, no `current`.
- Workers keep the fork's launch (test_kanban_core_functionality, test_kanban_model_override, test_kanban_db keep fork assertions).
- hermes_state_guard repointed to persistence.sqlite._state.guard. hermes_state._default_db_path (gone; a broad except hid it in the session
  lineage read) repointed to persistence_assembly.store_location(profile_scope()) in kanban_db.py and kanban.py.
- Dropped, deleted upstream and unchanged on the fork: test_none_board_falls_back_to_kanban_db_env, test_explicit_board_does_not_mutate_env.

## FOLLOWUP lines for the ledger
- hermes_state.py (lane 08): keep `_production_state_roots`; kanban_db._production_kanban_roots imports it (live-board write guard).
- hermes_cli/kanban_db_dispatch.py (lane 26): keep `result.woken_scheduled = _kb.wake_due_scheduled(conn)`; pass expect_assignee to claim_task / claim_review_task.
- tools/kanban_tools.py (lane 26): schedule_task accepts wake_at or until; there is no scheduled_until column.
- hermes_cli/kanban_parser.py (lane 26): `schedule` needs --until beside --at / --now, ideally in the same exclusive group.
- hermes_cli/kanban_db_workspace.py (lane 26): keep `_retention_defers` and the other fork names kanban_db imports at its tail.
- hermes_cli/model_switch.py (lane 36) resolve_model_pair_for_storage; gateway/session_context.py (lane 34) resolve_current_session_id;
  hermes_cli/sqlite_safe_read.py (lane 07) process_holds_open_fd, database_offline: used by lane 21 files, must survive.
- tests/conftest.py (lane 02): keep fixture `kanban_pins`.
- apps/docs kanban.md (lane 25): schedule needs a wake or an event gate; the tick's wake_due_scheduled wakes it.

## Left
1. Rebuild: stage the merge, copy these files in, scaffold.sh 21, `uv sync` (brief), then lane 26 files on the fork side (`git show :2:`),
   then graft.py on agent/redact.py gateway/run_config_loaders.py hermes_state.py hermes_cli/sqlite_safe_read.py gateway/session_context.py
   hermes_cli/model_switch.py tests/conftest.py (scaffold only, never commit). fill.sh loops until the kanban modules import.
   In grafted tests/conftest.py, delete the stray `_mod` lines before the last `return` of the credentials fixture.
2. Last blocker seen: NameError `_real_platform_state_root` in the grafted hermes_state.py; import it there from persistence.sqlite._state.guard.
3. Run with t.sh (fix its paths; 16 cores): the lane's test files, then tests naming the modules (test_kanban_*, tests/kanban,
   tests/plugins/test_kanban_*, gateway owner_wake / boomerang wake). New test to watch: test_a_review_card_and_the_board_side_tables_survive_an_import.
   test_chronos_cron: 2 failed, 20 passed, not diagnosed (IndexError; the two profile/root config cases).
4. Checks 1 to 7 of the brief, call_signature_breaks, moved_functions, registry row 63, ledger lane-21.md and lane-21.json, one commit, push.

# RUN 2 (msa2-3, 2026-12-23 00:46-01:00): parked on operator order (Studio overload)
Merge restaged, fingerprint cfc9b604 matched. Files done: all 15 plus the 3 extra edits. Files left: none to resolve.
Fixed this run: kanban_db.py imports build_subprocess_env from terminal_backends.local (old tools.environments.local is a stub);
tests/hermes_cli/test_kanban_db.py lacked `import os` (NameError in test_dispatch_does_not_restore_expired_spilled_board_state), put back, NOT re-run.
Better scaffold than run 1: scaffold.sh 21, then overlay.py (other lanes' wip branches, fetched as refs/w/NN, over upstream's side), then
fill.sh (grafts what is still missing), enumfix.py after grafting agent/error_classifier.py. Every kanban module, gateway.run and
hermes_cli.main import on that tree. No hand-made conftest edit was made. When final lane branches exist, fetch those in place of the -wip ones.
Workspace on msa2-3: /Volumes/fleet-scratch/workspaces/default/t_702c8a4b, repo/ (scaffolded merge, .venv), base/ (fork base, .venv, for comparison).

Tests run (BEFORE `import os` was put back); no file is green:
  test_kanban_blocked_sticky 3E; test_kanban_board_path_priority 6E; test_kanban_boards 13F 11P 2E;
  test_kanban_core_functionality 2F 5P 17E; test_kanban_db 18F 52P 1S 134E; test_kanban_db_schedule 5P 15E;
  test_kanban_transfer 18F 7P; test_kanban_model_override 1P 16E; test_chronos_cron 2F 20P.
230 of the error lines are one scaffold fault: persistence/sqlite/_holder.py (lane 08) imports register_live_writer and
unregister_live_writer from persistence/sqlite/_state/dbfile.py (lane 07, no wip branch yet; the fork's functions are in hermes_state_dbfile.py).
In the one case read (test_import_never_targets_the_default_board) the "is not in the subpath" ValueError is chained context of that ImportError.
NOT diagnosed: the 2 test_chronos_cron IndexErrors, 3 `assert 1 == 0`.

Next: append those two functions and their registry globals to the scaffold's _state/dbfile.py, re-run t.sh on the lane's files,
then the wider set: 657 test files name the lane's modules (487 in tests/hermes_cli, 80 in tests/gateway); start with test_kanban_*,
tests/kanban, tests/plugins/test_kanban_*, the wake tests; compare reds with base/. Then the checks, ledger, manifest, final commit.
Extra FOLLOWUP: persistence/sqlite/_state/dbfile.py (lane 07) must define register_live_writer and unregister_live_writer.
