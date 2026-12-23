# Lane 11 (t_0f21b34f) WIP notes, run 2 (parked by the operator, 2026-12-23 about 01:10 PST)

Base 3307790714c3, theirs 8868ca718caa. Run 2 is a second commit on the wip branch (no force-push). The final branch
parity/s3/lane-11 is still ONE commit on the base, without this file.

## Files done
All 24 lane files (resolved in run 1, not changed in run 2). Files outside the lane list, all unowned in the lane table:
- persistence/sqlite/conversation/_store/title_search.py (new), persistence/sqlite/conversation/sessions.py
- tests/hermes_cli/test_gateway_remove_legacy_units.py
- tests/persistence_sqlite/conversation_store/test_title_search.py (new, run 2): the old TestSearchSessionsByTitle cases
- tests/hermes_cli/test_worktree_selfheal.py (run 2): upstream's fixture pins maintenance.auto=false in the repo config, which
  is the fork's "never repack this store" mark (t_81c1f1b8); the fixture now sets it through GIT_CONFIG_* in the environment.

## Checks done in run 2
- Markers 0 and all compile. update_cmd_fleet.py defines _unit_main_pid twice, as BOTH parents do: kept.
- Fork-added and upstream-added lines missing from the result were listed for the 24 files, and the fork delta over upstream was
  read for the product files. No lost behaviour found. _legacy_unit_stopped is now _stop_legacy_unit (raises, does not return
  False). update_cmd_fleet.py and psutil_android.py are upstream's; launchd_label_skip_notice has the fork's foreign-home check.
- The generated systemd unit and launchd plist are still recognised as our own by the foreign-definition guard; the plist keeps
  ProcessType Interactive and PLACEMENT_ROOT_RECEIPT. scripts/check_service_definition_writers.py: OK.

## Tests run on msa2-2 (gate, one file at a time, tests/hermes_cli/conftest.py swapped for upstream's as scaffold)
- test_gateway 30 passed 10 skipped (skip reasons not read); test_gateway_migrate_multiplex 70 passed (whole file);
  test_web_server_session_search 7 passed; test_title_search 6 passed; test_worktree_selfheal 10 passed after the fixture fix.
- test_web_server_files 64 passed, 1 failed: test_upload_overwrite_keeps_the_file_group. The test's own chown gets EINVAL in the
  gate sandbox, before product code runs. A direct call of upload_managed_file outside the sandbox kept the group.
- Wider list of 533 files, stopped when parked. A file missing here has NOT run. The run was killed, so a last row with no counts
  is the kill, not a result:
```
rc=1 tests/hermes_cli/test_web_server.py 1 failed, 173 passed in 36.56s
rc=1 tests/hermes_cli/test_profiles.py 1 failed, 99 passed, 3 skipped in 27.49s
rc=0 tests/hermes_cli/test_gateway_multiplex_lifecycle.py 43 passed in 3.75s
rc=0 tests/hermes_cli/test_web_server_host_header.py 60 passed, 1 warning in 7.65s
rc=0 tests/hermes_cli/test_version_info.py 24 passed in 7.84s
rc=1 tests/hermes_cli/test_profiles_run_elsewhere.py 3 failed, 38 passed in 2.37s
rc=0 tests/hermes_cli/test_gateway_proc_fallback.py 6 passed, 2 skipped in 0.51s
rc=0 tests/hermes_cli/test_gateway_s6_dispatch.py 8 passed in 0.51s
rc=0 tests/hermes_cli/test_profile_distribution.py 53 passed, 1 skipped in 1.53s
rc=0 tests/hermes_cli/test_profiles_memory_hooks.py 10 passed in 6.49s
rc=0 tests/hermes_cli/test_update_inventory.py 7 passed in 0.51s
rc=0 tests/hermes_cli/test_web_server_gateway_topology.py 29 passed in 2.17s
rc=1 tests/gateway/test_profile_resolution.py 14 errors in 1.02s
rc=0 tests/hermes_cli/test_gateway_migrate_backends.py 30 passed, 4 skipped in 2.61s
rc=0 tests/hermes_cli/test_gateway_multiplex_served_record.py 14 passed in 2.10s
rc=0 tests/hermes_cli/test_dashboard_admin_endpoints.py 61 passed, 1 skipped in 10.20s
rc=0 tests/hermes_cli/test_update_fleet_check_fail_closed.py 28 passed in 17.84s
rc=0 tests/hermes_cli/test_update_old_backend_notice.py 50 passed, 1 skipped in 5.51s
rc=0 tests/hermes_cli/test_update_receipt.py 27 passed in 24.65s
rc=0 tests/hermes_cli/test_launchd_restart_refresh.py 28 passed in 2.16s
rc=0 tests/hermes_cli/test_profile_export_credentials.py 13 passed in 4.95s
rc=0 tests/hermes_cli/test_profiles_sidebar_singleflight_fingerprint.py 8 passed in 2.39s
rc=0 tests/hermes_cli/test_web_server_profile_unification.py 28 passed in 4.44s
rc=1 tests/hermes_cli/test_worktree_selfheal.py 2 failed, 8 passed in 2.11s
rc=0 tests/hermes_cli/test_update_state_compat.py 98 passed in 46.29s
rc=0 tests/hermes_cli/test_web_profiles_off_loop.py 9 passed in 2.08s
rc=0 tests/hermes_cli/test_web_server_cron_profiles.py 62 passed in 4.09s
rc=0 tests/hermes_cli/test_web_server_fs.py 93 passed, 8 skipped in 8.80s
```
Reds read (none was compared with the base commit; any other red above was not read):
- test_web_server: CANONICAL_PROVIDERS missing (not traced; perhaps hermes_cli/models.py, lane 20)
- test_profiles: CronLockDegraded missing from cron/jobs.py, lane 19
- test_profiles_run_elsewhere: 2 of 3 are _home_session_guarded missing from hermes_cli/kanban_db.py, lane 21. The third compares
  a directory's st_size (80 against 60); tmpfs is my guess, not confirmed. Rerun with TMPDIR on disk
- gateway/test_profile_resolution: TEST_PLACEMENT_ROOT_RECEIPT missing from tests/conftest.py, lane 02
- test_worktree_selfheal: this row is from before the fixture fix

## Left
1. The rest of the wider test list. To rebuild it: test files that import a lane module and whose name matches gateway, launchd,
   profile, web, dashboard, worktree, update, version, legacy, service, files, session, git, title or migrate.
2. The st_size red above.
3. lane-11.md and lane-11.json (extra_edits: the 5 files above), then the one final commit.

FOLLOWUP (lane 32): gateway/run_config_loaders.py must keep the fork's provider_routing_agent_kwargs (3 callers).
OPERATOR-DECISION to write in the ledger: legacy units are removed AFTER the new definition is written, and a system legacy unit
that needs root makes the install exit 1 (fork behaviour kept; upstream removes first and continues).

## persistence/sqlite/conversation/sessions.py against upstream 8868ca718caa
```diff
diff --git a/persistence/sqlite/conversation/sessions.py b/persistence/sqlite/conversation/sessions.py
index 2e4338e5217..e75c42b6488 100644
--- a/persistence/sqlite/conversation/sessions.py
+++ b/persistence/sqlite/conversation/sessions.py
@@ -58,6 +58,7 @@ from ._store.sessions import (
     update_session_runtime_lock, update_session_tool_names, update_system_prompt,
 )
 from ._store.telegram import list_unlinked_telegram_sessions_for_user
+from ._store.title_search import search_session_ids_by_title
 from ._store.titles import (
     _resolve_title_conflict, get_next_title_in_lineage, get_session_by_title, get_session_title,
     get_session_title_source, resolve_session_by_title, sanitize_title, set_auto_title, set_session_title,
@@ -996,6 +997,17 @@ class SQLiteSessionRepository:
             )
         return tuple(_list_entry(holder, row) for row in rows)
 
+    def search_by_title(
+        self, text: str, *, limit: int = 20, include_archived: bool = True
+    ) -> tuple[SessionListEntry, ...]:
+        """Fork: sessions matching *text* by title, channel/thread name or platform, best first
+        (``_store.title_search``). This backend only: not a verb of the ``SessionRepository`` contract."""
+        holder = self._store.holder()
+        with refusals(holder):
+            rows = [get_session_rich_row(holder, sid) for sid in search_session_ids_by_title(
+                holder, text, limit=limit, include_archived=include_archived)]
+        return tuple(_list_entry(holder, row) for row in rows if row)
+
     def count_sessions(self, query: SessionCountQuery = SessionCountQuery()) -> int:
         holder = self._store.holder()
         with refusals(holder):
```
