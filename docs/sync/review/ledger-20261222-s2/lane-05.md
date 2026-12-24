# Lane 05 (gw-service) ledger, parity slice 2 (upstream v0.23.0)

Card t_14de0e97. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced: `24cfa78d683c...`.
16 files, all resolved. No `extra_edits`, no deletions. Lint normalising (R4) was not used on any file.

## Files

- `gateway/drain_control.py`: both. Import union (`re` upstream, `sys` fork). Upstream's restart-wait allowlists and the fork's macOS boot-session epoch both kept. Risk: none known.
- `gateway/control_socket.py`: upstream structure plus fork delta. Verb order is private verbs, `session-ticket`, fork `request_handlers` (`wake`), unknown, plain verbs, so a fork verb cannot shadow an authenticated one. The fork's own handler pool stays, and `_run_handler` now takes upstream's `peer_subject`. Risk: upstream made this listener fatal at boot and mints attach tickets on it. Four parked `wake` calls (up to 20 s each) can therefore delay a ticket, because the fork pool has four workers.
- `gateway/lifecycle_ledger.py`: upstream structure (`_home_path`, `_now_iso`, deferred state.db scan) with the fork's kill attribution, heartbeat-ownership check, prior-exit carry-forward, teardown timing and `record_startup_async` put back. The report function keeps the fork name `_emit_unclean_report` and takes upstream's `defer_integrity_check`; upstream's `_report_unclean_exit` has no other caller. Fork constants `_LIFECYCLE_RELATIVE`, `_TEARDOWN_TIMING_RELATIVE` and `_EXIT_DIAG_RELATIVE` are gone (inlined through `_home_path`, no other user). Risk: see the run_bootstrap FOLLOWUP.
- `gateway/status.py`: signature union (`parked_profiles`, `keep_platforms` upstream; `cron_script_lane_*`, `drop_stale_platforms` fork). Process start time uses upstream's `process_birth`, which has the fork's macOS monotonic read. Risk: the fork also used that read on BSD; upstream does not. `_scoped_lock_record_is_stale`, `release_scoped_lock` and `release_all_scoped_locks` moved upstream; the fork had not changed them.
- `hermes_cli/gateway_service_owner.py`: upstream shape (#135340) as ruled, with the fork deltas on top: `HERMES_GATEWAY_INSTALL_DISABLED`, `ServiceMutationRefused`, home admission, `mutation_blocker`, and `assert_may_mutate` for writes and removals. The migration paths call it unchanged. `unit_home_for_caller` is new: it is the home resolution lifted out of upstream's `unit_belongs_to_caller`, so `systemd_install` shares it. `unit_belongs_to_caller` is kept but has no caller now. Risk: upstream's narrower plist error list is used, so a plist that fails to parse with another exception type would raise.
- `hermes_cli/gateway.py`: upstream structure. Temp-home helpers moved to the owner module. The fork chokepoint replaces upstream's `unit_belongs_to_caller` checks in install and refresh, and stays in uninstall. Fork foreign-launcher protection, deferred legacy-unit removal, refusals that exit 1, and `_guard_shadow_cwd` are kept; `idle_exit` and the start/stop/restart refusals are upstream's. `_service_home_for_unit` is now a one-line name for the owner module's function. `_sync_hermes_home_from_systemd_unit` was changed: the account's own default root adopts the unit's home again, which upstream's #108674 test requires; any other foreign home still does not. Risk: removal stays stricter than upstream for that same operator when the unit has no `User=`.
- `hermes_cli/gateway_launchd.py`: both helpers kept (`_refuse_operator_daemon_write`, `_bootout_drain_and_rebootstrap`). The chokepoint replaces upstream's duplicate ownership checks in install and refresh. A foreign plist on uninstall now exits 1 (upstream) where the fork returned; the worker kill switch still returns. `gateway_migrate._service_op` turns that exit into its handled RuntimeError.
- `hermes_cli/gateway_setup_wizard.py`: same `except SystemExit` on both sides, comments merged. `_setup_weixin`, `_setup_qqbot`, `_setup_signal` and their helpers left with upstream's platform move; the fork had not changed them.
- `hermes_cli/subcommands/gateway.py`: one `--force-unit-path` flag, fork help text (it also covers admission of an outside home).
- `tests/hermes_cli/test_gateway_service_owner.py`: all fork cases plus all upstream cases. The temp-home patch target is now the owner module.
- `tests/hermes_cli/test_gateway_service.py`: `TestServiceUnitRefreshOptOut` kept with the new patch target. `TestTempHomeServiceDefinitionGuard` moved to `test_gateway_service_owner.py`, as upstream did.
- `tests/hermes_cli/test_gateway.py`, `test_launchd_install_start_now.py`, `test_launchd_refresh_reporting.py`: upstream patch targets plus the fork's admission and foreign-overwrite patches.
- `tests/hermes_cli/test_service_manager.py`: import union.
- `tests/hermes_cli/test_update_launchd_restart_verification.py`: identical patch on both sides, upstream's comment.

## Registry features

- row 43 (dead writer's platform entries dropped on every status write): survived in `gateway/status.py` `_prepare_runtime_status_update` (the `own` / `_platform_entry_writer_alive` filter and the `drop_stale_platforms` argument). The probe wrote a dead writer's `whatsapp: fatal` and an unstamped entry, and both were gone after the startup write. Upstream's `keep_platforms` works beside it. The whatsapp opt-in half and the caller in `gateway/run_startup.py` are not in this lane.

## Follow-ups for other lanes

- FOLLOWUP: gateway/run_bootstrap.py (lane 09) needs `_unclean_exit = await record_startup_async()` in place of the sync `record_startup()`. The kill-attribution probe can block up to 10 s, and there it runs on the event loop with the control socket already listening. The fork's `gateway/run.py` already called the sync form, so this is an old gap, not a new loss.
- FOLLOWUP: gateway/run_bootstrap.py (lane 09) needs the fork's `_wake_handler` and `request_handlers={"wake": _wake_handler}` carried into `_start_gateway_start_control_socket`. The staged file has no `wake`; without it every control-socket wake answers "unknown verb".
- FOLLOWUP: plugins/model-providers/kimi-coding/__init__.py (no lane, merged clean) line 98 still calls `get_version_info()`, whose import upstream replaced with `hermes_user_agent`. The plugin fails to load with NameError. Use the `LazyHeaders` form that `_HEADERS` in the same file uses.
- FOLLOWUP: tests/hermes_cli/test_gateway_service_foreign_definition_guard.py (no lane) lines 165 and 228 patch `gateway_cli._refuse_temp_home_service_write`, which is gone. Patch `hermes_cli.gateway_service_owner.refuse_temp_home_service_write` instead.
- FOLLOWUP: tests/cron/test_store_pair.py (no lane) lines 246, 427 and 739 patch `gw.ensure_gateway_service`, which moved. Patch `hermes_cli.gateway_setup_service.ensure_gateway_service` instead.

## For the operator

- OPERATOR-DECISION: `hermes gateway stop` and `hermes gateway restart` now refuse (exit 1) when sessions, cron jobs or delegations are live and there is no terminal, unless `--yes`/`--interrupt` is passed. The fork's current behaviour is to proceed. No config key controls it. I took upstream's side because it is a safety refusal with an explicit flag. A grep of `~/.hermes/{scripts,fleet,hooks,bin}` on the Studio found no script that runs either command; other hosts were not read. To keep today's behaviour, drop the two `refuse_while_sessions_live` calls in `_cmd_stop` and `_cmd_restart`.

## Checks

    conflict markers (all four tokens) in the 16 files: 0
    py_compile: 16 of 16
    ruff 0.15.22, upstream's ruff.toml, 16 files: All checks passed
    scripts/check_service_definition_writers.py: OK (2 files)
    duplicate function/class/test names inside a file: none
    names only on one side and missing from the result: only those explained above, plus
      _mark_planned_stop, ensure_gateway_service, _discard_dead_host_record,
      _refuse_restart_of_service_managed_gateway, _print_standalone_by_config
      (gateway.py; upstream moved them, the fork had not changed them)
    facade names used through gw. / _gw() / gateway_service_owner.: all resolve, except the two
      test files under FOLLOWUP; 24 files with other lanes' markers were skipped

Test files: NOT RUN, all seven. Each one loads `tests/conftest.py`, which still holds another lane's markers in the staged tree; six also import `hermes_cli/config.py` and `gateway/config.py`, same state.

In their place, a throwaway probe script (not committed) exercised the merged modules: 33 checks, 33 passed. Where a supporting file still had markers it loaded upstream's v0.23.0 text, so this is not proof of the assembled tree. It covered:
- systemd: foreign home refused on refresh, install, uninstall, start, stop and restart, with the environment unchanged; repoint; scratch-home refusal; the worker kill switch on refresh and uninstall; the #108674 operator stop.
- launchd: foreign plist refused on every verb. launchctl itself was never run (Linux host).
- control socket: a real unix socket with the wake, params and private verbs.
- lifecycle ledger: async boot record, deferred scan, carry-forward, teardown timing.
- status, drain epoch, and the `--force-unit-path` flag.

No extra edits and no moved functions in this lane. Merged callers read: `gateway/run_bootstrap.py` startup section, `hermes_cli/gateway_setup_service.py` install paths, `hermes_cli/gateway_migrate.py` service operations, `hermes_cli/gateway_lifecycle_guards.py`.
