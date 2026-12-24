# Lane 12 (gw-shutdown), slice 3, card t_e4eb0c02

Ours 3307790714c3, theirs 8868ca718caa. Conflict fingerprint cfc9b604 matched the brief (checked in the first run).
All 16 files are resolved. 9 files outside the lane that no lane owns were edited too. Nothing was deleted.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| gateway/run_shutdown.py | upstream's structure, fork behaviour put back | Upstream moved restart waiting to restart_when_idle.py, the Windows watcher to restart_launch.py and home notices to run_shutdown_home_notice.py. Kept from the fork: one published watchdog deadline and its re-arm, the teardown reserve, exit 0 under systemd and 75 on launchd, stuck-loop accounting, durable process hand-off on a restart, and the shutdown event set when a phase raises. | The full stop path was tested only in a scaffold tree. |
| gateway/wake.py | both | Labelled wakes stay on the adapter path; only a bare wake may take upstream's FIFO, and only with the chat queue switch off. | See OPERATOR-DECISION 2. |
| gateway/shutdown_watchdog.py | both | Upstream's bounded forensics and memory record, plus the fork's starvation hold and blocked-loop site line. | The stack dump goes to the watchdog file only, not to stderr as well (upstream). |
| gateway/kanban_watchers.py | the fork's loops, upstream's plumbing | The fork's dispatcher loop replaces upstream's. Upstream's live cap re-read is wired into it. The stat_db_file_identity import now points to persistence.sqlite._state.common (asked for by lanes 07 and 50). | Upstream's loop test does not fit (FOLLOWUP). |
| gateway/kanban_watchers_dispatcher.py | upstream, the fork's removal kept | auto_decompose_tick and _decompose_one stay removed, as in slice 1; the fork's copy is in the loop. The per-profile cap accepts the fork's mapping. | low |
| gateway/kanban_watchers_notifier.py | both | Fork wake kinds, timed-out notice and draft note on upstream's text. | low |
| gateway/lifecycle_ledger.py | both | Upstream's watchdog-exit record plus the fork's kill attribution, teardown timing and prior-exit carry. The integrity-check lease helpers moved to persistence/sqlite/_state/repair.py. | low |
| gateway/run_background.py | both | Fork service-tier origin and the background_task_agent mark on upstream's cleanup stack. | Needs provider_routing_agent_kwargs from lane 32. |
| gateway/warning_notifications.py | both | present_notification takes chat_id, thread_id and parent_id, which its callers pass. | low |
| tests/gateway/test_kanban_multiplex_served_profile_parity.py | both | Asserts the fork's worker launch (R3-6). | none |
| tests/gateway/test_kanban_notifier.py | upstream's removals, fork cases kept | b93663dc507 removed tests the fork had not changed. | none |
| tests/gateway/test_loop_liveness_watchdog.py | same | same | none |
| tests/gateway/test_restart_resume_pending.py | same | The _simulate_note_injection cases tested a copy of the code, not the code. | none |
| tests/gateway/test_background_command.py | both | | none |
| tests/gateway/test_gateway_shutdown.py | both | Two upstream cases now expect the shutdown event set after a failed stop (fork, t_e3510105). Two fork cases no longer depend on the host's environment. | none |
| tests/gateway/test_stuck_loop.py | both | Upstream strikes and the fork's reset cases share one file format. | none |

## Extra edits (no lane owns these)

- gateway/restart_when_idle.py: see OPERATOR-DECISION 1.
- gateway/run_shutdown_home_notice.py: page-channel mute and per-profile notice text.
- gateway/stuck_loop_counts.py and gateway/fork_ext/restart_codec.py: one file format for upstream's strikes and the fork's replay breaker, under one lock.
- tests/gateway/test_restart_drain.py: admission is closed while a restart waits. The two upstream cases for a wait with no limit are replaced by the fork's two cap cases. The failure is injected at _idle, because an idle restart no longer calls background_units.
- tests/gateway/test_cancel_pending_restart.py: "too late to cancel" is _restart_committed, and the double's runtime descriptor is a dict, as on the real runner.
- tests/plugins/platforms/telegram/test_idle_restart.py: the busy-again case is dropped, since no turn can start while admission is closed.
- tests/gateway/test_lifecycle_ledger.py: a graceful exit's reason is carried forward (the fork's boot notice reads it).
- tests/gateway/test_liveness_starvation_hold.py: the dump is written to a file.

## OPERATOR-DECISION

1. Restart wait. Upstream keeps accepting messages and waits for idle with no time limit. I kept the fork's contract (slice 1 ruling 5): new turns are refused at the request, messages are spooled and answered once after the restart, the wait is capped by agent.restart_after_turn_timeout, and busy_policy=interrupt shortens it. A delegation the next boot can recover does not hold the restart; that last rule is my own reading, please check it.
2. Upstream 817088ebc3c marks kanban-wake, process-notification and delegation-result turns as unattended. With approvals.unattended_mode unset (deny), such a turn is refused flagged commands, `gh pr merge` and a push to main. I kept the mark. The default profile has approvals.mode off, which skips this check, so nothing changes there. A profile with approvals on would lose merges in wake turns unless it sets unattended_mode: approve. Check the other profiles at rollout.
3. R3-5 (/stop leaves background work running): the code is in lanes 04 and 05. No file here calls gateway/stop_processes.py. The process sweep in run_shutdown.py belongs to a gateway stop, not to /stop. Lane 04 ships tests/gateway/test_stop_keeps_chat_processes.py.

## Fork behaviour carried, and the test that guards it

- One watchdog deadline, re-arm, launchd cap: tests/gateway/test_launchd_exit_timeout_drain_cap.py
- A raised stop phase still ends the process: tests/gateway/test_stop_phase_raise_sets_shutdown_event.py
- A restart that dies before stop() reopens admission: tests/gateway/test_restart_task_dies_before_stop.py
- Capped restart wait: tests/gateway/test_restart_drain.py (the two cap cases)
- busy_policy=interrupt and spooled follow-ups: tests/gateway/test_restart_interrupt_intent_followups.py
- Kill attribution: tests/gateway/test_lifecycle_ledger_kill_attribution.py. Teardown timing: tests/gateway/test_lifecycle_ledger.py
- Starvation hold: tests/gateway/test_liveness_starvation_hold.py
- systemd exit 0: tests/gateway/test_gateway_shutdown.py::test_gateway_stop_systemd_service_restart_exits_cleanly
- Page-channel mute: tests/gateway/test_lifecycle_notice_alerts_mute.py
- Dispatcher summaries and alerts: tests/gateway/test_kanban_watchers_mixin.py
- /background keeps a delegated result in its reply: tests/gateway/test_background_command.py (not green yet, see the table)

NO-GUARD: a recoverable delegation does not hold a restart (_active_async_delegation_count).
NO-GUARD: the per-profile mapping form of max_in_progress_per_profile in the live cap re-read (_per_profile_cap).

## Registry features

- Row 1 (wake headers): kept in wake.py and the kanban watchers. test_wake_kind_producer_contract.py names no lane 12 file; it names two others (FOLLOWUP).
- Row 3, 26, 27 (model pins, change announcements): run_background.py passes the fork's origin and tier. Not tested here.
- Row 5 (exit codes): kept, tested.
- Row 6, 17, 18, 19, 20, 70, 76: listed because run_background.py and run_shutdown.py are part of the runner. No code of these features is in this lane's files.
- Row 37, 38, 39 (notify_suppress, owner wake, one event one turn): code kept in the three kanban watcher files. test_kanban_notify_suppress.py passes. The wake-contract canary cannot start in the scaffold (the store lanes' files), so rows 38 and 39 are not proved; run the canary first after assembly.
- Row 78 (in-process chat queue): wake.py asks chat_queue_in_process before using the FIFO.

## Tests

Run one file at a time through the test gate, in a scaffold tree: my files, with every other lane's file as fork text, upstream text or an early push. "Other lane" means the error is a name missing from that lane's file.

| Test file | Passed | Failed | Class of the failures |
|---|---|---|---|
| test_gateway_shutdown | 17 | 5 | other lane: scope_for_profile (32) 3, _parse_session_key in run_notifications.py (39) 1, _find_session_key_conflict (34) 1 |
| test_restart_drain | 35, 3 skipped | 2 | other lane: scope_for_profile (32) |
| test_cancel_pending_restart | 6 | 0 | needs the run_bootstrap.py FOLLOWUP |
| test_stuck_loop | 10 | 2 | other lane: _find_session_key_conflict (34) |
| test_kanban_notifier | 23 | 0 | |
| test_kanban_watchers_mixin | 51 | 0 | |
| test_launchd_exit_timeout_drain_cap | 96 | 0 | |
| test_stop_phase_raise_sets_shutdown_event | 7 | 0 | |
| test_restart_task_dies_before_stop | 9 | 0 | |
| test_restart_interrupt_intent_followups | 21 | 0 | with lane 04's restart_followups.py fix |
| test_restart_wait_unreal_work | 2 | 0 | |
| test_lifecycle_ledger | 31 | 0 | |
| test_lifecycle_ledger_kill_attribution | 15 | 0 | |
| test_liveness_starvation_hold | 20 | 0 | |
| test_wake_kind_producer_contract | 1 | 1 | other lanes: 39 and 32 (FOLLOWUP) |
| test_kanban_dispatcher_live_caps | 3 | 1 | stale test (FOLLOWUP) |
| test_kanban_auto_decompose_secret_scope | 2 | 1 | stale test (FOLLOWUP) |
| test_loop_liveness_watchdog (first run) | 28 | 0 | |
| test_restart_resume_pending | 49 | 33 | other lanes: _find_session_key_conflict (34) 23, `claims` in run_startup.py (32) 7, scope_for_profile (32) 2, _get_or_create_pool (32) 1 |
| test_lifecycle_notice_alerts_mute | 20 | 1 | other lane: scope_for_profile (32) |
| test_kanban_notify_suppress | 11 | 0 | |
| tests/fork_canaries/test_fork_canary_kanban_wake_contract | 0 | 1, and 27 errors | other lanes: capability attribute delegation_mirror (store) 27, TurnContext._cleanup_adapter (41) 1 |
| test_background_command (first run) | 1 | 5 | other lane: _SQL_IN_CHUNK (07) |
| test_kanban_multiplex_served_profile_parity (first run) | 1 | 1 | other lane: scope_for_profile (32) |

"First run" results are from the parked run, before today's edits.
Red on the base too: test_gateway_stop_systemd_service_restart_exits_cleanly failed on 3307790714c3 (its marker is written to the process home, not to the patched path). Fixed here.
Not run: tests/plugins/platforms/telegram/test_idle_restart.py (skipped: optional package missing), test_kanban_lifecycle_channel.py, test_kanban_owner_wake.py and test_kanban_notify_suppress_paths.py (no yaml module in the test environment), and the tests of rows 3, 70, 76. The full suite was not run.
Also seen red in the scaffold on other lanes' names, and not classified test by test: test_active_session_lease_offload (14), test_chat_queue_in_process_switch (2), test_drain_idle_wake_spool (1), test_native_ingress_trust (4), test_person_first_drain and test_person_first_pick_paths.

## FOLLOWUP

- FOLLOWUP: gateway/run_bootstrap.py (lane 32), _start_gateway_start_control_socket._cancel_update_pause_handler._cancel: in `stopping = getattr(runner, "_stop_task", None) is not None or getattr(runner, "_draining", False)` replace `_draining` with `_restart_committed`. On the fork `_draining` is set as soon as a restart is requested, so a store update whose reply was lost would be told a waiting gateway is already stopping. Proved in the scaffold: with this edit tests/gateway/test_cancel_pending_restart.py is 6 of 6.
- FOLLOWUP: gateway/run.py (lane 32), GatewayRunner._get_or_create_pool: take upstream's one-argument form (self, attr), or give make_pool a default. gateway/turn_setup_io.py::_offload (upstream, clean) calls get_pool(runner, attr); with the fork's two-argument form every turn setup raises TypeError.
- FOLLOWUP: gateway/run_goals.py (lane 39), _loop_tick_event: the _synthetic_prompt_event(...) call needs a wake_kind from gateway/wake_kind.py (registry row 1). tests/gateway/test_wake_kind_producer_contract.py names it. Seen on a scaffold copy, so check the final file.
- FOLLOWUP: gateway/run_plugin_injection.py (lane 32), the MessageEvent(...) built for a plugin injection needs a wake_kind from gateway/wake_kind.py (registry row 1). Same test, same caveat.
- FOLLOWUP: gateway/fork_ext/restart_followups.py (lane 04), event_fields: keep lane 04's edit (skip init=False fields outside CARRIED_FLAGS). Without it upstream's MessageEvent._stop_revoked_confirm_keys, a set, makes the restart spool drop every follow-up. Confirmed here: tests/gateway/test_restart_interrupt_intent_followups.py is 16 of 21 without it and 21 of 21 with it. Not edited in this lane.
- FOLLOWUP: tests/gateway/test_kanban_dispatcher_live_caps.py (no owner), test_the_gateway_loop_applies_a_cap_edit_and_stays_quiet_otherwise: drives upstream's watcher loop (_kanban_dispatcher_boot, _log_spawn_results), which the fork's loop replaces. Rewrite its harness for the fork's loop or drop it. The other 3 tests in the file pass.
- FOLLOWUP: tests/gateway/test_kanban_auto_decompose_secret_scope.py (no owner), test_auto_decompose_board_pin_stays_inside_the_tick: calls kanban_db.set_current_board and _KanbanDispatcher.auto_decompose_tick, both removed by the fork. Drop it; tests/gateway/test_kanban_auto_decompose_board_scope.py covers the board pin.
- FOLLOWUP: docs/sync/fork-features.json (verification lane): no path of the rows in this lane changed. Rows 3, 5, 17 to 20, 26, 27, 70 and 76 name gateway/run_shutdown.py only as part of the runner; the restart logic they rely on is now also in gateway/restart_when_idle.py.

## Checks

No conflict markers (all four tokens), every file compiles, no duplicated function or test name in a file, ruff F821 and F811 clean, and every fork name that other files import from this lane still exists. Names lost against either side:

```
gateway/run_shutdown.py markers [] compiles; names 109 dup []
   lost, fork-only: ['=_WINDOWS_RESTART_WATCHER']
gateway/wake.py markers [] compiles; names 20 dup []
gateway/shutdown_watchdog.py markers [] compiles; names 64 dup []
gateway/kanban_watchers.py markers [] compiles; names 118 dup []
   lost, upstream-only: ['=_GC_INTERVAL_SECONDS', '=_HEALTH_WINDOW', 'GatewayKanbanWatchersMixin._kanban_dispatcher_boot']
gateway/lifecycle_ledger.py markers [] compiles; names 59 dup []
   lost, fork-only: ['=_INTEGRITY_CHECK_LEASE_PHASE', '=_INTEGRITY_CHECK_LEASE_RENEW_S', '=_INTEGRITY_CHECK_LEASE_S', '=_INTEGRITY_CHECK_PROGRESS_OPS', '_install_integrity_check_lease']
   lost, upstream-only: ['_report_unclean_exit']
gateway/run_background.py markers [] compiles; names 5 dup []
tests/gateway/test_kanban_multiplex_served_profile_parity.py markers [] compiles; names 7 dup []
tests/gateway/test_kanban_notifier.py markers [] compiles; names 46 dup []
   lost, fork-only: ['DisconnectedAdapters', 'DisconnectedAdapters.get', 'ReportedFailureAdapter', 'ReportedFailureAdapter.__init__', 'ReportedFailureAdapter.send', 'test_review_requested_does_not_wake_a_notify_only_subscription']
   lost, upstream-only: ['test_notifier_subscription_survives_done_reopen_until_archive']
tests/gateway/test_loop_liveness_watchdog.py markers [] compiles; names 43 dup []
   lost, fork-only: ['test_gateway_config_loop_watchdog_tuning_round_trip', 'test_loop_liveness_watchdog_stop_after_first_recheck_skips_final_actions']
tests/gateway/test_restart_resume_pending.py markers [] compiles; names 71 dup []
   lost, fork-only: ['TestResumePendingSystemNote._pending_entry', 'TestResumePendingSystemNote.test_freshness_gate_disabled_via_zero_window', 'TestResumePendingSystemNote.test_legacy_history_without_timestamps_still_injects', 'TestResumePendingSystemNote.test_no_resume_pending_preserves_tool_tail_note', 'TestResumePendingSystemNote.test_resume_pending_fires_without_tool_tail', 'TestResumePendingSystemNote.test_stale_resume_pending_does_not_inject_restart_note', 'TestResumePendingSystemNote.test_stale_tool_tail_does_not_inject_auto_continue_note', 'TestResumePendingSystemNote.test_stale_tool_tail_with_production_data_shape', '_build_agent_history', '_simulate_note_injection']
gateway/kanban_watchers_dispatcher.py markers [] compiles; names 24 dup []
   lost, upstream-only: ['_KanbanDispatcher._decompose_one', '_KanbanDispatcher.auto_decompose_tick']
gateway/kanban_watchers_notifier.py markers [] compiles; names 56 dup []
gateway/warning_notifications.py markers [] compiles; names 12 dup []
tests/gateway/test_background_command.py markers [] compiles; names 8 dup []
tests/gateway/test_gateway_shutdown.py markers [] compiles; names 22 dup []
tests/gateway/test_stuck_loop.py markers [] compiles; names 16 dup []
   lost, fork-only: ['TestStuckLoopDetection.test_increment_creates_file', 'TestStuckLoopDetection.test_no_suspend_below_threshold', 'TestStuckLoopDetection.test_suspend_at_threshold']
gateway/restart_when_idle.py markers [] compiles; names 27 dup []
   lost, upstream-only: ['=_BARRIER_RETRY_MAX_S']
gateway/run_shutdown_home_notice.py markers [] compiles; names 9 dup []
gateway/stuck_loop_counts.py markers [] compiles; names 17 dup []
   lost, fork-only: ['_read_counts']
   lost, upstream-only: ['=_STRIKES', '_write_counts']
gateway/fork_ext/restart_codec.py markers [] compiles; names 2 dup []
tests/gateway/test_restart_drain.py markers [] compiles; names 41 dup []
   lost, fork-only: ['test_run_restart_excluded_from_stop_cancel_loop']
   lost, upstream-only: ['test_request_restart_after_turn_cap_elapsed_keeps_waiting_and_serving', 'test_restart_wait_never_interrupts_a_delegation_at_the_cap']
tests/gateway/test_cancel_pending_restart.py markers [] compiles; names 13 dup []
   lost, upstream-only: ['_DummyRunner.session_runtime_descriptor', 'test_cancel_pending_restart_refuses_once_draining_or_stopping']
tests/plugins/platforms/telegram/test_idle_restart.py markers [] compiles; names 11 dup []
tests/gateway/test_lifecycle_ledger.py markers [] compiles; names 34 dup []
   lost, fork-only: ['_write_heartbeat', 'test_running_sentinel_from_dead_pid_is_unclean']
tests/gateway/test_liveness_starvation_hold.py markers [] compiles; names 17 dup []
imported names gateway/run_shutdown.py missing: []
imported names gateway/shutdown_watchdog.py missing: []
imported names gateway/kanban_watchers.py missing: []
imported names gateway/lifecycle_ledger.py missing: []
imported names gateway/warning_notifications.py missing: []
```

- _WINDOWS_RESTART_WATCHER: now in gateway/restart_launch.py. The _INTEGRITY_CHECK_LEASE names: now in persistence/sqlite/_state/repair.py.
- _kanban_dispatcher_boot, _GC_INTERVAL_SECONDS, _HEALTH_WINDOW, auto_decompose_tick, _decompose_one: the fork's loop replaces them.
- _report_unclean_exit is the fork's _emit_unclean_report. _BARRIER_RETRY_MAX_S, _STRIKES, _write_counts and _read_counts are replaced by the new helpers in the same file.
- Lost fork-only tests are ones upstream removed; I compared each with the merge base and the fork had changed none of them.
