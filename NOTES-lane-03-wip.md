# Lane 03 (t_e931bd8e) WIP. Delete this file before the final commit.

Base 3307790714c3. Final branch name: parity/s3/lane-03, ONE commit. Merge fingerprint matched (cfc9b604...).

## Done: all 10 lane files are resolved (no conflict hunks left)
plugins_dispatch, config_defaults, config, plugins, plugin_host_child, config_migrations_browser, plugin_dev,
observability/shared_metrics_harness (all hermes_cli/), tests/hermes_cli/test_config.py, test_safe_mode.py.

## extra_edits (no other lane owns them; list them in lane-03.json)
hermes_cli/plugins_context.py and terminal_env.py (assigned); hermes_cli/config_schema.py, config_defaults_voice.py,
plugins_cadence.py, moa_config.py; approval/clarify_gateway.py; session_rules/automation.py; and the tests in this commit.
New test: tests/hermes_cli/test_fork_kept_defaults.py.

## Left
1. Ledger docs/sync/review/ledger-20261222-s3/lane-03.md and lane-03.json (resolved, deleted, extra_edits, followups).
2. Per-file check 2 (function names against both sides) and the moved_functions / registry row answers (32 41 42 51 73 75).
3. Tests not run yet: test_plugin_host*.py, test_config_migration_*.py other than 52, test_terminal_env_bridge.py,
   test_set_config_value.py, tests/agent/test_prepared_compaction.py, test_turn_recovery_autorecover.py, tests/speech.
   test_safe_mode, test_moa_config, test_resource_limits, test_plugin_dev need a rerun on the final files.
4. Final commit without this file, push, handback.

## Test results so far (scaffold tree, test-gate on ACE-MEDIA)
- test_config + test_fork_kept_defaults + test_config_set_preserves_comments: 179 passed, 1 failed; that one test was
  then changed (the key now goes to .env) and its file passed.
- test_config_migration_52_browser passes. test_clarify_gateway, test_sdk_extensions, test_thread_context_tool_whitelist pass.
- Red, missing name is in another lane's file: gateway.run_config_loaders.provider_routing_agent_kwargs (lane 32):
  test_plugins_cadence x2, test_plugin_auto_update_safety x1, test_resource_limits x1, test_safe_mode x1,
  test_loop_io_residue_offloop. agent.shell_hooks._make_callback/_spawn (lane 48): test_plugins x2.
  agent.message_sanitization._splice_surrogates (lane 31): test_plugins_tool_start_and_attribution x2.
  hermes_cli.runtime_provider._getenv (lane 20): test_dotenv_key_revocation x1.
  tests.conftest.TEST_PLACEMENT_ROOT_RECEIPT (lane 02): test_loop_io_residue_offloop, whole file.
- Red, probable cause only: test_plugin_dev x2 (providers/__init__.py is upstream's in the scaffold, not on
  provider_seam; lane 20). test_shared_metrics_harness x1 (tools.file_operations_common moved; lane 15).
  Both files pass on the pure upstream tree.
- test_a_stale_shipped_catalog_* fails in some runs, also on the pure upstream tree. Cause unknown.
- The scaffold needed local stand-ins in kanban_db.py (_worker_processes, _worker_identities, _recent_worker_exits)
  and utils/files.py (roundtrip_yaml_render, _roundtrip_merge_state). They are NOT in this commit.

## FOLLOWUPs for the ledger
- utils/files.py (lane 15) must keep the fork's roundtrip_yaml_render; hermes_cli/config.py imports it from there.
- Reader fallbacks still at upstream's default when a config lacks the key: agent/native_compaction.py
  codex_responses_native "auto" and agent/agent_init.py prepare_ahead True (lane 33); agent/lsp/manager.py
  install_strategy "manual" (lane 16); agent/subagents/config.py max_iterations None (lane 49);
  hermes_cli/model_catalog.py DEFAULT_CATALOG_URL (lane 20). Unowned, not edited: speech/voice/live_engines.py
  (unset = auto), agent/turn_recovery_autorecover.py (360).
- tests/agent/test_prepared_compaction.py:138 asserts prepare_ahead True; R6 keeps False. No owner, not edited.

## Decisions
- Old model_catalog URL still answers, byte-identical to the new one (sha256 compared), so the fork value stays.
- offline_wait_minutes 0, prompt_suggestions off, concise_responses off, tts instructions empty.
- PyYAML is gone; _targeted_config_edit now composes with ruamel. _thread_tool_whitelist is a read-only view over
  the fork's ContextVar because tools/context.py reads that name.
- register_command's overridable built-in ("context") moved to plugins_context.py.

# Run 2 (msa2-2, parked 2026-12-23 about 01:15 PST on the operator's order). This part overrides the text above where they differ.

## Files done in run 2
- All 10 lane files stay resolved. Only blank lines changed in plugins.py and plugins_dispatch.py.
- New extra_edits, no lane owns them (checked in LANES json): agent/turn_recovery_autorecover.py (unset = 0, off),
  speech/voice/live_engines.py (unset = chained), tests/speech/test_live_engines.py,
  tests/hermes_cli/test_config_migration_58_voice_chat_mode.py, tests/agent/test_prepared_compaction.py.
  Of these only test_turn_recovery_autorecover.py was run (2 failed, below); the rest is NOT tested.

## Checks done
- Fingerprint cfc9b604... matched again.
- Names against both sides: every fork-added or fork-changed name is present, or listed here:
  - PluginContext and _PLUGIN_OVERRIDABLE_BUILTINS are in plugins_context.py. TERMINAL_CONFIG_ENV_MAP is in
    terminal_env.py with the fork keys max_foreground_timeout and gateway_max_foreground_timeout.
  - _resolve_plugin_home: dropped; plugins.py now keys homes through hermes_constants.hermes_home_key.
  - _callback_fail_closed: folded into _fails_closed. _callback_label: in plugins.py, used by plugins_dispatch.
  - Upstream's _HOOK_SKIPPED and _pre_tool_call_timeout_block_message: replaced by the fork's _HookSkipped and block messages.
  - Upstream names missing from any other file: none.
- DEFAULT_CONFIG compared key by key (fork, upstream, merged): every fork value is kept except those upstream removed
  (display.copy_shortcut, display.file_mutation_verifier, display.platforms.wecom.streaming, honcho, sessions.cjk_fts)
  and prompt_caching.cache_ttl (ruled upstream's). _config_version is 61.
  Neither side's value, on purpose: offline_wait_minutes 0, prompt_suggestions False, tts.openai.instructions "",
  voice.concise_responses False.
- Registry rows, config part only: 32, 42, 51, 73, 75 defaults present; 41 has _validate_delegation_fallback in config.py.
  Their canary tests are not run.

## Tests run in run 2 (scaffold tree, test gate, local on msa2-2)
- test_fork_kept_defaults 16 passed. test_config 155 passed, 4 skipped. test_clarify_gateway 23 passed.
- test_safe_mode 1 passed, 1 failed: provider_routing_agent_kwargs missing (lane 32). Not rerun with a stand-in.
- test_plugin_dev: the cause given above is only half of it. The file needs providers/__init__.py (lane 20) to have BOTH
  _REGISTRY and _ALIASES as provider_seam GuardedDict AND upstream's _user_module_name(label, home_key).
  Upstream's file: 2 failed. Fork's file: 2 failed ('str' has no attribute 'name').
  Upstream's file with the two GuardedDict lines: 23 passed.

## Left
1. Run the tests: the five new files above first. test_turn_recovery_autorecover.py will probably need
   offline_wait_minutes set in the tests that relied on 360 (from line 470 on). Then the first section's list, the
   canaries of rows 32 41 42 51 73 75, and the test_config*, test_plugin* files.
2. Ledger lane-03.md and lane-03.json, then ONE commit on 3307790714c3 without this file, pushed as parity/s3/lane-03.

## Scaffold stand-ins (never commit)
utils/files.py: fork's _roundtrip_merge_state, roundtrip_yaml_render. kanban_db.py: _worker_processes,
_worker_processes_lock, _worker_identities, plus an import of _recent_worker_exits from kanban_db_dispatch.
Copied from the fork: provider_routing_agent_kwargs (gateway/run_config_loaders.py), _splice_surrogates
(agent/message_sanitization.py), _getenv (hermes_cli/runtime_provider.py), TEST_PLACEMENT_ROOT_RECEIPT (tests/conftest.py).
providers/__init__.py: the two GuardedDict lines.

## FOLLOWUP changes
- Add: providers/__init__.py (lane 20) as described under test_plugin_dev.
- Lane 33: native_compaction_settings fallback "auto" -> False; agent_init prepare_ahead default=True -> False.
  test_prepared_compaction.py now needs the second one.
- Lane 16: agent/lsp/manager.py also reads `enabled` as `is True`, so a config without the key is off (fork: on).
- Lane 49: agent/subagents/config.py reads the merged config, so 250 applies; only an unreadable config gives no cap.
- live_engines.py, turn_recovery_autorecover.py and test_prepared_compaction.py are no longer open: edited here.

## Last batch, stopped by the park order (with all stand-ins above and the lane 33 changes applied; replaces earlier results for these files)
- tests/agent/test_turn_recovery_autorecover.py rc=1 2 failed, 31 passed in 11.69s
- tests/approval/test_clarify_gateway.py rc=0 23 passed in 2.49s
- tests/gateway/test_loop_io_residue_offloop.py rc=1 5 failed, 7 passed in 0.87s
- tests/hermes_cli/test_config.py rc=0 
- tests/hermes_cli/test_config_migration_52_browser.py rc=0 25 passed in 1.37s
- tests/hermes_cli/test_config_schema.py rc=0 4 passed in 0.56s
- tests/hermes_cli/test_config_set_preserves_comments.py rc=0 9 passed in 1.30s
- tests/hermes_cli/test_fork_kept_defaults.py rc=0 16 passed in 0.66s
- tests/hermes_cli/test_plugin_auto_update_safety.py rc=0 7 passed in 0.96s
- tests/hermes_cli/test_plugins_cadence.py rc=0 17 passed in 1.12s
- tests/hermes_cli/test_plugins_tool_start_and_attribution.py rc=0 10 passed in 2.73s
- tests/hermes_cli/test_safe_mode.py rc=1 1 failed, 1 passed in 15.40s

Reds, not diagnosed yet:
- FAILED tests/agent/test_turn_recovery_autorecover.py::test_offline_turn_waits_for_the_network_then_resumes_the_same_call
- FAILED tests/agent/test_turn_recovery_autorecover.py::test_the_network_wait_spends_none_of_the_outage_budget_and_a_stop_in_it_ends_the_outage
- FAILED tests/gateway/test_loop_io_residue_offloop.py::test_set_fatal_error_on_loop_writes_status_off_the_loop_thread
- FAILED tests/gateway/test_loop_io_residue_offloop.py::test_slow_adapter_status_write_does_not_stall_the_loop
- FAILED tests/gateway/test_loop_io_residue_offloop.py::test_adapter_status_write_lands_on_disk_in_order
- FAILED tests/gateway/test_loop_io_residue_offloop.py::test_teardown_release_runs_off_the_loop_thread
- FAILED tests/gateway/test_loop_io_residue_offloop.py::test_queued_release_does_not_delete_a_retry_connects_lock
- FAILED tests/hermes_cli/test_safe_mode.py::test_canonical_safe_launch_is_frozen_policy_executed_in_isolated_worker
