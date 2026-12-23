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
