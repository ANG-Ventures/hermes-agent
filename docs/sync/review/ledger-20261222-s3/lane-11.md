# Lane 11 (cli-service), card t_0f21b34f

24 files / 49 hunks resolved, nothing deleted. Base 3307790714c3, theirs 8868ca718caa. Staged-merge fingerprint cfc9b604 matched
the brief in runs 1 and 2. This commit does not build alone: it needs the rest of the merge.

Method: upstream's structure, fork delta put back on it. "U" below is the number of lines that differ from upstream's file.

## Files

| File | U | Choice and why | Residual risk |
|---|---|---|---|
| hermes_cli/gateway.py | 691 | Merged. Kept from the fork: ownership chokepoint on every unit write/removal, foreign-definition guard, shadow-cwd guard and `-P` probe, operator LaunchDaemon discovery, psutil process listing on Windows, drop-in aware unit parsing, legacy units removed last | largest delta; see OPERATOR-DECISION 1 |
| hermes_cli/gateway_launchd.py | 140 | Merged. Kept: ProcessType Interactive, PLACEMENT_ROOT_RECEIPT, refusal to write an operator daemon, system-domain restart, foreign plist guard, fleet-managed status text. Upstream's unbootable-definition check kept beside it | no real launchd was used |
| hermes_cli/gateway_migrate.py | 210 | Merged. Kept: default definition written before any removal, undo of a failed preinstall, preflight through the chokepoint, worker kill switch, legacy units removed before the default starts. Upstream's `enable` step kept | none known |
| hermes_cli/gateway_service_owner.py | 188 | Upstream's owner rules plus the fork's `mutation_blocker` / `assert_may_mutate` and home admission | none known |
| hermes_cli/profiles.py | 57 | Upstream moved the export scrubber and the seeding helpers out; the fork's cron pair capture/fold on export and import is back in place | none known |
| hermes_cli/profile_distribution.py | 12 | Upstream; shipped cron jobs are read with the fork's `cron.store_pair.read_definitions` | none known |
| hermes_cli/version_info.py | 8 | Upstream; a failed git read is not cached (fork) | none known |
| hermes_cli/web_git.py | 4 | Upstream; `status` takes no optional lock (fork) | none known |
| hermes_cli/_subprocess_compat.py | 8 | Upstream; `bounded_git_probe` sets GIT_OPTIONAL_LOCKS=0 (fork) | none known |
| hermes_cli/worktree_ops.py | 15 | Upstream; fork: no repack of a store that pins maintenance.auto=false, lock-free status, a directory without `.git` is skipped by the pruner | none known |
| hermes_cli/update_cmd_git.py | 10 | Upstream; fork: git.exe is also looked up beside the PATH git | Windows only, not run |
| hermes_cli/update_cmd_fleet.py | 0 | Upstream | defines `_unit_main_pid` twice, as both parents do |
| hermes_cli/psutil_android.py | 0 | Upstream | none known |
| hermes_cli/web_server.py | 78 | Upstream; fork: cron dispatch gate of the desktop ticker, bounded heavy-read gate, state.db path log | none known |
| hermes_cli/web_server_app.py | 21 | Upstream; fork: checkout admission publisher in the lifespan | needs lane 43's name (FOLLOWUP) |
| hermes_cli/web_server_config.py | 8 | Upstream (model assignment moved to hermes_cli/model_assignment.py); fork: effort list from VALID_REASONING_EFFORTS plus `none` | none known |
| hermes_cli/web_routers/files.py | 25 | Upstream; fork: a symlink that cannot be followed is one broken entry, not a failed listing | none known |
| hermes_cli/web_routers/sessions.py | 30 | Upstream; fork: title/channel/platform search lane between the id and content lanes, heavy-read gate | SQLite store only |
| tests/hermes_cli/test_gateway.py | 7 | Upstream's cases; fixtures admit the sandbox home | none known |
| tests/hermes_cli/test_gateway_migrate_multiplex.py | 241 | Union | one upstream test rewritten, see below |
| tests/hermes_cli/test_version_info.py | 62 | Union | none known |
| tests/hermes_cli/test_web_server_files.py | 121 | Union | none known |
| tests/hermes_cli/test_web_server_session_search.py | 104 | Union; fork title tests moved to upstream's fake store | none known |
| tests/hermes_cli/test_web_server_sessiondb_eventloop.py | 3 | Upstream; the fake store gets the title verb | none known |

## Extra edits (not in the lane table)

- persistence/sqlite/conversation/_store/title_search.py (new) and one method `search_by_title` in
  persistence/sqlite/conversation/sessions.py: upstream deleted the SessionDB that held the fork's title search. Lane 44 also
  edits sessions.py; this copy holds both changes (FOLLOWUP 1). The union was compiled, no test ran on it.
- tests/persistence_sqlite/conversation_store/test_title_search.py (new): the old TestSearchSessionsByTitle cases.
- tests/hermes_cli/test_gateway_remove_legacy_units.py: expectations follow the fork's order (OPERATOR-DECISION 1).
- tests/hermes_cli/test_worktree_selfheal.py: upstream's fixture pins maintenance.auto=false in the repo config, which is the
  fork's "never repack this store" mark; the fixture now sets it through the environment.

## Fork behaviour carried, and the test that names it

The tests were found by name and most were run in run 2 (table below). Nobody reverted each behaviour to see its test fail.

- Ownership chokepoint, kill switch, home admission, drop-in parsing: test_gateway_service_owner (not run).
- Foreign definition guard, HERMES_DISABLE_SERVICE_UNIT_REFRESH: test_gateway_service_foreign_definition_guard (not run).
- Shadow-cwd guard and `-P`: test_gateway_shadow_cwd_guard (not run).
- Windows process list through psutil: test_windows_process_commands (not run).
- Legacy unit stop confirmed, LegacyUnitsRemain: test_legacy_unit_stop_failures, test_gateway_migrate_multiplex.
- Operator LaunchDaemon restart: test_launchd_restart_refresh. Fleet-managed status text: test_gateway_status_fleet_managed (not run).
- ProcessType and PLACEMENT_ROOT_RECEIPT in the plist: test_gateway_service (not run).
- Migration order and undo: test_gateway_migrate_multiplex.
- Cron pair on profile export/import: cron/test_runtime_state_split, cron/test_store_pair (not run).
- No optional git locks: test_version_info, test_worktree_prune_no_lock_residue (not run).
- Maintenance owner never repacked: test_worktree_selfheal.
- Title search: test_title_search, test_web_server_session_search. Heavy-read gate: tests/test_p2_backfill_small.py (not run).
- State.db path log: test_dashboard_state_db_log (not run). Broken symlink entry: test_web_server_files.
- Effort choices: test_web_server. Git SHA retry: test_version_info.

NO-GUARD: `_DesktopCronDispatchGate` (web_server.py): no test names the class; the ticker tests were not read for it.
NO-GUARD: checkout admission publisher in the web lifespan (web_server_app.py).
NO-GUARD: `_refuse_operator_daemon_write` (gateway_launchd.py): no test names it or its message.
NO-GUARD: `inspect_only_load` in the migration's config read; `read_definitions` in profile_distribution.py: no test names them.
NO-GUARD: git.exe lookup beside the PATH git (update_cmd_git.py).
NO-GUARD: the `--no-optional-locks` in web_git.py: no test calls `_git_in` by name.

## Function names against both sides

Every name upstream has is in the result, apart from two renamed tests. Names only the base had and the result has not:

- gateway.py: `_host_gateway_watcher_env`, `_restart_argv_is_host_gateway`, `_pm_runtime_venv_dir`, `_truthy_env`: gone upstream;
  no product file here calls them. `_systemd_env_line` is now imported from gateway_bundled_env. `_legacy_unit_stopped` is now
  `_stop_legacy_unit` (raises instead of returning False).
- profiles.py: `_scrub_export_secrets` is imported from upstream's new module (`_should_redact_export_file` and its two constants
  went with it); `_seed_file_if_missing` is in profiles_initialization.py.
- update_cmd_git.py `_npm_lockfile_owners`; web_routers/files.py `_fs_etag`, `_SENSITIVE_MANAGED_DIR_NAMES`; web_routers/sessions.py
  `_owner_db_for`; worktree_ops.py `_SERVED_TREE_SQL`: upstream code that upstream removed.
- web_server.py `_CONFIG_MUTATION_LOCK`: now `CONFIG_MUTATION_LOCK` in config_backend, upstream's routers import it there.
- web_server_config.py `_apply_main_model_assignment`, `_normalize_main_model_assignment`, `_same_endpoint`,
  `_entry_points_elsewhere`, `_is_explicit_custom_endpoint`, `drop_model_key`, `_BARE_CUSTOM_SELECTORS`: upstream moved model
  assignment to hermes_cli/model_assignment.py.
- Tests gone upstream and not kept: `test_kill_gateway_processes_force_uses_helper` (the recycled-pid test makes the same forced
  call), `test_stamp_version_info_returns_none_when_file_missing`, `test_update_hook_still_migrates_same_user_same_scope...`
  (`test_update_hook_migrates_when_unblocked...` covers it), the old `_FakeSessionDB` / `_ReadDB` helpers.
- Tests rewritten for OPERATOR-DECISION 1: `test_failed_legacy_disable_during_default_install_runs_migration_recovery` is
  `test_failed_legacy_disable_keeps_the_default_down_and_names_the_way_back`;
  `test_systemd_install_continues_when_non_root_system_legacy_unit_is_skipped` is
  `test_systemd_install_exits_nonzero_when_a_system_legacy_unit_needs_root`.

## Registry features

The lane table lists none for lane 11.

## Lines for the operator and the assembler

OPERATOR-DECISION: 1. Legacy units are removed AFTER the new definition is written and enabled, and a system legacy unit that needs
root makes the install exit 1. That is the fork's behaviour, kept. Upstream removes first and continues without the system unit.

FOLLOWUP: persistence/sqlite/conversation/sessions.py is changed by lane 44 too (static_prefix_len on update_system_prompt). The copy on this branch already holds BOTH changes (git merge-file, 0 conflicts, against s3/lane-44 2f1792a5bf3c). Take this lane's copy whole, together with lane 44's _store/sessions.py; do not take lane 44's copy after it, that drops search_by_title.
FOLLOWUP: gateway/run_config_loaders.py (lane 32) must keep the fork's provider_routing_agent_kwargs: gateway/kanban_boomerang_wake.py, cron/scheduler.py, gateway/run_background.py, gateway/session_execution.py and tools/delegation_unit_worker.py use it. lane-32-wip has it.
FOLLOWUP: tui_gateway/server.py (lane 43) must keep enable_checkout_admission: hermes_cli/web_server_app.py imports it inside a try, so a loss only logs and the serve admission hold is gone. lane-43-wip has it.
FOLLOWUP: hermes_state_ext.py (no lane, fork only) must stay with _session_title_search_like, _session_title_search_platform_sources and _session_title_search_score: _store/title_search.py imports them. Do not delete it with the old session store.
FOLLOWUP: hermes_cli/web_server_files.py (no lane, merges clean) must keep the fork's _managed_broken_entry; gateway/config_env.py (no lane, merges clean) must keep the fork's inspect_only_load. Both are imported by this lane's files.

## Checks (run 3, on the files of this commit)

```
hermes_cli/_subprocess_compat.py: markers=0 compile=ok names=52 dup=[]
hermes_cli/gateway.py: markers=0 compile=ok names=275 dup=[]
hermes_cli/gateway_launchd.py: markers=0 compile=ok names=45 dup=[]
hermes_cli/gateway_migrate.py: markers=0 compile=ok names=90 dup=[]
hermes_cli/gateway_service_owner.py: markers=0 compile=ok names=41 dup=[]
hermes_cli/profile_distribution.py: markers=0 compile=ok names=42 dup=[]
hermes_cli/profiles.py: markers=0 compile=ok names=106 dup=[]
hermes_cli/psutil_android.py: markers=0 compile=ok names=1 dup=[]
hermes_cli/update_cmd_fleet.py: markers=0 compile=ok names=67 dup=['_unit_main_pid']
hermes_cli/update_cmd_git.py: markers=0 compile=ok names=51 dup=[]
hermes_cli/version_info.py: markers=0 compile=ok names=25 dup=[]
hermes_cli/web_git.py: markers=0 compile=ok names=67 dup=[]
hermes_cli/web_routers/files.py: markers=0 compile=ok names=88 dup=[]
hermes_cli/web_routers/sessions.py: markers=0 compile=ok names=50 dup=[]
hermes_cli/web_server.py: markers=0 compile=ok names=54 dup=[]
hermes_cli/web_server_app.py: markers=0 compile=ok names=5 dup=[]
hermes_cli/web_server_config.py: markers=0 compile=ok names=33 dup=[]
hermes_cli/worktree_ops.py: markers=0 compile=ok names=59 dup=[]
persistence/sqlite/conversation/_store/title_search.py: markers=0 compile=ok names=1 dup=[]
persistence/sqlite/conversation/sessions.py: markers=0 compile=ok names=105 dup=[]
tests/hermes_cli/test_gateway.py: markers=0 compile=ok names=47 dup=[]
tests/hermes_cli/test_gateway_migrate_multiplex.py: markers=0 compile=ok names=65 dup=[]
tests/hermes_cli/test_gateway_remove_legacy_units.py: markers=0 compile=ok names=10 dup=[]
tests/hermes_cli/test_version_info.py: markers=0 compile=ok names=23 dup=[]
tests/hermes_cli/test_web_server_files.py: markers=0 compile=ok names=70 dup=[]
tests/hermes_cli/test_web_server_session_search.py: markers=0 compile=ok names=33 dup=[]
tests/hermes_cli/test_web_server_sessiondb_eventloop.py: markers=0 compile=ok names=12 dup=[]
tests/hermes_cli/test_worktree_selfheal.py: markers=0 compile=ok names=18 dup=[]
tests/persistence_sqlite/conversation_store/test_title_search.py: markers=0 compile=ok names=9 dup=[]
```
`dup` is a function, class or method name defined twice in one scope. The one hit is upstream's own (both parents have it).
The only data file is lane-11.json; it parses.

## Tests

Run 2 on msa2-2 unless the row says run 1 (ci-box): single files through the test gate, on a scaffolded tree: every other lane's conflicted file on upstream's side
and tests/hermes_cli/conftest.py swapped for upstream's. Run 3 ran no test: it had no staged tree, and the 01:20 ruling leaves the
rest to the repair wave. The 24 lane files did not change after these runs.

| Test file (tests/hermes_cli/ unless given) | Result | Class of the red |
|---|---|---|
| test_gateway | 30 passed, 10 skipped | skip reasons not read |
| test_gateway_migrate_multiplex | 70 passed | |
| test_web_server_session_search | 7 passed | |
| tests/persistence_sqlite/conversation_store/test_title_search | 6 passed | before the lane 44 union |
| test_worktree_selfheal | 10 passed | after the fixture fix |
| test_version_info | 24 passed | |
| test_web_server_sessiondb_eventloop | 5 passed (run 1) | |
| test_gateway_remove_legacy_units | 15 passed (run 1) | |
| test_legacy_unit_stop_failures | 6 passed (run 1) | |
| test_web_server_files | 64 passed, 1 failed | test_upload_overwrite_keeps_the_file_group: the test's own chown gets EINVAL in the gate sandbox; a direct call kept the group |
| test_web_server | 173 passed, 1 failed | CANONICAL_PROVIDERS missing; not traced, perhaps hermes_cli/models.py (lane 20) |
| test_profiles | 99 passed, 1 failed, 3 skipped | BLOCKED-BY lane 19: CronLockDegraded missing from cron/jobs.py |
| test_profiles_run_elsewhere | 38 passed, 3 failed | 2 BLOCKED-BY lane 21 (_home_session_guarded in kanban_db.py); 1 compares a directory's st_size (80 against 60), cause NOT confirmed, rerun with TMPDIR on disk |
| tests/gateway/test_profile_resolution | 14 errors | BLOCKED-BY lane 02: TEST_PLACEMENT_ROOT_RECEIPT missing from tests/conftest.py |
| test_profile_distribution | 53 passed, 1 skipped | |
| test_gateway_multiplex_lifecycle | 43 passed | |
| test_web_server_host_header | 60 passed | |
| test_gateway_proc_fallback | 6 passed, 2 skipped | |
| test_gateway_s6_dispatch | 8 passed | |
| test_profiles_memory_hooks | 10 passed | |
| test_update_inventory | 7 passed | |
| test_web_server_gateway_topology | 29 passed | |
| test_gateway_migrate_backends | 30 passed, 4 skipped | |
| test_gateway_multiplex_served_record | 14 passed | |
| test_dashboard_admin_endpoints | 61 passed, 1 skipped | |
| test_update_fleet_check_fail_closed | 28 passed | |
| test_update_old_backend_notice | 50 passed, 1 skipped | |
| test_update_receipt | 27 passed | |
| test_launchd_restart_refresh | 28 passed | |
| test_profile_export_credentials | 13 passed | |
| test_profiles_sidebar_singleflight_fingerprint | 8 passed | |
| test_web_server_profile_unification | 28 passed | |
| test_update_state_compat | 98 passed | |
| test_web_profiles_off_loop | 9 passed | |
| test_web_server_cron_profiles | 62 passed | |
| test_web_server_fs | 93 passed, 8 skipped | |

No red was compared with the base commit. scripts/check_service_definition_writers.py passed in runs 1 and 2. NOT RUN: every other file
of the 533 that name a lane module (run 2 was parked). The repair wave should start with the ones marked "not run" above.
