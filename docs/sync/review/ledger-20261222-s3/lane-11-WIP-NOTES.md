# Lane 11 (t_0f21b34f) WIP notes: host going down, not the final branch

Base 3307790714c3, theirs 8868ca718caa. Final branch name stays parity/s3/lane-11 (one commit, without this file).

## Files done
All 24 lane-11 files are resolved, marker-free and compile. No lane file is left to resolve.

Three files outside the lane list are included on purpose:
- persistence/sqlite/conversation/_store/title_search.py (new): the fork's session title search; upstream deleted SessionDB, its old home.
- persistence/sqlite/conversation/sessions.py: upstream's file plus the one method that calls it (diff below). In no lane's list.
- tests/hermes_cli/test_gateway_remove_legacy_units.py: merged file, expectations changed to the fork's order (legacy units removed after
  the new definition is written; a system legacy unit that needs root exits 1). Check that no other lane owns it before the final commit.

## Test state (half-merged tree, scaffold.sh 11, tests/hermes_cli/conftest.py swapped for upstream's)
- Passed: test_version_info 24, test_web_server_session_search 7, test_web_server_sessiondb_eventloop 5,
  test_gateway_remove_legacy_units 15, test_legacy_unit_stop_failures 6. scripts/check_service_definition_writers.py: OK.
- test_gateway_migrate_multiplex: 66 passed, 4 failed; after fixes those were rerun by -k (7 passed). Whole file NOT rerun since.
- test_gateway: 27 passed, 3 failed (test_gateway_run_subprocess_preserves_daemon_exit_codes): the fork's shadow-cwd guard refuses a
  checkout under /Volumes/fleet-scratch. Not rerun from another path.
- test_web_server_files: 64 passed, 1 failed (test_upload_overwrite_keeps_the_file_group, OSError EINVAL). Cause not established.

## Left
1. Rerun test_gateway_migrate_multiplex.py whole; settle the 4 failures above (compare with the base commit).
2. Run the wider related tests (about 209 files: gateway, launchd, profiles, web_server, worktree, update). They have NOT run: that
   attempt died on an empty -k argument in the runner script.
3. Port the title search cases from tests/test_hermes_state_core.py (at 3307790714c3) to a new test for title_search.py.
   Only the endpoint tests are there so far.
4. Write the lane ledger, make the one final commit, push parity/s3/lane-11.

FOLLOWUP: gateway/run_config_loaders.py needs the fork's provider_routing_agent_kwargs kept (callers: gateway/session_execution.py,
gateway/kanban_boomerang_wake.py, tools/delegation_unit_worker.py). The scaffolded copy lacked it; I appended it as scaffold only.
On the 256-thread hosts limit test runs to 16 cores (taskset), per the operator.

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
