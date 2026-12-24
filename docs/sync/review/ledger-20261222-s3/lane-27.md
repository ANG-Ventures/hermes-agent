# Slice 3, lane 27 (process-registry), card t_09a2b7c1

Base 3307790714c3, theirs 8868ca718caa. Staged merge fingerprint matched the brief (cfc9b604f4d8...).
This commit holds only this lane's files. It is not buildable alone.

## Lane files

- `tools/process_registry.py`: upstream's generated stub, byte for byte. The fork change (+468/-48) went to the new homes below. Residual risk: none in this file.
- `tools/terminal_tool_background.py`: both sides. Upstream's device owner, finite-turn delivery and cwd fallback; the fork's durable output, `completion_requested`, `completion_required`, `resolved_cwd`, the child-notification refusal before the spawn, and the empty-success hint. The hint is not shown when a finite turn's stop gate delivers the exit. Risk: `terminal_tool()` (lane 37) has to pass the fork arguments.
- `terminal_backends/process_registry_checkpoint.py`: upstream's sandbox and adoptable-log rules plus the fork's restart handoff. A row with an `exit_path` is finished from that file, not by the log reader. Risk: low, the restart test covers it.
- `tests/tools/test_process_wait_auto_notify.py`: union of both sides.
- `tests/tools/test_terminal_watcher_arming.py`: union, on the new module path.

## Extra edits, product

- `terminal_backends/process_registry.py`: new home; three-way merge, 10 hunks. Both `durable_output` and `restore_login_path` are accepted. A registered worker's own output log wins over `durable_output`.
- `gateway/systemd_scope.py`: `_SYSTEMD_SCOPE_PROBED_AT` starts at minus infinity, so the first probe is never read as fresh on a machine that has just booted.
- `tools/process_manage_tool.py`: when the wait policy promises an exit notice, the completion is marked required, so the fork's default of no exit wake does not drop it.
- `terminal_backends/process_registry_wait.py` (nobody owned it): the fork's wait clamp under the tool executor's deadline, and the limit read through the terminal scope.
- `tools/process_registry_handoff.py` (nobody owned it): the fork's gateway route from the verified parent, and `HANDOFF_UNAVAILABLE`.
- `tools/process_registry_wait_policy.py` (nobody owned it): the "notifications may be off" note is replaced by the policy's own advice. The fork default (off) was already merged.

## Extra edits, tests

Nobody owned these. All are moved from `tools.process_registry` to the module that now holds the name, because the test tree refuses the old name. The full list is in lane-27.json. More than a rename:

- `tests/tools/test_gateway_nofork_lint.py`: the lint did not scan `terminal_backends/`, so moving the registry took its pty fork out of the check without any failure. The scan roots now include upstream's new packages (approval, bots, browser, persistence, session_rules, speech, terminal_backends, utils, hermes_agent). One new site is allowed with its reason: the `umask` in the interactive `hermes whatsapp` pairing command, which never runs in the gateway.
- The supervised-gateway tests patch `gateway.systemd_scope`. The guard reads the function there, so a patch on the registry module had no effect.
- `tests/gateway/test_async_delegation_session_binding.py`: fixture database renamed to `state.db`; upstream's `SessionDB` refuses any other name.
- `tests/gateway/test_completion_silence_hint.py`: also uses `hermes_cli.goals.manager` and `bots.dm_delivery`.

## Moved functions and names

- Carried under the same name to `terminal_backends/process_registry.py`: every `ProcessRegistry` row of the table, `_CHECKPOINT_FIELDS`, `_process_output_dir`, `_DRAIN_*`, the new session fields, `_file_reader_loop`, `_load_durable_output`, `_read_durable_exit_code`, `_pty_exit_status`, `require_completion`, `suppress_completion`, `restart_durable_ids`, `hand_off_to_next_boot`, `_discard_durable_files`, the agent-notify-mode functions, `HANDOFF_UNAVAILABLE`.
- To `terminal_backends/process_registry_wait.py`: `_EXECUTOR_DEADLINE_MARGIN_S`, `_terminal_wait_limit`, `_executor_deadline`. `wait_max_timeout` is an alias of upstream's `max_wait_timeout`, because `tools/terminal_tool.py` imports the fork name.
- `_handoff_process` is upstream's `tools/process_registry_handoff.py::handoff_process`. `_handle_process` is in `tools/process_manage_tool.py`. `_SYSTEMD_SCOPE_PROBED_AT` is in `gateway/systemd_scope.py`.
- Kept although upstream dropped it: `CHECKPOINT_PATH` (None means the profile's file). `tools/delegate_detached.py` and `tools/delegation_unit_worker.py` set it. Without it a detached worker rewrites the gateway's `processes.json`.
- Dropped: `_wait_auto_notify_opted_in` (`_enabled()` in the wait policy already has the fork default). Dropped with upstream, unchanged by the fork: `_log_delta_command`, `_CHECKPOINT_PATH_AT_IMPORT`, `_output_tail`, `_WORKER_MEMORY_MAX_CAP_BYTES`.

## Fork behaviours and the test that guards each

The test names the behaviour. I did not remove each behaviour to watch its test fail.

- Restart-durable background jobs: `tests/gateway/test_restart_durable_background_process.py`
- Bounded drain of an orphaned pipe: `tests/tools/test_poll_drain_bounded.py`
- Closed output is not an exit; an unknown exit is `handle-lost`; pty signal status: `tests/tools/test_process_reader_exit.py`
- Wait clamped under the executor deadline: `tests/tools/test_process_wait_executor_deadline.py`
- Wait does not arm a notice unless switched on: `tests/tools/test_process_wait_auto_notify.py`
- Agent-notify modes, required completion, replay: `tests/gateway/test_completion_silence_hint.py`
- Empty-success launch hint, child never arms the parent's delivery: `tests/tools/test_terminal_watcher_arming.py`
- Shell init files sourced for background jobs: `tests/terminal_backends/test_local_shell_init.py`
- Darwin background priority for a child's jobs: `tests/tools/test_delegated_child_qos.py`
- Handoff refused in a detached worker, job-local checkpoint: `tests/tools/test_delegate_detached_safety.py`
- Handoff uses the verified parent's route: `tests/tools/test_subagent_process_handoff.py`

NO-GUARD: `_discard_durable_files` (log and exit files removed at prune) has no test naming it.
NO-GUARD: the text of `NOTIFY_MAY_BE_OFF_NOTE` on a direct `wait()` has no test.
NO-GUARD: `require_completion` called from `process_manage` after a promised notice has no test of that call.
NO-GUARD: the handoff refusal "parent has no active gateway route" has no test naming the text.

## Registry features

- Row 2 (delegated completion keeps the human route and execution ownership): carried in `transfer_ownership`, `handoff_process`, `spawn_background_process` and `_stamp_routing_if_gateway`. `test_terminal_watcher_arming.py` passes. The other two tests of the row are still red here; see the table.
- Row 80 (bot DM background command carries `completion_required`): `spawn_background_process` accepts it and sets it on the session. Its test needs lane 37.

## Follow-ups

FOLLOWUP: lane 37, `terminal_backends/delegated_child_qos.py` must exist with `background_prefix()` (moved from `tools/environments/`). `_scope_argv` imports it, so without it EVERY local background command fails.
FOLLOWUP: lane 37, `terminal_backends/local.py::_resolve_shell_init_files` needs `explicit_only: bool = False` back (skip the bashrc fallback when true). `spawn_local` passes it, so without it EVERY local background command fails.
FOLLOWUP: lane 37, `tools/terminal_tool.py::terminal_tool` must accept `_completion_required` and pass `completion_required` and `resolved_cwd` to `spawn_background_process`. Lane 17's branch already passes `_completion_required`.
FOLLOWUP: lane 37, `tools/terminal_tool_guards.py::_blocked_json` needs the fork's `blocked_by` field back.
FOLLOWUP: lane 49, `tools/delegate_detached.py` lines 616 and 645: import `restart_safe_gateway_child_argv` from `gateway.systemd_scope` and only `_IS_WINDOWS` from `terminal_backends.process_registry`. Lane 49's wip branch imports both from `terminal_backends.process_registry`, which does not have the first name, so every detached spawn would fail.
FOLLOWUP: lane 39, `GatewayRunner._load_background_agent_notify_mode` must exist and import `AGENT_NOTIFY_MODES` and `normalize_agent_notify_mode` from `terminal_backends.process_registry`. The launch hint calls it.
FOLLOWUP: assembler, `tests/gateway/test_completion_silence_hint.py` is also in lane 39's wip branch. Take this lane's copy: it holds lane 39's one change and the moved imports.
FOLLOWUP: lane 12, `gateway/run_shutdown.py` keeps `restart_durable_ids()` and `hand_off_to_next_boot()` at the final cleanup of a RESTART only. Lane 12's wip branch already does this.
FOLLOWUP: lane 17, `tools/browser_tool_lifecycle.py` line 312 and `tests/tools/test_builtin_browser_orphan_reaper.py`: `tools.process_registry` becomes `terminal_backends.process_registry`.
FOLLOWUP: lane 50, `gateway/admitted_completion_sweep.py` line 107: the same change.
FOLLOWUP: lane 24, `scripts/ci/classify_changes.py` line 423 names `tools/process_registry.py`; the code is now in `terminal_backends/process_registry.py`.
FOLLOWUP: lane 50, `docs/sync/fork-features.json` rows 2 and 80: the registry path is now `terminal_backends/process_registry*.py`, and `tools/bot_mode_dm.py` is `bots/dm_delivery.py`.

OPERATOR-DECISION: none open.

## Checks

- conflict markers (all four tokens) in 34 files: 0
- Python parses and compiles: 34 of 34
- `tools/process_registry.py` equals upstream's file: yes
- duplicated function, class or test names in one scope: 0
- names against both sides: no upstream name lost in any file. Fork names not in the new home are all listed under Moved functions. Test cases missing against the fork (4 in test_async_delegation_session_binding, 2 in test_notify_on_complete, the `_StubSessionDB` helper in test_delegate_control_actions) are in the merge base and upstream removed them.
- data files: only lane-27.json, and it parses.

## Tests

Single files through the test gate, sandboxed HOME, HERMES_HOME unset, 16 cores. Other lanes' files were on upstream's side, with temporary stand-ins that are NOT in this commit: the two lane 37 follow-ups, the notify-mode loader, some missing fork names in gateway and agent modules, and a restart-only patch in `gateway/run_shutdown.py`. A pass here is therefore a pass against those stand-ins.

Column "run": 1 = first run on ci-box, 2 = this run on msa2-2. Product files are the same in both.

| test file | run | result | class of the reds |
|---|---|---|---|
| `tests/agent/test_owned_process_cleanup.py` | 2 | 2 passed |  |
| `tests/agent/test_tool_deadline_declared_floor.py` | 2 | 2 passed |  |
| `tests/agent/test_turn_finite_completions.py` | 2 | 8 passed |  |
| `tests/cron/test_lifecycle_guard_budget_refusal_text.py` | 2 | 1 error | BLOCKED-BY lane 19 (cron/lifecycle_guard.py) |
| `tests/cron/test_lifecycle_guard_command_position.py` | 2 | 1 error | BLOCKED-BY lane 19 (cron/lifecycle_guard.py) |
| `tests/cron/test_restart_safe_worker.py` | 2 | 42 passed, 1 skipped, 6 warnings |  |
| `tests/gateway/test_abandoned_turn_process_cleanup.py` | 2 | 13 passed |  |
| `tests/gateway/test_async_delegation_session_binding.py` | 2 | 10 failed, 101 passed, 1 warning | after the state.db rename all 10 reach the delivery code; likely lane 39, not traced further (gateway/run_notifications.py) |
| `tests/gateway/test_async_delivery_capability.py` | 2 | 1 failed, 4 passed | a delegation is dispatched on a stateless channel; not this lane's code, likely lane 49, not traced |
| `tests/gateway/test_background_process_notifications.py` | 2 | 31 passed |  |
| `tests/gateway/test_clean_shutdown_marker.py` | 2 | 1 failed, 2 passed | BLOCKED-BY lane 12 (gateway/run_shutdown.py) |
| `tests/gateway/test_completion_silence_hint.py` | 2 | 16 failed, 21 passed | BLOCKED-BY lanes 39 (run_notifications), 32 (notify mode), 03 (config default), 17 (dm_delivery), 37 (tool text) |
| `tests/gateway/test_detached_worker_launch.py` | 2 | 20 passed |  |
| `tests/gateway/test_restart_durable_background_process.py` | 2 | 4 passed |  |
| `tests/gateway/test_stop_kills_chat_processes.py` | 2 | 1 error | imports test_stop_ends_background_delegations, which is absent here; upstream's wider stop, see R3-5 |
| `tests/gateway/test_systemd_scope_memory.py` | 2 | 4 passed |  |
| `tests/gateway/test_user_device_bridge.py` | 2 | 4 failed, 22 passed | BLOCKED-BY lane 50 (tools/file_operations_lint_shell.py imports tools.file_operations_common) |
| `tests/gateway/test_watch_notification_queue_pressure.py` | 2 | 1 error | BLOCKED-BY lane 04 (gateway/run_busy.py, WATCH_NOTIFICATION_META) |
| `tests/hermes_cli/test_kanban_gateway_restart_handoff.py` | 2 | 6 errors | BLOCKED-BY lane 21 or 26 (kanban_db `_worker_processes`) |
| `tests/hermes_cli/test_process_dock.py` | 2 | 3 errors | BLOCKED-BY lane 21 or 26 (kanban_db `_worker_processes`) |
| `tests/terminal_backends/test_local_shell_init.py` | 2 | 10 passed |  |
| `tests/tools/test_async_delegation_ack_no_boot_replay.py` | 1 | 2 failed | the test imports tools.async_delegation, which moved to agent.subagents.background (lane 06). Error text of the first run not kept |
| `tests/tools/test_delegate_control_actions.py` | 1 | 34 passed |  |
| `tests/tools/test_delegate_detached_safety.py` | 1 | 1 error | BLOCKED-BY lane 49 (the test imports tools.async_delegation, tools.delegate_tool and tools.file_state) |
| `tests/tools/test_delegated_child_qos.py` | 1 | 1 failed, 8 passed | BLOCKED-BY lane 37 (owns this test; it imports tools.environments and tools.process_registry) |
| `tests/tools/test_gateway_nofork_lint.py` | 2 | 15 passed |  |
| `tests/tools/test_launchctl_guard_diagnostic.py` | 2 | 1 failed, 2 passed | BLOCKED-BY lane 37 (`blocked_by` in tools/terminal_tool_guards.py) |
| `tests/tools/test_macos_spawn.py` | 2 | 1 failed, 5 passed, 2 skipped | BLOCKED-BY lane 49 (tools/delegate_detached.py imports tools.environments) |
| `tests/tools/test_notify_on_complete.py` | 1 | 26 passed |  |
| `tests/tools/test_poll_drain_bounded.py` | 1 | 3 passed |  |
| `tests/tools/test_process_reader_exit.py` | 1 | 5 passed |  |
| `tests/tools/test_process_registry.py` | 1 | 105 passed, 4 skipped, 1 warning |  |
| `tests/tools/test_process_registry_poll_acknowledge.py` | 1 | 2 passed |  |
| `tests/tools/test_process_wait_auto_notify.py` | 1 | 11 passed |  |
| `tests/tools/test_process_wait_executor_deadline.py` | 1 | 1 passed |  |
| `tests/tools/test_subagent_process_handoff.py` | 2 | 2 failed, 2 passed | BLOCKED-BY lane 49: the test (its broken-importer list) still imports tools.process_registry, which upstream refuses |
| `tests/tools/test_terminal_background_real_local.py` | 1 | 2 failed | BLOCKED-BY lane 37 (terminal_tool lacks _completion_required) |
| `tests/tools/test_terminal_executor_deadline.py` | 1 | 7 failed, 1 passed | drives terminal_tool (lane 37, on upstream's side here). Error text of the first run not kept: re-run first in the repair wave |
| `tests/tools/test_terminal_guard_spillover_json_read.py` | 1 | 1 error | BLOCKED-BY lane 19 (cron/lifecycle_guard.py) |
| `tests/tools/test_terminal_promoted_note_wait.py` | 1 | 5 failed, 3 passed | stale imports of tools.process_registry; the test is on lane 45's broken-importer list. Error text of the first run not kept |
| `tests/tools/test_terminal_watcher_arming.py` | 2 | 18 passed |  |

Not run, by the operator's 01:20 ruling (host saturated, other lanes' files still conflicted): the remaining files that name these modules, among them `test_process_registry_access.py`, `test_process_registry_import_fence.py`, the three `tests/terminal_backends/test_process_registry_*.py`, `test_oneshot_completion_linger.py`, `test_completed_process_results.py`, `test_terminal_owned_jobs.py`, `test_terminal_yield_to_background.py`, `test_local_foreground_scope.py`, `test_hosted_process_host_state.py`, `test_sandbox_scope_conformance.py`, `test_process_stdin_unavailable_error.py`, `test_file_ops_dead_cwd.py`, `test_terminal_reaper_env_processes.py`. Of the tests edited in this run, `test_terminal_home_deletion_guard.py`, `test_terminal_guard_local_script_read.py` and `test_async_delegation_restart_recovery.py` were not run either, and `test_completion_silence_hint.py` was not re-run after its last two import changes. The repair wave should run these first for this lane.
