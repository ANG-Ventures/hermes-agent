# Parity slice 3, lane 34 (gw-sessions), card t_0b4af8c7

Base 3307790714c3, upstream 8868ca718caa. Conflict fingerprint matched the brief: cfc9b604f4d8f015a64e0e97eaad6b282891b224ad0d2ec6426ac052148b7cdb.
This commit does not build alone. It needs lanes 07, 08, 23 and 44 (the storage interface) and lane 32 (the runner).

Design: upstream's RoutingIndexState and off-lock saves are the only mechanism. The fork's `_StoreLock` and its deferral helpers are removed, and the fork behaviours that used them are ported. Every method loads first, changes memory and takes a snapshot under `_lock`, and writes after release. `SessionStore._db` is None unless a test pins it.

## Files

| File | Choice, why, risk |
|---|---|
| gateway/session_persistence.py | both. Upstream's load, save and per-key write locks; the fork's sessions.json writer thread, retired_keys, uniqueness refusal and write timings kept. |
| gateway/session.py | both. Upstream's RoutingIndexState, off-lock saves and storage interface; the fork's route-uniqueness guard, alias folds, chat model pins, /stop marker, boot-resume marks, undo and answerability lookups are ported onto them. Risk: highest in the lane, see NO-GUARD. |
| gateway/session_lifecycle.py | both. Upstream's candidate persistence; fork's turn marker, resume kind, and stale rules kept. |
| gateway/session_transcript.py | both. Upstream's repository calls; fork's spool and retry behaviour kept. |
| gateway/session_context.py | both. All 11 fork names that clean files import are present. |
| gateway/session_recovery.py | both. Upstream's recovery; fork's supersede-on-rotation of /goal and /loop kept. |
| tests/gateway/test_compression_failure_session_sync.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_info.py | both. Upstream's fixture address 127.0.0.1:4000 is a fleet lane-door port that the fork's conftest refuses; changed to :4999. |
| tests/gateway/test_session_model_reset.py | both sides merged; expectations follow the storage interface. |
| gateway/hosted_room_links.py | upstream; the fork's `_make_private` moved to persistence/sqlite/gateway/hosted_room_peers.py, where the write now is. |
| gateway/memory_status.py | both. |
| gateway/session_automation.py | both. Five fold helpers upstream removed are gone; the fork had not changed them. |
| gateway/session_cron.py | both. |
| gateway/session_mutations.py | both. |
| tests/gateway/test_canonical_resume_display_projection.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_hosted_rooms.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_context_inheritance.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_continuity.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_model_override_persistence.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_split_brain.py | both sides merged; expectations follow the storage interface. |
| tests/gateway/test_session_store_lock_never_spans_io.py | deleted. It tests the removed `_StoreLock`. test_session_store_lock_off_io.py, its wave2c file and persistence/core/io_guard.py (raises in tests) check the same rule. |

Extra edits, none owned by another lane:

- gateway/session_room_shape.py: fold and snapshot under the lock, persist after release.
- hermes_undo.py: PersistenceUndoStore adapter over a storage handle; a busy store error is retryable.
- persistence/sqlite/gateway/hosted_room_peers.py: new upstream module; owner-only mode on the database, -wal and -shm before and after a grant write.
- tests/gateway/restart_test_helpers.py: the bare runner gets `_resumed_this_boot`, which run_startup.py writes.
- tests/gateway/test_boot_resume_attempt_cap.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_boot_resume_skips_finished_sessions.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_c5_session_races.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_has_platform_message_id_answerable.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_hosted_room_links.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_legacy_alias_redirect.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_matrix_room_shape_routes.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_sessions_json_write_off_loop.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_session_store_never_persisted_stub.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_shutdown_mark_batch_save.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_stop_marker_single_row_write.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_telegram_redelivery_live.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_undo_drain_guard.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_undo_error_honesty.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_undo_redo_half_turn.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.
- tests/gateway/test_user_stopped_never_resumes.py: fork test ported off `store._db` or the removed lock internals; no assertion weakened on purpose.

## Moved and removed names

- `_routing_db` -> `_routing_persistence`. Dropped: the fork's rule that a re-pointed `hermes_state.DEFAULT_DB_PATH` also moves the routing store. That module is now a stand-in, and the tests that patch the constant also set HERMES_HOME.
- `_import_legacy_sessions_json` -> `_import_legacy_sessions_json_into`. Dropped: the fork's `legacy_data` / `legacy_error` arguments, which carried a read done with the lock released; upstream loads into detached dicts instead.
- `_apply_stale_prune_locked`, `_prune_stale_sessions_off_lock`, `_plan_stale_prune`, `_read_routing_sources` -> upstream's `_prune_stale_entries_dict` and detached load.
- `_persist_captured_entry`, `_persist_captured_entry_fallback`, `_publish_persisted_entry` -> `_persist_entry_candidate` and `_save_entry_durably`.
- `_redirect_legacy_alias_routes_locked`, `_fold_alias_groups_locked`, `_seed_chat_model_pins_locked` -> same names without `_locked`; they take the entries and only change memory.
- `_StoreLock`, `_defer_while_locked`, `_with_lock_released`, `_claim_turn_marker_revision`, `_stop_applies_to_entry_locked`, `_write_sessions_json_unlocked`: removed with the mechanism.
- Other names absent from the result were removed by upstream and unchanged in the fork (checked by syntax tree).

## Registry features and guards

- Row 3, chat model pins: seeded on every load by `_settle_loaded_routes`. Guard: test_chat_model_pins.py.
- Row 4, cron approval gate reads the ContextVar: `is_cron_session` kept. Guard: test_cron_session_contextvar.py (11 of 12 pass; the red is lane 42, see FOLLOWUP).
- Row 72, /stop marker is a single-entry write, durable before return: `_save_entry_durably`. Guard: test_stop_marker_single_row_write.py, test_user_stopped_never_resumes.py.
- Row 73, reset retires /goal and /loop: Guard: tests/fork_canaries/test_fork_canary_goal_loop_gc.py.
- Route uniqueness: test_c5_session_races.py. Alias folds: test_legacy_alias_redirect.py, test_matrix_room_shape_routes.py.
- sessions.json written off the loop: test_sessions_json_write_off_loop.py. Shutdown marks saved as one batch: test_shutdown_mark_batch_save.py.
- Half-turn undo and redo, honest errors: test_undo_redo_half_turn.py, test_undo_error_honesty.py, test_undo_drain_guard.py.
- Grants never readable in WAL sidecars: test_hosted_room_links.py.
- "Guard" means the test covers the behaviour and passes. I did not remove each behaviour to see the test fail.

NO-GUARD: clear_model_route_override saving again when a newer /model lands during its write: I found no test for that race.
NO-GUARD: `_undo_tail_suffix` (lane 05) reads through the active profile's handle; no test here covers it with two profiles.
OPERATOR-DECISION: none.

## Follow-ups

FOLLOWUP (lane 08): hermes_state.py SessionDB.get_messages: add `preserve_unparseable_tool_calls: bool = False` and pass it into TranscriptRead (diff in lane-34.md). Without it gateway/run.py (three calls: boot resume check, supersession check, /stop marker) gets a TypeError that is caught and logged, so user_stopped_message_id stays None and the boot gate cannot judge the transcript. Proven: 8 reds in test_user_stopped_never_resumes.py became 3, and those 3 were stale tests, fixed here.

FOLLOWUP (lane 32): gateway/run.py _persist_telegram_aggregate_constituents: it reads `session_store._db`, which is now None unless pinned, so the companion rows (INV-6) are silently never written and a redelivered part of an aggregated Telegram message is answered twice. Use `_persistence_for_session_id(session_id).messages` (diff in lane-34.md). Proven: test_telegram_redelivery_live.py is 1 red with lane 32's file, 8 passed with the diff.

FOLLOWUP (lane 32): gateway/run.py _describe_state_db_write_lock_holders: `store._routing_db.db_path` is gone, so every slow /stop logs 'holder unknown'. Use `persistence_assembly.store_location(store._routing_persistence.scope)` (diff in lane-34.md). Proven by test_stop_marker_slow_write_attribution.py.

FOLLOWUP (lane 12): gateway/kanban_watchers.py the routing lookup that builds `_WakeRoutingIdentity` (near line 1725): call `store._ensure_loaded()` BEFORE `with store._lock:` and remove `store._ensure_loaded_locked()` inside it: a first load under the lock is storage I/O under a MemoryLock. Not covered by a test I ran.

FOLLOWUP (lane 50): tests/gateway/test_active_turn_recovery.py 4 tests: stale on `store._db.append_message`, `_lock.held_by_current_thread()` and the `_save_entry` call shape (`revision=`). Apply the diff in lane-34.md. Proven: 4 failed became 32 passed.

FOLLOWUP (lane 08): tests/gateway/test_stop_marker_slow_write_attribution.py test_stop_stages_carry_store_substages_and_invoke_lag: the SimpleNamespace store needs `snapshot_stop_targets=lambda *_a, **_k: []` (diff in lane-34.md). Proven: 7 passed.

FOLLOWUP (lane 42): gateway/outbound/send.py _has_messaging_origin, _warn_unexpected_home_fallback: both import `_get_session_platform` (and `get_current_session_key`) from tools.approval; under tests that raises 'tools.approval has moved', the except returns False, and a chat turn's bare send goes to the home channel. Import both from approval.context. Seen in test_cron_session_contextvar.py::test_resolve_send_target_origin_after_cron_cycle.

FOLLOWUP (lane none): tests that use `store._db` or `session_store._db` : `SessionStore._db` is None unless a test pins it. Recipe: `SessionDB(db_path=store_location(store.persistence.scope))` for writing test rows, never `store._db = SessionDB(...)`. Known red and not fixed here: tests/discord/test_restart_backfill_steered_message.py (3).

FOLLOWUP (lane none): tests/gateway/test_routing_save_contention.py whole file (46 reds): it calls SessionDB.replace_gateway_routing_entries, save_gateway_routing_entry and _gateway_route_snapshot_pairs, which moved to persistence/sqlite/gateway/routing.py (lane 44) and _route_validation.py (lane 08). Port to `store.routing.*`.

FOLLOWUP (lane none): tests/gateway/test_stop_durable_recovery.py 4 upstream tests: stale against the fork: three expect /stop to discard a queued message (the fork keeps the queue on stop_command*), one expects /stop to interrupt background units (refused by R3-5). Adapt or drop these four cases.

FOLLOWUP (lane none): tests/gateway/test_plugin_injected_turn.py, tests/gateway/test_plugin_injected_turn_person_controls.py all (27 reds): lane 32 lists them as blocked by this lane; they are still red with the store loading. authority.sessions has no row for the chat. Inferred, not proven: gateway/run_inbound.py bypasses the session authority when chat_queue_in_process() is true (registry feature 78), and these upstream tests need that switch off.

Exact diffs, against lane 32, 08 and 50 as pushed at 04:00 PST:

```diff
--- a/gateway/run.py
+++ b/gateway/run.py
@@ -2199,10 +2199,12 @@
 def _describe_state_db_write_lock_holders(store: Any, window_s: float) -> str:
     """Executor job: who held the routing store's state.db write lock in the last ``window_s``.
 
-    Resolves the DB handle here, off the event loop: ``SessionStore._routing_db`` can take the
+    Resolves the DB handle here, off the event loop: ``SessionStore._routing_persistence`` can take the
     store's lock (t_41843f70; tests/gateway/test_no_agent_construction_on_event_loop.py).
     """
-    db_path = getattr(getattr(store, "_routing_db", None), "db_path", None)
+    from persistence_assembly import store_location
+    routing = getattr(store, "_routing_persistence", None)
+    db_path = store_location(routing.scope) if routing is not None else None
     if not db_path:
         return "holder unknown: no routing state.db"
     from persistence.sqlite._state.lockowners import describe_write_lock_holders
@@ -8253,23 +8255,20 @@
         session_id = getattr(session_entry, "session_id", None)
         if session_id is None:
             return
-        db = getattr(self.session_store, "_db", None)
-        if db is None:
+        lookup = getattr(self.session_store, "_persistence_for_session_id", None)
+        store = lookup(session_id) if callable(lookup) else None
+        if store is None:
             return
+        from persistence.conversation.messages import NewMessage
         for mid in ids:
             mid = str(mid)
             if first is not None and mid == first:
                 continue  # the conversational turn row already stamps the first
             try:
-                if db.has_platform_message_id(session_id, mid):
+                if store.messages.has_platform_message_id(session_id, mid):
                     continue  # already recorded (idempotent)
-                db.append_message(
-                    session_id,
-                    "user",
-                    content="",
-                    platform_message_id=mid,
-                    observed=True,
-                )
+                store.messages.append(session_id, NewMessage(
+                    role="user", content="", platform_message_id=mid, observed=True))
             except Exception:
                 logger.debug(
                     "scope-B: failed to persist companion observed row for %s", mid,
--- a/hermes_state.py
+++ b/hermes_state.py
@@ -489,12 +489,13 @@
     def get_messages(
         self, session_id: "str", include_inactive: "bool" = False, include_compacted: "bool" = False,
         limit: "Optional[int]" = None, offset: "int" = 0, latest: "bool" = False, after_id: "Optional[int]" = None,
-        include_ancestors: "bool" = False,
+        include_ancestors: "bool" = False, preserve_unparseable_tool_calls: "bool" = False,
     ) -> "list[dict[str, Any]]":
         from persistence.conversation.messages import TranscriptRead
 
         request = TranscriptRead(view=_transcript_view(include_inactive, include_compacted), limit=limit,
-                                 offset=offset, latest=latest, after_id=after_id, include_lineage=include_ancestors)
+                                 offset=offset, latest=latest, after_id=after_id, include_lineage=include_ancestors,
+                                 preserve_unparseable_tool_calls=preserve_unparseable_tool_calls)
         return [row.as_wire_row() for row in self._store.messages.read_transcript(session_id, request)]
 
     @_held
--- a/tests/gateway/test_active_turn_recovery.py
+++ b/tests/gateway/test_active_turn_recovery.py
@@ -12,7 +12,7 @@
 from pathlib import Path
 from types import SimpleNamespace
 from typing import Any, cast
-from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
+from unittest.mock import ANY, AsyncMock, MagicMock, PropertyMock, patch
 
 import pytest
 
@@ -52,6 +52,14 @@
     store.close_all_db_handles()
 
 
+def _seed_db(store: SessionStore):
+    """The store's own state.db, opened for writing test rows."""
+    from hermes_state import SessionDB
+    from persistence_assembly import store_location
+
+    return SessionDB(db_path=store_location(store.persistence.scope))
+
+
 def _entry_for(store: SessionStore, source: SessionSource) -> SessionEntry:
     key = store._generate_session_key(source)
     with store._lock:
@@ -130,7 +138,7 @@
 
     def _tracking_save_entry(*args, **kwargs):
         # t_cc8533d1: the durable write must run with the store lock released.
-        held_during_save.append(store._lock.held_by_current_thread())
+        held_during_save.append(store._lock.locked())
         return real_save_entry(*args, **kwargs)
 
     store._save_entry = MagicMock(side_effect=_tracking_save_entry)
@@ -140,6 +148,7 @@
     store._save_entry.assert_called_once_with(
         entry.session_key,
         entry_data=store._entries[entry.session_key].to_dict(),
+        revision=ANY,
     )
 
     store._save_entry.reset_mock()
@@ -147,6 +156,7 @@
     store._save_entry.assert_called_once_with(
         entry.session_key,
         entry_data=store._entries[entry.session_key].to_dict(),
+        revision=ANY,
     )
     assert held_during_save == [False, False]
 
@@ -525,7 +535,7 @@
     runner, store = _db_runner(tmp_path)
     source = _turn(store, "cut-mid-turn", marked=True, reply=None)
     entry = _entry_for(store, source)
-    store._db.append_message(session_id=entry.session_id, role="assistant", content="Operation interrupted.",
+    _seed_db(store).append_message(session_id=entry.session_id, role="assistant", content="Operation interrupted.",
                              finish_reason="interrupt_close")
 
     assert await runner._recover_unclean_sessions() == (1, 0)
@@ -545,14 +555,14 @@
     entry = _entry_for(store, source)
     call = {"id": "call_1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
     if final is None:
-        store._db.append_message(session_id=entry.session_id, role="assistant",
+        _seed_db(store).append_message(session_id=entry.session_id, role="assistant",
                                  content="Closing #5559, since it swept in other sessions' skill edits:",
                                  tool_calls=[call], finish_reason="tool_calls")
     else:
-        store._db.append_message(session_id=entry.session_id, role="assistant", content="Checking.",
+        _seed_db(store).append_message(session_id=entry.session_id, role="assistant", content="Checking.",
                                  tool_calls=[call], finish_reason="tool_calls")
-        store._db.append_message(session_id=entry.session_id, role="tool", content="ok", tool_call_id="call_1")
-        store._db.append_message(session_id=entry.session_id, role="assistant", content=final)
+        _seed_db(store).append_message(session_id=entry.session_id, role="tool", content="ok", tool_call_id="call_1")
+        _seed_db(store).append_message(session_id=entry.session_id, role="assistant", content=final)
     assert store.mark_resume_pending(entry.session_key, "shutdown_timeout")
     return source
 
--- a/tests/gateway/test_stop_marker_slow_write_attribution.py
+++ b/tests/gateway/test_stop_marker_slow_write_attribution.py
@@ -282,7 +282,8 @@
         return True
 
     runner.session_store = SimpleNamespace(
-        _entries={key: SimpleNamespace(session_id="sess-a")}, mark_user_stopped=_mark)
+        _entries={key: SimpleNamespace(session_id="sess-a")}, mark_user_stopped=_mark,
+        snapshot_stop_targets=lambda *_a, **_k: [])
     runner.hooks = MagicMock()
     runner.hooks.emit = AsyncMock()
     agent = MagicMock()
```

## Tests

Run with pytest directly, one file at a time, on msa2-3, HOME sandboxed, HERMES_HOME unset, NOT through the test gate. The tree was the staged merge overlaid with every lane branch pushed at the time (many were still -wip) and lane 00, with upstream's side for the rest, and with the diffs above applied. File names without a folder are in tests/gateway/.

| Test file | Result | Class or note |
|---|---|---|
| test_session.py | 50 passed |  |
| test_session_store_lock_off_io.py | 45 passed |  |
| test_session_store_lock_off_io_wave2c.py | 12 passed |  |
| test_session_store_lock_io.py | 5 passed |  |
| test_routing_save_fast_path.py | 11 passed |  |
| test_session_routing_state.py | 1 passed |  |
| test_routing_entry_origin_heal.py | 5 passed |  |
| test_held_route_late_platform.py | 15 passed |  |
| test_multiplex_session_db_profile_scope.py | 20 passed |  |
| test_session_store_stale_prune.py | 7 passed |  |
| test_compression_failure_session_sync.py | 3 passed |  |
| test_session_info.py | 19 passed |  |
| test_session_model_reset.py | 27 passed |  |
| test_canonical_resume_display_projection.py | 2 passed |  |
| test_hosted_rooms.py | 46 passed |  |
| test_session_context_inheritance.py | 10 passed |  |
| test_session_continuity.py | 12 passed |  |
| test_session_model_override_persistence.py | 9 passed |  |
| test_session_split_brain.py | 6 passed |  |
| test_c5_session_races.py | 5 passed |  |
| test_has_platform_message_id_answerable.py | 5 passed |  |
| test_hosted_room_links.py | 6 passed |  |
| test_legacy_alias_redirect.py | 8 passed |  |
| test_matrix_room_shape_routes.py | 21 passed |  |
| test_session_store_never_persisted_stub.py | 3 passed |  |
| test_sessions_json_write_off_loop.py | 12 passed |  |
| test_shutdown_mark_batch_save.py | 9 passed |  |
| test_stop_marker_single_row_write.py | 2 passed |  |
| test_undo_drain_guard.py | 8 passed |  |
| test_undo_error_honesty.py | 14 passed |  |
| test_undo_redo_half_turn.py | 16 passed |  |
| test_undo_no_user_turn.py | 1 passed |  |
| test_undo_rewind_session.py | 4 passed, 2 xfailed |  |
| tests/test_undo_redo_stack.py | 18 passed |  |
| test_user_stopped_never_resumes.py | 17 passed | needs FOLLOWUP hermes_state.py |
| test_boot_resume_skips_finished_sessions.py | 24 passed | run only with FOLLOWUP hermes_state.py applied |
| test_boot_resume_attempt_cap.py | 20 passed | run only with FOLLOWUP hermes_state.py applied |
| test_telegram_redelivery_live.py | 8 passed | 1 red without FOLLOWUP run.py |
| test_active_turn_recovery.py | 32 passed | with the FOLLOWUP diff; 4 red without |
| test_stop_marker_slow_write_attribution.py | 7 passed | with the FOLLOWUP diffs; 2 red without |
| test_stop_marker_fast_lookup.py | 2 passed | lane 32's version |
| test_chat_model_pins.py | 4 passed |  |
| test_model_override_persistence.py | 8 passed |  |
| tests/fork_canaries/test_fork_canary_goal_loop_gc.py | 30 passed |  |
| test_session_mutation_model.py | 12 passed |  |
| test_local_session_recovery.py | 5 passed |  |
| test_memory_status.py | 22 passed |  |
| test_session_cron.py | 4 passed |  |
| test_clean_shutdown_marker.py | 3 passed |  |
| test_control_socket_wake.py | 34 passed | was blocked by this lane in lane 32's ledger |
| test_deferred_restart_taxonomy.py | 61 passed | same |
| test_preagent_setup_stop.py | 9 passed | same |
| test_stop_keeps_background_delegations.py | 4 passed | same; R3-5 |
| test_stop_keeps_chat_processes.py | 3 passed | same; R3-5 |
| test_secondary_route_fence_scope.py | 5 failed, 11 passed | red on the base too: 7 failed at 3307790714c3 on this host, the 5 are among them |
| test_delegate_route_owner_restore.py | 2 failed, 10 passed | stale: new upstream tests expect the index not to be loaded when the runner is built; the fork's runner loads it |
| test_stop_durable_recovery.py | 4 failed, 7 passed | stale against the fork, see FOLLOWUP |
| test_cron_session_contextvar.py | 1 failed, 11 passed | lane 42, see FOLLOWUP |
| test_no_atomic_write_reachable_from_loop.py | 2 failed, 11 passed | one of the two is red on the base too; the call sites listed are outside this lane's files; not analysed further |
| test_restart_resume_pending.py | 19 failed, 63 passed | file is lane 12's; 17 of them are `_idle_gap_anchor_ts` set on None in gateway/run.py (lane 32), not in the store |
| test_voice_restart_cancel_recovery.py | 11 failed | lane 50's file; cause not found |
| tests/discord/test_restart_backfill_steered_message.py | 3 failed, 2 passed | stale on `store._db`, see FOLLOWUP |
| test_routing_save_contention.py | 46 failed | stale, see FOLLOWUP |
| test_plugin_injected_turn.py, ..._person_controls.py | 27 failed | see FOLLOWUP |
| test_runtime_bootstrap_lifecycle.py | 2 failed, 1 passed | the two drain cases lane 32 already lists as a follow-up |
| tests/acp_adapter/test_acp_delegate_inline.py | not run (collection error) | imports acp_adapter.server, which upstream removed (lane 43) |
| tests/tools/test_subagent_send_origin.py | not run (skipped by the file itself) |  |

## Checks

```
files checked: 40 (20 resolved, 20 extra)
conflict markers (all four tokens): 0
Python parses and compiles: 40 of 40
duplicate function, class or test names in one scope: 0
```

The function-name comparison against both sides is answered under "Moved and removed names": no upstream-added name is missing, and every missing fork-added name is listed there or in the Files table.
