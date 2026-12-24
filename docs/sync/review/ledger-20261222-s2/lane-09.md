# Lane 09 (gw-lifecycle) ledger, parity slice 2 (upstream v0.23.0)

Card t_aafa1787. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced: `24cfa78d683c...`.
14 files, all resolved, plus the 3 `extra_edits`. No deletions. The commit is not buildable alone.
Lint normalising (R4: upstream's ruff config, safe fixes, applied to base and fork before the three-way merge) was used on all 14 files. The name comparison under Checks covers each one. Fork `# noqa` comments that upstream's config calls unused went with it.

## Files

- `gateway/session_lifecycle.py`: both, no hunk left after normalising. Upstream's `_local_receipt_target`, `_api_bound` and pending-row guard sit beside the fork's persist-first turn markers. Upstream's `_set_turn_marker_locked` is not taken: the fork had already replaced it. Risk: none known.
- `gateway/session_recovery.py`: both sides kept at the one hunk. Risk: none known.
- `gateway/session_state.py`, `gateway/session_transcript.py`, `gateway/shutdown_flush.py`, `gateway/shutdown_forensics.py`: no hunk left after normalising; fork code in upstream's formatting. Risk: none known.
- `hermes_cli/mem_trim.py`: upstream structure (separate stamp for allocator-only trims). Both stamps start at `-inf`, because monotonic time starts at boot and 0.0 reads as "just trimmed"; upstream had 0.0 for the new one. Risk: none known.
- `tests/gateway/conftest.py`: both sides kept. It needs the fork's `TEST_PLACEMENT_ROOT_RECEIPT` in `tests/conftest.py`.
- `gateway/run_adapters.py`: upstream structure; the secondary-profile reconnect code moved to `run_adapters_recovery.py`. The backoff line has both deltas: upstream's `retry_now` and the fork's per-platform cap (`_reconnect_backoff(attempt, platform)`). Risk: none known.
- `gateway/shutdown_watchdog.py`: fork structure (it dumps asyncio tasks, so `_write_watchdog_dump` takes `loop`). Upstream's `event` argument and its dump for the loop-liveness watchdog are added. Risk: none known.
- `gateway/run_startup.py`: both. Upstream removed the free-tier bootstrap (two functions the fork had not changed), so it goes. Risk: none known.
- `gateway/run_shutdown.py`: both. `_finalize_session_off_loop` moved to `run_shutdown_session_end.py` (fork had not changed it) and its new return value is used. The restart-failure counters stay the fork's, because their entries also hold replay-breaker state that upstream's `stuck_loop_counts.py` would lose. `_clear_restart_failure_count` is now async, as upstream's caller in `run_turn_persistence.py` awaits it; the fork's worker-thread gate calls the new sync `_drop_restart_failure_entry`. Risk: `gateway/stuck_loop_counts.py` has no caller now.
- `gateway/session.py`: both. The fork's off-lock staleness checks stay, and upstream's local-receipt, API-bound and pending-row guards are added inside them. `reset_session` takes upstream's local-session path first. `profile_from_session_key_namespace` moved to `hermes_state_keys`. The pending-row set is read through `_lazy`, so partly built stores in tests work. Risk: the busiest merge in the lane; read the staleness block first if a session resets unexpectedly.
- `gateway/run.py`: upstream structure. The init phases and `start_gateway` phases left for the two files below. The config-to-env bridge stays in the fork's `hermes_cli/process_bootstrap.py`, which cron scripts share, so upstream's inline copies are not taken. Hygiene compression passes both `trigger` and `trigger_reason`. The hard-exit steps are the union, with the fork's lane fencing before upstream's metrics flush. `_persist_active_agents` left for lane 03's `run_agent_cache.py`, which holds the fork's off-loop write and `active_agent_keys` plus upstream's peak counter; the copy here is removed as lane 03 asked. Risk: see Busy messages below.

## Extra edits (read in full after the merge)

- `gateway/run_adapters_recovery.py`: upstream, with the fork's per-platform backoff cap on the moved reconnect loop.
- `gateway/run_runtime_init.py`: upstream, with the fork's state carried in: turn-lease callbacks and stale wait, `_draining_turns`, restart breadcrumbs, startup-restore counters, auto-resume store.
- `gateway/run_bootstrap.py`: upstream, with the fork's changes carried in: configurable replace grace, queued stderr handler, in-process shutdown diagnostic, `wake` control verb, cron dispatch gate, boot preload, fork signal reset, no-fork spawn hook, shared start env. `_start_gateway_resolve_terminal_cwd` is dropped because the fork's `apply_start_env()` does that job. Both lane 05 follow-ups for this file are done: `wake` is registered, and the lifecycle startup record runs through `asyncio.to_thread`. The thread call wraps the sync `record_startup`, not `record_startup_async`, because upstream's `test_bootstrap_deferred_integrity_scan.py` patches the sync name.

## Registry features

"Shared file" means the row lists the file only as part of the gateway package; the feature's own code is in another lane.

- row 1 (wake header kinds): survived, `run_startup.py:973` (`wake_kind="restart"`) and `:2379` (`"handoff"`).
- row 3 (chat model pins): survived, `session.py:1632`, `:1655`, `:2199`, `:2888`, `:3224`, `:3232`.
- row 5 (systemd exits 0, launchd exits 75): survived, `run_shutdown.py:2665`.
- row 6 (hygiene compaction announce): survived, `run.py:5537`.
- row 17 (/undo, /redo), row 18 (/branch), row 19 (/merge): handlers are in other lanes (shared file). In this lane: the branch context note and pin check, `session.py:406` and `:440`.
- row 20 (/fast): the tier file and override state survived, `run.py:9809` and `session_state.py:61`; the command is in another lane.
- row 26 (model and provider transitions): survived, `run.py:4147` and `:8553`.
- row 27 (effort-only changes): survived, `session_state.py:60`, `run.py:5761` and `:8590`.
- row 43 (dead writer's platform entries): survived, `run_startup.py:1360` passes `drop_stale_platforms=True`.
- row 52 (turn-lease flush window): state survived, `session_state.py:40`; the lease callbacks are wired in `run_runtime_init.py:114`.
- row 69 (command sent during /stop teardown): state survived, `session_state.py:33`; the wait is in another lane.
- row 70 (/stop marker and stage log): survived, `run.py:7553` and `:7652`.
- row 72 (single-entry upsert for user-stopped): survived, `session.py:2439` and `:3039`.
- row 73 (goal and loop orphan GC): the reset path survived, `session_recovery.py:423`; the hourly reaper is in another lane.
- row 76 (boot preload): survived and moved to `run_bootstrap.py:959`.

## Follow-ups

FOLLOWUP: `gateway/stuck_loop_counts.py` (no lane) has no caller after this merge. Delete it, or leave it for upstream's sake.
FOLLOWUP: `hermes_cli/process_bootstrap.py` (no lane) needs `config_exists(config_path)` in place of `config_path.exists()` in `load_and_bridge_config`. Upstream config can now live outside a file, and then this bridge would silently skip it.
FOLLOWUP: `tests/gateway/test_stderr_log_handler_off_loop.py` (no lane) needs `RUN_PY` pointed at `gateway/run_bootstrap.py`. It reads the source for the queued stderr handler, which moved there (`run_bootstrap.py:192`).

## Busy messages: who gets them (operator ruling, 2026-12-22)

Measured with the merged lane 09 wiring, lane 13's `base.py` and lane 11's `run_busy.py` / `run_inbound.py`, a turn marked running, and the end points replaced by recorders:

| Setup | Message | Goes to |
|---|---|---|
| authority present | `hello` | shared runtime (`dispatch_busy_burst`) |
| authority present | `/queue later`, `/steer left`, `/stop` | `runner._handle_message`, inline |
| authority present, `_shared_runtime_owns_input` forced to False | `hello` | fork busy handler |
| no authority (the fork today) | `hello` | fork busy handler |
| authority present, `runner.chat_queue_in_process = True` (lane 11's switch) | `hello` | shared runtime: the switch does nothing until `base.py` reads it |
| shutdown has begun (handler removed) | `hello` | nowhere: dropped with an error log |

What the runner side does:

- The authority is always there. `run_bootstrap.py:873` calls `initialize_gateway_runtime` on every boot, before the adapters connect. I found no config key or environment variable read in `run_runtime.py` or `session_authority.py` that turns it off.
- `run_adapters.py:1396` still installs the fork's busy handler on every adapter, but a plain message never reaches it.
- Is the fork's queue manager still reached? Not by a plain busy message. The shared runtime calls `_handle_message`, and `_hm_authority_admission` writes the message to `session_admissions` in state.db. Lane 11's preempt step can still steer or interrupt first. The queue verbs are reached, but they act on the in-process queue, which no longer holds those messages. The text of `/queue <text>` also goes to the durable queue.
- The restart spool in this lane (`run.py:9304`, `:9332`, `:9361`, called from `run_shutdown.py:2188`, `:2198`, `:2484`) reads only the in-process queue, so it finds none of those messages. They survive a restart another way: `recover_gateway_native_sessions` (`run_startup.py:2002`) runs them from state.db.
- Shutdown is a second gap. `run_shutdown.py:2156` calls upstream's `drain_gateway_runtime`, which removes the message handler from every adapter before the drain wait. The fork queues and spools a message that arrives in that window; the merged code drops it.

If the shared runtime did NOT own input (first candidate: `_shared_runtime_owns_input` returns False for chats). Only the routing in the table was run; the rest is from reading the code:

- That change alone covers only messages the adapter sees as busy. A message it sees as idle still goes through `_hm_authority_admission` to the durable queue, so one chat would have two queues with no order between them. Lane 11's `chat_queue_in_process` closes that on the runner side; both are needed.
- Busy messages would no longer be in state.db. A clean restart keeps them through the fork's spool; a hard kill loses them, as in the fork today.
- Rows queued before the switch still run at boot through `recover_gateway_native_sessions`, and `run_startup.py:937` skips auto-resume for any session that has one. They can run beside spooled follow-ups.
- Input that reaches the same chat session through the authority (a viewer, the API, automation wakes) stays in the durable queue, so it is not ordered against the in-process queue.
- The turn counts and the settle step in `run_shutdown.py` (`managed_turn_count`, `settle_gateway_runtime`) cover authority work only. In-process turns are counted by the fork's own `_running_agents`, so I expect no loss there.
- Local, API and group-room sessions need the authority (`run_startup.py:1246`, `:1259`), so it cannot simply be left out at boot.
- The shutdown gap stays open. It needs its own change.

## Operator decisions

OPERATOR-DECISION: who owns a chat message that arrives while a turn runs. Measured: the shared runtime takes every plain one, and the fork's busy handler and queue manager do not see it (table above). Forcing `_shared_runtime_owns_input` to False sends it back to the fork handler, but is not enough alone, for the reasons above. No mechanism is chosen or applied here. If the choice is lane 11's switch, this lane's part is one line in `run_runtime_init.py::_init_runtime_settings` that sets `self.chat_queue_in_process`; it is not in this commit.
OPERATOR-DECISION: a chat message that arrives after shutdown begins. Fork: queued, spooled, answered after the restart. Merged: dropped, because `drain_gateway_runtime` in `gateway/run_runtime.py` (no lane) removes the adapters' handlers first. Keeping the fork contract needs a change there or at `run_shutdown.py:2156`, whichever queue wins.

OPERATOR-DECISION: new upstream behaviour, on by default. When the disk holding `state.db` runs low and `sessions.auto_prune` is unset, the gateway posts one question to each served profile's home channel, then snoozes. Fork today: no such message. It is taken as upstream has it (`run.py:10175`); nothing is pruned without an answer. To silence it, set `sessions.auto_prune` explicitly in the fleet configs.

## Checks

- Name comparison, markers and compile, per file (`added` = names one side added over the base, found in this file):

  - gateway/run.py | markers 0 | compiles | fork-added 156/156 | upstream-added 1/1 | total 380 | dup []
  - gateway/run_adapters.py | markers 0 | compiles | fork-added 0/0 | upstream-added 1/1 | total 80 | dup []
  - gateway/run_adapters_recovery.py | markers 0 | compiles | fork-added 0/0 | upstream-added 18/18 | total 18 | dup []
  - gateway/run_bootstrap.py | markers 0 | compiles | fork-added 0/0 | upstream-added 16/17 | total 16 | dup []
  - gateway/run_runtime_init.py | markers 0 | compiles | fork-added 0/0 | upstream-added 7/7 | total 7 | dup []
  - gateway/run_shutdown.py | markers 0 | compiles | fork-added 7/7 | upstream-added 0/0 | total 102 | dup []
  - gateway/run_startup.py | markers 0 | compiles | fork-added 4/4 | upstream-added 5/5 | total 82 | dup []
  - gateway/session.py | markers 0 | compiles | fork-added 68/68 | upstream-added 0/0 | total 132 | dup []
  - gateway/session_lifecycle.py | markers 0 | compiles | fork-added 2/2 | upstream-added 2/2 | total 22 | dup []
  - gateway/session_recovery.py | markers 0 | compiles | fork-added 1/1 | upstream-added 2/2 | total 27 | dup []
  - gateway/session_state.py | markers 0 | compiles | fork-added 0/0 | upstream-added 0/0 | total 36 | dup []
  - gateway/session_transcript.py | markers 0 | compiles | fork-added 3/3 | upstream-added 0/0 | total 36 | dup []
  - gateway/shutdown_flush.py | markers 0 | compiles | fork-added 16/16 | upstream-added 0/0 | total 36 | dup []
  - gateway/shutdown_forensics.py | markers 0 | compiles | fork-added 10/10 | upstream-added 0/0 | total 22 | dup []
  - gateway/shutdown_watchdog.py | markers 0 | compiles | fork-added 11/11 | upstream-added 0/0 | total 34 | dup []
  - hermes_cli/mem_trim.py | markers 0 | compiles | fork-added 0/0 | upstream-added 2/2 | total 10 | dup []
  - tests/gateway/conftest.py | markers 0 | compiles | fork-added 8/8 | upstream-added 5/5 | total 27 | dup []

  Fork names that left a file are in one of the three extra-edit files, or: `_checkpoint_agent_kwargs` is now imported from `session_worker_construct`, `_csv_or_list_to_set` from `run_common`, `_housekeeping_media_caches` is `housekeeping_media_caches` in `run_housekeeping_disk`, the free-tier pair is gone upstream. The fork had changed none of these five.
- Line comparison: every code line either side added over the base was searched for in the result. The few missing ones were read one by one and are lines merged with the other side's, or the choices listed above.
- Kept-name counts (definitions / uses in the lane): `_reconnect_backoff` 1/5, `_drop_restart_failure_entry` 1/4, `_clear_restart_failure_count` 1/3, `_wake_handler` 1/2, `_write_watchdog_dump` 1/3.
- No SQL statement was touched. No data files in the lane.
- Ruff with upstream's config: 3 findings, all in fork code in `run.py` (one PLW1510, two UP031). Not changed.

### Run, with a caveat

No test could run in the staged tree, because the modules these files import still had conflicts. A throwaway copy was used: the pushed files of lanes 01 to 08, 11, 13, 15, 16 and 19 to 23, with the other conflicted files filled mechanically and the names still missing stubbed. It shows the lane's code runs with those lanes. It is not the assembled tree.

- All lane modules import. A probe script passed 18 of 18: init phases, restart counters under concurrent clears, session env, session create/reuse/rename/reset/switch, control socket with `wake`, signal handlers, and a full `stop()`.
- `test_stuck_loop.py` (lane 03's) 12 passed; `test_restart_failure_counts_rmw.py` 5 passed; `test_shutdown_forensics.py` 7 passed, 1 skipped; `test_shutdown_watchdog.py` 3 passed, 1 skipped; `test_bootstrap_deferred_integrity_scan.py` 3 passed; `test_restart_drain.py` 22 passed, 2 skipped; `test_active_agent_keys_persist_on_promotion.py` 2 passed.
- `test_restart_resume_pending.py`: 54 passed, 1 failed. `test_served_profile_reconnect_resumes_what_boot_deferred` hits the test suite's real-home guard, because the stub plugin imports `gateway.run` before the test sets its temporary home. Rerun it at assembly.
- Every other test file: not run. The person-first and queue tests must run on the assembled tree after the busy-message decision.
