# Resolution ledger: parity slice 3 assembly (t_d6a92a21)

Structural commit 53b2e3096fee, parents 3307790714c3 (ours) and 8868ca718caa (upstream). Integration tip merged: c248a113365c (merge 85bc47c0bbf).

## Lane heads used

| lane | head |
|---|---|
| 01 | c2258dd024ac550cd89430d7e81a57221990c96f |
| 02 | d776b7c3eb159a4fce04856ec52680e72718b8f9 |
| 03 | 6ac333dc11ce29e520227e8f7a7e0f22ef92a187 |
| 04 | 8c604e919a58553fe8d721de771ed293eb947b49 |
| 05 | 76755eea6efb125d4cf6f750350f250d61ee3ec2 |
| 06 | 779451ebc6182ce8f1924ed2d64f23d8e476788b |
| 07 | 545adfece47da8b9e984262444deafa61d0995bc |
| 08 | e57a94851e09d8e9bd79561a4109357893a27c9e |
| 09 | bb6d39c463b2398d868f3ce80776413cfa31bd84 |
| 10 | 8b3efa7884263646dd34be62c14b71a457f28b52 |
| 11 | 3931a3b0f92b5a10f5caaa737f64af41749d7518 |
| 12 | f3a6e8fe2e0889a876da58a5dfd27f7e1152f1ef |
| 13 | 7b746bfb4e63bb47a58b1e929877cfe32b890e50 |
| 14 | 4cd2cd536efca0c7eff29d988f2eb7a83d51869a |
| 15 | c9ea3a32fa3bc8bc74388f2d9402987d82e08aa6 |
| 16 | fa30c104f9af8d5623e56a98ee81e99f1807c370 |
| 17 | 36b4a9cbc4001c17e4f813fe1bd3cc1e989d4d49 |
| 18 | cccb468d481bfd5335440e02e7dd44db1e608d12 |
| 19 | 26db88d73dbd7f5e573655109eda66384ce97c85 |
| 20 | ecdb774c470d8ab2faef2a9bb4a366c2cddee441 |
| 21 | a757e980df9eda0c594a4b255a989592e98cc028 |
| 22 | 541970ec9cfe495003dfb0e23f6bfe4a6a3a4056 |
| 23 | 3bfa262348f2e8024f52faab6b4606aa34e645fe |
| 24 | a1cd08183f666b7510191a2c8235fa38f637532f |
| 25 | cdaef35d4ebdb41a8a95cf3d96f1df35160dc2ac |
| 26 | a3cf0dc2d01be5d4aec4b8cb6bba7497a3c7fd42 |
| 27 | 4238deb66cadc841e3a169781fdedbb382177ccc |
| 28 | ab47f98b932e9db0f68936711fac9ae4dadeb839 |
| 29 | b0919b5df0c74771e0268d1bc1c570ca2ee54bd5 |
| 30 | 489d5ca24ae679ac9b171a3666b5693709c792ed |
| 31 | 91ef6b0a411724ee3886ebe296d9505b264597d6 |
| 32 | ab137c9e6b9e140904036c5c32516177310f2709 |
| 33 | e3aa3e3fce71b92e3cb749896fdfe0b9eceb725d |
| 34 | 266fc6852199bacc30b9dfab21a3876d459d3e58 |
| 35 | f12a8f381e51d4a04a28bf29f63c2e646573c76b |
| 36 | 1b24553beda36573cce0030fd20de8d04c94abd5 |
| 37 | 4f99325d76e9fadbf465465177f65035f9f0df8b |
| 38 | 998f25df7e2814f17fa1c203d976bca785cbaa52 |
| 39 | 6dd425a323f92a923e749a4cb62e2fde0c1cb722 |
| 40 | f4af6662e84d9085587028faca9268a5946694b7 |
| 41 | 4b595b97fc97d71da2c870c3fc1a64c385d7673f |
| 42 | 349e709090e7235d65fb38cca26fbe69a66fea53 |
| 43 | cba1cde89ab50bc65eefa5216029ad72b0b946d7 |
| 44 | 2f1792a5bf3c2d2299030a11322525019a320eae |
| 45 | e5f7b97429ac2e882082b8c349472461c96a857a |
| 46 | 129180b471b3481342fea863922207ed4b9f377f |
| 47 | 3a6ebb5f1f227f6dc7674f9e3af53d2762daa63f |
| 48 | f17d05d8d624bd8aa6b9b251d0226954cbc43f1e |
| 49 | 2f3eae6893f203dc9863fbe6a88889703fd7cc45 |
| 50 | f0b673ad89d72b6a3dc1260507107631cc3fc082 |

## Paths two lanes edit

The merge of both edits, except where the hunks were worded twice. Commit d02309041ea.

```
agent/fork_ext/tool_gate.py | lanes 45, 50 | LANE45 50:inside
agent/replay_cleanup.py | lanes 43, 50 | IDENTICAL
agent/shell_hooks_batch.py | lanes 37, 48 | MERGED (== lane 48)
gateway/boot_preload.py | lanes 32, 50 | MERGED, 1 hunk(s) worded twice, lane 50's wording kept (== lane 50)
gateway/fork_ext/restart_followups.py | lanes 04, 42 | MERGED (== lane 42)
persistence/sqlite/_backend.py | lanes 06, 08 | IDENTICAL
persistence/sqlite/conversation/sessions.py | lanes 11, 44 | MERGED (== lane 11)
tests/_fixtures/pooled_state_reset.py | lanes 20, 29 | MERGED, 1 hunk(s) worded twice, lane 29's wording kept
tests/agent/test_credential_pool_logins.py | lanes 20, 29 | MERGED, 2 hunk(s) worded twice, lane 29's wording kept (== lane 29)
tests/agent/test_loop_cap_denial.py | lanes 38, 45 | IDENTICAL
tests/agent/test_malformed_tool_args_not_truncation.py | lanes 33, 45 | LANE45 33:inside
tests/agent/test_readonly_toolsets.py | lanes 45, 50 | LANE45 50:inside
tests/agent/test_redact_cards.py | lanes 33, 41, 45 | LANE45 33:conflict 41:inside
tests/agent/test_relay_lane_quota_state.py | lanes 29, 33 | MERGED, 1 hunk(s) worded twice, lane 33's wording kept (== lane 33)
tests/agent/test_resume_interlock.py | lanes 33, 45 | LANE45 33:inside
tests/gateway/test_boot_preload.py | lanes 32, 50 | MERGED
tests/gateway/test_fallback_tier_bounded_overlay.py | lanes 14, 33, 45 | LANE45 14:inside 33:inside
tests/gateway/test_fallback_tier_cached_reuse.py | lanes 14, 33, 45 | LANE45 14:inside 33:inside
tests/gateway/test_fast_off_command_during_fallback.py | lanes 14, 33, 45 | LANE45 14:inside 33:inside
tests/gateway/test_goal_idle_wake_off_loop.py | lanes 06, 39 | MERGED (== lane 39)
tests/gateway/test_person_first_pick_paths.py | lanes 41, 42 | MERGED (== lane 42)
tests/gateway/test_reasoning_persistent_run_sync.py | lanes 41, 50 | MERGED
tests/gateway/test_route_change_turn_contract.py | lanes 14, 33, 45 | LANE45 14:inside 33:inside
tests/gateway/test_stop_kills_chat_processes.py | lanes 04, 05 | IDENTICAL
tests/hermes_cli/test_auth_oauth_pkce_plugin.py | lanes 20, 29 | MERGED, 4 hunk(s) worded twice, lane 29's wording kept
tests/hermes_cli/test_capability_gap.py | lanes 45, 50 | LANE45 50:inside
tests/hermes_cli/test_codex_leftover_vendor_base_url.py | lanes 20, 29 | MERGED, 2 hunk(s) worded twice, lane 29's wording kept
tests/hermes_cli/test_kanban_browser_capability_split.py | lanes 45, 50 | LANE45 50:inside
tests/persistence_sqlite/conversation/test_detached_result_lineage_index.py | lanes 08, 23 | MERGED, 1 hunk(s) worded twice, lane 23's wording kept
tests/run_agent/test_rate_limit_long_reset_failover.py | lanes 14, 33, 45 | LANE45 14:inside 33:inside
tests/terminal_backends/test_local_shell_init.py | lanes 27, 37 | MERGED, 1 hunk(s) worded twice, lane 37's wording kept (== lane 37)
tests/tools/test_code_kernel_parallel_rpc.py | lanes 45, 50 | LANE45 50:inside
tests/tools/test_rail_preflight.py | lanes 16, 17 | MERGED (== lane 16)
tests/tools/test_terminal_guard_local_script_read.py | lanes 27, 37 | IDENTICAL
tests/tools/test_terminal_home_deletion_guard.py | lanes 27, 37 | IDENTICAL
```

## Conflicts with the moved integration branch (143)

| path | settled |
|---|---|
| .github/workflows/lint.yml | slice 3's structure, integration's change carried into it |
| agent/agent_runtime_helpers.py | slice 3's structure, integration's change carried into it |
| agent/chat_completion_helpers.py | slice 3's structure, integration's change carried into it |
| agent/codex_runtime.py | slice 3's structure, integration's change carried into it |
| agent/context_compressor.py | slice 3's structure, integration's change carried into it |
| agent/context_compressor_tail.py | slice 3's structure, integration's change carried into it |
| agent/conversation_compression.py | slice 3's structure, integration's change carried into it |
| agent/curator.py | slice 3's structure, integration's change carried into it |
| agent/redact.py | slice 3's structure, integration's change carried into it |
| agent/review_idle_queue.py | slice 3's structure, integration's change carried into it |
| agent/session_persistence.py | slice 3's structure, integration's change carried into it |
| agent/subagents/background.py | slice 3's structure, integration's change carried into it |
| agent/subagents/spawn.py | slice 3's structure, integration's change carried into it |
| agent/tool_executor.py | slice 3: the row is rewritten (accepted 05:30) |
| agent/transcript_repair.py | slice 3's structure, integration's change carried into it |
| agent/transports/codex.py | slice 3's structure, integration's change carried into it |
| agent/turn_empty_response.py | slice 3's structure, integration's change carried into it |
| apps/docs/content/en/developer-guide/gateway-command-parity.md | slice 3's structure, integration's change carried into it |
| apps/docs/content/en/reference/cli-commands.md | slice 3's structure, integration's change carried into it |
| apps/docs/content/en/reference/slash-commands.md | slice 3's structure, integration's change carried into it |
| apps/shared/src/gateway-contract.generated.ts | slice 3's structure, integration's change carried into it |
| apps/shared/src/gateway-contract.openrpc.json | slice 3's structure, integration's change carried into it |
| cli.py | slice 3's structure, integration's change carried into it |
| gateway/platforms/api_server_openai_routes.py | slice 3's structure, integration's change carried into it |
| gateway/platforms/api_server_runs.py | slice 3's structure, integration's change carried into it |
| gateway/run_bootstrap.py | both hunks kept |
| gateway/run_idle_exit.py | slice 3's structure, integration's change carried into it |
| gateway/run_turn_hygiene.py | slice 3's structure, integration's change carried into it |
| gateway/session_automation.py | slice 3's structure, integration's change carried into it |
| gateway/session_kanban.py | slice 3's structure, integration's change carried into it |
| gateway/session_local.py | slice 3's structure, integration's change carried into it |
| gateway/session_messaging_picks.py | slice 3's structure, integration's change carried into it |
| gateway/session_mutation_compress.py | slice 3's structure, integration's change carried into it |
| gateway/session_usage.py | both hunks kept |
| gateway/slash_commands_session.py | slice 3's structure, integration's change carried into it |
| hermes_cli/cli_modal_mixin.py | slice 3's structure, integration's change carried into it |
| hermes_cli/config_defaults.py | slice 3's structure, integration's change carried into it |
| hermes_cli/gateway_chat_commands.py | slice 3's structure, integration's change carried into it |
| hermes_cli/kanban_db.py | slice 3's structure, integration's change carried into it |
| hermes_cli/kanban_db_dispatch.py | slice 3's structure, integration's change carried into it |
| hermes_cli/kanban_owner_recovery.py | slice 3's structure, integration's change carried into it |
| hermes_cli/kanban_worker_client.py | slice 3's structure, integration's change carried into it |
| hermes_cli/main_web_build.py | slice 3's structure, integration's change carried into it |
| hermes_cli/models.py | slice 3's structure, integration's change carried into it |
| hermes_test_context.py | slice 3's structure, integration's change carried into it |
| run_agent.py | slice 3's structure, integration's change carried into it |
| scripts/ci/docs_drift_baseline.json | integration's, then regenerated |
| scripts/run_tests.sh | slice 3's structure, integration's change carried into it |
| tests/agent/test_turn_budget_durable_rows.py | slice 3's structure, integration's change carried into it |
| tests/e2e/core/cli_tmux/_classic.py | slice 3's structure, integration's change carried into it |
| tests/e2e/core/providers/_catalog_helpers.py | both hunks kept |
| tests/e2e/core/upgrade/handoff/_scenario.py | slice 3's structure, integration's change carried into it |
| tests/fixtures/prompt_surface/surfaces.json | slice 3's structure, integration's change carried into it |
| tests/fixtures/prompt_surface/tools/delegate_task.json | slice 3's structure, integration's change carried into it |
| tests/fixtures/prompt_surface/tools/terminal.json | slice 3's structure, integration's change carried into it |
| tests/gateway/test_api_canonical_projection.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_authority_unknown_resolution.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_boot_preload.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_child_notice_profile_admission.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_completion_missing_origin.py | both hunks kept |
| tests/gateway/test_completion_silence_hint.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_messaging_slash_command_fifo.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_restart_interrupt_notice.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_session_authority_cancel_settlement.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_session_config_loaders.py | slice 3's structure, integration's change carried into it |
| tests/gateway/test_slash_config_writes_routed_profile.py | slice 3's structure, integration's change carried into it |
| tests/hermes_cli/test_classic_cli_routing.py | slice 3's structure, integration's change carried into it |
| tests/hermes_cli/test_kanban_tick_hotpath.py | slice 3's structure, integration's change carried into it |
| tests/hermes_cli/test_left_core_camofox.py | slice 3's structure, integration's change carried into it |
| tests/providers/test_missing_credentials_hints.py | slice 3's structure, integration's change carried into it |
| tests/scripts/test_public_workflow_allowlist_lint.py | slice 3's structure, integration's change carried into it |
| tests/scripts/test_run_tests_shell.py | slice 3's structure, integration's change carried into it |
| tests/tools/test_browser_use_vault_transaction.py | slice 3's structure, integration's change carried into it |
| tests/tools/test_process_heartbeat.py | slice 3's structure, integration's change carried into it |
| tests/tools/test_tool_result_storage.py | slice 3's structure, integration's change carried into it |
| tools/async_delegation_store.py | slice 3's structure, integration's change carried into it |
| tools/terminal_hints.py | slice 3's structure, integration's change carried into it |
| tools/terminal_tool.py | slice 3's structure, integration's change carried into it |
| tools/terminal_tool_background.py | slice 3's structure, integration's change carried into it |
| tui_gateway/contracts/canonical.py | both hunks kept |
| tui_gateway/contracts/events.py | both hunks kept |
| tui_gateway/server.py | slice 3's structure, integration's change carried into it |
| ui-tui/src/__tests__/canonicalResumeDisplayProjection.test.ts | slice 3's structure, integration's change carried into it |
| ui-tui/src/app/slash/canonicalSessionCommands.ts | slice 3's structure, integration's change carried into it |
| acp_adapter/gateway_session_meta.py | slice 3; the integration change is there already or was carried to the new file |
| agent/subagents/child_run.py | slice 3; the integration change is there already or was carried to the new file |
| agent/turn_preflight.py | slice 3; the integration change is there already or was carried to the new file |
| gateway/run_turn_runner.py | slice 3; the integration change is there already or was carried to the new file |
| hermes_cli/process_bootstrap.py | slice 3; the integration change is there already or was carried to the new file |
| hermes_state.py | slice 3; the integration change is there already or was carried to the new file |
| model_tools.py | slice 3; the integration change is there already or was carried to the new file |
| persistence/sqlite/workers/_lifecycle.py | slice 3; the integration change is there already or was carried to the new file |
| scripts/check_detached_spawns.py | slice 3; the integration change is there already or was carried to the new file |
| scripts/ci/setup_toolchain.py | slice 3; the integration change is there already or was carried to the new file |
| scripts/run_tests_launch.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_credential_pool_adopt_rotated_entry.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_credential_pool_singleton_freshness.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_iron_proxy.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_prepared_compaction.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_refusal_breaker.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_safe_worker_policy.py | slice 3; the integration change is there already or was carried to the new file |
| tests/agent/test_vault_backends.py | slice 3; the integration change is there already or was carried to the new file |
| tests/approval/test_approval_config_readonly.py | slice 3; the integration change is there already or was carried to the new file |
| tests/browser/test_browser_headed_mode.py | slice 3; the integration change is there already or was carried to the new file |
| tests/e2e/core/cli_tmux/test_classic_cli_live_session.py | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/env_write_allowlist.txt | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/test_gateway_platform_event_hook.py | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/test_local_automation.py | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/test_queued_native_image_session_key.py | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/test_session_mutation_compress_managed.py | slice 3; the integration change is there already or was carried to the new file |
| tests/gateway/test_shutdown_runtime_ownership.py | slice 3; the integration change is there already or was carried to the new file |
| tests/hermes_cli/test_cli_retired_model_rewrite.py | slice 3; the integration change is there already or was carried to the new file |
| tests/hermes_cli/test_config_retired_key_migrations.py | slice 3; the integration change is there already or was carried to the new file |
| tests/hermes_cli/test_gateway_session_store.py | slice 3; the integration change is there already or was carried to the new file |
| tests/hermes_cli/test_left_core_provider_rows.py | slice 3; the integration change is there already or was carried to the new file |
| tests/hermes_cli/test_web_server_session_search.py | slice 3; the integration change is there already or was carried to the new file |
| tests/persistence_sqlite/core/test_archive_compact_lock_scope.py | slice 3; the integration change is there already or was carried to the new file |
| tests/persistence_sqlite/core/test_session_list_denorm_acceptance.py | slice 3; the integration change is there already or was carried to the new file |
| tests/persistence_sqlite/core/test_session_list_denorm_reland.py | slice 3; the integration change is there already or was carried to the new file |
| tests/persistence_sqlite/core/test_token_guard_noop_skip.py | slice 3; the integration change is there already or was carried to the new file |
| tests/plugins/video_gen/test_fal_param_coercion.py | slice 3; the integration change is there already or was carried to the new file |
| tests/terminal_backends/test_base_environment.py | slice 3; the integration change is there already or was carried to the new file |
| tests/tools/test_browser_harness_default_socket.py | slice 3; the integration change is there already or was carried to the new file |
| tests/tools/test_browser_use_cli.py | slice 3; the integration change is there already or was carried to the new file |
| tests/tools/test_browser_vault.py | slice 3; the integration change is there already or was carried to the new file |
| tests/tools/test_safe_worker_tools.py | slice 3; the integration change is there already or was carried to the new file |
| tools/bot_desktop/runtime.py | slice 3; the integration change is there already or was carried to the new file |
| tools/process_registry.py | slice 3; the integration change is there already or was carried to the new file |
| tools/tool_result_storage.py | slice 3; the integration change is there already or was carried to the new file |
| tools/tool_search.py | slice 3; the integration change is there already or was carried to the new file |
| toolsets.py | slice 3; the integration change is there already or was carried to the new file |
| agent/credential_pool.py | stays deleted; the integration change was carried to the file that holds the code now |
| agent/gemini_long_decode.py | stays deleted; the integration change was carried to the file that holds the code now |
| hermes_cli/left_core_migration.py | stays deleted; the integration change was carried to the file that holds the code now |
| hermes_state_messages.py | stays deleted; the integration change was carried to the file that holds the code now |
| hermes_state_mutation_retirement.py | stays deleted; the integration change was carried to the file that holds the code now |
| hermes_state_mutations.py | stays deleted; the integration change was carried to the file that holds the code now |
| hermes_state_prune_rewrite.py | stays deleted; the integration change was carried to the file that holds the code now |
| plugins/platforms/yuanbao/adapter.py | stays deleted; the integration change was carried to the file that holds the code now |
| tests/gateway/platforms/test_yuanbao_recall_db_only.py | stays deleted; the integration change was carried to the file that holds the code now |
| tests/tools/test_mcp_trust_gating.py | stays deleted; the integration change was carried to the file that holds the code now |
| tests/tools/test_search_error_guard.py | stays deleted; the integration change was carried to the file that holds the code now |
| tools/mcp_tool_handlers.py | stays deleted; the integration change was carried to the file that holds the code now |

## Cross-lane follow-ups (446)

"checked by name" means the named function, import or value is in the file; the behaviour was not tested here.

| id | status | line |
|---|---|---|
| 01:1 | in the tree (checked by name) | file=tools/toolsets.py :: where=_HERMES_CORE_TOOLS and the browser toolset :: change=lane 45, REQUIRED: replac |
| 01:2 | in the tree (checked by name) | file=tools/schemas.py :: where=_rewrite_input_tool_for_vault, _rewrite_browser_vault, _DYNAMIC_SCHEMA_REWRITER |
| 01:3 | applied (32 pass) | file=tests/tools/test_browser_vault_cards.py :: where=whole file :: change=lane 13 lists this file: apply lane |
| 01:4 | fork pin kept, uv.lock agrees (operator decision, lane 02/17) | file=pyproject.toml :: where=browser-harness pin (and uv.lock) :: change=lane 02: same item as lane 17's OPERA |
| 01:5 | no change needed (lane says so) | file=hermes_cli/config_defaults.py :: where=tools.tool_search.defer :: change=lane 03: no change needed. "brow |
| 01:6 | refused: optional, unreachable code | file=agent/inline_tool_executors.py :: where="browser_vault" entry, _browser_vault, _preview_is_default_vault_ |
| 02:1 | applied | file=tools/terminal_tool.py :: where=line 146, the import inside the wait-limit helper :: change=lane 37: impo |
| 02:2 | in the tree, gateway constructs | file=gateway/session_persistence.py :: where=_settle_loaded_routes, line 760 :: change=lane 34 (seen in its wi |
| 02:3 | APPLIED LATE: uv.lock still had browser-harness 0.1.16; regenerated with uv 0.13.5, --check passes | file=uv.lock :: where=whole file :: change=assembler: regenerate with `uv lock` (uv 0.13.5) after pyproject.to |
| 02:4 | done: see two-lane list | file=tests/_fixtures/provider_registry_isolation.py :: where=whole file :: change=assembler: take lane 20's ve |
| 02:5 | in the tree | file=hermes_cli/config.py :: where=line 3076 in lane 03's branch, the in-place scalar edit :: change=lane 03:  |
| 03:1 | in the tree (checked by name) | providers/__init__.py (lane 20): _REGISTRY and _ALIASES must be provider_seam.GuardedDict AND upstream's _user |
| 03:2 | in the tree (checked by name) | hermes_cli/fallback_config.py (lane 20): keep the fork's is_auto_chain; hermes_cli/config.py _validate_delegat |
| 03:3 | in the tree (checked by name) | hermes_cli/runtime_provider.py (lane 20): keep the fork's _getenv (dotenv revocation; test_dotenv_key_revocati |
| 03:4 | in the tree (default False) | agent/agent_init.py (lane 33): the fallback for compression.prepare_ahead must be False, not True (R6). tests/ |
| 03:5 | in the tree (default False) | agent/native_compaction.py (lane 33): the fallback for compression.codex_responses_native must be False, not " |
| 03:6 | refused: only matters for a caller that passes a config without the defaults; none found | agent/lsp/manager.py, create_from_config (lane 16): the fallback for lsp.install_strategy is "manual" and lsp. |
| 03:7 | in the tree | cli-config.yaml.example (lane 25): runtime.malloc_arena_max must be 0, terminal.process_wait_auto_notify false |
| 03:8 | in the tree (checked by name) | session_rules/automation.py (lane 39): DEFAULT_MAX_TURNS must be 20 (upstream 250). Not edited here because la |
| 03:9 | in the tree (checked by name) | utils/files.py (lane 15): keep the fork's roundtrip_yaml_render; hermes_cli/config.py _render_config_set impor |
| 03:10 | applied | providers/plugin_reload.py:291 (no owner, not edited): iterate list(sys.modules) instead of sys.modules; test_ |
| 04:1 | in the tree (checked by name) | gateway/slash_commands.py (lane 05), _handle_stop_command: do not take upstream's process sweep (R3-5): no cha |
| 04:2 | in the tree (checked by name) | gateway/run_agent_cache.py (lane 32), _interrupt_and_clear_session: must keep the fork's keyword arguments rel |
| 04:3 | in the tree (checked by name) | gateway/run_agent_cache.py (lane 32), _release_running_agent_state: release through mark_release_queued + self |
| 04:4 | in the tree (checked by name) | gateway/run.py (lane 32), _BusySteerOutcome: field demoted_for_startup_resume: bool = False. Already on parity |
| 04:5 | in the tree (checked by name) | gateway/run.py (lane 32): drop the import of legacy_lease_token_property and the line _turn_lease_tokens = leg |
| 04:6 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_turn_lease.py (no lane): it uses the dropped _turn_lease_tokens view; read runner._session_ |
| 04:7 | in the tree (checked by name) | gateway/run_goals.py (lane 39), _post_turn_hooks_after_delivery: accept stop_epoch and pass it to _run_post_tu |
| 04:8 | in the tree (checked by name) | hermes_cli/goals/__init__.py (lane 39): is_goal_synthetic_text must be exported; run_busy imports it. Already  |
| 04:9 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_stop_durable_recovery.py (no lane), cases 4 and 5: they assert upstream's process sweep on  |
| 04:10 | applied | gateway/stop_processes.py (no lane): dead once lanes 05 and 32 hold no import of it; delete it together with i |
| 04:11 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_voice_stt_transient_retry.py (no lane): tools.transcription_tools -> speech.transcription.t |
| 04:12 | applied | tests/gateway/{test_inbound_record,test_steer_inbound_record,test_voice_inbound_accounting,test_voice_restart_ |
| 04:13 | applied | tests/gateway/test_stop_clears_pending_clarify.py (no lane): tools.clarify_gateway -> approval.clarify_gateway |
| 04:14 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_stop_turn_lease_leak.py (no lane): its _FakeAdapter needs _discard_text_debounce and _event |
| 05:1 | in the tree (no import in the tree dangles) | gateway/session.py mark_user_stopped (lane 34): BLOCKER in its wip. It calls `_save_entry(..., lock_held=True) |
| 05:2 | in the tree | gateway/session.py and gateway/session_persistence.py (lane 34): define `_seed_chat_model_pins(entries)`, `_re |
| 05:3 | test edit, not checked one by one: wave card 4-6 | gateway/session.py rewind_session (lane 34): calls `self._db_for_session_id`, which is gone, so /undo and /red |
| 05:4 | applied: hermes_undo reads through the stand-in; see tests | hermes_undo.py (in no lane): still built on SessionDB; `_undo_tail_suffix` in gateway/slash_commands.py import |
| 05:5 | APPLIED LATE: the read raised and was swallowed; now store.fork (5e0e78eeaa4) | persistence usage store (lane 44): /usage reads the last-turn card through `store.aio.usage.get_last_turn_usag |
| 05:6 | in the tree, both entries | persistence/sqlite/_backend.py: lanes 06 and 08 both edit it. Keep "delegation_mirror" in the attribute list ( |
| 05:7 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_stop_durable_recovery.py, the 3 cases of test_wedged_marker_writer_unblocks_stop_and_finali |
| 05:8 | applied: gateway/stop_processes.py deleted | gateway/run_agent_cache.py `_schedule_chat_process_stop` and gateway/stop_processes.py: no caller in lane 05 ( |
| 05:9 | done: contracts, verdicts and parity page regenerated | Regenerate after assembly: the desktop slash registry, the slash exec verdicts and the gateway command parity  |
| 06:1 | applied | lane=44 :: file=persistence/authority/coordination.py :: function=DELEGATION_MAX_DELIVERY_ATTEMPTS, class Deli |
| 06:2 | applied | lane=44 :: file=persistence/sqlite/authority/coordination.py :: function=recover_abandoned_delegations :: chan |
| 06:3 | applied | lane=none :: file=tests/contracts/_reference/authority/coordination_delegations.py :: function=DelegationLedge |
| 06:4 | applied | lane=34 :: file=gateway/session_persistence.py :: function=_save_entry :: change=DEADLOCK on /stop: with lock_ |
| 06:5 | in the tree | lane=34 :: file=gateway/session_persistence.py :: function=_settle_loaded_routes :: change=_seed_chat_model_pi |
| 06:6 | applied | lane=49 :: file=tests/test_one_bound_per_limit.py :: function=test_cron_cap_lookup_failure_runs_the_claimed_jo |
| 06:7 | applied | lane=27 :: file=tests/tools/test_async_delegation_ack_no_boot_replay.py :: function=the three subprocess strin |
| 06:8 | test edit, not checked one by one: wave card 10 | lane=none :: file=tests/tui_gateway/test_restored_delegation_transport.py :: function=imports :: change=the in |
| 07:1 | in the tree (checked by name) | persistence/sqlite/_state/lockowners.py (lane 50) line 234 needs `from hermes_state_holders import describe_ho |
| 07:2 | in the tree (checked by name) | agent/turn_explainers.py (lane 38) line 274 needs `from hermes_state_lockowners import last_timeout_holder` -> |
| 07:3 | in the tree (checked by name) | gateway/run.py line 2384 needs `hermes_state_lockowners.describe_write_lock_holders` repointed to persistence. |
| 07:4 | in the tree (checked by name) | gateway/kanban_watchers.py (lane 12) line 267 imports stat_db_file_identity from hermes_state_common, which no |
| 07:5 | in the tree (checked by name) | hermes_cli/goals/manager.py (lane 39) line 1083 imports _sql_session_last_active from hermes_state_common. New |
| 07:6 | in the tree (checked by name) | hermes_state.py (lane 08) must keep `end_orphaned_cron_sessions` on the stand-in, delegating to store.maintena |
| 07:7 | in the tree (no import in the tree dangles) | persistence/sqlite/_schema.py (lane 08) must land with this lane: persistence/sqlite/admin/_maintenance.py imp |
| 07:8 | test edit, not checked one by one: wave card 11 | tests/contracts/_reference/conversation/sessions_titles_config.py (lane 44) must land with this lane: the refe |
| 07:9 | in the tree (no import in the tree dangles) | persistence/sqlite/_last_active.py (lane 08) must land with this lane: persistence/sqlite/housekeeping/mainten |
| 07:10 | applied | tests/conftest.py (lane 02) fixture _holder_scan_ignores_unrelated_host_processes looks up sys.modules['hermes |
| 07:11 | in the tree (capture_definitions; the lint passes) | hermes_cli/profile_distribution.py (lane 11) line 657 (lane 11's WIP) copies cron/jobs.json with shutil.copyfi |
| 07:12 | in the tree (checked by name) | persistence/sqlite/_backend.py needs the capability attribute 'delegation_mirror' that persistence/sqlite/auth |
| 07:13 | test edit, not checked one by one: wave card 10 | cron/jobs.py (lane 19): tests/cron/test_runtime_state_split.py::test_700_job_store_heartbeats_and_marks_leave_ |
| 07:14 | applied | Clean-merged fork tests import names hermes_state_common.py no longer has: tests/agent/test_usage_unknown_pers |
| 07:15 | applied | docs/sync/fork-features.json row 55 names hermes_state*.py and tests/hermes_state/test_wal_checkpoint_strategy |
| 08:1 | in the tree (no import in the tree dangles) | persistence/sqlite/_state/lockowners.py needs, in `_write_record` (line 234), `from persistence.sqlite._state. |
| 08:2 | in the tree (checked by name) | gateway/session_persistence.py line 760 (lane 34's branch at the time) calls `self._seed_chat_model_pins(entri |
| 08:3 | in the tree | agent/session_persistence.py (lane 33) needs the fork's `write_user_row_content` (agent/turn_context.py and ag |
| 08:4 | test edit, not checked one by one: wave card 7-8 | tests/agent/test_redact_served_replies_logs.py line 295 and tests/discord/test_restart_backfill_steered_messag |
| 08:5 | wave card 12: run the allowlist script it names | scripts/ci/state_db_access_allowlist.tsv needs the fork files that open or query a state.db themselves (about  |
| 09:1 | in the tree (checked by name) | agent/agent_init.py (lane 33): keep the module constant _SERVICE_TIER_OVERRIDE_KEYS = ("service_tier", "speed" |
| 09:2 | in the tree (checked by name) | gateway/run_turn_prepare.py (lane 41): _resolve_session_agent_runtime must store the notice with set_pending_f |
| 09:3 | in the tree (checked by name) | gateway/turn_context.py and gateway/run_turn.py (lane 41): take upstream's bind_status_adapter with _status_ad |
| 09:4 | in the tree (checked by name) | gateway/response_filters.py (lane 41): keep is_internal_silence_response, strip_internal_silence_marker_lines, |
| 09:5 | in the tree (checked by name) | agent/subagents/progress.py (lane 49): keep renders_failure_notice; gateway/run_turn_progress.py imports it fr |
| 09:6 | in the tree (checked by name) | gateway/kanban_watchers.py (lane 12): keep _needs_input_channels; gateway/run_turn_runner.py::_bg_review_chat_ |
| 09:7 | in the tree (checked by name) | gateway/platforms/base.py (lane 42): keep mark_commentary_send; the interim callback in gateway/run_turn_runne |
| 09:8 | in the tree (checked by name) | hermes_constants.py (no lane owns it): the staged merge must still define the fork's reasoning_label; gateway/ |
| 10:1 | test edit, not checked one by one: wave card 1-3 | lane=08 :: file=tests/hermes_cli/test_cli_hint.py :: function=test_the_live_checkout_block_message_names_a_clo |
| 10:2 | in the tree (checked by name) | lane=none :: file=hermes_cli/setup_quick.py :: function=line 290 :: change=`from toolsets import resolve_tools |
| 10:3 | in the tree (checked by name) | lane=none :: file=agent/fork_ext/tool_gate.py :: function=line 102 :: change=`from toolsets import TOOLSETS` - |
| 10:4 | applied | lane=09 :: file=gateway/run_turn_runner.py :: function=_LEDGER_PASSTHROUGH_KEYS :: change=add "served_model" a |
| 10:5 | in the tree (checked by name) | lane=03 :: file=hermes_cli/config_defaults.py :: function=DEFAULT_CONFIG :: change=no edit; must keep browser. |
| 10:6 | test edit, not checked one by one: wave card 1-3 | lane=none :: file=tests/hermes_cli/test_kanban_worker_chat_identity.py :: function=_fake_cli and test_dispatch |
| 10:7 | test edit, not checked one by one: wave card 1-3 | lane=none :: file=tests/hermes_cli/test_classic_cli_routing.py, test_argparse_flag_propagation.py, test_gatewa |
| 11:1 | in the tree (no import in the tree dangles) | persistence/sqlite/conversation/sessions.py is changed by lane 44 too (static_prefix_len on update_system_prom |
| 11:2 | in the tree (checked by name) | gateway/run_config_loaders.py (lane 32) must keep the fork's provider_routing_agent_kwargs: gateway/kanban_boo |
| 11:3 | in the tree (checked by name) | tui_gateway/server.py (lane 43) must keep enable_checkout_admission: hermes_cli/web_server_app.py imports it i |
| 11:4 | in the tree (checked by name) | hermes_state_ext.py (no lane, fork only) must stay with _session_title_search_like, _session_title_search_plat |
| 11:5 | in the tree (checked by name) | hermes_cli/web_server_files.py (no lane, merges clean) must keep the fork's _managed_broken_entry; gateway/con |
| 12:1 | applied | gateway/run_bootstrap.py (lane 32), _start_gateway_start_control_socket._cancel_update_pause_handler._cancel:  |
| 12:2 | in the tree (make_pool has a default) | gateway/run.py (lane 32), GatewayRunner._get_or_create_pool: take upstream's one-argument form (self, attr), o |
| 12:3 | in the tree (checked by name) | gateway/run_goals.py (lane 39), _loop_tick_event: the _synthetic_prompt_event(...) call needs a wake_kind from |
| 12:4 | in the tree (checked by name) | gateway/run_plugin_injection.py (lane 32), the MessageEvent(...) built for a plugin injection needs a wake_kin |
| 12:5 | in the tree (checked by name) | gateway/fork_ext/restart_followups.py (lane 04), event_fields: keep lane 04's edit (skip init=False fields out |
| 12:6 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_kanban_dispatcher_live_caps.py (no owner), test_the_gateway_loop_applies_a_cap_edit_and_sta |
| 12:7 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_kanban_auto_decompose_secret_scope.py (no owner), test_auto_decompose_board_pin_stays_insid |
| 12:8 | no change needed | docs/sync/fork-features.json (verification lane): no path of the rows in this lane changed. Rows 3, 5, 17 to 2 |
| 13:1 | in the tree | agent/home_deletion_guard.py line 801: the import of `strip_inert_heredoc_bodies` must come from approval.dete |
| 13:2 | in the tree | cron/lifecycle_guard.py (lane 19) must keep `_mask_python_data_strings` and `_writes_then_runs`; approval/dete |
| 13:3 | wave card 9: 2 cases of test_approval_detection_backtracking.py are red (a harmless 32-deep substitution asks) | cron/lifecycle_guard.py `contains_gateway_lifecycle_command` (lane 19) returns True for a harmless substitutio |
| 13:4 | in the tree | plugins/memory/mem0/__init__.py line 38: `from tools.daemon_pool import DaemonThreadPoolExecutor` becomes `fro |
| 13:5 | in the tree | tools/file_operations_lint_shell.py line 19: `from tools.file_operations_common import LintResult` becomes `fr |
| 13:6 | applied | fork-only tests that no lane owns still do `from tools import process_registry`; the module is now terminal_ba |
| 14:1 | in the tree (checked by name) | file=agent/fallback_wiring.py :: where=restore_allowed :: change=lane 33 carries it (same edit in its WIP 3da3 |
| 14:2 | in the tree (checked by name) | file=agent/turn_recovery.py :: where=the notice call that uses _fallback_reason_text (base line 1349) :: chang |
| 14:3 | test edit, not checked one by one: wave card 7-8 | file=tests/agent/test_error_classifier.py :: where=endpoint_not_found label test (base lines 946 to 954) :: ch |
| 14:4 | applied | file=docs/sync/fork-features.json :: where=rows 32, 34 (0-based, as in the lane table) :: change=lane 50: row  |
| 15:1 | in the tree (checked by name) | file=tools/file_operations_lint_shell.py :: lane=50 :: change=line 19: replace `from tools.file_operations_com |
| 15:2 | in the tree (checked by name) | file=agent/subagents/background.py :: lane=06 :: change=keep cross_process_active_count(). tools/builtin/files |
| 16:1 | in the tree (checked by name) | file=hermes_cli/config_defaults.py :: where=DEFAULT_CONFIG["lsp"] :: change=lane 03: keep the fork key max_ser |
| 16:2 | in the tree (checked by name) | file=providers/base.py :: where=ProviderProfile :: change=lane 20: keep the fork field native_images_over_aux_ |
| 16:3 | in the tree (checked by name) | file=gateway/run_inbound_transcription.py :: where=_STT_RETRY_DELAYS_S, _STT_CLIPS and the retry loop; gateway |
| 16:4 | in the tree (checked by name) | file=gateway/platforms/base.py :: where=the auto-TTS reply path (`tts_reply_<hex>`, upstream line 217, fork li |
| 16:5 | test edit, not checked one by one: wave card 9 | file=tests/tools/test_rail_preflight.py :: where=backend_for_call stub in _computer_use :: change=assembler: l |
| 17:1 | fork pin kept | file=pyproject.toml :: where=dependency browser-harness (and uv.lock) :: change=lane 02: see OPERATOR-DECISION |
| 17:2 | in the tree (checked by name) | file=agent/delegation_context.py :: where=spare_dispatched_workers, _live_dispatched_worker_roots :: change=la |
| 17:3 | in the tree (no import in the tree dangles) | file=tools/browser_vault_tool.py :: where=evaluate/focus calls :: change=lane 01: supervisor contract is evalu |
| 17:4 | in the tree (checked by name) | file=cli.py :: where=startup notices :: change=lane 10: keep the call of tools.browser_use_cli.default_downgra |
| 17:5 | in the tree (checked by name) | file=hermes_cli/cli_commands_mixin.py :: where=/browser use [off] and the browser status line :: change=lane 1 |
| 17:6 | in the tree (browser_manage tests pass) | file=tui_gateway/methods_tools.py :: where=browser.manage :: change=lane 43: keep action "use" (set_browser_us |
| 17:7 | in the tree (checked by name) | file=tools/registry.py :: where=_TOOL_MODULES :: change=lane 45, REQUIRED (R1, R3-7): add "tools.browser_tool" |
| 17:8 | in the tree (checked by name) | file=tools/toolsets.py :: where=browser toolset and _HERMES_CORE_TOOLS :: change=lane 45: list the fork browse |
| 17:9 | in the tree (checked by name) | file=hermes_cli/config_defaults.py :: where=DEFAULT_CONFIG["browser"] :: change=lane 03: keep snapshot_thresho |
| 17:10 | test edit, not checked one by one: wave card 9 | file=tests/tools/test_browser_lease.py :: where=imports :: change=lane 37 (same for test_browser_lease_screenl |
| 17:11 | applied | file=docs/sync/fork-features.json :: where=row 80 paths :: change=lane 50: tools/bot_mode_dm.py -> bots/dm_del |
| 18:1 | in the tree (checked by name) | file=agent/agent_init.py :: function=_resolve_per_model_threshold and the other callers of _compression_thresh |
| 18:2 | in the tree (checked by name) | file=agent/replay_cleanup.py :: function=module imports :: change=add `import re` after the module docstring i |
| 18:3 | in the tree (checked by name) | file=hermes_cli/kanban_headroom.py :: function=lines 1005 and 1062 :: change=import run_control_scope, control |
| 18:4 | in the tree (checked by name) | file=hermes_cli/kanban_worker_hosts.py :: function=line 63 :: change=import run_control_scope from terminal_ba |
| 18:5 | in the tree (checked by name) | file=hermes_cli/kanban_worker_ident_probe.py :: function=lines 69 and 70 :: change=import ssh and remote_commo |
| 18:6 | in the tree (checked by name) | file=tests/agent/test_primary_runtime_restore.py :: function=lines 600 and 623 :: change=`agent._swap_credenti |
| 19:1 | applied | lane=13 :: file=tests/cron/test_lifecycle_guard_heredoc_data.py :: function=test_mutation_without_masking_the_ |
| 19:2 | in the tree, both entries | lane=06, 08 :: file=persistence/sqlite/_backend.py :: function=(whole file) :: change=both lanes edit it: appl |
| 19:3 | in the tree | lane=30 :: file=cron/scheduler.py :: function=_summarize_cron_failure_for_delivery :: change=cron/scheduler.py |
| 19:4 | NOT at assembly: needs the hermes-home PR first | lane=operator :: file=cron/runtime_state.py :: function=RUNTIME_FIELDS :: change=NOT at assembly: first a herm |
| 19:5 | operator: pin the test to json mode, scrub the store once at rollout | lane=operator :: file=tests/cron/test_cron_jobs_error_redaction.py :: function=test_run_scrubs_preupgrade_stam |
| 20:1 | in the tree (checked by name) | file=tests/providers/test_registry_home_scope.py :: where=the registry reset :: change=lane 02: drop `_PROVIDE |
| 20:2 | test edit, not checked one by one: wave card 11 | file=tests/_fixtures/provider_registry_isolation.py :: where=whole file :: change=lane 02 (branch parity/s3/la |
| 20:3 | in the tree (checked by name) | file=tests/conftest.py :: where=_pin_codex_context_policy_advertised :: change=lane 02: keep this fork autouse |
| 20:4 | in the tree (checked by name) | file=agent/models_dev.py :: where=the models-dev-refresh thread start :: change=lane 36: keep the fork's `targ |
| 20:5 | in the tree (checked by name) | file=agent/reasoning_effort.py :: where=ASTRA_BASE_IDS :: change=lane 36: keep the fork's name (it is in parit |
| 20:6 | in the tree (500,000) | file=agent/model_metadata.py :: where=_CODEX_OAUTH_CONTEXT_FALLBACK :: change=lane 36: gpt-6.1-sol must be 500 |
| 20:7 | applied | file=acp_adapter/gateway_session_meta.py :: where=line 107, the speed picker :: change=lane 43 or 50 (no lane  |
| 20:8 | done: build_model_catalog.py run | file=website or apps/docs static model catalog JSON :: where=generated manifest :: change=assembler: rebuild i |
| 21:1 | in the tree (checked by name) | hermes_cli/kanban_db_dispatch.py (lane 26, dispatch tick) must keep `result.woken_scheduled = _kb.wake_due_sch |
| 21:2 | in the tree | tools/kanban_tools.py (lane 26) calls `schedule_task(..., wake_at=<epoch>)` or `until=<ISO8601>`; there is no  |
| 21:3 | in the tree (no import in the tree dangles) | hermes_cli/kanban_parser.py (lane 26): `schedule` needs `--until` beside `--at` and `--now`. lane-26-wip makes |
| 21:4 | in the tree (checked by name) | hermes_cli/kanban_db_workspace.py (lane 26) must keep `_retention_defers`, `_workspace_reader_of`, `canon`, `r |
| 21:5 | in the tree (checked by name) | hermes_state.py (lane 08) must keep `_production_state_roots` and `SessionDB`; persistence/sqlite/_state/guard |
| 21:6 | in the tree (checked by name) | persistence/sqlite/_state/dbfile.py (lane 07) must define `register_live_writer` and `unregister_live_writer`, |
| 21:7 | in the tree (checked by name) | hermes_cli/model_switch.py (lane 36) `resolve_model_pair_for_storage`, gateway/session_context.py (lane 34) `r |
| 21:8 | in the tree (checked by name) | agent/redact.py (lane 13) must keep the fork's `redact_sensitive_json`; kanban_db.py imports it. Not checked o |
| 21:9 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_kanban_auto_decompose_secret_scope.py line 64 (upstream's numbering): delete `kb.set_curren |
| 21:10 | test edit, not checked one by one: wave card 1-3 | hermes_cli/kanban_boards.py, tests/hermes_cli/test_kanban_watch_banner.py, tests/plugins/test_kanban_board_lif |
| 21:11 | wave card 12 (docs text) | apps/docs/content/en/user-guide/features/kanban.md (lane 25), near line 1075: say that `schedule` needs a wake |
| 22:1 | in the tree (checked by name) | file=session_rules/turns.py :: lane=33 :: function=_INTERNAL_NOTE_RE :: status=OPEN :: change=replace `authori |
| 22:2 | in the tree (checked by name) | file=plugins/memory/mem0/__init__.py :: lane=50 :: function=import of DaemonThreadPoolExecutor :: status=OPEN  |
| 22:3 | in the tree | file=agent/redact.py :: lane=13 :: function=redact_for_egress, register_credential_redaction_value :: status=K |
| 22:4 | in the tree (no import in the tree dangles) | file=gateway/session_context.py :: lane=34 :: function=resolve_current_session_id :: status=KEEP :: change=kee |
| 22:5 | in the tree (checked by name) | file=hermes_cli/_subprocess_compat.py :: lane=11 :: function=bounded_git_probe :: status=KEEP :: change=keep G |
| 22:6 | in the tree (checked by name) | file=hermes_cli/profiles.py :: lane=11 :: function=profile export ignore filter :: status=KEEP :: change=still |
| 22:7 | in the tree (checked by name) | file=tools/context.py :: lane=45 :: function=propagate_context_to_thread :: status=KEEP :: change=carry the th |
| 22:8 | in the tree (checked by name) | file=tools/toolsets.py :: lane=45 :: function=_HERMES_CORE_TOOLS :: status=KEEP :: change=mem0_remember stays  |
| 22:9 | in the tree (checked by name) | file=hermes_cli/config_defaults.py :: lane=03 :: function=curator defaults :: status=KEEP :: change=stale_afte |
| 22:10 | in the tree (checked by name) | file=approval/write_approval.py :: lane=13 :: function=_create_preview, skill_pending_diff :: status=KEEP :: c |
| 23:1 | in the tree | persistence/sqlite/workers/_compression.py (lane 44): `payload.get('include_timestamp', False)` becomes `paylo |
| 23:2 | in the tree (8 pass) | persistence/sqlite/_last_active.py (lane 08) `_resolve_effective_last_active_root`: write the two joins as `CR |
| 23:3 | in the tree (checked by name) | agent/message_metadata.py (lane 31): re-export `OVERSIZED_USER_PROMPT` and `UNANSWERED_VOICE_NOTE_KEY` from `s |
| 23:4 | test edit, not checked one by one: wave card 11 | tests/persistence_sqlite/core/test_runtime_restore_mutation.py (lane 44): imports the deleted `hermes_state_ru |
| 23:5 | test edit, not checked one by one: wave card 11 | tests/test_undo_redo_stack.py (no lane): calls `db.replace_messages` and reads `get_session()['redo_count']`;  |
| 24:1 | applied (check-windows-footguns --all is clean) | file=.github/workflows/tests.yml :: where=step 'Upload local matrix for placement', path list :: change=lane 4 |
| 24:2 | applied (check-windows-footguns --all is clean) | file=.github/workflows/windows-venv-e2e.yml :: where=the run_tests.sh line naming tests/tools/test_process_reg |
| 24:3 | applied (check-windows-footguns --all is clean) | file=tests/ci/test_update_ci_routing.py :: where=test_pr_deflake_requires_a_known_file_list :: change=lane 46: |
| 24:4 | applied (check-windows-footguns --all is clean) | file=.github/workflows/ci.yaml :: where=job e2e-desktop-core :: change=lane 47: gate it on desktop_core_deflak |
| 24:5 | applied (check-windows-footguns --all is clean) | file=tests/ci/test_trusted_gate_ref.py :: where=_world, the seed copies :: change=after the existing copies ad |
| 24:6 | applied (check-windows-footguns --all is clean) | file=tests/scripts/test_release_canary_git.py :: where=test_oversized_canary_changelog_publishes_the_frame_ins |
| 24:7 | applied (check-windows-footguns --all is clean) | file=bots/desktop/sandbox_host.py :: where=capture_output=True, text=True, timeout=15, check=False, stdin=subp |
| 24:8 | applied (check-windows-footguns --all is clean) | file=agent/command_token_source.py :: where=command, stdin=subprocess.DEVNULL, shell=True, capture_output=True |
| 24:9 | applied (check-windows-footguns --all is clean) | file=agent/verify/runner.py :: where=cwd=root, capture_output=True, text=True, timeout=15, stdin=subprocess.DE |
| 24:10 | applied (check-windows-footguns --all is clean) | file=plugins/platforms/photon/adapter.py :: where=[binary, "--version"], stdin=subprocess.DEVNULL, capture_out |
| 24:11 | applied (check-windows-footguns --all is clean) | file=plugins/platforms/discord/adapter.py :: where=text=True, :: change=lane 40: after text=True insert encodi |
| 24:12 | applied (check-windows-footguns --all is clean) | file=scripts/pre_push.py :: where=git_args, cwd=repo, env=snap_env, capture_output=True, text=True, :: change= |
| 24:13 | applied (check-windows-footguns --all is clean) | file=scripts/check_packaged_imports.py :: where=cwd=root, capture_output=True, text=True, check=True, timeout= |
| 24:14 | applied (check-windows-footguns --all is clean) | file=scripts/check_tool_discovery.py :: where=cwd=tools_dir, capture_output=True, text=True, check=True, timeo |
| 24:15 | applied (check-windows-footguns --all is clean) | file=scripts/gen_serve_handler_ledger.py :: where=env=env, stdin=subprocess.DEVNULL, capture_output=True, text |
| 24:16 | applied (check-windows-footguns --all is clean) | file=scripts/check_detached_spawns.py :: where=capture_output=True, text=True, check=True, stdin=subprocess.DE |
| 24:17 | applied (check-windows-footguns --all is clean) | file=scripts/run_tests_launch.py :: where=cwd=repo_root, capture_output=True, text=True, check=True, timeout=6 |
| 24:18 | applied (check-windows-footguns --all is clean) | file=scripts/bundles/hpkg_packages.py :: where=capture_output=True, text=True, check=False, timeout=180, :: ch |
| 24:19 | applied (check-windows-footguns --all is clean) | file=scripts/ci/setup_toolchain.py :: where=text=True, check=True, timeout=30).stdout.rstrip("\n") :: change=a |
| 24:20 | applied (check-windows-footguns --all is clean) | file=scripts/ci/skills_index_watchdog_issue.py :: where=check=False, stdin=subprocess.DEVNULL, stdout=subproce |
| 24:21 | applied (check-windows-footguns --all is clean) | file=scripts/ci/pr_diff_report.py :: where=stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL, :: cha |
| 24:22 | applied (check-windows-footguns --all is clean) | file=scripts/ci/lint_baseline.py :: where=text=True, :: change=after text=True insert encoding="utf-8" (and er |
| 24:23 | applied (check-windows-footguns --all is clean) | file=scripts/move/generate_shims.py :: where=capture_output=True, text=True, check=True, stdin=subprocess.DEVN |
| 24:24 | applied (check-windows-footguns --all is clean) | file=scripts/move/renames.py :: where=text=True, timeout=120).stdout :: change=after text=True insert encoding |
| 25:1 | in the tree (checked by name) | hermes_cli/config_schema.py (lane 03): FallbackSection must keep the fork defaults no_first_byte_budget_second |
| 25:2 | in the tree (no import in the tree dangles) | hermes_cli/config_defaults.py (lane 03): keep process_wait_auto_notify False, codex_responses_native False, pr |
| 25:3 | applied | apps/docs/content/en/user-guide/features/lsp.md and the zh-Hans page (no lane, merge clean): they say language |
| 25:4 | applied | apps/docs/content/en/user-guide/messaging/discord.md line 805, zh-Hans discord.md line 701, zh-Hans telegram.m |
| 25:5 | applied | apps/docs/content/zh-Hans/user-guide/features/goals.md lines 32-155 (no lane): the goal budget default is 20,  |
| 25:6 | applied | apps/docs/content/zh-Hans/user-guide/features/delegation.md line 337 (no lane): max_iterations default is 250; |
| 25:7 | applied | apps/docs/content/zh-Hans/reference/tools-reference.md line 95 (no lane): a kanban_schedule call with no wake  |
| 25:8 | applied | apps/docs/content/en/guides/delegation-patterns.md line 224 (no lane): a messaging `/stop` ends only the turn  |
| 25:9 | in the tree | apps/docs/content/en/user-guide/features/kanban.md (this lane): if lanes 21 or 26 change `until`, `--until` or |
| 25:10 | done: baseline updated | scripts/ci/docs_drift_baseline.json: after assembly run `python scripts/ci/check_docs_drift.py --update`, then |
| 26:1 | applied | hermes_cli/kanban_db.py (lane 21), `_cohort_death_ids`: change `hb = row["last_heartbeat_at"] if ...` to `hb = |
| 26:2 | applied | tests/hermes_cli/test_kanban_db_schedule.py (on lane 21's branch), `test_dispatcher_tick_wakes_due_park`: chan |
| 26:3 | applied | hermes_cli/kanban_db.py (lane 21), `normalize_reasoning_effort`: refuse `persistent`, if OPERATOR-DECISION 2 s |
| 27:1 | in the tree (checked by name) | lane 37, `terminal_backends/delegated_child_qos.py` must exist with `background_prefix()` (moved from `tools/e |
| 27:2 | in the tree (checked by name) | lane 37, `terminal_backends/local.py::_resolve_shell_init_files` needs `explicit_only: bool = False` back (ski |
| 27:3 | in the tree (checked by name) | lane 37, `tools/terminal_tool.py::terminal_tool` must accept `_completion_required` and pass `completion_requi |
| 27:4 | in the tree (checked by name) | lane 37, `tools/terminal_tool_guards.py::_blocked_json` needs the fork's `blocked_by` field back. |
| 27:5 | in the tree (checked by name) | lane 49, `tools/delegate_detached.py` lines 616 and 645: import `restart_safe_gateway_child_argv` from `gatewa |
| 27:6 | in the tree (checked by name) | lane 39, `GatewayRunner._load_background_agent_notify_mode` must exist and import `AGENT_NOTIFY_MODES` and `no |
| 27:7 | test edit, not checked one by one: wave card 4-6 | assembler, `tests/gateway/test_completion_silence_hint.py` is also in lane 39's wip branch. Take this lane's c |
| 27:8 | in the tree (checked by name) | lane 12, `gateway/run_shutdown.py` keeps `restart_durable_ids()` and `hand_off_to_next_boot()` at the final cl |
| 27:9 | in the tree (checked by name) | lane 17, `tools/browser_tool_lifecycle.py` line 312 and `tests/tools/test_builtin_browser_orphan_reaper.py`: ` |
| 27:10 | in the tree (checked by name) | lane 50, `gateway/admitted_completion_sweep.py` line 107: the same change. |
| 27:11 | applied | lane 24, `scripts/ci/classify_changes.py` line 423 names `tools/process_registry.py`; the code is now in `term |
| 27:12 | applied | lane 50, `docs/sync/fork-features.json` rows 2 and 80: the registry path is now `terminal_backends/process_reg |
| 28:1 | in the tree (checked by name) | FOLLOWUP: agent/turn_response_check.py (lane 38), check_api_response: pass turn_calls, call_route, call_compos |
| 28:2 | in the tree (checked by name) | FOLLOWUP: agent/turn_api_call.py (lane 35): pass turn_calls and turn_id to record_response_usage on the redire |
| 28:3 | in the tree (checked by name) | FOLLOWUP: agent/codex_runtime.py (lane 18): the fork's `from agent.turn_usage import _agent_session_source` an |
| 28:4 | in the tree (checked by name) | FOLLOWUP: agent/context_compressor.py (lane 31), line 66: delete `from agent.turn_context import drop_stale_ap |
| 28:5 | in the tree (checked by name) | FOLLOWUP: agent/compression_facade.py (lane 31), _compress_context: keep the `trigger_reason` keyword; turn_co |
| 28:6 | in the tree (checked by name) | FOLLOWUP: agent/context_engine/contract.py (lane 31): must define call_with_messages, should_compress_request  |
| 28:7 | in the tree (checked by name) | FOLLOWUP: agent/moa_loop.py (lane 31): MoAClient and its completions object must keep the fork's consume_refer |
| 28:8 | in the tree (checked by name) | FOLLOWUP: agent/chat_completion_helpers.py (lane 14): (a) the summary path must call `_canonicalize_api_tool_c |
| 28:9 | applied | FOLLOWUP: agent/voice_turn_route.py (lane 14), spoken_steer_row: accept and pass `agent` (t_b8fbfc54) |
| 28:10 | in the tree | FOLLOWUP: agent/prompt_builder.py (lane 22), steer_user_row: accept `agent=` (t_b8fbfc54) |
| 28:11 | in the tree | FOLLOWUP: agent/memory_manager.py (lane 22), on_turn_start: scrub `previous_message` as well as the message, a |
| 28:12 | in the tree (checked by name) | FOLLOWUP: agent/session_persistence.py (lane 33): keep write_user_row_content and PENDING_USER_CONTENT_REWRITE |
| 28:13 | in the tree (checked by name) | FOLLOWUP: agent/agent_init.py (lane 33): initialise every session_*_unknown flag (USAGE_UNKNOWN_FIELDS) to Fal |
| 28:14 | in the tree (checked by name) | FOLLOWUP: run_agent.py (lane 33), reset_session_state: clear every session_*_unknown flag with the counters (t |
| 28:15 | in the tree (checked by name) | FOLLOWUP: agent/usage_pricing.py (lane 36): CanonicalUsage needs both the fork's *_unknown flags and upstream' |
| 28:16 | in the tree | FOLLOWUP: agent/replay_cleanup.py (no lane, merges clean): add `import re`; line 201 calls re.sub and the stag |
| 28:17 | applied | FOLLOWUP: tests/agent/test_history_injection_turn_bound.py (no lane): delete the assertion at line 235 naming  |
| 28:18 | applied | FOLLOWUP: tests/run_agent/test_usageless_response_accounting.py (no lane), _moa_client: make the double empty  |
| 28:19 | applied | FOLLOWUP: tests/agent/test_moa_usage_and_context.py (no lane), line 201: expect "partial", see OPERATOR-DECISI |
| 29:1 | in the tree (checked by name) | file=agent/agent_runtime_helpers.py :: lane=33 :: change=keep the fork's _swap_installed(agent, entry). agent/ |
| 29:2 | in the tree (checked by name) | file=agent/agent_runtime_helpers.py :: lane=33 :: change=in _recover_rate_limit keep the fork's relay rule (t_ |
| 29:3 | in the tree (checked by name) | file=run_agent.py :: lane=33 :: change=keep class SwapOutcome; _swap_installed and tests/agent/test_credential |
| 29:4 | in the tree (checked by name) | file=agent/model_metadata.py :: lane=36 :: change=keep codex_uses_large_window, codex_context_policy, _codex_c |
| 29:5 | in the tree (checked by name) | file=agent/anthropic_adapter.py :: lane=36 :: change=keep _kimi_oauth_token_provider_for and the swap of a sto |
| 29:6 | in the tree (checked by name) | file=agent/usage_pricing.py :: lane=36 :: change=keep _infer_vendor_from_model and the kimi membership prices  |
| 29:7 | in the tree (checked by name) | file=agent/auxiliary_client.py :: lane=18 :: change=keep the kimi-oauth branch of the auxiliary resolver (same |
| 29:8 | in the tree (checked by name) | file=agent/codex_headers.py :: lane=18 :: change=read the account id through hermes_cli.auth.get_codex_account |
| 29:9 | applied | file=agent/codex_owner.py :: lane=50 :: change=apply docs/sync/review/ledger-20261222-s3/lane-29-codex_owner.p |
| 29:10 | in the tree (checked by name) | file=hermes_cli/config.py :: lane=03 :: change=get_env_value_prefer_dotenv must keep the fork's revoked-dotenv |
| 29:11 | test edit, not checked one by one: wave card 1-3 | file=tests/conftest.py :: lane=02 :: change=keep the fork's autouse fixture _pin_codex_context_policy_advertis |
| 29:12 | in the tree (no import in the tree dangles) | file=gateway/run_config_loaders.py :: lane=32 :: change=keep provider_routing_agent_kwargs; without it gateway |
| 29:13 | in the tree (checked by name) | file=agent/message_sanitization.py :: lane=31 :: change=keep _splice_surrogates, _SurrogateSplicer and their h |
| 29:14 | provider_catalog() works (52 rows), but the constant is a plain list: wave card 1 runs its tests | file=hermes_cli/models_catalog_static.py :: lane=20 :: change=CANONICAL_PROVIDERS must be a provider_seam cont |
| 29:15 | in the tree (no import in the tree dangles) | file=test files that pop, clear or setitem a provider registry :: lane=assembler :: change=registry row 30 mak |
| 30:1 | NOT at assembly: same hermes-home PR as 19:4 | lane=none :: file=cron/runtime_state.py :: function=RUNTIME_FIELDS :: change=add `last_run_silent`, `last_deli |
| 30:2 | in the tree (no import in the tree dangles) | lane=34 :: file=gateway/session_cron.py :: function=RUN_JOB_FLAGS :: change=keep `_capped` beside `_session_st |
| 30:3 | in the tree (no import in the tree dangles) | lane=19 :: file=cron/scheduler_authority.py :: function= :: change=import both `_apply_capped_verdict` and `_f |
| 30:4 | in the tree (no import in the tree dangles) | lane=none :: file=cron/scheduler_prompt.py :: function= :: change=take the staged merge's copy, which imports  |
| 30:5 | in the tree (no import in the tree dangles) | lane=19 :: file=cron/jobs.py :: function= :: change=keep `CronLockDegraded`, `LATE_FIRE_KEY`, `RuntimeExportNo |
| 30:6 | in the tree (no import in the tree dangles) | lane=32 :: file=gateway/run_config_loaders.py :: function= :: change=keep `provider_routing_agent_kwargs`; `cr |
| 30:7 | in the tree (no import in the tree dangles) | lane=38 :: file=agent/turn_finalizer.py :: function= :: change=keep `emit_abandoned_session_ends`. Present in  |
| 31:1 | in the tree (no import in the tree dangles) | FOLLOWUP: agent/session_persistence.py (lane 33): keep the fork's write_user_row_content, _persisted_content_p |
| 31:2 | applied | FOLLOWUP: agent/turn_overflow.py (lane 35), line 306 on lane-35-wip: import split_user_originated_turn from se |
| 31:3 | applied | FOLLOWUP: persistence/sqlite/conversation/_store/sessions.py (lane 44), classify_session_status, line 302: `if |
| 31:4 | in the tree | FOLLOWUP: session_rules/fork_markers.py (lane 23) must be applied together with this lane: agent/message_metad |
| 31:5 | in the tree (no import in the tree dangles) | FOLLOWUP: agent/turn_context.py (lane 28) must keep carry_turn_sidecar_into_compacted; agent/conversation_comp |
| 31:6 | in the tree (no import in the tree dangles) | FOLLOWUP: agent/conversation_loop.py (lane 38) must keep _current_turn_tail_tool_index, _settle_unaccepted_bil |
| 31:7 | in the tree | FOLLOWUP: gateway/session.py (lane 34), line 3066 on lane-34-wip: gateway/session_persistence.py line 760 call |
| 32:1 | applied | lane=20 :: file=hermes_cli/fallback_config.py :: function=apply_fallback_chain_to_agent :: change=carry the fo |
| 32:2 | in the tree | lane=39 :: file=gateway/run_notifications.py :: function=_settle_durable_claim :: change=lane-39-wip defines t |
| 32:3 | applied | lane=42 :: file=gateway/outbound/send.py :: function=session-key fallback in the bare-target resolver (line 18 |
| 32:4 | in the tree (no import in the tree dangles) | lane=39 :: file=gateway/run_notifications.py :: function=any fork text that still imports `_parse_session_key` |
| 32:5 | in the tree (no import in the tree dangles) | lane=12 :: file=gateway/run_shutdown.py :: function=any fork text that still imports `_parse_session_key` from |
| 32:6 | in the tree (no import in the tree dangles) | lane=33 :: file=agent/agent_init.py :: function=_SERVICE_TIER_OVERRIDE_KEYS :: change=keep this fork constant: |
| 32:7 | in the tree (checked by name) | lane=38 :: file=agent/turn_finalizer.py :: function=emit_abandoned_session_ends, in_flight_turn_ids :: change= |
| 32:8 | methods in the tree; _StoreLock is not (tests that name it: wave card 5) | lane=34 :: file=gateway/session.py + gateway/session_persistence.py :: function=_seed_chat_model_pins, _find_s |
| 32:9 | test edit, not checked one by one: wave card 4-6 | lane=06 :: file=tests/gateway/test_stop_ends_background_delegations.py :: function=whole file :: change=delete |
| 32:10 | test edit, not checked one by one: wave card 4-6 | lane=none :: file=tests/gateway/test_stop_kills_chat_processes.py :: function=whole file :: change=delete or i |
| 32:11 | test edit, not checked one by one: wave card 4-6 | lane=none :: file=tests/gateway/test_runtime_bootstrap_lifecycle.py :: function=the two drain cases (lines 99  |
| 32:12 | no action (lane says so) | lane=none :: file=gateway/session_detached.py, gateway/session_local_recovery.py, tests that patch gateway.run |
| 33:1 | in the tree (checked by name) | agent/conversation_loop.py (lane 38): keep the fork names `keep_tool_arg_order_flag`, `_tool_args_sort_keys`,  |
| 33:2 | applied | agent/voice_turn_route.py `spoken_steer_row` (lane 14): call `steer_user_row(steer_text, agent=agent)`; upstre |
| 33:3 | applied | agent/route_identity.py `_persist_note_on_fold_head` (no owner in the table; lane 31 edits another line of it) |
| 33:4 | in the tree (checked by name) | persistence/sqlite/_backend.py CAPABILITY_ATTRIBUTES (lanes 08 and 49 both edit it): the assembled tuple needs |
| 33:5 | in the tree | persistence/sqlite/fork.py (lane 08): `store.fork.update_message_finish_reason(session_id, row_id, finish_reas |
| 33:6 | in the tree | persistence/conversation/messages.py and persistence/sqlite/conversation/messages.py (lane 23): agent/session_ |
| 33:7 | applied | tests/run_agent/test_run_agent_tool_exec.py (lane 48), `test_keyboard_interrupt_emits_cancelled_post_tool_hook |
| 33:8 | applied | tests/run_agent/test_run_agent_api_kwargs.py (lane 45): the environment-probe cases need `from agent import en |
| 33:9 | applied | 26 test files owned or already edited by other lanes (list in the section Repointed tests) still patch `model_ |
| 33:10 | applied | tests/tools/test_delegate_child_lifecycle.py (lane 49): the `_Agent` stub needs `_release_token_memo = AIAgent |
| 33:11 | in the tree | plugins/blackbox/store.py:88 (lane 50): reads `hermes_state._STATE_DB_GUARD_BYPASS` and `_STATE_DB_GUARD_BYPAS |
| 34:1 | in the tree | lane=08 :: file=hermes_state.py :: function=SessionDB.get_messages :: change=add `preserve_unparseable_tool_ca |
| 34:2 | in the tree, test_telegram_redelivery_live passes | lane=32 :: file=gateway/run.py :: function=_persist_telegram_aggregate_constituents :: change=it reads `sessio |
| 34:3 | in the tree, its test passes | lane=32 :: file=gateway/run.py :: function=_describe_state_db_write_lock_holders :: change=`store._routing_db. |
| 34:4 | applied | lane=12 :: file=gateway/kanban_watchers.py :: function=the routing lookup that builds `_WakeRoutingIdentity` ( |
| 34:5 | test edit, not checked one by one: wave card 4-6 | lane=50 :: file=tests/gateway/test_active_turn_recovery.py :: function=4 tests :: change=stale on `store._db.a |
| 34:6 | test edit, not checked one by one: wave card 4-6 | lane=08 :: file=tests/gateway/test_stop_marker_slow_write_attribution.py :: function=test_stop_stages_carry_st |
| 34:7 | applied | lane=42 :: file=gateway/outbound/send.py :: function=_has_messaging_origin, _warn_unexpected_home_fallback ::  |
| 34:8 | wave cards 4-6: 12 test files still use store._db | lane=none :: file=tests that use `store._db` or `session_store._db` :: function= :: change=`SessionStore._db`  |
| 34:9 | test edit, not checked one by one: wave card 4-6 | lane=none :: file=tests/gateway/test_routing_save_contention.py :: function=whole file (46 reds) :: change=it  |
| 34:10 | test edit, not checked one by one: wave card 4-6 | lane=none :: file=tests/gateway/test_stop_durable_recovery.py :: function=4 upstream tests :: change=stale aga |
| 34:11 | test edit, not checked one by one: wave card 4-6 | lane=none :: file=tests/gateway/test_plugin_injected_turn.py, tests/gateway/test_plugin_injected_turn_person_c |
| 35:1 | applied | agent/turn_failure_copy.py (lane 38), dict `_NONRETRYABLE_LABELS`: add `FailoverReason.pin_refused: "The relay |
| 35:2 | in the tree (no import in the tree dangles) | agent/conversation_loop.py (lane 38): keep what lane-38-wip a472932270d7 has now, my files depend on it: `_set |
| 35:3 | in the tree (no import in the tree dangles) | session_rules/turns.py (lane 33): keep `split_user_originated_turn` there; agent/turn_overflow.py imports it f |
| 35:4 | applied | tests/plugins/blackbox/test_provider_error_turn_row.py (lane 33 edits it): at line 101 change `agent.turn_reco |
| 35:5 | applied | tests/run_agent/test_rate_limit_long_reset_failover.py (lanes 14 and 33 both edit it; take lane 33's) and test |
| 35:6 | test edit, not checked one by one: wave card 11 | tests/run_agent/test_pool_capacity_503_retry.py, test_same_pool_fallback.py, test_relay_door_503.py, test_pin_ |
| 35:7 | applied | tests/gateway/test_person_first_pick_paths.py (lanes 41 and 42), test_row05_row06_*: import abort_turn_on_inte |
| 35:8 | applied | tests/gateway/test_boomerang_wake_child_detached.py (lane 49), line 334: import interruptible_backoff_sleep fr |
| 35:9 | test edit, not checked one by one: wave card 9 | tests/tools/test_fork_bridge_seed_refused.py line 100 and tests/tools/test_fork_pin_kept_until_served.py line  |
| 36:1 | superseded: codex_uses_large_window gives the same result, its 68 tests pass | hermes_cli/codex_models.py (lane 29), `_add_context_variants(model_ids, windows=None)`: as its first statement |
| 36:2 | in the tree (checked by name) | agent/auxiliary_client.py (lane 18), `_is_codex_gpt54_or_gpt55`: replace upstream's `bare.endswith(CODEX_CONTE |
| 36:3 | in the tree (checked by name) | agent/chat_completion_helpers.py (lane 14): in `_image_part_chars` return `int(image_cost * COMPOSITION_CHARS_ |
| 36:4 | test edit, not checked one by one: wave card 1-3 | tests/hermes_cli/test_gpt6_tiers_registration.py (lane 20), test_gpt6_tiers_share_the_codex_900k_contract_with |
| 36:5 | in the tree (checked by name) | hermes_cli/cli_init_mixin.py (lane 10), `_init_model_and_provider`: keep the fork's `resolve_startup_model_arg |
| 36:6 | in the tree (checked by name) | cron/jobs.py (lane 19, 3307790714c3 line 3982) and hermes_cli/kanban_db.py (lane 21, line 3716): keep the fork |
| 36:7 | applied | agent/subagents/config.py, `_resolve_delegation_credentials` (moved from tools/delegate_tool_config.py lines 5 |
| 37:1 | in the tree, both halves; guard tests pass | agent/home_deletion_guard.py (lane 50) needs TWO changes, SAFETY: (a) line 801 import from approval.detection. |
| 37:2 | applied | agent/shell_hooks (lane 48) needs _terminal_session_cwd to return terminal_tool.tool_session_cwd(kwargs.get('t |
| 37:3 | in the tree (checked by name) | agent/subagents/spawn.py (lane 49) needs _release_child_handles to keep calling tools.terminal_tool.release_de |
| 37:4 | in the tree (checked by name) | tools/terminal_tool_background.py (lane 27) needs spawn_background_process to accept resolved_cwd: Optional[st |
| 37:5 | in the tree | terminal_backends/process_registry.py (lane 27) needs wait_max_timeout and _EXECUTOR_DEADLINE_MARGIN_S (tools/ |
| 37:6 | in the tree (checked by name) | gateway/session_context.py (lane 34) needs bridge_session_env(env) kept (imported by terminal_backends/local.p |
| 37:7 | in the tree (checked by name) | agent/delegation_context.py (lane 06) needs spare_dispatched_workers and KANBAN_OWNER_PID_ENV kept (terminal_b |
| 37:8 | in the tree (checked by name) | cron/lifecycle_guard.py (lane 19) needs scan_gateway_lifecycle_detail to take BOTH read_remote_script_is_local |
| 37:9 | in the tree (checked by name) | approval/detection/shell_heredoc.py (lane 13) needs inert_python_heredoc_bodies and the python_semicolon_chain |
| 37:10 | in the tree | hermes_cli/kanban_headroom.py, kanban_worker_hosts.py and kanban_worker_ident_probe.py (lane 50): import from  |
| 37:11 | applied | tests/tools/test_delegate_sibling_shell_isolation.py (lane 48) needs: _scoped_snapshot_path -> _task_snapshot_ |
| 37:12 | in the tree (checked by name) | hermes_cli/goal_judge_chain.py (lane 18) and agent/curator_shared.py (lane 22): tools.environments.local -> te |
| 38:1 | applied | id=F-1 :: lane=lane 44 :: file=persistence/conversation/sessions.py and persistence/sqlite/conversation/sessio |
| 38:2 | in the tree | id=F-2 :: lane=lane 14 :: file=agent/voice_turn_route.py :: where=spoken_steer_row, line 174 :: change=`steer_ |
| 38:3 | in the tree | id=F-3 :: lane=lane 14 :: file=agent/interrupt_control.py :: where=settle_turn_end_steer, stand-in path (line  |
| 38:4 | in the tree | id=F-4 :: lane=lane 50 :: file=tools/file_operations_lint_shell.py :: where=line 19 :: change=import LintResul |
| 38:5 | in the tree | id=F-5 :: lane=lane 35 :: file=agent/turn_overflow.py :: where=import of split_user_originated_turn (line 306  |
| 38:6 | test edit, not checked one by one: wave card 7-8 | id=F-6 :: lane=lanes 33, 16, 49 :: file=tests/agent/test_resume_interlock.py, tests/agent/test_redact_cards.py |
| 38:7 | applied | id=F-7 :: lane=lane 43 :: file=tui_gateway/session_workdir.py :: where=_write_submit_user_row, line 828 :: cha |
| 39:1 | applied | gateway/session_lifecycle.py (lane 34), `is_delegate_child_row`. RUNTIME: without it a wake to such a chat is  |
| 39:2 | applied | tests/gateway/test_async_delegation_session_binding.py (lane 27): delete the 4 lines `runner._session_db = Asy |
| 39:3 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_completion_delivery.py (lane 06): stub `GatewayRunner.persistence` (rows with attributes, ` |
| 39:4 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_completion_claim_cancellation.py (lane 06), test_batch_claim_exception_releases_prior_sibli |
| 39:5 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_async_delegation_restart_recovery.py (lane 27), test_async_injection_ack_outcome_distinguis |
| 39:6 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_completion_ownership_proof.py (no lane): set `runner.chat_queue_in_process = False` after t |
| 39:7 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_goal_idle_wake_off_loop.py: lane 06's wip branch edits it too. Take THIS lane's copy; lane  |
| 39:8 | applied | persistence/authority/coordination.py (lane 44): `CoordinationRepository` should also inherit `UndeliveredChat |
| 39:9 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_completion_silence_hint.py: take lane 27's copy. This lane no longer ships it. |
| 40:1 | applied | cron/fork_ext/channel_sends_record.py, function live_posted_text (no lane owns it): delete the two `_cap_split |
| 40:2 | in the tree (topic tests pass) | gateway/slash_commands_session.py (lane 05): the /new handler must call reset_session(key, preserve_route_pref |
| 40:3 | wave card 4: test is red, needs a ruling (decision 4) | tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py (no lane owns it): nine chains in plugins/platf |
| 41:1 | in the tree (checked by name) | gateway/run_voice.py (no lane, merges clean): keep _run_agent_start_streaming_tts; upstream moved it there fro |
| 41:2 | in the tree (no import in the tree dangles) | gateway/run_config_loaders.py (lane 32): keep provider_routing_agent_kwargs; gateway/session_execution.py impo |
| 41:3 | in the tree (no import in the tree dangles) | gateway/run.py (lane 32): keep SessionRouteUnavailableError, _compose_inbound_user_turn, _endpoint_url_for_dis |
| 41:4 | in the tree (checked by name) | gateway/display_config.py (lane 32): keep display_scope. Present in lane 32 wip. |
| 41:5 | in the tree (no import in the tree dangles) | gateway/run_busy.py (lane 04): keep leftover_steer_display_metadata, leftover_steer_is_internal, _adapter_drai |
| 41:6 | in the tree (checked by name) | gateway/session.py and gateway/session_context.py (lane 34): keep PersistedSessionRouteLookup and restore_sess |
| 41:7 | in the tree (no import in the tree dangles) | agent/agent_init.py (lane 33): keep _SERVICE_TIER_OVERRIDE_KEYS; run_turn_prepare.py imports it. Present in la |
| 41:8 | in the tree (checked by name) | agent/conversation_loop.py (lane 38): keep is_interrupt_placeholder. agent/message_sanitization.py (lane 31):  |
| 41:9 | test edit, not checked one by one: wave card 7-8 | tests/agent/test_failed_turn_site_codes.py (lane 35): import is_context_overflow_failure_result from gateway.r |
| 41:10 | in the tree (no import in the tree dangles) | gateway/run_turn_progress.py and run_turn_runner.py (lane 09): use take_pending_fallback and ctx._status_adapt |
| 41:11 | applied in step 4 | ASSEMBLY, merge with the moved integration branch: gateway/run_turn_hygiene.py will conflict at the hygiene ag |
| 41:12 | test edit, not checked one by one: wave card 4-6 | ASSEMBLY, tests/gateway/test_leftover_steer_hosts.py (new upstream file, unchanged here): see OPERATOR-DECISIO |
| 42:1 | wave card 4: shrink the baseline | tests/gateway/test_no_sync_syscalls_on_event_loop.py: shrink `PER_MESSAGE_BASELINE` on the assembled tree. No  |
| 42:2 | applied | docs/sync/fork-features.json: row 61 names `plugins/platforms/yuanbao/`, which is gone; row 7 names `toolsets. |
| 42:3 | in the tree | hermes_cli/kanban_home_move.py line 45 and plugins/memory/mem0/rerank_guard.py line 57 (lane 50) need `from ga |
| 42:4 | applied | tui_gateway/session_workdir.py line 828, `_write_submit_user_row` (lane 43): `_persistence_for` is not defined |
| 42:5 | applied | agent/turn_context.py, `build_api_messages` (lane 28, ab47f98b932): 8 tests in tests/agent/test_route_note_ing |
| 43:1 | in the tree, gateway constructs | gateway/session.py (lane 34) needs `SessionStore._seed_chat_model_pins(entries)`. gateway/session_persistence. |
| 43:2 | in the tree | gateway/session.py (lane 34) `_find_session_key_conflict` needs an `entries=None` keyword that replaces `self. |
| 43:3 | in the tree | tools/terminal_tool.py (lane 37) `_executor_safe_foreground_timeout` must import `_EXECUTOR_DEADLINE_MARGIN_S` |
| 43:4 | applied | tests/acp_adapter/test_acp_delegate_inline.py (lane 49) imports the deleted `acp_adapter.server`. Drop its fir |
| 43:5 | done: regenerated | apps/shared/src/gateway-contract.generated.ts and gateway-contract.openrpc.json: run scripts/gen_gateway_contr |
| 44:1 | in the tree (checked by name) | persistence/sqlite/housekeeping/maintenance.py (lane 07): the two sweeps `prune_empty_ghost_sessions` and `pru |
| 44:2 | in the tree (checked by name) | tests/contracts/_reference/housekeeping/maintenance.py (lane 07): `auto_archive_lineage` must end with `self._ |
| 44:3 | in the tree (checked by name) | tests/persistence_sqlite/core/_wal_generation_harness.py (lane 07): `gateway_writer(tmp_path, *, lockguard=Tru |
| 44:4 | in the tree (no import in the tree dangles) | persistence/sqlite/conversation/sessions.py (lane 11 also edits it): lane 11 adds `search_by_title` and one im |
| 44:5 | the argument is kept, not dropped: wave card 7 runs test_runtime_worker_metadata.py | agent/turn_context.py (lane 28): drop `preflight_compressed` from `_stamp_api_content_sidecar` and `_append_mu |
| 44:6 | in the tree (checked by name) | agent/session_persistence.py (lane 33): pass `recompute_last_active=True` on the flush and keep the `_persist_ |
| 44:7 | in the tree (checked by name) | hermes_cli/config_defaults.py (lane 03): keep `dashboard.session_list_denorm: False`. |
| 44:8 | test edit, not checked one by one: wave card 11 | tests/contracts/authority/test_mutation_commands_contract.py (lane 23): the union case needs `restore`. Lane 2 |
| 44:9 | test edit, not checked one by one: wave card 11 | tests/persistence_sqlite/conversation/test_detached_result_lineage_index.py (lane 23): 6 cases reject `SCAN an |
| 44:10 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_session_store_lock_off_io.py (lane 34): its fake stores lack `retired_keys` and `timings`.  |
| 45:1 | in the tree | tools/terminal_tool.py (lane 37), `_executor_safe_foreground_timeout` line 146: `from terminal_backends.proces |
| 45:2 | test edit, not checked one by one: wave card 9 | tests/tools/test_fork_bridge_seed_refused.py (lane 49), `_run`: patch `agent.turn_interrupt_exit.interruptible |
| 45:3 | applied | tui_gateway/session_workdir.py (lane 43), `_persist_submit_user_row` line 828 and the six other uses: `_persis |
| 45:4 | applied on the test side: a real run generation is set | gateway/platforms/base.py (lane 42), `_fire_post_delivery_callback` line 4386: `int(generation)` gets an async |
| 45:5 | applied | OLD NAMES, tests only (an import of a moved root module fails under pytest). Rule: `model_tools.get_tool_defin |
| 45:6 | done: lane 45's 13 copies taken last | ASSEMBLER, same file in two manifests: for these 13 extra edits take lane 45's copy LAST. Each is a three-way  |
| 45:7 | applied | docs/sync/fork-features.json row 7 (messaging + moa toolsets): the file path `toolsets.py` becomes `tools/tool |
| 46:1 | applied | file=.github/workflows/tests.yml :: where=job e2e-upgrade, step "Fetch upstream release tags" :: lane=47 :: ch |
| 46:2 | refused: optional README lines | file=.github/workflows/README.md :: where=job tree (line 43), lane table (line 254), checks table (line 287),  |
| 47:1 | in the tree (checked by name) | FOLLOWUP: .github/scripts/run-workspace-checks.mjs (lane 24) needs: argument parsing: accept the fork's repeat |
| 47:2 | in the tree (checked by name) | FOLLOWUP: scripts/ci/classify_changes.py (lane 24) needs: keep the fork outputs `ci_review`, `ci_review_files` |
| 47:3 | in the tree (checked by name) | FOLLOWUP: .github/actions/detect-changes/action.yml (lane 24) needs: declare the same outputs. Upstream's copy |
| 47:4 | in the tree (checked by name) | FOLLOWUP: scripts/run_tests_parallel.py (lane 24) needs: keep `--test-scope`, `--self-hosted-slots`, `--self-h |
| 47:5 | in the tree (checked by name) | FOLLOWUP: .github/actions/setup-pm/action.yml (lane 24) needs: keep the fork's self-hosted cache steps and the |
| 47:6 | in the tree, tests pass | FOLLOWUP: tests/ci/test_required_results.py (lane 24) needs: `test_gate_scripts_run_from_the_gate_jobs_sparse_ |
| 47:7 | in the tree (checked by name) | FOLLOWUP: scripts/ci/required_results.py (lane 24) needs: take upstream's list but keep `review-labels` as a j |
| 47:8 | in the tree (checked by name) | FOLLOWUP: scripts/check-windows-footguns.py (lane 24) needs: keep upstream's `run_all(root, *, read_text=None) |
| 47:9 | applied, 0 hits | FOLLOWUP: scripts/check_bash_shebangs.py (lane 24) needs: keep the fork's version of the scan: upstream's repo |
| 47:10 | in the tree, lint passes | FOLLOWUP: scripts/check_no_tmp_literals.py (lane 24) needs: rebuild `_BASELINE` on the assembled tree with `-- |
| 47:11 | in the tree, test passes | FOLLOWUP: tests/ci/test_stable_release_commit_threading.py (lane 46) needs: keep the fork row `("ci-executed-s |
| 47:12 | in the tree, allowlist tests pass | FOLLOWUP: .github/workflows/{sign-pm-inputs,deploy-docs-vercel,desktop-deps-warm,docker-preview,canary-release |
| 47:13 | in the tree, label lint: 0 of 77 | FOLLOWUP: .github/workflows/{desktop-release-publish,desktop-release-win32-bundle,install-e2e-macos-bundled,in |
| 47:14 | in the tree (checked by name) | FOLLOWUP: tests/cli/test_chrome_launcher_keychain_guard.py:152 (lane 17) needs: add `@pytest.mark.platforms("m |
| 47:15 | OPEN, wave card 12: AGENTS.md + gateway/AGENTS.md is 30,992 characters, cap 30,600; with tools/AGENTS.md 30,929 | FOLLOWUP: AGENTS.md + gateway/AGENTS.md (no owner) needs: the chain is 30,992 characters and the cap is 30,600 |
| 48:1 | in the tree | FOLLOWUP: terminal_backends/environment_session_env.py (lane 37) needs SESSION_GIT_CONFIG_COVERAGE (fork: tool |
| 48:2 | in the tree | FOLLOWUP: tools/terminal_tool.py (lane 37) must keep these names importable: call_shell_scope, current_env_git |
| 48:3 | superseded: upstream's shell_state_scope; 52 tests pass | FOLLOWUP: terminal_backends/environment.py (lane 37) needs shell_scope (fork: tools/environments/base.py); tes |
| 48:4 | in the tree | FOLLOWUP: agent/redact.py (lane 13) must export register_credential_redaction_value; tools/mcp/transport.py::_ |
| 48:5 | in the tree | FOLLOWUP: hermes_cli/plugins.py and hermes_cli/plugins_dispatch.py (lane 03) must keep _callback_label, HookIn |
| 48:6 | applied | FOLLOWUP: hermes_cli/plugins_dispatch.py (lane 03) comment names agent/shell_hooks.py; the path is now agent/s |
| 48:7 | test edit, not checked one by one: wave card 9 | FOLLOWUP: agent/subagents/spawn.py (lane 49) must keep _release_child_handles and child._delegate_shell_key (p |
| 49:1 | applied | `tests/tools/test_delegate_late_completion.py` (lane 06): every `monkeypatch.setattr(delegate_tool/dt, "_get_c |
| 49:2 | applied | `tests/tools/test_delegate_sign_grant_background.py` (lane 06): `from agent.subagents.spawn import _model_back |
| 49:3 | applied | `tests/tools/test_delegate_admission_rejection.py` (lane 06): `monkeypatch.setattr(dt, "_load_config", lambda: |
| 49:4 | applied | `tests/tools/test_delegate_pool_placement.py` (lane 45): `tools.terminal_tool_lifecycle` becomes `terminal_bac |
| 49:5 | in the tree | `run_agent.py` (lane 33) must keep `SwapOutcome` (agent/subagents/spawn.py line 2627 and agent/client_lifecycl |
| 49:6 | in the tree (checked by name) | `run_agent.py` (lane 33) must keep `_close_delegated_child`, called from `_close_active_children`: it routes a |
| 49:7 | in the tree (checked by name) | `run_agent.py::_dispatch_delegate_task` (lane 33) must forward `inherit_context`, `inherit_mode` and the other |
| 49:8 | in the tree (checked by name) | `agent/tool_executor.py` (lane 38) must keep `_touch_heartbeat` and `_heartbeat_touch_fn`, and the activity su |
| 49:9 | in the tree (checked by name) | `agent/route_snapshot.py` line 28 (lane 50): `tools.delegate_tool_config` becomes `agent.subagents.config` (26 |
| 49:10 | in the tree | `gateway/kanban_boomerang_wake.py` lines 3488, 3517, 3602, 3700 (lane 50): `tools.delegate_tool` becomes `agen |
| 49:11 | test edit, not checked one by one: wave card 9 | Upstream tests with a bare `MagicMock()` parent (`tests/tools/test_delegate_auto_resume*.py`, `test_delegate_c |
| 49:12 | test edit, not checked one by one: wave card 7-8 | `tests/agent/subagents/test_dispatch_request_identity.py` (nobody owns it): its fixture patches `agent.subagen |
| 49:13 | test edit, not checked one by one: wave card 9 | `tests/tools/test_delegation_unit_worker.py::test_custom_base_url_env_on_the_parent_url_never_sends_the_config |
| 49:14 | applied | `docs/sync/fork-features.json`: delegation rows that name `tools/delegate_tool.py` move to `agent/subagents/sp |
| 50:1 | applied | agent/voice_turn_route.py line 174 (lane 14) calls steer_user_row(steer_text) without the fork's required agen |
| 50:2 | in the tree | gateway/run_turn_prepare.py line 463 calls _resolve_runtime_agent_kwargs(target), but the function in gateway/ |
| 50:3 | in the tree | agent/agent_init.py line 1283 on upstream's side passes allow_codex_gpt55_autoraise to _compression_threshold_ |
| 50:4 | in the tree | persistence/sqlite/_backend.py needs both CAPABILITY_ATTRIBUTES entries, "delegation_mirror" (lane 06) and "fo |
| 50:5 | in the tree (checked by name) | tools/openrouter_client.py must be kept, not deleted (lane 49). tools/mixture_of_agents_tool.py imports it and |
| 50:6 | in the tree (checked by name) | gateway/session.py needs `_seed_chat_model_pins(entries)` (lane 34). gateway/session_persistence.py calls it o |
| 50:7 | in the tree | tools/delegate_detached.py lines 616 and 645 (lane 49) import restart_safe_gateway_child_argv from terminal_ba |
| 50:8 | applied | tools/terminal_tool.py line 146 (lane 37) imports _EXECUTOR_DEADLINE_MARGIN_S from terminal_backends.process_r |
| 50:9 | in the tree | gateway/kanban_watchers.py line 268 (lane 12) imports stat_db_file_identity from hermes_state_common. It is in |
| 50:10 | done: restored from upstream | tests/agent/test_run_agent.py must come from upstream (lane 33). The fork deleted it, but about 30 upstream te |
| 50:11 | done with 05:8 | tests/gateway/test_stop_ends_background_delegations.py must come from upstream (lane 06). tests/gateway/test_s |
| 50:12 | superseded: tests use the new names, 50 pass | agent/subagents/background.py needs _update_delivery and _sync_completion, or their tests need the new names ( |
| 50:13 | test edit, not checked one by one: wave card 4-6 | tests/gateway/test_claim_cancel_not_orphaned.py, tests/gateway/test_loop_until_judge_after_delivery.py and tes |
| 50:14 | applied | Files changed by two lanes with different content; the assembler must merge them: tests/_fixtures/provider_reg |
| 50:15 | done: regenerated | docs/sync/slash-shortcuts.md is generated: run scripts/dump_slash_shortcuts.py after assembly. |
| 50:16 | applied: 95 rows moved | docs/sync/fork-features.json row 55 needs the test path tests/persistence_sqlite/core/test_wal_checkpoint_stra |
| 50:17 | wave card 4: shrink the baseline | tests/gateway/test_no_sync_syscalls_on_event_loop.py: six baseline entries no longer matched on the overlay. S |
| 50:18 | test edit, not checked one by one: wave card 10 | tests/cron/test_cron_script_exit_house_page.py and tests/cron/test_cron_host_down_gate.py: the failure page us |

## NO-GUARD lines of the lanes

Fork behaviour that no test is known to protect.

- [01] - NO-GUARD: the witness check inside the secret-bearing script (`_witnessed` in `_eval_js_secret`). With it removed, test_browser_vault_target.py -k atomically still passes 10 of 10, because the driver check just before it refuses first. It closes the gap between that check and the write.
- [01] - NO-GUARD: `_unstamp` sends the stamp cleanup to the pinned session instead of the navigation driver.
- [02] - NO-GUARD: `hermes_yaml.compose` for in-place config edits. tests/hermes_cli/test_config_set_preserves_comments.py covers it only once hermes_cli/config.py calls it again, see the lane 03 follow-up.
- [02] - NO-GUARD: `hermes_logging.session_context_handback`; no test names it.
- [02] - NO-GUARD: the lazy child snapshot in live_system_guard.py; no test names it.
- [02] - NO-GUARD: `child_base_env()` in the tui_pty helpers has tests/e2e/core/tui_pty/test_child_env_scrub.py, but it skipped here (no tmux, no ui-tui build).
- [02] - NO-GUARD: the `[tool.ruff]` block, `mem0` extra and pyyaml pin in pyproject.toml; only the CI jobs that read them would notice.
- [03] NO-GUARD: agent/turn_recovery_autorecover.py's own fallback of 0, used only when the config cannot be read.
- [03] NO-GUARD: the `deny` verdict in shared_metrics_harness.py; a search of tests/hermes_cli/test_shared_metrics* found no test that names it.
- [04] - NO-GUARD: a message that cancels a clarify follows the chat's busy mode when the chat is on the in-process queue.
- [04] - NO-GUARD: `/steer` with media goes through `_busy_enqueue_prompt`.
- [04] - NO-GUARD: an internal wake gets no sender label, no @-expansion, and does not clear the turn origin.
- [06] NO-GUARD: `_recoveries` skips rows already delivered or parked. No test failed with the line removed, while the lane 44 UPDATE rule was applied in the overlay: that rule covers the same case. Keep both.
- [07] NO-GUARD: `--routines-paused` export and import over the cron pair. `backup_keep_host/test_routines.py` covers it but was 9 of 9 red on the tree, so this new code has not been seen to pass.
- [07] NO-GUARD: the stall limit and budget inside the store admin's own copy of state.db. The tests exercise `backup_sqlite._safe_copy_db` only.
- [07] NO-GUARD: the barrier in `persistence/sqlite/admin/_backup.py`. The test covers `backup_restore` only.
- [08] NO-GUARD: `_route_validation.py` has no test of its own in this lane; tests/gateway/test_routing_save_contention.py covers it once lane 44's route saves and tests/conftest.py are assembled. Not run green here.
- [08] NO-GUARD: `session_list_denorm.py` is covered by lane 44's test_session_list_denorm_acceptance.py and _reland.py, which that lane still has to repoint.
- [08] NO-GUARD: `sweep_desktop_auto_resume_state` and `get_last_turn_usage` have no store-level test here.
- [08] - NO-GUARD: `test_message_rendered_content_is_append_only_source_contract` is not carried. It scanned the text of hermes_state.py; the message SQL is now in lane 23's messages_sql.py.
- [09] NO-GUARD: mute_interim_messages check in _setup_stream_consumer; no test file mentions the name.
- [09] NO-GUARD: new in this merge, no test written: "still inside" line removed from a closed bubble that owes a flood edit; repaint waiting out a flood window; marker strip before a file handoff.
- [10] - NO-GUARD: `_carry_route_known` on a session id change (`cli_abandoned_turn.py`, `cli_session_mixin.py`, `cli_commands_mixin.py`). No test names it.
- [10] - NO-GUARD: `served_model` and `service_tier_served` in the `-z` usage report. No test names `service_tier_served`.
- [10] - NO-GUARD: CLI `/reasoning persistent`. No test names it or `persistent_reasoning`.
- [10] - NO-GUARD: the order "service-status before the worker grant claim". I found no test for the order itself.
- [11] NO-GUARD: `_DesktopCronDispatchGate` (web_server.py): no test names the class; the ticker tests were not read for it.
- [11] NO-GUARD: checkout admission publisher in the web lifespan (web_server_app.py).
- [11] NO-GUARD: `_refuse_operator_daemon_write` (gateway_launchd.py): no test names it or its message.
- [11] NO-GUARD: `inspect_only_load` in the migration's config read; `read_definitions` in profile_distribution.py: no test names them.
- [11] NO-GUARD: git.exe lookup beside the PATH git (update_cmd_git.py).
- [11] NO-GUARD: the `--no-optional-locks` in web_git.py: no test calls `_git_in` by name.
- [12] NO-GUARD: a recoverable delegation does not hold a restart (_active_async_delegation_count).
- [12] NO-GUARD: the per-profile mapping form of max_in_progress_per_profile in the live cap re-read (_per_profile_cap).
- [13] NO-GUARD: utils/url_safety.py SENSITIVE_PERSIST_PARAM_NAMES and `sensitive_query_param_name`: no test names them.
- [13] NO-GUARD: agent/redact_vault_values.py `registered_redaction_max_len`: no test names it.
- [13] NO-GUARD: hermes_cli/profile_env.py without HERMES_KANBAN_BOARD in the exact set: no test found.
- [13] NO-GUARD: agent/command_token_source.py utf-8 decoding: tests/agent/test_command_token_source.py exists; whether a case fails without the encoding was not checked.
- [14] - NO-GUARD: label texts of lane_incapable, session_busy and relay_door_down in agent/fallback_notice.py.
- [15] NO-GUARD: tools/AGENTS.md (text). The stop rule it describes is code in other lanes.
- [16] - NO-GUARD: video provider routing (#209), _resolve_video_provider_model: no test names it.
- [16] - NO-GUARD: yt-dlp page URLs (#211) and their private-address check: no test names them.
- [16] - NO-GUARD: voice_temp_dir is per user: no test names it.
- [16] - NO-GUARD: neutral wording in the text_to_speech and video_generate schemas: no test asserts it.
- [16] - NO-GUARD: utf-8 decode in agent/verify/runner.py: I found no test for it.
- [17] - NO-GUARD: desktop_profile: AGENT_BROWSER_PROFILE fallback. Broke it on purpose; still green: 'tests/tools/test_builtin_browser_bot_desktop_fence.py', 'tests/browser/test_bot_desktop_browser.py'
- [17] - NO-GUARD: desktop_profile: AGENT_BROWSER_EXECUTABLE_PATH fallback. Broke it on purpose; still green: 'tests/browser/test_bot_desktop_browser.py', 'tests/tools/test_builtin_browser_bot_desktop_fence.py'
- [17] - NO-GUARD: desktop_profile: running_instance_cdp_port. Broke it on purpose; still green: 'tests/tools/test_builtin_browser_bot_desktop_fence.py', 'tests/browser/test_bot_desktop_browser.py'
- [17] - NO-GUARD: dm_delivery: completion_required (row 80). Broke it on purpose; still green: 'tests/tools/test_bot_mode_dm.py'
- [18] - NO-GUARD: Kimi OAuth aux client; `credential_refresh_lock` being the route lock; the direct-fork credential pin; `note_compaction` failing without skipping the usage reset. I found no test that names them.
- [19] - NO-GUARD: `_pipes_into_unknown_program` has no test that was shown to fail without it.
- [20] - NO-GUARD: Bedrock in `resolve_fast_mode_capability` (D2). tests/agent/test_bedrock_ultrafast.py should cover it end to end but is blocked by lane 32. A direct call returned ultrafast for the exact us-east-1 route and nothing for us-west-2 or priority.
- [20] - NO-GUARD: the bundled-module replay in `_exec_plugin_module`; I found no test that names it.
- [20] - NO-GUARD: `hermes_cli/runtime_provider.py` `_getenv` against upstream's `get_secret_str`: no test was checked by reverting it.
- [21] - NO-GUARD: `expect_assignee` (upstream's); no test on either side names it.
- [21] - NO-GUARD: recording the file identity after the fork's last DDL.
- [21] - NO-GUARD: `_pid_create_time` taking `build_subprocess_env` from `terminal_backends.local`.
- [22] - NO-GUARD: agent/background_review.py: compression stays off on the review fork.
- [22] - NO-GUARD: agent/context_references.py: GIT_OPTIONAL_LOCKS=0 on the git reference probe.
- [22] - NO-GUARD: agent/system_prompt.py: the compact_skill_index config switch is named in no test.
- [22] - NO-GUARD: plugins/memory/__init__.py: _LOAD_LOCK around the provider import (only the context-engine twin has a race test).
- [22] - NO-GUARD: tools/skills_hub_github.py: the gh-shim skip at this call site (gh_is_shim_fronted itself is tested in tests/hermes_cli/test_gh_shim.py).
- [22] - NO-GUARD: tools/skill_manager_batch.py: rollback of the existing target of an op that raises.
- [22] - NO-GUARD: tools/skill_manager_tool.py: the target lock over unmounted library skills.
- [22] - NO-GUARD: tools/skill_usage.py: no test names _is_curator_read.
- [23] - `_append_detached_result` (recency bump): `_store/detached_results.py`. NO-GUARD 1.
- [23] - `_row_to_message_dict`, `get_messages` (`preserve_unparseable_tool_calls`): M, and `TranscriptRead`. NO-GUARD 2.
- [23] 1. NO-GUARD: the recency bump of a detached result.
- [23] 2. NO-GUARD: `preserve_unparseable_tool_calls` at the new location. The reference backend stores decoded calls, so the flag has no effect there.
- [24] NO-GUARD, no test found that fails; each was run by hand and works:
- [24] - NO-GUARD: detect-changes CHANGED_PATHS split. By hand, the awk line only: a renamed row gives both paths.
- [24] - NO-GUARD: --idle-timeout reaches the pool. By hand: a 25 s silent test was killed as a hang after 5 s with --idle-timeout 4.
- [24] - NO-GUARD: --junit-dir overrides --pooled and --split-over. By hand: note printed, two files gave two junit files.
- [24] - NO-GUARD: quota clamp in main(). By hand: -j 5000 became 32 workers on 32 CPUs; HERMES_TEST_WORKERS_FORCE=1 -j 40 kept 40.
- [24] - NO-GUARD: the classifier CLI reads the tree for os_tests. By hand: tests/tools/builtin/files/test_cwd.py gave os_tests=true.
- [24] NO-GUARD, read in the code only, not run:
- [24] - NO-GUARD: a red chunk keeps its file red in the manifest (run_tests_parallel.py).
- [24] - NO-GUARD: a runner crash records rc -1 (run_tests_parallel.py).
- [24] - NO-GUARD: run_tests.sh passes HERMES_TEST_WORKERS_FORCE and CI_TEST_IDLE_TIMEOUT.
- [25] NO-GUARD: no test reads the fork wording in the prose pages (messaging /stop, role opt-in, one wake per park, goal budget 20, clarify 3600, no current board).
- [26] NO-GUARD (searched by name in the kanban test files, no hit):
- [26] - NO-GUARD: `_worker_profile_scope(bind_home=False)`, the dispatcher's own env_passthrough list decides what crosses.
- [26] - NO-GUARD: `LocalLedgerUnavailable` as a host fault.
- [26] - NO-GUARD: `retarget_notify_subs` (upstream's function).
- [27] NO-GUARD: `_discard_durable_files` (log and exit files removed at prune) has no test naming it.
- [27] NO-GUARD: the text of `NOTIFY_MAY_BE_OFF_NOTE` on a direct `wait()` has no test.
- [27] NO-GUARD: `require_completion` called from `process_manage` after a promised notice has no test of that call.
- [27] NO-GUARD: the handoff refusal "parent has no active gateway route" has no test naming the text.
- [28] NO-GUARD: steer refs committing only at injection, and the delegate ledger note, inside `_deliver_pending_steer_at_tool_tail`: no test confirmed to fail without them.
- [28] NO-GUARD: card masking of upstream's `previous_message`: test_redact_cards_memory.py still has 3 reds that wait on lane 22.
- [28] NO-GUARD: advisor price rows (`_attach_moa_pricing_calls`): their tests stop at the missing MoAClient method (lane 31).
- [29] NO-GUARD: `_save_xai_oauth_tokens` clears `last_auth_error` after a good save (fork #326). I did not confirm a test for it.
- [29] NO-GUARD: gpt-6.2-sol in the offline list is covered only by the general check in test_codex_catalog_never_offers_chatgpt_rejected_pro_slugs.
- [30] NO-GUARD: `_bind_cron_delivery_target_hint` (`cron/scheduler_delivery.py`).
- [30] NO-GUARD: the #logs digest spool call in delivery.
- [30] NO-GUARD: `--force-model` on `cron create` and `cron edit`.
- [31] - NO-GUARD: `_kept_head_len` in conversation_compression_reply_anchor.py. With `kept_head=0`, test_compression_last_assistant_anchor.py still passes 20 of 20.
- [31] - NO-GUARD (in this tree): tool-notice split and reinsert. test_confab_notice_compaction_stats.py covers it but cannot run yet, see the table.
- [31] - NO-GUARD (in this tree): reset of `_context_rejected_tokens`. tests/run_agent/test_same_pool_fallback.py names it, but tests/run_agent does not collect: tests/agent/conftest.py lacks `_block_real_claude_keychain` in the scaffold.
- [31] - NO-GUARD: `static_prefix_kwargs` on the two compression store paths. test_runtime_session_store_fork_fields.py covers the store side only.
- [32] - resume-request dropbox: test_resume_requests. Unknown-reason warning: NO-GUARD run.
- [32] - starvation hold: test_liveness_starvation_hold. Watchdog pre-exit record: NO-GUARD found.
- [32] - NO-GUARD: vault mask start, console-loss page, spawn hook and script-lane delegation in their new places in run_bootstrap.py. Not searched for beyond the files run here.
- [32] - NO-GUARD: wake pool separate from the identify pool, as a unit test.
- [33] - NO-GUARD: `recompute_last_active` passed by the flush, checked by reading only (lane 44 names tests/persistence_sqlite/core/test_session_list_denorm_reland.py; not run here).
- [33] - NO-GUARD: `_fallback_model_slot` set in the init walk; tests/plugins/blackbox/test_turn_model_slot.py is blocked by lane 50.
- [33] - NO-GUARD: `untrusted reference data` strip; lane 22 names test_memory_manager_label.py, not run here.
- [34] NO-GUARD: clear_model_route_override saving again when a newer /model lands during its write: I found no test for that race.
- [34] NO-GUARD: `_undo_tail_suffix` (lane 05) reads through the active profile's handle; no test here covers it with two profiles.
- [35] - NO-GUARD: the `stamp_request_shape` call in build_api_request.
- [36] - NO-GUARD: the fork's published rates that differ from upstream's (GPT-5.6, o3, gemini-2.5-*, gemini-3.6-flash, argon/carbon) were
- [36] - NO-GUARD: `probe_catalog=` and the `refresh("typed")` / `refresh("picker")` seam calls. Their tests
- [37] - NO-GUARD: idle reaper keeps environments with a live foreground command or a shared ControlMaster (t_db3261ec): not run by this lane, no test named here.
- [37] - Row 80, bot DM background command carries completion_required: kept in tools/terminal_tool.py (_completion_required), needs the lane 27 FOLLOWUP to arrive. NO-GUARD here: not exercised against lane 27's file.
- [37] NO-GUARD: D7 on macOS (the native spawn tests skip on Linux). NO-GUARD: D8, no test covers the capped floor.
- [38] NO-GUARD (searched the tests by name, found none that names it): the capability-gap hook call in tool_executor; cron creator model binding in tool_executor; provider_context_rejection; the _MAX_MALFORMED_ARGS_RECOVERIES bound; the _tail.step timers.
- [39] NO-GUARD: the update notice's two time limits (24 h configured, 5 min unconfigured) and its one-line-per-target logging. No test names them.
- [39] NO-GUARD: goals/progress.py carrying `revision` over an edit. I found no test for it.
- [40] NO-GUARD: `thread_channels` in the live keys of adapter_live_gates.py; I know of no test that changes it live.
- [41] NO-GUARD: hygiene agent built off the event loop. I found no test on this base that fails without it.
- [41] NO-GUARD: the persisted-route refusal's new position inside run_preagent_setup. The existing test covers the check, and I did not confirm that it covers the call.
- [41] NO-GUARD: parking a leftover steer after content_policy_blocked with the fork's queue records. test_leftover_steer_hosts.py covers upstream's shape only.
- [41] NO-GUARD: refuse_fallback by name; test_reasoning_persistent.py covers it through the command.
- [42] NO-GUARD: the once-per-hour limit on the webhook "Invalid signature" warning.
- [42] NO-GUARD: `session_context_handback` in `api_server_runs.py` (no test names it).
- [42] NO-GUARD: Matrix with `catch_up_window_seconds` set, where upstream's replay replaces the fork's cursor.
- [42] NO-GUARD: `get_running_pid_cached` in `_check_send_message`.
- [43] - NO-GUARD: the WAL anchor (t_dd40e9f2). `test_idle_poll_does_not_recreate_the_wal_files` still passes when `_open_wal_anchor` returns None, likely because the new store keeps its own handle open. The anchor may no longer be needed; I kept it.
- [43] - NO-GUARD: I ran mutations only for the six defects above. The other carried fork changes are named per file, and I did not map each one to a test that fails without it.
- [44] NO-GUARD: `list_gateway_sessions` ranking ids before joining prompts. The result is covered, the temp-file size is not.
- [44] NO-GUARD: `upsert_routing_entry(timings=...)` stage times.
- [44] NO-GUARD: the warning logged on an explicit `system_prompt=NULL` write.
- [44] NO-GUARD: `retired_keys` exempting an alias from the uniqueness check at store level.
- [45] NO-GUARD: the long-wait reporter around registry.dispatch (tools/tool_wait_watchdog.py): I did not find or run a test for the call site.
- [45] NO-GUARD: the build-stage clock lines in tools/registry.py and tools/schemas.py: same.
- [45] NO-GUARD: session identity sent to a remote kernel cell: no remote backend was run.
- [46] NO-GUARD: evidence trim and the retention days in the install-e2e files.
- [46] NO-GUARD: the CI_RUN_ON_DRAFTS draft guard on these workflows.
- [46] NO-GUARD: reading release tags from upstream in install-e2e.yml and the three run workflows.
- [46] NO-GUARD: the 74 min, 3600 s and 3900 s limits and the never-cancel group on main in windows-install-update-e2e.yml.
- [46] NO-GUARD: the 360 min ceilings in deploy-site.yml.
- [47] - NO-GUARD: the report-only state of the code-health, ty and new-guard steps in lint.yml
- [47] - NO-GUARD: blob size and prompt surface on manual runs only (repo-guards.yml)
- [47] - NO-GUARD: the desktop `--skip` list in js-tests.yml
- [47] - NO-GUARD: the empty apt source repair in rust-tests.yml
- [48] NO-GUARD: agent/tool_snapshot.py wrapped-schema normalisation: I did not look for or run a test for it.
- [48] NO-GUARD: agent/shell_hooks_batch.py leaves async_rewake hooks out of the batch.
- [48] NO-GUARD: agent/shell_hooks/rewake.py logs error_detail.
- [48] NO-GUARD: the 404 recorder being attached to the owned HTTP client (fork test_owned_streamable_client_records_a_404_for_its_own_server patched a seam that is gone; not ported).
- [49] NO-GUARD: `registry.live_subagent_agents` has no test that names it.
- [49] NO-GUARD: in the fork's `_delegate_task_impl`, the release of a child whose tier pin fails. The cleanup test covers `_build_children`, not this path.
- [49] NO-GUARD: `auto_resume.refuse_waiting_duplicates` on the fork's dispatch (upstream's tests are red on the mock parent, see FOLLOWUP).
- [50] NO-GUARD: plugins/platforms/raft/adapter.py line 471 builds an internal wake without wake_kind. It did so on the fork too, and the producer test scans only gateway/.
- [50] NO-GUARD: evals/gateway_status_render/inflight_delegate_canary.py, tools/dev_probes/boomerang_v2_p2_live.py and docs/boomerang-v2/evidence/qa-output/inv1_probe.py are hand-run scripts with no test. Checked by compile and name lookup only.
