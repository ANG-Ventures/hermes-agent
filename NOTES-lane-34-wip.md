# Lane 34 WIP (t_0b4af8c7), saved because gpu-box is powering off
NOTHING HERE HAS BEEN TESTED. No test file was run.
Final branch stays parity/s3/lane-34 (one commit on 3307790714c3). This file and lane-34-wip-scripts/ must NOT go into it.

Resolved, untested: gateway/ session_context, hosted_room_links, memory_status, session_automation, session_cron, session_mutations,
session_persistence, session_lifecycle, session_recovery, session_transcript; all lane test files except test_session_continuity.py.
Extra edits: persistence/sqlite/gateway/hosted_room_peers.py, tests/gateway/test_hosted_room_links.py (0600 on -wal/-shm).

Left:
1. gateway/session.py: markers are gone but it still holds the fork's removed mechanism. The second pass (port those methods onto
   RoutingIndexState) was written but never ran and is not saved: that command hung for 420 s before writing a file, cause unknown.
   session_persistence.py already calls names that pass must create: _seed_chat_model_pins(entries),
   _redirect_legacy_alias_routes(entries) -> (merged, retired_keys), _find_session_key_conflict(entries=),
   _retire_mirror_aliases(retired_keys). Also still to edit: session_room_shape.py, hermes_undo.py (StoreContention is transient).
2. tests/gateway/test_session_continuity.py: 1 hunk, markers still in the file (_malformed takes the request object: upstream's side).
3. Fork tests on removed internals: test_c5_session_races, test_session_store_lock_never_spans_io, test_sessions_json_write_off_loop,
   test_no_atomic_write_reachable_from_loop, test_stop_marker_*, test_shutdown_mark_batch_save, test_undo_*.
4. Scaffold, run tests (TOKIO_WORKER_THREADS or 16 cores on 256-thread hosts), ledger lane-34.md and lane-34.json, final commit.

Design: upstream RoutingIndexState and off-lock saves are the only mechanism; _StoreLock and its deferral helpers go. No storage I/O
under _lock (io_guard raises in tests). Store lane interfaces: comments 716042 and 716189 on t_f43b8ee8. Lane 44 keeps retired_keys=
and timings= and raises SessionKeyConflict unwrapped.
FOLLOWUPs seen: hermes_cli/goals/manager.py and loops.py (lane 39): retire_goal/retire_loop now get a storage handle; gateway/run.py:2381
_routing_db (lane 32); kanban_watchers.py:1725, run_busy.py:1449, run_startup.py:816 call _ensure_loaded_locked under _lock.

# Run 2 (msa2-2, 2026-12-23), parked by the operator after about 15 minutes
Run 2 changed NO lane file and ran NO test. It re-staged the merge (fingerprint matches), read the store files and settled the design below.
Files done / left are exactly the lists above. `lane-34-wip-scripts/names.py <files>` (run in the staged merge) prints the function-name comparison.

## Second pass of gateway/session.py, decided, not written
Delete (mechanism replaced by RoutingIndexState): _persist_captured_entry, _persist_captured_entry_fallback, _publish_persisted_entry,
_apply_stale_prune_locked, _prune_stale_sessions_off_lock, _read_routing_sources, _with_lock_released, _defer_while_locked,
_claim_turn_marker_revision. Also the duplicated `stale = self._routing_entry_staleness_in_db(observed)` line in _get_or_create_session_impl.
Port, always: _ensure_loaded(); mutate and take `_routing_save_locked()` under _lock; persist after release.
- _redirect_legacy_alias_routes(entries) -> (merged, retired_keys) and _fold_alias_groups(groups, entries) -> same: memory only, no save.
- session_room_shape._adopt_room_shape_aliases: fold and snapshot under _lock, then _persist_routing_data(*save, retired_keys=...) and
  _retire_mirror_aliases. It still calls _ensure_loaded_locked and _fold_alias_groups_locked.
- migrate_discord_session_keys: same order.
- _retire_mirror_aliases(retired_keys): only when write_sessions_json is off and sessions.json exists; best effort; snapshot under _lock,
  release, then dispatch the mirror save under save_lock (never both locks together).
- _find_session_key_conflict(candidate=None, entries=None). _seed_chat_model_pins(entries): takes the entry itself, since entries are not
  published yet (_chat_pin_key reads self._entries).
- mark_user_stopped / clear_user_stopped: end with _save_entry_durably after the lock is released. Compute the compression tip for
  _stop_applies_to_entry BEFORE taking _lock (it reads state.db).
- clear_model_route_override: full snapshot with the candidate, require_primary=True; publish only if the override is still the captured one;
  save the live entry again if a newer /model set or a newer snapshot landed meanwhile.
- clear_stale_resume_pending, suspend_recently_active: use _update_all_entries_locked (held rows get the verdict too).
- flush: _save_index() then drain_sessions_json_writes(). persist: _save_index(). snapshot_entries, mark_resume_pending_in_memory: _ensure_loaded().
- self._db is None unless pinned now. _routing_entry_staleness_in_db, restore_session, _rewind_via_undo_core and
  has_platform_message_id_answerable must use _persistence_for_session_id / _owned_row. Keep upstream's delegate-child rule from
  _is_session_ended_in_db in the staleness check (it is lost in the wip text), and pass session_key.
- hermes_undo.py (no lane owns it, take it as an extra edit): add a small adapter over a storage handle: get_messages
  (messages.read_transcript + as_wire_row, as SessionDB in lane 08's hermes_state.py does), get_session (sessions.get + as_session_row),
  and rewind_to_message, restore_ids, bump_redo_count from lane 08's `store.fork`. Treat StoreContention as transient there and in
  _is_transient_db_busy. RewindWouldOrphanError now lives in persistence.core.errors (lane 08).
- FOLLOWUP lane 05: gateway/slash_commands.py _undo_tail_suffix sets hermes_undo._session_db = session_store._db (None now): use the adapter.

For tests, overlay the store lanes on the scaffold: parity/s3/lane-08, lane-23, lane-44 (or their -wip branches), and lane-07 when pushed.
