# Lane 27 (t_09a2b7c1) WIP notes, 2026-12-23 00:3x PST (ci-box powered off)

Fingerprint of the staged merge matched the brief. This tree = 3307790714c3 + resolved files (not buildable alone).
Final branch must be parity/s3/lane-27: ONE commit on 3307790714c3, without this lane-27-wip folder.

## Files done (all resolved, no markers, compile)
- Lane files: tools/process_registry.py (upstream stub byte for byte), tools/terminal_tool_background.py,
  terminal_backends/process_registry_checkpoint.py, tests/tools/test_process_wait_auto_notify.py,
  tests/tools/test_terminal_watcher_arming.py
- extra_edits from the table: terminal_backends/process_registry.py, gateway/systemd_scope.py, tools/process_manage_tool.py
- extra_edits nobody owns: terminal_backends/process_registry_wait.py (wait clamp, terminal scope, NOTIFY_MAY_BE_OFF_NOTE),
  tools/process_registry_handoff.py (gateway route + HANDOFF_UNAVAILABLE), tools/process_registry_wait_policy.py (swaps the note)
- 19 unowned test files: `tools.process_registry` repointed to `terminal_backends.process_registry` (tests refuse the old name);
  test_notify_on_complete.py also names process_manage in the hint assertion.

## Decisions
- CHECKPOINT_PATH kept in terminal_backends/process_registry.py (None = profile file): tools/delegate_detached.py and
  tools/delegation_unit_worker.py set it. Without it a detached worker silently rewrites the gateway's processes.json.
- wait_max_timeout = alias of upstream's max_wait_timeout (tools/terminal_tool.py imports the fork name).
- _wait_auto_notify_opted_in dropped: tools/process_registry_wait_policy._enabled already has the fork default (off).
- _log_delta_command, _CHECKPOINT_PATH_AT_IMPORT dropped with upstream. _handoff_process is now handoff_process.
- empty-success hint is not shown when a finite turn's stop gate delivers the exit.

## Files left / still to do
1. ledger lane-27.md and lane-27.json (not written).
2. tests/tools/test_gateway_nofork_lint.py: my repoint of the ALLOWED row makes it "no longer match any site"; the lint
   does not see the new path. Read its scan roots, then fix or drop the row.
3. tests/tools/test_macos_spawn.py: uses process_registry.restart_safe_gateway_child_argv; repoint to gateway.systemd_scope.
4. Finish the test runs: rest.txt lists what had not run at the batch restart (results.txt has every result so far).
5. Not looked into: test_launchctl_guard_diagnostic.py (json None), test_clean_shutdown_marker.py (1 red).

## FOLLOWUPs for the ledger
- lane 37: terminal_backends/delegated_child_qos.py must exist with background_prefix(), and
  terminal_backends/local.py::_resolve_shell_init_files needs explicit_only=False back. Without both EVERY local background
  command fails. terminal_tool() needs _completion_required (row 80; test_terminal_background_real_local.py).
- lane 49: tools/delegate_detached.py lines 616 and 645: import restart_safe_gateway_child_argv from gateway.systemd_scope
  and _IS_WINDOWS from terminal_backends.process_registry; repoint the old module name in delegate_detached.py,
  delegation_unit_worker.py, async_delegation_kanban.py.
- lane 12: gateway/run_shutdown.py keeps restart_durable_ids() / hand_off_to_next_boot() at final-cleanup of a RESTART only.
- lanes 17, 50: repoint tools.process_registry in tools/browser_tool_lifecycle.py, gateway/admitted_completion_sweep.py.
- repoint if their lane did not: tests/gateway/test_async_delegation_restart_recovery.py,
  tests/tools/test_builtin_browser_orphan_reaper.py, tests/terminal_backends/test_local_shell_init.py,
  tests/tools/test_terminal_guard_local_script_read.py, tests/tools/test_terminal_home_deletion_guard.py.

## Test setup used (scaffold only, never committed)
scaffold.sh 27, uv 0.13.5 sync, fork delegated_child_qos.py copied to terminal_backends/, explicit_only added to local.py,
standin.py appended missing fork names to agent/delegation_context.py, gateway/run_config_loaders.py,
gateway/response_filters.py (also needs `import logging, os`), tests/conftest.py, gateway/run.py. A hand patch in
run_shutdown.py kept durable ids: 3 of 4 restart-durable tests passed, the 4th (plain stop must kill) is red only because
that patch keeps them on every stop; it passed without the patch.
