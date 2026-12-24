# Lane 07 (store-admin), card t_58bbb582

28 files: 26 resolved, 2 deleted, 11 extra edits. Lists are in `lane-07.json`.
The six extra edits outside the manifest's list (nobody owned them): `cron/store_pair.py`, `hermes_cli/backup_keep_host/__init__.py`, `hermes_cli/backup_keep_host/policy.py`, `persistence/sqlite/admin/_backup.py`, and the two `tests/contracts` maintenance files.
`hermes_cli/backup_atomic.py` and `persistence/core/admin.py` were in the manifest's list and needed no edit.

## Where the logic went

| Fork name | Now |
|---|---|
| `sqlite_util.open_db` (8 WAL lock retries) | `sqlite_support.open_db`, default 8 kept |
| `SessionMaintenanceMixin.end_orphaned_cron_sessions` | new verb on `persistence/housekeeping/maintenance.py`, the SQLite backend and the reference backend, with a contract test |
| `prune_sessions` (recency recompute for orphaned children) | `persistence/sqlite/housekeeping/maintenance.py` |
| `prune_empty_ghost_sessions`, `prune_stale_open_empty_sessions` (recency recompute, asked for by lane 44) | same file |
| `optimize-storage` keeps the trigram index off when `session_store.trigram_fts` is false (asked for by lane 08) | `persistence/sqlite/admin/_maintenance.py` |
| `vacuum` (write-lock ledger entry, watchdog started outside the lock) | `persistence/sqlite/admin/_maintenance.py` |
| `_page_pragmas` (tests the connection it was handed) | same file |
| `sever_crossed_parents`, `delete_moved_session` (recency recompute) | `persistence/sqlite/admin/profile_repair.py` |
| `SCHEMA_SQL`, `DEFERRED_INDEX_SQL` fork columns, tables, indexes | `persistence/sqlite/_schema_ddl.py` |
| `_FTS_TRIGRAM_TRIGGERS`, `_FTS_BASE_TRIGGERS` | already in `persistence/sqlite/_schema.py` |
| `_trigram_fts_config_enabled` (`session_store.trigram_fts`) | lane 08: `hermes_state_ext.py`, read by its `_schema.py` |
| `_atomic_output_path` | upstream's `backup_atomic.py`. The fork's `_staging_prefix` and `_is_staging_of` are dropped: staging is a directory now, and the walk prunes it |
| safe-copy stall limit and size-scaled budget | `backup_sqlite._copy_progress_guard`, also used by `persistence/sqlite/admin/_backup.py`, which now copies state.db |
| macOS checkpoint barrier on restore (t_e8c62e86) | `backup_restore.py` and `persistence/sqlite/admin/_backup.py` |

`hermes_state_common.py` is upstream's stub.

## A design change to read: paused routines and the cron pair

Upstream pauses routines in a transferred `cron/jobs.json` alone. The fork keeps run state in `runtime_state.db` beside it, and the two must move together (t_82c613d9).
- Export with `--routines-paused` pauses the jobs in the captured copy, folds the database rows into `jobs.json`, and archives that file only.
- Import with it pauses the staged pair before publishing, through a new `prepare` argument of `store_pair.restore_members`.
- A keep-host import that removes a stale cron store removes both halves (new `store_pair.remove`).
- Upstream's `routine_stores`, `paused_jobs_copy`, `write_paused_routines` and `_publish_jobs` are gone. A grep of `hermes_cli` and `tests` finds no caller.

## Registry rows

- Row 55 (checkpoint on its own connection): the code is in `_holder.py`, lane 08. This lane keeps the barrier and `writer_autocheckpoint_enabled` in `sqlite_support.py`.
- Row 68 (reply before post-turn hooks): matched only by the `hermes_state_*.py` glob. No code of it is in these files.

## Checks that need no import

No conflict markers. Every Python file compiles. ruff F821, F811 and E9 pass. The function-name comparison finds no duplicate and no unexplained loss on either side.
Fork tests absent from `test_backup.py`, `test_state_db_guard.py`, `test_state_db_repair_non_destructive.py`, `test_state_db_repair_live_writer_guard.py` and `test_write_lock_patience.py` were in the merge base and upstream deleted them. No test the fork added was dropped.
Fork tests under `tests/hermes_state/` moved to `tests/persistence_sqlite/core/`; the staged merge already drops the old paths, this branch does not.

## Second commit

The branch has two commits. Lanes 08 and 44 had asked for three edits in files this lane holds, and I read those comments after the first push. The rules forbid a force-push, so they are a second commit. The tip is the version to take. None of the three has been run.

## Tests

Run in a mixed tree (my files, other lanes' WIP branches, upstream's side elsewhere), before the operator's ruling of 01:20. It is not the assembled tree.

Not in the failure list of the core run: `test_checkpoint_conn_macos_barrier`, `test_readonly_preflight`, `test_state_db_repair_non_destructive`, `test_write_lock_patience`, `test_writer_autocheckpoint_off`, `test_deleted_wal_generation_guard`.

Red in that run, and edited since WITHOUT a rerun: `test_write_lock_hold_history` (10 red), `test_write_lock_holder_ledger` (11 red), `test_wal_checkpoint_guard_refresh` (1 red). My ports had fake locks without `acquire`/`release` and one method call that is a function now; both are fixed by reading. Many of the ledger reds come from the lockowners FOLLOWUP.
Red and not edited: `test_hold_stack_sample_and_worker_patience` (2, lockowners FOLLOWUP), `test_state_db_repair_live_writer_guard` (1, conftest FOLLOWUP by reading).

Second run, stopped by its 400 s limit, so it has no summary:
- `test_real_home_tripwire` 37 passed; `test_runtime_state_split` 124 passed, 1 failed; `test_backup` 114 passed, 17 failed; `test_backup_stability` 15 passed, 1 failed.
- `test_session_recovery_lost_and_found` 4 passed, 12 failed; `test_state_db_guard` 1 passed, 3 failed.
- `test_store_pair` 50 passed; `test_store_pair_lint` 1 failed (lane 11's file, see FOLLOWUP).
- The error printed for nearly all other reds is `unknown capability attribute 'delegation_mirror'`. The log is trimmed per file, so I did not see the error of every single red.

Blocked by other lanes' files: most of `tests/hermes_cli/backup_keep_host`, the SQLite half of `tests/contracts/housekeeping`, `tests/persistence_sqlite/housekeeping`, `tests/persistence_sqlite/admin`.

NO-GUARD: `--routines-paused` export and import over the cron pair. `backup_keep_host/test_routines.py` covers it but was 9 of 9 red on the tree, so this new code has not been seen to pass.
NO-GUARD: the stall limit and budget inside the store admin's own copy of state.db. The tests exercise `backup_sqlite._safe_copy_db` only.
NO-GUARD: the barrier in `persistence/sqlite/admin/_backup.py`. The test covers `backup_restore` only.

OPERATOR-DECISION: none.

FOLLOWUP: persistence/sqlite/_state/lockowners.py (lane 50) line 234 needs `from hermes_state_holders import describe_holder_pid` -> `from persistence.sqlite._state.holders import describe_holder_pid`. REQUIRED: the old module is gone and the ImportError is swallowed, so the write-lock ledger records nothing and no test but the ledger ones notices.
FOLLOWUP: agent/turn_explainers.py (lane 38) line 274 needs `from hermes_state_lockowners import last_timeout_holder` -> the persistence_assembly or persistence.sqlite._state.lockowners route the import rules allow. Without it the 'session storage was busy' message no longer names the holder (test_write_lock_holder_ledger.py::test_locked_stop_message_names_the_holder and ::test_stop_message_names_only_the_failing_stores_holder).
FOLLOWUP: gateway/run.py line 2384 needs `hermes_state_lockowners.describe_write_lock_holders` repointed to persistence.sqlite._state.lockowners.
FOLLOWUP: gateway/kanban_watchers.py (lane 12) line 267 imports stat_db_file_identity from hermes_state_common, which now holds two constants. New home: persistence/sqlite/_state/common.py.
FOLLOWUP: hermes_cli/goals/manager.py (lane 39) line 1083 imports _sql_session_last_active from hermes_state_common. New home: persistence/sqlite/conversation/_store/sql_common.py.
FOLLOWUP: hermes_state.py (lane 08) must keep `end_orphaned_cron_sessions` on the stand-in, delegating to store.maintenance (lane 08's WIP has it), because cron/executions.py calls it on SessionDB.
FOLLOWUP: persistence/sqlite/_schema.py (lane 08) must land with this lane: persistence/sqlite/admin/_maintenance.py imports its _ensure_trigram_fts_schema.
FOLLOWUP: tests/contracts/_reference/conversation/sessions_titles_config.py (lane 44) must land with this lane: the reference auto_archive_lineage calls its _stamp_archive_end.
FOLLOWUP: persistence/sqlite/_last_active.py (lane 08) must land with this lane: persistence/sqlite/housekeeping/maintenance.py and persistence/sqlite/admin/profile_repair.py import its recompute helpers.
FOLLOWUP: tests/conftest.py (lane 02) fixture _holder_scan_ignores_unrelated_host_processes looks up sys.modules['hermes_state_holders']; needs 'persistence.sqlite._state.holders'. Until then test_state_db_repair_live_writer_guard.py::test_holder_scan_suspects_only_this_tests_processes[detach] is red.
FOLLOWUP: hermes_cli/profile_distribution.py (lane 11) line 657 (lane 11's WIP) copies cron/jobs.json with shutil.copyfile; tests/cron/test_store_pair_lint.py refuses that outside cron/store_pair.py.
FOLLOWUP: persistence/sqlite/_backend.py needs the capability attribute 'delegation_mirror' that persistence/sqlite/authority/delegation_mirror.py registers. In my mixed test tree its absence broke every store open.
FOLLOWUP: cron/jobs.py (lane 19): tests/cron/test_runtime_state_split.py::test_700_job_store_heartbeats_and_marks_leave_jobs_json_untouched is red 4 of 4 runs in my mixed tree with lane 19's WIP (jobs.json is rewritten). Same red with the fork's own cron/store_pair.py, so my edit there is not the cause. Cause not traced.
FOLLOWUP: Clean-merged fork tests import names hermes_state_common.py no longer has: tests/agent/test_usage_unknown_persisted_export.py, tests/test_hermes_state_core.py, tests/test_hermes_state_search.py, tests/test_hermes_state_maintenance.py, tests/hermes_cli/test_session_system_prompt_dedup.py. SCHEMA_SQL, SCHEMA_VERSION, FTS_* and _ephemeral_child_sql are in persistence/sqlite/_schema_ddl.py. AUTO_VACUUM_MIN_FREELIST_RATIO was not found by name in persistence/.
FOLLOWUP: docs/sync/fork-features.json row 55 names hermes_state*.py and tests/hermes_state/test_wal_checkpoint_strategy.py; the code is in persistence/sqlite/_holder.py and the test in tests/persistence_sqlite/core/.
