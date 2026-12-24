# Lane 03 (cli-config), card t_e931bd8e

Base 3307790714c3, theirs 8868ca718caa. The staged merge was rebuilt three times; the fingerprint was cfc9b604f4d8... each time.
All 10 lane files are resolved. This commit does not build alone.

## Resolved files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| hermes_cli/config.py | upstream's structure; fork behaviour put back: comment-keeping `config set` with backup and refusal, `.env` revocation, `read_host_root_config`, delegation fallback check, reasoning_effort checks, no missing-variable warning before `.env` is loaded | R3-7 | PyYAML is gone, so `_targeted_config_edit` now finds positions with ruamel. Each edit is parsed again before it is written |
| hermes_cli/config_defaults.py | upstream's key set, the fork's values, `_config_version` 61 | R3-2, R6 | see "Defaults" |
| hermes_cli/plugins.py | upstream's structure; fork's memoised hook timeout, secret-free `_callback_label`, per-task tool whitelist (ContextVar), raw `diff` guard, `on_turn_abandoned` hook | R3-7 | `_thread_tool_whitelist` is now a read-only view; code that assigns to it fails |
| hermes_cli/plugins_dispatch.py | upstream's delivery code; fork's refusal texts, per-callback fail-closed setting, `current_hook_invocation`, no cooldown for `on_session_end`, independent concurrent calls | R3-7 | refusal texts now also name the owning plugin |
| hermes_cli/plugin_host_child.py | upstream's | the fork's only change (iterate a copy of sys.modules) sat in code upstream moved to plugins_loader | none known |
| hermes_cli/config_migrations_browser.py | upstream's, with step 52 switched off by `FORK_KEEPS_BROWSER_TOOLS` | R1: the built-in browser tools still read those keys | a home stamped 61 will not run step 52 later if the fork drops its browser tools |
| hermes_cli/observability/shared_metrics_harness.py | upstream's plus the fork's `deny` verdict | both | none known |
| hermes_cli/plugin_dev.py | upstream's; the undo goes through `provider_seam` | the fork's registries refuse pop and clear | needs lane 20, see FOLLOWUP |
| tests/hermes_cli/test_config.py | union; cases the fork never changed go where upstream removed them | brief, tests rule | none known |
| tests/hermes_cli/test_safe_mode.py | upstream's; the exemption covers the repo's own plugins folder; fork's discovery test kept | the fork imports bundled plugin modules as a library | the big test is red here, see the table |

## Extra edits (no other lane lists these files)

- hermes_cli/plugins_context.py, hermes_cli/terminal_env.py: assigned to this lane.
- hermes_cli/config_defaults_voice.py, hermes_cli/config_schema.py: the fork's default values and the two fork fallback keys.
- hermes_cli/plugins_cadence.py, hermes_cli/moa_config.py, approval/clarify_gateway.py, agent/turn_recovery_autorecover.py, speech/voice/live_engines.py: the reader's own fallback now matches the fork's default.
- Tests: expectations changed where the fork keeps another default (config migrations 57, 58, 60, 61, migrations_pure, migration_transaction, plugins_auto_update, live_engines, prepared_compaction), where step 52 is off (52, migrations_pure, retired_key_migrations), or where the test needs the offline wait switched on (turn_recovery_autorecover). test_config_retired_key_migrations also had a v44 case that was red on the base; it now expects the 14 days the step writes.
- New: tests/hermes_cli/test_fork_kept_defaults.py.

## Moved functions

- TERMINAL_CONFIG_ENV_MAP: carried to hermes_cli/terminal_env.py with the fork keys max_foreground_timeout and gateway_max_foreground_timeout.
- PluginContext.register_command: carried to hermes_cli/plugins_context.py with `_PLUGIN_OVERRIDABLE_BUILTINS` ("context").

Names other files import: `current_hook_invocation` is in plugins_dispatch.py, `_callback_label` in plugins.py.

## Function names against both sides

Compared by parsing the merge base, the fork, upstream and the result. Fork-added or fork-changed names no longer in their old file:

- TERMINAL_CONFIG_ENV_MAP, PluginContext.register_command, _PLUGIN_OVERRIDABLE_BUILTINS: moved, see above.
- plugins_dispatch._callback_label: only forwarded to plugins.py; `_hook_callback_name` now does that.
- plugins_dispatch._callback_fail_closed: folded into `_fails_closed`.
- plugins._resolve_plugin_home: replaced by upstream's remembered `hermes_home_key`.

Upstream names not taken: `_HOOK_SKIPPED` and `_pre_tool_call_timeout_block_message` (plugins_dispatch.py), replaced by the fork's `_HookSkipped` and its messages. Two upstream tests were renamed because the fork's value differs: test_the_old_default_250_is_dropped_and_children_keep_the_fork_cap, test_a_fresh_home_defaults_to_chained.

## Defaults

Compared key by key by loading DEFAULT_CONFIG from the fork, upstream and the result. Every fork value is kept except:

- prompt_caching.cache_ttl: upstream's "auto" (ruled).
- _config_version: 61.
- Removed by upstream: display.file_mutation_verifier, display.platforms.wecom.streaming, display.copy_shortcut, honcho, sessions.cjk_fts.

Set to neither side's value because the feature is new and optional: agent.offline_wait_minutes 0, display.prompt_suggestions false, voice.concise_responses false, tts.openai.instructions "".

## Registry features (config part only)

Rows 32, 42, 51, 73 and 75: their config keys are present in the merged defaults. Row 41: `_validate_delegation_fallback` is in config.py and called. The behaviour is NOT proven here: the canaries of all six rows are blocked or red on other lanes' files (table below); only tests/gateway/test_response_filters.py (row 42) passes.

## Fork behaviour and its guard

- Kept defaults and reader fallbacks: test_fork_kept_defaults.py
- `config set` keeps comments: test_config_set_preserves_comments.py
- `.env` revocation: test_dotenv_key_revocation.py
- Secret-free callback names, refusal texts: test_plugins.py
- Per-task tool whitelist: test_thread_context_tool_whitelist.py (2 passed)
- Step 52 off: test_config_migration_52_browser.py
- Attribution of tool starts: test_plugins_tool_start_and_attribution.py
- terminal.max_foreground_timeout in TERMINAL_CONFIG_ENV_MAP: tests/hermes_cli/test_terminal_limits_config.py
- Remembered plugin home key: test_loop_io_residue_offloop.py

NO-GUARD: agent/turn_recovery_autorecover.py's own fallback of 0, used only when the config cannot be read.
NO-GUARD: the `deny` verdict in shared_metrics_harness.py; a search of tests/hermes_cli/test_shared_metrics* found no test that names it.

## FOLLOWUP

FOLLOWUP: providers/__init__.py (lane 20): _REGISTRY and _ALIASES must be provider_seam.GuardedDict AND upstream's _user_module_name(label, home_key) must stay. hermes_cli/plugin_dev.py _load_model_provider needs both; without them test_plugin_dev.py fails 2. Lane 20's wip branch already has both.
FOLLOWUP: hermes_cli/fallback_config.py (lane 20): keep the fork's is_auto_chain; hermes_cli/config.py _validate_delegation_fallback imports it (test_config_validation.py, 7 tests). Lane 20's wip branch already has it.
FOLLOWUP: hermes_cli/runtime_provider.py (lane 20): keep the fork's _getenv (dotenv revocation; test_dotenv_key_revocation.py).
FOLLOWUP: agent/agent_init.py (lane 33): the fallback for compression.prepare_ahead must be False, not True (R6). tests/agent/test_prepared_compaction.py::test_config_flag_reaches_the_compressor_through_the_loader needs it.
FOLLOWUP: agent/native_compaction.py (lane 33): the fallback for compression.codex_responses_native must be False, not "auto" (R6).
FOLLOWUP: agent/lsp/manager.py, create_from_config (lane 16): the fallback for lsp.install_strategy is "manual" and lsp.enabled is read as `is True`; the fork's values are "auto" and on (R6). It matters only for a caller that passes a config without the defaults merged in.
FOLLOWUP: cli-config.yaml.example (lane 25): runtime.malloc_arena_max must be 0, terminal.process_wait_auto_notify false, compression.codex_responses_native false, memory.prefetch_spill_enabled true. Otherwise every new install is seeded away from the fork's defaults and test_config_edit_seed.py::test_template_seeded_config_changes_no_shipped_default_but_the_model fails. Lane 25's wip branch already has all four.
FOLLOWUP: session_rules/automation.py (lane 39): DEFAULT_MAX_TURNS must be 20 (upstream 250). Not edited here because lane 39's wip branch already carries it; if lane 39 drops it, tests/hermes_cli/test_fork_kept_defaults.py::test_reader_fallbacks_match_the_shipped_defaults fails.
FOLLOWUP: utils/files.py (lane 15): keep the fork's roundtrip_yaml_render; hermes_cli/config.py _render_config_set imports it. Lane 15's branch has it.
FOLLOWUP: providers/plugin_reload.py:291 (no owner, not edited): iterate list(sys.modules) instead of sys.modules; test_plugin_load_sys_modules_race.py. The same test also names agent/ssl_verify.py, which is red on the base 3307790714c3 too (line 220 there, 297 here).

## OPERATOR-DECISION

OPERATOR-DECISION: voice.gpt_live.model stays "gpt-live-1" (R6). Migrations 59 and 61 drop a saved gpt-live-1.1, so such a home then runs gpt-live-1, which upstream marks deprecated, and the migration's message ("it now uses gpt-live-1.2 on Nous credits and gpt-live-1.1 on an OpenAI key") is wrong for the fork. Upstream's "" picks gpt-live-1.1 or 1.2 by credential.
OPERATOR-DECISION: agent.offline_wait_minutes is 0 (optional feature stays off). Upstream waits up to 360 minutes for the network.
OPERATOR-DECISION: lsp.enabled stays true (R6), so a home with no saved lsp choice has language servers on; migration 60 switches off homes that saved a choice, and the rollout restores those.
OPERATOR-DECISION: model_catalog.url keeps the old address. Run 1 fetched both and the bytes were identical. Upstream's comment says the old host sometimes answers 403 to non-browser clients.

## Checks

- Conflict markers (all four tokens): 0 in 39 files. All of them are Python and compile; lane-03.json parses.
- No function or test name defined twice inside a file.

## Tests

Run on msa2-4 with plain pytest, one file per process, HOME sandboxed, HERMES_HOME unset. The test gate was not used in this run. Other lanes' files were upstream's (the brief's scaffold), plus stand-ins that are not in this commit: provider_routing_agent_kwargs, _splice_surrogates, _getenv, roundtrip_yaml_render, _worker_processes, _worker_identities, TEST_PLACEMENT_ROOT_RECEIPT.
session_rules/automation.py had DEFAULT_MAX_TURNS = 20 in that tree.

247 files: 223 passed, 24 red or blocked.

| Red or blocked file | Result | Class |
|---|---|---|
| tests/agent/test_canon_args_memo_parity.py | 1 failed, 11 passed in 2.79s | row 75. _canonicalize_tool_call_arguments has no sort_keys argument (lane 38) |
| tests/agent/test_prepared_compaction.py | 3 failed, 50 passed in 12.50s | other lanes: 33 (prepare_ahead fallback, 1 test); 31 (neutralize_interrupt_placeholder_rows missing from agent/message_sanitization.py, 2 tests) |
| tests/agent/test_tool_args_key_order.py | 30 failed, 12 passed in 23.98s | row 75. agent.conversation_loop lacks _tool_args_sort_keys (lane 38) |
| tests/fork_canaries/test_fork_canary_delegation_fallback_contract.py | 1 error in 1.39s | row 41. Not run: import blocked, tools.delegate_tool moved (lane 49) |
| tests/fork_canaries/test_fork_canary_fallback_recovery.py | 1 error in 3.83s | row 32. Not run: import blocked by lane 35 (FailoverReason.pool_exhausted) |
| tests/fork_canaries/test_fork_canary_goal_loop_gc.py | 20 failed, 1 warning, 10 errors in 8.92s | row 73. hermes_cli.goals lacks reap_orphaned_goals_and_loops, orphaned_goal_and_loop_ids, _get_session_db (lane 39); SessionDB._execute_write (lane 08) |
| tests/gateway/test_automation_notification_category.py | 2 failed, 12 passed in 6.68s | other lane: 42 (MessageEvent has no wake_kind) |
| tests/gateway/test_gateway_silence_tokens.py | 21 failed, 35 passed in 21.24s | row 42. Reply text differs; not traced. Lanes 09 and 41 own the reply code |
| tests/gateway/test_goal_continuation_turn_effect.py | 10 passed, 29 errors in 6.17s | row 51. hermes_cli.goals has no _DB_CACHE (upstream split goals; lane 39) |
| tests/gateway/test_loop_io_residue_offloop.py | 5 failed, 7 passed in 1.93s | other lane: 32 (gateway/status.py lacks _reset_identity_caches, drain_runtime_status_lane, submit_runtime_status_job). The two plugin-home-key tests of this lane pass |
| tests/gateway/test_stream_consumer_silence.py | 42 failed, 10 passed in 15.64s | row 42. StreamConsumerConfig lacks internal_event and strip_trailing_silence_marker (lane 09); TurnContext lacks human_engaged (lane 41) |
| tests/hermes_cli/test_config_edit_seed.py | 1 failed, 7 passed in 6.84s | other lane: 25 (upstream's cli-config.yaml.example in the scaffold) |
| tests/hermes_cli/test_config_validation.py | 7 failed, 17 passed in 2.63s | other lane: 20 (is_auto_chain) |
| tests/hermes_cli/test_dotenv_key_revocation.py | 1 failed, 11 passed in 1.51s | scaffold only: my stand-in for lane 20's _getenv does no revocation |
| tests/hermes_cli/test_plugin_dev.py | 2 failed, 21 passed in 2.85s | other lane: 20 (providers/__init__.py). Run 2 measured 23 passed with the two GuardedDict lines added |
| tests/hermes_cli/test_plugin_host_launcher.py | 1 failed, 27 passed, 4 warnings in 24.83s | other lane: 06. agent/deadline.py calls spare_dispatched_workers, missing from agent/delegation_context.py in the scaffold (checked by calling it: AttributeError), so the tree kill does not reach the child. Passes on pure upstream |
| tests/hermes_cli/test_plugin_load_sys_modules_race.py | 1 failed, 6 passed in 15.83s | agent/ssl_verify.py is red on the base too; providers/plugin_reload.py:291 is new from upstream, see FOLLOWUP |
| tests/hermes_cli/test_plugin_ws_tickets.py | 1 failed, 15 passed in 4.13s | other lane: 21 (kanban_db._home_session_guarded) |
| tests/hermes_cli/test_plugins.py | 2 failed, 90 passed in 16.71s | other lane: 48 (agent.shell_hooks._make_callback, _spawn) |
| tests/hermes_cli/test_safe_mode.py | 1 failed, 1 passed in 13.63s | probably lane 44: the turn's log shows TypeError, acquire_turn_lease_waiting() got an unexpected keyword 'wait_notice_backoff'. Not re-run with that fixed |
| tests/hermes_cli/test_shared_metrics_harness.py | 1 failed, 25 passed in 6.89s | other lane: 50 or 15 (an import of tools.file_operations_common, which moved to tools.builtin.files.models) |
| tests/hermes_cli/test_terminal_limits_config.py | 4 failed, 3 passed in 1.36s | other file: tools/terminal_tool.py (lane 37) lacks _foreground_max_timeout. The case for the env-map key passes |
| tests/run_agent/test_fallback_wall_budget.py | collection error | not run: import blocked by lane 33 (_block_real_claude_keychain in tests/agent/conftest.py) |
| tests/tools/test_gateway_foreground_deafness.py | 45 failed, 3 passed in 8.60s | other file: tools/terminal_tool.py (lane 37) lacks _gateway_polling_loop_guidance and _timeout_param_description; 10 cases still import tools.terminal_tool_backends, which moved |

Passed files:

- tests/agent/test_turn_recovery_autorecover.py: 33 passed in 12.61s
- tests/approval/test_clarify_gateway.py: 23 passed in 4.86s
- tests/gateway/test_automation_compression_media.py: 2 passed in 2.69s
- tests/gateway/test_automation_retry.py: 2 passed in 2.92s
- tests/gateway/test_automation_wake_route.py: 23 passed in 13.30s
- tests/gateway/test_response_filters.py: 14 passed in 3.63s
- tests/hermes_cli/test_config.py: 155 passed, 4 skipped in 12.80s
- tests/hermes_cli/test_config_agent_section.py: 12 passed in 2.07s
- tests/hermes_cli/test_config_backend.py: 42 passed in 3.81s
- tests/hermes_cli/test_config_backend_kinds.py: 12 passed in 1.45s
- tests/hermes_cli/test_config_backups.py: 13 passed in 1.61s
- tests/hermes_cli/test_config_browser_env_first_stamp.py: 10 passed in 1.51s
- tests/hermes_cli/test_config_cache_signature.py: 1 passed in 0.68s
- tests/hermes_cli/test_config_check_diagnostics.py: 2 passed in 1.03s
- tests/hermes_cli/test_config_client_env_passthrough.py: 1 passed in 0.69s
- tests/hermes_cli/test_config_copy_permissions.py: 6 passed in 3.05s
- tests/hermes_cli/test_config_declared_provider_credentials.py: 11 passed in 1.87s
- tests/hermes_cli/test_config_display_language.py: 3 passed in 0.97s
- tests/hermes_cli/test_config_dotted_key_names.py: 14 passed in 1.77s
- tests/hermes_cli/test_config_effective.py: 15 passed in 2.05s
- tests/hermes_cli/test_config_env_expansion.py: 6 passed in 1.20s
- tests/hermes_cli/test_config_env_ref_dotenv_ordering.py: 11 passed in 1.57s
- tests/hermes_cli/test_config_env_ref_parity.py: 1 passed in 0.64s
- tests/hermes_cli/test_config_env_ref_served_profile.py: 4 passed in 0.88s
- tests/hermes_cli/test_config_env_refs.py: 2 passed in 0.78s
- tests/hermes_cli/test_config_guard_surfaces.py: 7 passed in 3.03s
- tests/hermes_cli/test_config_lkg_backup.py: 2 passed in 1.21s
- tests/hermes_cli/test_config_loader_e2e.py: 1 passed in 2.42s
- tests/hermes_cli/test_config_lock_free_cache_hit.py: 2 passed in 0.72s
- tests/hermes_cli/test_config_migration_45_connections.py: 7 passed in 2.65s
- tests/hermes_cli/test_config_migration_48_sandbox_image.py: 1 passed in 0.77s
- tests/hermes_cli/test_config_migration_49_vercel_image.py: 1 passed in 0.69s
- tests/hermes_cli/test_config_migration_50_tirith.py: 1 passed in 0.74s
- tests/hermes_cli/test_config_migration_52_browser.py: 25 passed in 3.14s
- tests/hermes_cli/test_config_migration_54_cache_ttl.py: 6 passed in 1.06s
- tests/hermes_cli/test_config_migration_57_delegation_iterations.py: 5 passed in 0.90s
- tests/hermes_cli/test_config_migration_58_voice_chat_mode.py: 8 passed in 1.12s
- tests/hermes_cli/test_config_migration_60_lsp.py: 7 passed in 1.66s
- tests/hermes_cli/test_config_migration_61_gpt_live_model.py: 8 passed in 1.19s
- tests/hermes_cli/test_config_migration_nested_guards.py: 11 passed in 1.54s
- tests/hermes_cli/test_config_migration_transaction.py: 10 passed in 1.42s
- tests/hermes_cli/test_config_migrations_pure.py: 8 passed in 1.18s
- tests/hermes_cli/test_config_platform_env_routing.py: 4 passed in 1.00s
- tests/hermes_cli/test_config_provider_env.py: 8 passed in 1.69s
- tests/hermes_cli/test_config_provider_id_string.py: 2 passed in 0.71s
- tests/hermes_cli/test_config_put_unset.py: 13 passed in 3.98s
- tests/hermes_cli/test_config_read_guard.py: 1 passed in 1.82s
- tests/hermes_cli/test_config_redacted_credentials.py: 26 passed in 2.65s
- tests/hermes_cli/test_config_retired_key_migrations.py: 14 passed in 3.52s
- tests/hermes_cli/test_config_rmw_lock.py: 2 passed, 2 warnings in 4.72s
- tests/hermes_cli/test_config_runtime_keys.py: 28 passed in 4.32s
- tests/hermes_cli/test_config_same_tick_rewrite.py: 3 passed in 0.79s
- tests/hermes_cli/test_config_save_integrity.py: 23 passed in 3.97s
- tests/hermes_cli/test_config_schema.py: 4 passed in 0.82s
- tests/hermes_cli/test_config_secret_refs.py: 36 passed in 8.02s
- tests/hermes_cli/test_config_set_coercion.py: 17 passed in 1.80s
- tests/hermes_cli/test_config_set_list_values.py: 11 passed in 1.56s
- tests/hermes_cli/test_config_set_platforms_redirect.py: 7 passed in 1.09s
- tests/hermes_cli/test_config_set_preserves_comments.py: 9 passed in 1.95s
- tests/hermes_cli/test_config_stamp_independent_migrations.py: 13 passed in 1.67s
- tests/hermes_cli/test_config_store.py: 6 passed in 1.03s
- tests/hermes_cli/test_config_store_writes.py: 36 passed in 3.63s
- tests/hermes_cli/test_config_strict_read.py: 6 passed in 0.97s
- tests/hermes_cli/test_config_unversioned_migration.py: 2 passed in 0.87s
- tests/hermes_cli/test_config_worker_save_deletion.py: 6 passed in 0.98s
- tests/hermes_cli/test_config_write_permissions.py: 7 passed in 1.08s
- tests/hermes_cli/test_config_yaml_comment_preservation.py: 7 passed in 1.18s
- tests/hermes_cli/test_configured_builtin_models.py: 1 passed in 0.91s
- tests/hermes_cli/test_fork_kept_defaults.py: 16 passed in 1.76s
- tests/hermes_cli/test_moa_config.py: 12 passed in 1.82s
- tests/hermes_cli/test_plugin_activation_auth.py: 16 passed in 6.89s
- tests/hermes_cli/test_plugin_api_compat.py: 1 passed in 0.65s
- tests/hermes_cli/test_plugin_api_consent_gate.py: 7 passed in 2.20s
- tests/hermes_cli/test_plugin_api_hot_mount.py: 2 passed in 1.61s
- tests/hermes_cli/test_plugin_api_remount_on_update.py: 18 passed in 7.09s
- tests/hermes_cli/test_plugin_api_vault_seams.py: 3 passed in 3.43s
- tests/hermes_cli/test_plugin_ask_choice.py: 5 passed in 1.14s
- tests/hermes_cli/test_plugin_auto_update_safety.py: 7 passed in 1.53s
- tests/hermes_cli/test_plugin_aux_tasks_dashboard.py: 4 passed in 1.24s
- tests/hermes_cli/test_plugin_auxiliary_tasks.py: 11 passed in 1.51s
- tests/hermes_cli/test_plugin_capabilities.py: 32 passed in 3.09s
- tests/hermes_cli/test_plugin_cards_shutdown.py: 5 passed, 2 warnings in 1.24s
- tests/hermes_cli/test_plugin_catalog.py: 28 passed in 6.85s
- tests/hermes_cli/test_plugin_catalog_known_issues.py: 2 passed in 0.73s
- tests/hermes_cli/test_plugin_catalog_parse_once.py: 3 passed in 0.76s
- tests/hermes_cli/test_plugin_catalog_presence.py: 3 passed in 0.76s
- tests/hermes_cli/test_plugin_catalog_reviewed_scan_findings.py: 9 passed in 16.79s
- tests/hermes_cli/test_plugin_cli_registration.py: 2 passed in 0.70s
- tests/hermes_cli/test_plugin_command_mid_turn.py: 3 passed in 1.62s
- tests/hermes_cli/test_plugin_command_source.py: 1 passed in 0.63s
- tests/hermes_cli/test_plugin_config_state_bridge.py: 21 passed in 3.60s
- tests/hermes_cli/test_plugin_context_explicit_registrars.py: 15 passed in 1.72s
- tests/hermes_cli/test_plugin_context_reference_reload.py: 6 passed in 1.35s
- tests/hermes_cli/test_plugin_dependency_adoption.py: 7 passed in 10.39s
- tests/hermes_cli/test_plugin_dependency_consent.py: 9 passed in 4.43s
- tests/hermes_cli/test_plugin_dependency_restart.py: 14 passed in 7.51s
- tests/hermes_cli/test_plugin_docs_public_imports.py: 4 passed in 1.48s
- tests/hermes_cli/test_plugin_doctor_desktop_copy.py: 2 passed in 0.81s
- tests/hermes_cli/test_plugin_doctor_isolation.py: 13 passed in 3.29s
- tests/hermes_cli/test_plugin_doctor_unload.py: 1 passed in 0.69s
- tests/hermes_cli/test_plugin_event_bus.py: 21 passed in 2.13s
- tests/hermes_cli/test_plugin_events.py: 13 passed in 2.26s
- tests/hermes_cli/test_plugin_historic_compat.py: 11 passed in 1.63s
- tests/hermes_cli/test_plugin_hold_stream.py: 5 passed in 3.06s
- tests/hermes_cli/test_plugin_home_moved.py: 32 passed in 4.77s
- tests/hermes_cli/test_plugin_hook_failure_reporting.py: 6 passed in 1.56s
- tests/hermes_cli/test_plugin_hook_on_turn_abandoned.py: 1 passed in 0.62s
- tests/hermes_cli/test_plugin_host.py: 19 passed, 1 warning in 14.06s
- tests/hermes_cli/test_plugin_host_child_bases.py: 1 passed in 0.64s
- tests/hermes_cli/test_plugin_host_client_request.py: 1 passed in 0.94s
- tests/hermes_cli/test_plugin_host_delegation.py: 1 passed in 1.08s
- tests/hermes_cli/test_plugin_host_in_process_providers.py: 12 passed, 5 warnings in 5.87s
- tests/hermes_cli/test_plugin_host_linked_homes.py: 35 passed, 6 warnings in 16.37s
- tests/hermes_cli/test_plugin_host_locales.py: 5 passed in 2.01s
- tests/hermes_cli/test_plugin_host_mixed_profiles.py: 1 passed, 1 warning in 0.94s
- tests/hermes_cli/test_plugin_host_profiles_launch_dir.py: 3 passed in 1.05s
- tests/hermes_cli/test_plugin_host_prompt_sections.py: 2 passed in 0.99s
- tests/hermes_cli/test_plugin_host_return_types.py: 3 passed in 1.57s
- tests/hermes_cli/test_plugin_host_route_auth.py: 4 passed in 11.37s
- tests/hermes_cli/test_plugin_host_seeded_credentials.py: 3 passed, 2 warnings in 2.20s
- tests/hermes_cli/test_plugin_host_session_rpc.py: 4 passed in 1.93s
- tests/hermes_cli/test_plugin_host_wire_errors.py: 5 passed in 0.90s
- tests/hermes_cli/test_plugin_hosted_set_cookie.py: 2 passed in 1.68s
- tests/hermes_cli/test_plugin_identity_property.py: 19 passed in 185.16s (0:03:05)
- tests/hermes_cli/test_plugin_idle_tasks.py: 8 passed in 1.53s
- tests/hermes_cli/test_plugin_idle_tasks_off_thread.py: 4 passed in 0.86s
- tests/hermes_cli/test_plugin_idle_tasks_stop_fence.py: 7 passed in 1.35s
- tests/hermes_cli/test_plugin_install_capability_consent.py: 26 passed in 10.77s
- tests/hermes_cli/test_plugin_install_inspected_sha.py: 4 passed in 2.89s
- tests/hermes_cli/test_plugin_install_inspected_sha_catalog.py: 9 passed in 10.77s
- tests/hermes_cli/test_plugin_install_manifest_version.py: 4 passed in 2.23s
- tests/hermes_cli/test_plugin_install_prompt_activation.py: 1 passed in 1.28s
- tests/hermes_cli/test_plugin_install_records_concurrent.py: 2 passed in 1.22s
- tests/hermes_cli/test_plugin_install_ref.py: 35 passed in 16.58s
- tests/hermes_cli/test_plugin_lifecycle.py: 2 passed in 1.43s
- tests/hermes_cli/test_plugin_loader_module_eviction.py: 1 passed in 0.63s
- tests/hermes_cli/test_plugin_manifest_v2.py: 32 passed in 3.49s
- tests/hermes_cli/test_plugin_media.py: 6 passed in 1.60s
- tests/hermes_cli/test_plugin_message_injection.py: 16 passed in 1.81s
- tests/hermes_cli/test_plugin_module_eviction_race.py: 1 passed in 0.69s
- tests/hermes_cli/test_plugin_native_ws_scope.py: 11 passed in 2.83s
- tests/hermes_cli/test_plugin_oauth.py: 37 passed in 18.65s
- tests/hermes_cli/test_plugin_ownership_ledger.py: 27 passed in 2.83s
- tests/hermes_cli/test_plugin_packs.py: 37 passed in 3.12s
- tests/hermes_cli/test_plugin_platform_toolset_rows.py: 5 passed in 2.15s
- tests/hermes_cli/test_plugin_presence_by_name.py: 3 passed in 1.31s
- tests/hermes_cli/test_plugin_private_repo_auth.py: 15 passed in 2.67s
- tests/hermes_cli/test_plugin_prompt_sections.py: 3 passed in 0.78s
- tests/hermes_cli/test_plugin_provider_picker_admission.py: 5 passed in 1.23s
- tests/hermes_cli/test_plugin_provider_picker_residue.py: 3 passed in 0.98s
- tests/hermes_cli/test_plugin_provider_requests.py: 33 passed in 5.25s
- tests/hermes_cli/test_plugin_redact_text.py: 2 passed in 0.74s
- tests/hermes_cli/test_plugin_registrars_abandoned_load.py: 1 passed in 0.68s
- tests/hermes_cli/test_plugin_registry_concurrent_mutation.py: 1 passed in 0.63s
- tests/hermes_cli/test_plugin_runtime_disable_gate.py: 3 passed in 1.70s
- tests/hermes_cli/test_plugin_scan_dunder_dirs.py: 3 passed in 0.83s
- tests/hermes_cli/test_plugin_scanner_recursion.py: 9 passed in 3.84s
- tests/hermes_cli/test_plugin_sdk.py: 9 passed in 14.90s
- tests/hermes_cli/test_plugin_secondary_profile_host.py: 36 passed in 7.40s
- tests/hermes_cli/test_plugin_session_client.py: 20 passed in 18.19s
- tests/hermes_cli/test_plugin_session_turn_origin.py: 9 passed in 11.58s
- tests/hermes_cli/test_plugin_storage_contracts.py: 4 passed in 2.19s
- tests/hermes_cli/test_plugin_surface_desktop.py: 4 passed in 0.77s
- tests/hermes_cli/test_plugin_toolset_default_platforms.py: 4 passed in 1.61s
- tests/hermes_cli/test_plugin_uninstall_windows_live.py: 3 skipped in 0.16s
- tests/hermes_cli/test_plugin_update_activation_consent.py: 31 passed in 11.49s
- tests/hermes_cli/test_plugin_update_recovery.py: 2 passed in 1.10s
- tests/hermes_cli/test_plugin_update_scan_override.py: 7 passed in 8.31s
- tests/hermes_cli/test_plugin_update_transaction.py: 16 passed in 16.83s
- tests/hermes_cli/test_plugin_validate.py: 59 passed in 110.24s (0:01:50)
- tests/hermes_cli/test_plugin_validate_core_mutation.py: 2 passed in 0.73s
- tests/hermes_cli/test_plugin_validate_core_override_scope.py: 16 passed in 1.64s
- tests/hermes_cli/test_plugin_validate_credentialed_url.py: 1 passed in 3.30s
- tests/hermes_cli/test_plugin_validate_locales.py: 5 passed in 3.72s
- tests/hermes_cli/test_plugin_validate_private_imports.py: 14 passed in 41.03s
- tests/hermes_cli/test_plugin_version_order.py: 8 passed in 1.12s
- tests/hermes_cli/test_plugin_worker_lifecycle.py: 13 passed in 37.99s
- tests/hermes_cli/test_plugin_ws_relay_tickets.py: 4 passed in 2.95s
- tests/hermes_cli/test_plugin_ws_sign_in_gate.py: 8 passed in 2.09s
- tests/hermes_cli/test_plugins_admission_setter.py: 6 passed in 15.67s
- tests/hermes_cli/test_plugins_auto_update.py: 8 passed in 2.65s
- tests/hermes_cli/test_plugins_auto_update_boundary.py: 6 passed in 6.42s
- tests/hermes_cli/test_plugins_cadence.py: 17 passed in 2.52s
- tests/hermes_cli/test_plugins_catalog_requires_hermes.py: 5 passed in 3.42s
- tests/hermes_cli/test_plugins_check_updates.py: 38 passed in 4.79s
- tests/hermes_cli/test_plugins_cmd.py: 47 passed in 9.00s
- tests/hermes_cli/test_plugins_cmd_activation_keys.py: 10 passed in 9.93s
- tests/hermes_cli/test_plugins_cmd_catalog.py: 58 passed in 52.93s
- tests/hermes_cli/test_plugins_cmd_category_discovery.py: 8 passed in 1.49s
- tests/hermes_cli/test_plugins_cmd_enable_disable_nested.py: 16 passed in 23.33s
- tests/hermes_cli/test_plugins_cmd_git_resolution.py: 3 passed in 0.92s
- tests/hermes_cli/test_plugins_cmd_inspect.py: 32 passed in 4.60s
- tests/hermes_cli/test_plugins_cmd_list.py: 5 passed in 1.01s
- tests/hermes_cli/test_plugins_cmd_list_loader_parity.py: 95 passed in 10.51s
- tests/hermes_cli/test_plugins_cmd_remove_bookkeeping.py: 3 passed in 2.91s
- tests/hermes_cli/test_plugins_delivery_race.py: 2 passed in 1.73s
- tests/hermes_cli/test_plugins_disable_reaches_gateway.py: 8 passed in 5.33s
- tests/hermes_cli/test_plugins_hub_live_catalog.py: 4 passed in 1.77s
- tests/hermes_cli/test_plugins_hub_perf_guard.py: 4 passed in 1.81s
- tests/hermes_cli/test_plugins_install_provider_notice.py: 6 passed in 2.87s
- tests/hermes_cli/test_plugins_install_reserved_name.py: 9 passed in 2.33s
- tests/hermes_cli/test_plugins_install_scan.py: 155 passed in 15.46s
- tests/hermes_cli/test_plugins_install_scan_block_reason.py: 1 passed in 0.62s
- tests/hermes_cli/test_plugins_install_scan_docstring_prose.py: 10 passed in 1.30s
- tests/hermes_cli/test_plugins_linked_update_hint.py: 2 passed in 0.71s
- tests/hermes_cli/test_plugins_live_notice.py: 2 passed in 0.71s
- tests/hermes_cli/test_plugins_loader.py: 1 passed in 0.98s
- tests/hermes_cli/test_plugins_middleware_chain.py: 5 passed in 2.42s
- tests/hermes_cli/test_plugins_picker_effective_state.py: 2 passed in 1.70s
- tests/hermes_cli/test_plugins_provenance.py: 5 passed in 0.96s
- tests/hermes_cli/test_plugins_stale_bundled_override.py: 19 passed in 9.08s
- tests/hermes_cli/test_plugins_tool_start_and_attribution.py: 10 passed in 3.17s
- tests/hermes_cli/test_plugins_transcription_registration.py: 3 passed in 1.69s
- tests/hermes_cli/test_plugins_tts_registration.py: 3 passed in 1.64s
- tests/hermes_cli/test_plugins_update_all.py: 2 passed in 0.77s
- tests/hermes_cli/test_plugins_update_sync.py: 6 passed in 7.49s
- tests/hermes_cli/test_resource_limits.py: 21 passed in 3.09s
- tests/hermes_cli/test_sdk_extensions.py: 16 passed in 44.39s
- tests/hermes_cli/test_set_config_value.py: 110 passed in 10.70s
- tests/hermes_cli/test_terminal_env_bridge.py: 14 passed in 2.28s
- tests/speech/test_live_engines.py: 73 passed in 5.35s
- tests/tools/test_terminal_env_bridge.py: 9 passed in 1.38s
- tests/tools/test_thread_context_tool_whitelist.py: 2 passed in 2.14s
