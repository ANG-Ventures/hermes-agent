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
