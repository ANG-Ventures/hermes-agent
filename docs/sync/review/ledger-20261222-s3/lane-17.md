# Lane 17, browser-core (card t_6f5becd4)

Base 3307790714c3, upstream 8868ca718caa, merge fingerprint cfc9b604f4d8 (matched on both hosts). All 13 files resolved.
The commit is not buildable alone.

## Files
- tools/bot_desktop/browser.py: upstream's stub, byte for byte. Fork change carried to browser/desktop_profile.py: AGENT_BROWSER_* fallbacks, keychain flags, running_instance_cdp_port, _launched_by_session, _pid_alive, env_for_agent. Risk: low.
- tools/bot_desktop/sandbox_host.py: stub. Fork change in bots/desktop/sandbox_host.py: root per login, private root check, first free display. bots/desktop/runtime.py read, nothing to carry. Risk: low.
- tools/browser_supervisor.py: stub. Fork change in browser/supervisor.py: target pin, deadline, dispatch guard, cancel on timeout, focus_page leaves rejected tabs alone. Upstream's session_id check and `document` count sit inside it. Risk: medium, two contracts in one function.
- tools/bot_mode_dm.py: stub. Fork change in bots/dm_delivery.py (_completion_required, row 80). tools/message_agent_tool.py read, nothing to carry. Risk: low.
- tools/browser_session_lifecycle.py: deleted as upstream did. Fork change in browser/session_lifecycle.py: the built-in browser_* sessions are closed by the same three cleanup calls. Risk: low.
- browser/session_cdp.py: upstream plus the lease override and the pool-placed loopback rule. Risk: low.
- tools/browser_use_cli.py: upstream's structure plus the fork's mode switch, scoped daemon names, vault route record and selection fence. Upstream finds a daemon by its session name and the fork hashes that name, so a new `_daemon_labels` maps one to the other. Fork consequence: unnamed daemons are one per task here, so they expire when idle (upstream exempts its single one). Three base names are gone because upstream replaced them: _FHS_BIN_DIRS and _floor_subprocess_path (browser.lightpanda.merge_sane_path), _sidecar_daemon_name (browser_harness_dirs.sidecar_daemon_name). Risk: medium.
- tools/browser_cdp_tool.py: upstream's URL redaction plus the fork's rail check; offered when either browser tool set is available. Risk: low.
- plugins/web/firecrawl/provider.py: upstream plus the 10-result cap and the browser_navigate hint. Risk: low.
- tests/bots/desktop/test_bot_desktop_browser_fence.py: the two vault cases stay removed; the fork has them in tests/tools/test_builtin_browser_bot_desktop_fence.py.
- tests/bots/desktop/test_bot_desktop_runtime.py: upstream plus the fork's memory-gate stand-in.
- tests/e2e/core/security/test_attach_handshake.py: upstream plus the fork's dependency selection. NOT RUN.
- tests/tools/test_browser_use_harness.py: union; BU_NAME is asserted as the fork's scoped name.

## Extra edits
- 11 fork browser modules repointed to browser/, bots/desktop/, terminal_backends/, tools.context, utils. A scan of every tools/browser_*.py, browser/*.py and changed file against the forwarding table finds no old import left.
- tools/browser_use_target.py: daemon requests carry `owner` (the daemon keeps one current tab per owner); the vault's page view has current_page_session and accepts session_id and await_promise.
- Tests nobody owned: old imports repointed. tests/tools/test_browser_use_cli.py (3 cases) and tests/browser/test_session_daemon_teardown.py now assert the scoped daemon names. Lane 01's WIP edits two of the same files (test_browser_use_vault_target.py, test_browser_use_vault_transaction.py): take mine, they contain its changes.

## Registry
- Row 80 (a bot DM's background command carries completion_required): kept, in bots/dm_delivery.py::_spawn_delivery.

## Moved functions
All 14 rows carried to the place the manifest names. CDPSupervisor.__init__ (no target in the manifest): browser/supervisor.py, `_detach_tasks`.

## OPERATOR-DECISION
1. browser-harness pin. Upstream's 0.1.16 has no selection lease, so with it every vault fill in browser-use mode is refused (fails closed). The built-in tools, the fleet default, are not affected.
   Measured on the merged code, 2026-12-23, only the harness swapped:
   - fork pin 502ea12 (0.1.13 + lease): lease contract 4/4, vault transaction 17/17, owned daemon 10/10; test_browser_use_harness 1 red (reload of an absent named daemon hits the default one), test_browser_use_shot 4 red (created-tab tracking per owner).
   - upstream 0.1.16: lease contract 2 red of 4; those five reds are green.
   Proposal: keep the fork's pin 502ea12 now (today's behaviour) and rebase the lease onto 0.1.16 as its own card. A trial cherry-pick conflicts throughout daemon.py, so it is real work. The pin is in lane 02's file.

## FOLLOWUP
- FOLLOWUP: pyproject.toml (dependency browser-harness (and uv.lock)): lane 02: see OPERATOR-DECISION 1. Upstream pins 0.1.16, which has no lease_acquire/lease_check/lease_release request.
- FOLLOWUP: agent/delegation_context.py (spare_dispatched_workers, _live_dispatched_worker_roots): lane 06: keep both fork functions; terminal_backends/process_registry_termination.py imports the first on every host tree-kill. Lane 06's WIP has them: with it the tests/browser launcher files are green.
- FOLLOWUP: tools/browser_vault_tool.py (evaluate/focus calls): lane 01: supervisor contract is evaluate_runtime(expr, *, return_by_value, await_promise, timeout, session_id, target_id, deadline, dispatch_guard), success carries `document`, a fenced failure carries `outcome`; focus_page returns session_id AND target_id. fit_default_socket_dir is gone upstream (namespace_harness_dirs does it): import it nowhere.
- FOLLOWUP: cli.py (startup notices): lane 10: keep the call of tools.browser_use_cli.default_downgrade_notice (base cli.py:1077). In the scaffold (upstream's side) nothing calls it.
- FOLLOWUP: hermes_cli/cli_commands_mixin.py (/browser use [off] and the browser status line): lane 10: keep set_browser_use_mode (base line 255) and the is_browser_use_cli_mode probe (base line 378).
- FOLLOWUP: tui_gateway/methods_tools.py (browser.manage): lane 43: keep action "use" (set_browser_use_mode) and the `browser_use` field of the reply (base lines 1293 to 1297). If upstream moved the method to tui_gateway/methods_browser.py, put it there. Test: tests/tui_gateway/test_tui_gateway_server_browser_manage.py::test_browser_manage_use_swaps_the_profiles_browser_tools_for_new_agents.
- FOLLOWUP: tools/registry.py (_TOOL_MODULES): lane 45, REQUIRED (R1, R3-7): add "tools.browser_tool" (after tools.browser_dialog_tool). Upstream replaced the folder scan with this fixed list, so without the line none of the fork's built-in browser_* tools is registered, with no error. Measured: with the line all of them register. Four other fork modules are missing the same way: tools.mem0_remember_tool, tools.mixture_of_agents_tool, tools.session_model_tool, tools.skill_search.
- FOLLOWUP: tools/toolsets.py (browser toolset and _HERMES_CORE_TOOLS): lane 45: list the fork browser_* and browser_vault_* names. Tests: tests/tools/test_builtin_browser_offered_by_default.py (2 red without it), tests/tools/test_browser_vault.py::test_every_vault_tool_is_in_the_browser_toolset.
- FOLLOWUP: hermes_cli/config_defaults.py (DEFAULT_CONFIG["browser"]): lane 03: keep snapshot_threshold. Test: tests/tools/test_browser_snapshot_threshold.py::test_default_matches_browser_config.
- FOLLOWUP: tests/tools/test_browser_lease.py (imports): lane 37 (same for test_browser_lease_screenless.py, test_browser_lease_socket_dir.py, test_bot_desktop_private_root.py, tests/bots/desktop/test_bot_desktop_placement.py): tools.bot_desktop -> bots.desktop, tools.environments.{ssh,docker,streams} -> terminal_backends.{ssh,docker,streams}. I ran them with exactly that edit: all green.
- FOLLOWUP: docs/sync/fork-features.json (row 80 paths): lane 50: tools/bot_mode_dm.py -> bots/dm_delivery.py.

## Guards
Each line was measured: I broke the behaviour in the scaffold tree and ran the tests.
- browser_use_cli: re-admit after the selection wait: fails without it: tests/tools/test_browser_use_vault_transaction.py::test_queued_exec_rechecks_desktop_lease_after_selection_wait
- browser_use_cli: label for teardown: fails without it: tests/tools/test_browser_use_cli.py::TestExecHybridPrivateUrlRouting::test_long_sidecar_sessions_keep_distinct_daemons_through_cleanup
- browser_use_cli: scoped daemon name: fails without it: tests/tools/test_browser_use_vault_transaction.py::test_daemon_selection_follows_backend_browser_across_tasks[]
- supervisor: target pin: fails without it: tests/tools/test_browser_use_vault_target.py::test_supervisor_pinned_wire_ignores_blank_initial_tab
- supervisor: dispatch_guard: fails without it: tests/tools/test_browser_use_vault_transaction.py::test_supervisor_dispatch_rechecks_transaction_after_setup[deadline]
- NO-GUARD: desktop_profile: AGENT_BROWSER_PROFILE fallback. Broke it on purpose; still green: 'tests/tools/test_builtin_browser_bot_desktop_fence.py', 'tests/browser/test_bot_desktop_browser.py'
- NO-GUARD: desktop_profile: AGENT_BROWSER_EXECUTABLE_PATH fallback. Broke it on purpose; still green: 'tests/browser/test_bot_desktop_browser.py', 'tests/tools/test_builtin_browser_bot_desktop_fence.py'
- NO-GUARD: desktop_profile: running_instance_cdp_port. Broke it on purpose; still green: 'tests/tools/test_builtin_browser_bot_desktop_fence.py', 'tests/browser/test_bot_desktop_browser.py'
- NO-GUARD: dm_delivery: completion_required (row 80). Broke it on purpose; still green: 'tests/tools/test_bot_mode_dm.py'
- Not measured (host too busy, sweep stopped): desktop_profile: env_for_agent; desktop_profile: keychain flags in dock_argv; sandbox_host: root per login; sandbox_host: private root checked first; sandbox_host: first free display; session_cdp: lease override wins; session_cdp: placed loopback not probed; session_lifecycle: built-in tools torn down too; supervisor: revoke before late dispatch; supervisor: _schedule cancels on timeout; supervisor: focus_page leaves rejected tabs alone; supervisor: focus_page returns target_id; firecrawl: limit cap; firecrawl: timeout text names browser_navigate; browser_use_cli: unset backend means built-in tools; browser_use_cli: browser_exec offered only when selected; browser_use_cli: own tab on unnamed shared browser; browser_use_cli: empty workspace for the driver query; browser_cdp_tool: rail check; browser_cdp_tool: offered with the built-in tools; browser_use_target: owner in requests
- For those, the covering tests by reading: test_bot_desktop_private_root.py (private root), test_bot_desktop_placement.py::test_ssh_sandbox_desktop_root_is_per_login, test_chrome_launcher_keychain_guard.py, test_browser_lease*.py (lease override), test_rail_preflight.py (rail, placed loopback), test_web_search_budget.py::test_firecrawl_search_caps_limit_at_ten, test_builtin_browser_offered_by_default.py. For the rest of that list I established no test: read each as NO-GUARD.

## Checks
- Conflict markers (all four tokens): 0 in 50 files. All 50 files compile. No data file in this lane.
- Function and module names against both sides: no fork-added name and no duplicate in any file. Only these lines are not empty:
  - bots/dm_delivery.py | ours True up True | fork-added 0 missing [] | upstream missing [] | base names gone ['FAN_OUT_MAX', 'MESSAGE_AGENT_TOOL_NAME', '_agent_home', '_envelope', '_session_title', '_wants_reply', 'ensure_message_agent_tool', 'message_agent_authorized', 'message_agent_tool', 'message_agent_tool_schema'] | dup []
  - browser/desktop_profile.py | ours True up True | fork-added 4 missing [] | upstream missing [] | base names gone ['_is_root'] | dup []
  - tests/bots/desktop/test_bot_desktop_browser_fence.py | ours True up True | fork-added 0 missing [] | upstream missing ['test_secret_write_re_admits_after_a_takeover_during_the_code_prompt', 'test_vault_page_operations_respect_the_human_lease'] | base names gone [] | dup []
  - tools/browser_use_cli.py | ours True up True | fork-added 14 missing [] | upstream missing [] | base names gone ['_FHS_BIN_DIRS', '_floor_subprocess_path', '_sidecar_daemon_name'] | dup []
  The dm_delivery names moved to tools/message_agent_tool.py upstream; `_is_root` went with upstream's own change.

## Tests
Run in the staged merge on msa2-3 with scaffold.sh 17, one file at a time through the test gate, empty HOME, HERMES_HOME unset. For testing only, these WIP files were laid over the scaffold: lane 06 agent/delegation_context.py, lane 01 vault files and test patch, lane 27 process registry. The operator's 01:20 ruling stopped the sweep; a file that is not listed was not run.

| File | Result | Class of a red |
|---|---|---|
| tests/agent/redaction/test_cdp_path.py | 32 passed in 0.86s |  |
| tests/agent/test_inline_browser_vault_identity.py | 1 failed, 1 passed in 1.95s | lane 01: `browser_vault` is not registered in the fork |
| tests/agent/test_vault_backend_browser.py | 16 passed in 7.51s |  |
| tests/agent/test_vault_backends.py | 2 failed, 8 passed in 1.72s | lane 01 lists it as open (1Password message text) |
| tests/agent/test_vault_onepassword_cards.py | 41 passed in 1.72s |  |
| tests/agent/test_vault_onepassword_service_account.py | 1 failed, 12 passed in 2.26s | not analysed; vault backend, lane 01 area |
| tests/bots/desktop/test_bot_desktop_browser_fence.py | 5 passed in 0.87s |  |
| tests/bots/desktop/test_bot_desktop_idle.py | 16 passed in 1.29s |  |
| tests/bots/desktop/test_bot_desktop_idle_self_stop.py | 6 passed in 63.51s (0:01:03) |  |
| tests/bots/desktop/test_bot_desktop_install.py | 10 passed in 2.86s |  |
| tests/bots/desktop/test_bot_desktop_lease.py | 9 passed in 1.12s |  |
| tests/bots/desktop/test_bot_desktop_placement.py | 22 passed in 0.95s |  |
| tests/bots/desktop/test_bot_desktop_published_env.py | 17 passed in 1.00s |  |
| tests/bots/desktop/test_bot_desktop_runtime.py | 21 passed in 7.67s |  |
| tests/browser/test_bot_desktop_browser.py | 19 passed in 1.28s |  |
| tests/browser/test_browser_cdp_override.py | 13 passed in 1.03s |  |
| tests/browser/test_browser_cleanup.py | 35 passed in 2.95s |  |
| tests/browser/test_browser_cleanup_owner_scope.py | 1 passed in 0.88s |  |
| tests/browser/test_browser_cloud_fallback.py | 3 passed in 0.86s |  |
| tests/browser/test_browser_cloud_provider_cache.py | 6 passed in 0.94s |  |
| tests/browser/test_browser_command_timeout_race.py | 1 passed in 0.85s |  |
| tests/browser/test_browser_env_loopback_no_proxy.py | 9 passed in 0.90s |  |
| tests/browser/test_browser_eval_supervisor_path.py | 4 passed in 1.28s |  |
| tests/browser/test_browser_headed_mode.py | 7 passed in 1.65s |  |
| tests/browser/test_browser_launcher.py | 24 passed in 14.96s |  |
| tests/browser/test_browser_launcher_alias.py | 1 passed in 1.85s |  |
| tests/browser/test_browser_launcher_foreign_attach.py | 4 passed in 1.20s |  |
| tests/browser/test_browser_launcher_holders_lock.py | 5 passed, 1 skipped in 1.01s |  |
| tests/browser/test_browser_launcher_identity.py | 4 passed in 1.95s |  |
| tests/browser/test_browser_launcher_pidns.py | 5 passed in 2.82s |  |
| tests/browser/test_browser_launcher_reclaim.py | 2 passed in 1.29s |  |
| tests/browser/test_browser_launcher_shared_profile.py | 4 passed in 3.53s |  |
| tests/browser/test_browser_launcher_shared_start.py | 3 passed in 8.45s |  |
| tests/browser/test_browser_launcher_unresponsive.py | 1 passed in 7.84s |  |
| tests/browser/test_browser_lightpanda.py | 22 passed in 0.99s |  |
| tests/browser/test_browser_lightpanda_serve.py | 26 passed, 1 skipped in 1.14s |  |
| tests/browser/test_browser_open_timeout.py | 3 passed in 0.86s |  |
| tests/browser/test_browser_orphan_reaper.py | 18 passed in 1.06s |  |
| tests/browser/test_browser_pm.py | 17 passed, 1 warning in 1.82s |  |
| tests/browser/test_browser_profile_live_cdp.py | 1 error in 1.31s | lane 32: provider_routing_agent_kwargs |
| tests/browser/test_browser_real_profile.py | 70 passed, 1 skipped in 12.37s |  |
| tests/browser/test_browser_real_profile_copy_lock.py | 2 passed in 4.06s |  |
| tests/browser/test_browser_real_profile_logins_live.py | 8 skipped in 0.04s |  |
| tests/browser/test_browser_sandbox_stop_identity.py | 5 passed in 3.85s |  |
| tests/browser/test_browser_session_profile_keys.py | 2 passed in 2.16s |  |
| tests/browser/test_browser_supervisor.py | 6 skipped in 0.04s |  |
| tests/browser/test_browser_supervisor_capture.py | 2 passed in 1.83s |  |
| tests/browser/test_browser_supervisor_capture_dispatch.py | 13 passed in 3.17s |  |
| tests/browser/test_browser_supervisor_healthcheck.py | 2 passed in 0.90s |  |
| tests/browser/test_browser_supervisor_insert_text.py | 7 passed in 0.98s |  |
| tests/browser/test_browser_supervisor_reconnect.py | 2 passed in 0.91s |  |
| tests/browser/test_browser_userns_sandbox.py | 4 passed in 1.07s |  |
| tests/browser/test_browser_windows_headless.py | 2 passed, 1 skipped in 1.06s |  |
| tests/browser/test_session_daemon_teardown.py | 7 passed in 2.40s |  |
| tests/cli/test_chrome_launcher_keychain_guard.py | 4 passed in 0.40s |  |
| tests/e2e/core/security/test_attach_handshake.py | no tests collected | NOT RUN: conftest import, lane 32 provider_routing_agent_kwargs |
| tests/gateway/test_discord_vault_code_modal.py | 1 error in 1.11s | lane 32: provider_routing_agent_kwargs |
| tests/gateway/test_local_viewer_vault_prompt.py | 21 errors in 1.30s | lane 02: tests/conftest.py TEST_PLACEMENT_ROOT_RECEIPT |
| tests/gateway/test_slack_vault_code_modal.py | 1 error in 1.44s | lane 32: provider_routing_agent_kwargs |
| tests/gateway/test_telegram_vault_code_reply.py | 1 error in 1.38s | lane 32: provider_routing_agent_kwargs |
| tests/hermes_cli/test_browser_preview_signins.py | 4 errors in 0.57s | lane 21: kanban_db._worker_processes |
| tests/hermes_cli/test_classic_browser_manage.py | 6 errors in 1.18s | lane 21: kanban_db._worker_processes |
| tests/hermes_cli/test_config_browser_env_first_stamp.py | 10 errors in 0.71s | lane 21: kanban_db._worker_processes |
| tests/hermes_cli/test_config_migration_52_browser.py | 25 errors in 1.02s | lane 21: kanban_db._worker_processes |
| tests/hermes_cli/test_kanban_browser_capability_split.py | 23 errors in 0.96s | lane 21: kanban_db._worker_processes |
| tests/hermes_cli/test_tools_picker_agent_browser.py | 5 errors in 0.62s | lane 21: kanban_db._worker_processes |
| tests/plugins/browser/test_browser_provider_plugins.py | 7 passed in 3.18s |  |
| tests/plugins/web/test_firecrawl_redirect_recheck.py | 5 passed in 0.30s |  |
| tests/plugins/web/test_web_search_provider_plugins.py | 13 passed in 3.70s |  |
| tests/tools/test_bot_desktop_private_root.py | 28 passed in 3.09s |  |
| tests/tools/test_bot_mode_dm.py | 71 passed, 1 skipped in 3.03s |  |
| tests/tools/test_browser_camofox.py | 21 passed in 1.60s |  |
| tests/tools/test_browser_camofox_auth.py | 8 passed in 1.15s |  |
| tests/tools/test_browser_camofox_ensure_tab.py | 2 passed in 1.13s |  |
| tests/tools/test_browser_camofox_persistence.py | 14 passed in 1.49s |  |
| tests/tools/test_browser_camofox_private_page_guard.py | 9 passed in 1.15s |  |
| tests/tools/test_browser_camofox_state.py | 2 passed in 1.06s |  |
| tests/tools/test_browser_camofox_timeout.py | 1 passed in 1.30s |  |
| tests/tools/test_browser_cdp_tool.py | 47 passed in 1.78s |  |
| tests/tools/test_browser_computer_use_profile_cache_keys.py | 2 passed in 1.47s |  |
| tests/tools/test_browser_config_effective.py | 6 passed in 1.77s |  |
| tests/tools/test_browser_console.py | 11 passed in 1.65s |  |
| tests/tools/test_browser_console_ssrf.py | 4 passed in 1.06s |  |
| tests/tools/test_browser_eval_shim_args.py | 2 passed in 0.79s |  |
| tests/tools/test_browser_eval_ssrf.py | 20 passed in 1.06s |  |
| tests/tools/test_browser_get_images_ssrf.py | 4 passed in 0.94s |  |
| tests/tools/test_browser_hardening.py | 3 passed in 0.98s |  |
| tests/tools/test_browser_harness_default_socket.py | 6 passed in 1.09s |  |
| tests/tools/test_browser_hybrid_routing.py | 9 passed in 0.94s |  |
| tests/tools/test_browser_lease.py | 31 passed in 8.50s |  |
| tests/tools/test_browser_lease_ended_session.py | 3 passed in 0.93s |  |
| tests/tools/test_browser_lease_screenless.py | 4 passed in 0.90s |  |
| tests/tools/test_browser_lease_socket_dir.py | 4 passed in 0.83s |  |
| tests/tools/test_browser_private_page_action_guard.py | 7 passed in 0.94s |  |
| tests/tools/test_browser_process_tree.py | 9 passed, 2 skipped in 1.10s |  |
| tests/tools/test_browser_profile_scope_edges.py | 1 error in 0.83s | lane 32: provider_routing_agent_kwargs |
| tests/tools/test_browser_redact_depth.py | 3 passed in 0.98s |  |
| tests/tools/test_browser_secret_exfil.py | 16 passed in 2.22s |  |
| tests/tools/test_browser_snapshot_ssrf.py | 12 passed in 1.55s |  |
| tests/tools/test_browser_snapshot_threshold.py | 1 failed, 8 passed in 1.26s | lane 03 config default |
| tests/tools/test_browser_ssrf_local.py | 14 passed in 1.08s |  |
| tests/tools/test_browser_suspect_recycle.py | 9 passed in 1.30s |  |
| tests/tools/test_browser_tool_real_profile.py | 31 passed in 6.16s |  |
| tests/tools/test_browser_type_redaction.py | 3 passed in 1.35s |  |
| tests/tools/test_browser_use_cli.py | 94 passed in 6.92s |  |
| tests/tools/test_browser_use_cli_owned_daemon.py | 10 passed in 3.35s |  |
| tests/tools/test_browser_use_harness.py | 4 passed in 1.17s |  |
| tests/tools/test_browser_use_lease_contract.py | 2 failed, 2 passed in 1.16s | OPERATOR-DECISION 1 (upstream's harness pin has no lease) |
| tests/tools/test_browser_use_session_expiry.py | 3 passed in 0.90s |  |
| tests/tools/test_browser_use_shot.py | 13 passed in 2.49s |  |
| tests/tools/test_browser_use_vault_target.py | 16 passed in 0.92s |  |
| tests/tools/test_browser_use_vault_transaction.py | 17 passed, 1 skipped in 1.33s |  |
| tests/tools/test_browser_vault.py | 1 failed, 97 passed in 11.15s | lane 45 toolsets |
| tests/tools/test_browser_vault_browser_use.py | 26 skipped in 0.89s |  |
| tests/tools/test_browser_vault_cards.py | 32 failed in 2.01s | lane 13: patches tools.approval_prompt, now approval.prompt |
| tests/tools/test_browser_vault_channel_pin.py | 32 passed in 1.68s |  |
| tests/tools/test_browser_vault_cli_target.py | 8 skipped in 0.83s |  |
| tests/tools/test_browser_vault_driven_tab.py | 1 failed, 10 passed in 1.09s | lane 01: _bound_page_origin returns a dict in its WIP |
| tests/tools/test_browser_vault_origin_guard.py | 15 passed in 1.29s |  |
| tests/tools/test_browser_vault_page_backend.py | 5 passed in 1.11s |  |
| tests/tools/test_browser_vault_plugin_isolation.py | 11 passed in 5.32s |  |
| tests/tools/test_browser_vault_preview.py | 11 failed in 1.88s | lane 01: preview target not in its WIP |
| tests/tools/test_browser_vault_save_login_identifier.py | 10 passed in 1.33s |  |
| tests/tools/test_browser_vault_stamps.py | 8 passed in 1.61s |  |
| tests/tools/test_browser_vault_target.py | 2 passed, 41 skipped in 1.85s |  |
| tests/tools/test_browser_vault_trusted_typing.py | 21 passed in 2.02s |  |
| tests/tools/test_builtin_browser_bot_desktop_fence.py | 6 passed in 0.90s |  |
| tests/tools/test_builtin_browser_cdp_override.py | 17 passed in 1.21s |  |
| tests/tools/test_builtin_browser_cleanup.py | 8 passed in 1.12s |  |
| tests/tools/test_builtin_browser_cloud_fallback.py | 3 passed in 0.99s |  |
| tests/tools/test_builtin_browser_cloud_provider_cache.py | 6 passed in 1.02s |  |
| tests/tools/test_builtin_browser_command_timeout_race.py | 2 passed in 1.00s |  |
| tests/tools/test_builtin_browser_env_loopback_no_proxy.py | 9 passed in 1.00s |  |
| tests/tools/test_builtin_browser_eval_ssrf.py | 12 passed in 1.37s |  |
| tests/tools/test_builtin_browser_eval_supervisor_path.py | 8 passed in 1.18s |  |
| tests/tools/test_builtin_browser_hardening.py | 8 passed in 1.34s |  |
| tests/tools/test_builtin_browser_headed_mode.py | 5 passed in 2.29s |  |
| tests/tools/test_builtin_browser_hybrid_routing.py | 9 passed in 1.10s |  |
| tests/tools/test_builtin_browser_lightpanda.py | 38 passed in 1.86s |  |
| tests/tools/test_builtin_browser_lightpanda_serve.py | 26 passed, 1 skipped in 1.52s |  |
| tests/tools/test_builtin_browser_offered_by_default.py | 2 failed, 1 passed in 2.82s | lane 45: tools/toolsets.py; the run has the tools/registry.py line of the FOLLOWUP |
| tests/tools/test_builtin_browser_open_timeout.py | 10 passed in 1.18s |  |
| tests/tools/test_builtin_browser_orphan_reaper.py | 20 passed in 1.16s |  |
| tests/tools/test_builtin_browser_secret_exfil.py | 9 passed in 1.15s |  |
| tests/tools/test_builtin_browser_ssrf_local.py | 20 passed in 1.36s |  |
| tests/tools/test_builtin_browser_supervisor_capture.py | 2 passed in 1.85s |  |
| tests/tools/test_builtin_browser_supervisor_healthcheck.py | 2 passed in 0.94s |  |
| tests/tools/test_builtin_browser_use_session_expiry.py | 3 passed in 1.00s |  |
| tests/tools/test_builtin_browser_windows_headless.py | 3 passed, 1 skipped in 0.92s |  |
| tests/tools/test_managed_browserbase_and_modal.py | 3 passed in 0.95s |  |
| tests/tools/test_rail_preflight.py | 12 failed, 27 passed in 2.58s | lanes 16 and 21 (computer_use, kanban_db names) and turn code; stale imports repointed here; the run has the tools/registry.py line of the FOLLOWUP |
| tests/tools/test_web_extract_budget.py | 8 failed, 16 errors in 1.25s | lane 34: gateway.session_context.resolve_current_session_id |
| tests/tools/test_web_search_budget.py | 1 failed, 7 errors in 1.00s | lane 34: gateway.session_context.resolve_current_session_id |
| tests/tui_gateway/test_tui_gateway_server_browser_manage.py | 1 failed, 20 passed in 2.29s | lane 43, see FOLLOWUP |
| tests/tui_gateway/test_vault_prompt_unanswered.py | 6 errors in 5.79s | lane 32: provider_routing_agent_kwargs |
