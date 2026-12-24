# Resolution ledger: parity slice 3, lane 50 (verification)

Card t_061e11d2. Ours 3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb, theirs 8868ca718caa2783317e0ea144fcdfdc73bb93f5. Conflict fingerprint cfc9b604f4d8 reproduced with git 2.53.0.

How the tests ran: single files through the test gate, on a scratch copy of the merge with the other lanes' pushed branches laid over it (upstream's side where a lane had nothing yet). It is not the assembled tree. For most files the result is from the latest of several overlays.

## Broken by the clean merge, now fixed

1. gateway/fork_ext/restart_followups.py: every message sent during a restart was dropped. Upstream's MessageEvent now has a set-valued run field, and the spool refused any event it could not write as JSON. Run-only fields are now skipped; they were never restored anyway. Lane 04 made the same fix in its final branch, so theirs stands and mine is not in this branch. tests/gateway/test_chat_queue_in_process_switch.py: 9 passed (1 failed before).
2. agent/home_deletion_guard.py: the guard no longer saw variables exported by an earlier terminal call, so `rm -rf "$D"` on the live home could pass. Upstream's shell snapshot now opens with a `__hermes_sgen=` line and the parser stopped there. tests/agent/test_home_deletion_guard.py: 106 passed, with a new case; tests/tools/test_terminal_home_deletion_guard.py: 8 passed.
3. hermes_cli/kanban_worker_ident_probe.py: the probe crashed on a renamed function and the git-identity check then let every host through. tests/hermes_cli/test_kanban_worker_git_identity.py: 24 passed.
4. agent/replay_cleanup.py lost `import re`; persistence/sqlite/conversation/_store/identity.py used `Tuple` without importing it. Both fail when the line runs, not at import.
5. gateway/boot_preload.py did not import upstream's 11 new top-level packages. tests/gateway/test_boot_preload.py: 13 passed; tests/fork_canaries/test_fork_canary_gateway_boot_preload.py: 7 passed.
6. hermes_cli/github_pr_preview.py (new upstream file) ran `gh auth token` through the fleet gh-shim. tests/hermes_cli/test_gh_shim.py: 6 passed, with a new case.

## Part 1: the 18 listed files

| File | Import that was gone | Where it lives now | Test |
|---|---|---|---|
| agent/codex_owner.py | agent.credential_pool._upsert_entry | agent.credential_pool.seeding | tests/agent/test_codex_owner_transaction.py: 20 passed<br>tests/agent/test_codex_owner_selection_review.py: 48 passed<br>tests/agent/test_codex_owner_refreshless_row.py: 12 passed<br>tests/agent/test_codex_owner_review_receipts.py: 8 passed |
| agent/home_deletion_guard.py | tools.shell_heredoc | approval.detection.shell_heredoc. Also fixed: see Broken 2 | tests/agent/test_home_deletion_guard.py: 106 passed<br>tests/tools/test_terminal_home_deletion_guard.py: 8 passed |
| agent/route_snapshot.py | tools.delegate_tool_config | agent.subagents.config | tests/agent/test_api_call_attribution.py: 1 failed, 41 passed |
| docs/boomerang-v2/evidence/qa-output/inv1_probe.py | tools.delegate_tool | agent.subagents.spawn, agent.subagents.config | no test exists; compiles, names resolve |
| evals/gateway_status_render/inflight_delegate_canary.py | tools.delegate_tool_child_run | agent.subagents.child_run | no test exists; compiles, names resolve |
| gateway/admitted_completion_sweep.py | tools.async_delegation, tools.process_registry | agent.subagents.background, terminal_backends.process_registry | tests/gateway/test_admitted_completion_sweep.py: 2 failed, 24 passed |
| gateway/kanban_boomerang_wake.py | tools.delegate_tool, _child_run, _registry | agent.subagents.spawn, child_run, registry | tests/gateway/test_kanban_boomerang_wake_coalesce.py: 1 warning, 18 errors<br>tests/gateway/test_kanban_boomerang_wake_operator_home.py: 1 passed, 5 errors |
| gateway/kanban_wake_child_route.py | tools.delegate_tool_config | agent.subagents.config | tests/gateway/test_kanban_wake_child_route.py: 20 failed, 45 passed, 25 errors |
| hermes_cli/kanban_headroom.py | tools.environments.ssh | terminal_backends.ssh | tests/hermes_cli/test_kanban_headroom_placement.py: 60 passed, 1 skipped<br>tests/hermes_cli/test_kanban_headroom_v2_fields.py: 17 passed |
| hermes_cli/kanban_home_move.py | tools.send_message_tool | gateway.outbound.send | tests/hermes_cli/test_kanban_home_move.py: 7 passed |
| hermes_cli/kanban_worker_hosts.py | tools.environments.ssh | terminal_backends.ssh | tests/hermes_cli/test_kanban_worker_hosts.py: 13 passed |
| hermes_cli/kanban_worker_ident_probe.py | tools.environments.ssh, .remote_common, tools.env_passthrough, tools.terminal_tool_backends | terminal_backends.ssh, .remote_common, .env_passthrough, .backends. Also `_load_hermes_env_vars` is now `load_hermes_env_vars`: the probe crashed and the identity check let every host through | tests/hermes_cli/test_kanban_worker_git_identity.py: 24 passed |
| persistence/sqlite/_state/lockowners.py | hermes_state_holders | persistence.sqlite._state.holders | tests/persistence_sqlite/core/test_write_lock_owner_attribution.py: 3 passed |
| plugins/memory/mem0/__init__.py | tools.daemon_pool | agent.daemon_pool | tests/plugins/memory/test_mem0_prefetch_floor.py: 89 passed<br>tests/plugins/memory/test_mem0_prefetch_current_turn.py: 22 failed, 38 passed |
| plugins/memory/mem0/rerank_guard.py | tools.send_message_tool | gateway.outbound.send | tests/plugins/memory/test_mem0_rerank_guard.py: 43 passed |
| tools/dev_probes/boomerang_v2_p2_live.py | tools.delegate_tool | agent.subagents.spawn | no test exists; compiles, names resolve |
| tools/file_operations_lint_shell.py | tools.file_operations_common | tools.builtin.files.models | tests/tools/test_file_operations_lint_shell.py: 20 passed, 1 skipped |
| tools/mixture_of_agents_tool.py | tools.openrouter_client | no upstream home. File unchanged: lane 49 must keep the fork tools/openrouter_client.py | tests/agent/test_fork_custom_toolsets.py: 2 failed, 4 passed |

Why some are red: admitted_completion_sweep needs two names lane 06 has not carried; the kanban wake files stop at the session seeding call (lane 34 follow-up); route_snapshot's one failure is the anthropic SDK missing here; the toolset test needs tools/openrouter_client.py; the mem0 prefetch test needs write_user_row_content from agent/session_persistence.py, which lane 33 had not pushed. All of these must run after assembly.

The three listed test importers: tests/tools/test_builtin_browser_real_profile_pin.py repointed to tests.browser.test_browser_real_profile (4 passed). tests/providers/test_fetch_models_base_url.py (7 passed) and tests/scripts/test_hermes_parity_gate_fidelity.py (6 passed) were false alarms and are unchanged.

## Files nobody owned that I took

The test suite refuses the old module names, even where a forwarding stub exists, so unowned fork files that used them were repointed too. A few were edited for the reasons above or because they listed files upstream removed.

- agent/fork_ext/tool_gate.py
- agent/replay_cleanup.py
- gateway/boot_preload.py
- hermes_cli/github_pr_preview.py
- hermes_cli/setup_quick.py
- persistence/sqlite/conversation/_store/identity.py
- scripts/check_liveness_patches.py
- tests/agent/subagents/test_delegate_sibling_cache.py
- tests/agent/test_413_compression.py
- tests/agent/test_compaction_trigger_coverage.py
- tests/agent/test_fork_custom_toolsets.py
- tests/agent/test_home_deletion_guard.py
- tests/agent/test_idle_compaction_lock_and_guards.py
- tests/agent/test_readonly_toolsets.py
- tests/agent/test_relay_lane_quota_store_lint.py
- tests/agent/test_repair_reanchors_current_turn_user_idx.py
- tests/agent/test_steer_compaction_persistence.py
- tests/agent/test_turn_context.py
- tests/cron/test_cron_alerts_audience_gate.py
- tests/cron/test_cron_host_down_gate.py
- tests/cron/test_cron_logs_audience_gate.py
- tests/cron/test_cron_logs_digest_gate.py
- tests/cron/test_cron_script_exit_house_page.py
- tests/discord/test_restart_voice_backfill_stt_e2e.py
- tests/fork_canaries/test_fork_canary_gateway_boot_preload.py
- tests/gateway/test_active_turn_recovery.py
- tests/gateway/test_auto_continue_interrupted_turns.py
- tests/gateway/test_boot_preload.py
- tests/gateway/test_inbound_record.py
- tests/gateway/test_kanban_auto_decompose_secret_scope.py
- tests/gateway/test_model_command_flat_string_config.py
- tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py
- tests/gateway/test_no_sync_syscalls_on_event_loop.py
- tests/gateway/test_reasoning_persistent_run_sync.py
- tests/gateway/test_scale_to_zero_external_work.py
- tests/gateway/test_steer_inbound_record.py
- tests/gateway/test_stop_clears_pending_clarify.py
- tests/gateway/test_stop_thread_sibling.py
- tests/gateway/test_telegram_audio_vs_voice.py
- tests/gateway/test_tool_response_drop_recovery.py
- tests/gateway/test_voice_inbound_accounting.py
- tests/gateway/test_voice_restart_cancel_recovery.py
- tests/gateway/test_voice_stt_cancelled_by_stop.py
- tests/gateway/test_voice_stt_transient_retry.py
- tests/hermes_cli/test_agent_host_shell_hook_coverage.py
- tests/hermes_cli/test_capability_gap.py
- tests/hermes_cli/test_gh_shim.py
- tests/hermes_cli/test_kanban_browser_capability_split.py
- tests/hermes_cli/test_kanban_cli_entrypoint_parity.py
- tests/plugins/memory/test_mem0_rerank_guard.py
- tests/scripts/test_check_liveness_patches.py
- tests/tools/kanban_worker_store_parity.py
- tests/tools/test_code_kernel_parallel_rpc.py
- tests/tools/test_loop_cap_docs_wording.py
- tests/tools/test_session_model_tool.py
- tests/tools/test_tool_description_brand_leak.py
- tests/tools/test_tool_result_storage_remote_reader.py
- tests/tools/test_web_search_budget.py

I also edited these, but another lane's branch now changes them, so my copy is NOT in this branch and theirs stands:

- agent/curator_shared.py (lane 22)
- agent/redact_cards.py (lane 37)
- agent/shell_hooks_batch.py (lane 37, 48)
- gateway/fork_ext/restart_followups.py (lane 04)
- gateway/overview_command.py (lane 37)
- hermes_cli/goal_judge_chain.py (lane 18)
- tests/agent/test_background_review_cache_parity.py (lane 22)
- tests/agent/test_background_review_session_tag.py (lane 22)
- tests/cron/test_cron_channel_sends_record.py (lane 40)
- tests/cron/test_lifecycle_guard_budget_refusal_text.py (lane 27)
- tests/cron/test_lifecycle_guard_command_position.py (lane 27)
- tests/gateway/test_async_delegation_restart_recovery.py (lane 27)
- tests/gateway/test_async_delegation_session_binding.py (lane 27)
- tests/gateway/test_clean_shutdown_marker.py (lane 27)
- tests/gateway/test_completion_silence_hint.py (lane 27, 39)
- tests/gateway/test_restart_durable_background_process.py (lane 27)
- tests/gateway/test_watch_notification_queue_pressure.py (lane 27)
- tests/hermes_cli/test_chat_oneshot_sigterm_blackbox.py (lane 37)
- tests/hermes_cli/test_kanban_read_startup.py (lane 37)
- tests/hermes_cli/test_oneshot_sigterm_blackbox.py (lane 10)
- tests/persistence_sqlite/core/test_fts_index_fail_open.py (lane 08)
- tests/persistence_sqlite/core/test_writer_conn_thread_safety.py (lane 08)
- tests/terminal_backends/test_local_shell_init.py (lane 27, 37)
- tests/test_p2_backfill_small.py (lane 13)
- tests/tools/test_apollo172_r4.py (lane 37)
- tests/tools/test_approval_mode_off_bypass.py (lane 13)
- tests/tools/test_base_environment_high_fd_drain.py (lane 37)
- tests/tools/test_browser_suspect_recycle.py (lane 17)
- tests/tools/test_browser_tool_real_profile.py (lane 17)
- tests/tools/test_browser_use_vault_target.py (lane 17)
- tests/tools/test_browser_use_vault_transaction.py (lane 17)
- tests/tools/test_browser_vault_browser_use.py (lane 01)
- tests/tools/test_browser_vault_target.py (lane 01)
- tests/tools/test_builtin_browser_bot_desktop_fence.py (lane 17)
- tests/tools/test_builtin_browser_cdp_override.py (lane 17)
- tests/tools/test_builtin_browser_env_loopback_no_proxy.py (lane 17)
- tests/tools/test_builtin_browser_eval_supervisor_path.py (lane 17)
- tests/tools/test_builtin_browser_headed_mode.py (lane 17)
- tests/tools/test_builtin_browser_open_timeout.py (lane 17)
- tests/tools/test_builtin_browser_supervisor_healthcheck.py (lane 17)
- tests/tools/test_builtin_browser_windows_headless.py (lane 17)
- tests/tools/test_delegate_control_actions.py (lane 27)
- tests/tools/test_delegate_teardown_door.py (lane 49)
- tests/tools/test_env_snapshot_session_leak.py (lane 37)
- tests/tools/test_execute_code_session_env.py (lane 37)
- tests/tools/test_launchctl_guard_diagnostic.py (lane 27)
- tests/tools/test_local_cleanup_scoped_snapshot_listing.py (lane 37)
- tests/tools/test_macos_spawn.py (lane 27)
- tests/tools/test_notify_on_complete.py (lane 27)
- tests/tools/test_poll_drain_bounded.py (lane 27)
- tests/tools/test_process_reader_exit.py (lane 27)
- tests/tools/test_process_wait_executor_deadline.py (lane 27)
- tests/tools/test_rail_preflight.py (lane 16, 17)
- tests/tools/test_session_scratch_and_script_snapshot.py (lane 37)
- tests/tools/test_skill_manager_neardup.py (lane 22)
- tests/tools/test_snapshot_execution_identity_leak.py (lane 37)
- tests/tools/test_spawn_nofork.py (lane 37)
- tests/tools/test_spawn_parity.py (lane 37)
- tests/tools/test_terminal_background_real_local.py (lane 27)
- tests/tools/test_terminal_executor_deadline.py (lane 27)
- tests/tools/test_terminal_guard_local_script_read.py (lane 27, 37)
- tests/tools/test_terminal_guard_spillover_json_read.py (lane 27)
- tests/tools/test_terminal_home_deletion_guard.py (lane 27, 37)
- tests/tools/test_terminal_workdir_refusal_deadline.py (lane 37)
- tests/tools/test_tree_kill_spares_kanban_workers.py (lane 37)
- tests/tools/test_web_extract_local_pdf.py (lane 13)
- tools/async_delegation_store.py (lane 06)
- tools/web_pdf_local.py (lane 13)

## The four upstream deletions without a ruling

The fork had changed none of the four. I searched the merged tree and, on the Studio, scripts, config, cron jobs, hooks, plugins, fleet, profile configs, skills and LaunchAgents.

| File | Still used? | Result |
|---|---|---|
| mini_swe_runner.py | No. Only an exclusion entry in gateway/boot_preload.py, removed here | accepted |
| scripts/sample_and_compress.py | No | accepted |
| tools/osv_check.py | Its code moved to tools/mcp/transport.py. Only old MCP tests name it (lane 48) | accepted, nothing lost |
| gateway/memory_monitor.py | No. Nothing started it on the fork either | accepted |

## Lanes 43 and 44

Both fixed: tui_gateway/contracts/registry.py passes the declarer for namespaces (lane 43), and acquire_turn_lease_waiting takes the two wait-notice arguments (lane 44).

## Part 2: the 39 rows where the fork edited a clean-merged file

Row numbers are fork main's registry; "tip" rows are on this slice's base only. A red test here usually means a lane had not pushed yet. I read the first error of each red file, not every failure.

| Row | Feature | What upstream changed in the clean-merged files | Result | Tests on the overlay | Waits on lane |
|---|---|---|---|---|---|
| 0 | Discord typing cadence, owner-matched stop and in-flight refresh survive adapter replaceme | new role re-check, slash role grant and media batching in the Discord mixins; the fork edit (one shared PairingStore) is untouched | safe by reading, tests green | tests/gateway/test_discord_typing_stop.py: 5 passed<br>tests/gateway/test_discord_typing_recreate_race.py: 4 passed<br>tests/gateway/test_midturn_reconnect_probe.py: 12 passed | - |
| 1 | wake headers name their kind from producer metadata: '🔔 kanban wake · review · t_X', '🔔 go | new watcher helpers in kanban_watchers_common; locale files merge key by key. Every internal MessageEvent in the merged tree still names wake_kind except the Raft adapter, which has never named one | safe by reading, tests green | tests/fork_canaries/test_fork_canary_wake_kind_headers.py: 17 passed<br>tests/gateway/test_wake_kind_producer_contract.py: 2 passed<br>tests/gateway/test_wake_progress_header.py: 26 passed | - |
| 2 | delegated process completion preserves human route and execution ownership | completion text moved to agent/completion_notices/rendering.py; the fork Event marker, schema lines, restarted notice and NO_REPLY hint are all there. The tree-kill keeps the fork spare_dispatched_workers call in both snapshots | must run after assembly | tests/tools/test_subagent_process_handoff.py: 2 failed, 2 passed<br>tests/gateway/test_async_delegation_session_binding.py: 109 failed, 2 passed<br>tests/tools/test_terminal_watcher_arming.py: 18 passed | 06, 27, 49 |
| 3 | chat model pins and cross-session reply mismatch announcements | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text. session_bot, session_execution and session_messaging_picks keep the fork wake_kind, routing kwargs and per-chat switch lock | must run after assembly | tests/gateway/test_discord_chat_identity.py: 3 failed, 5 passed<br>tests/gateway/test_chat_model_pins.py: 4 failed<br>tests/gateway/test_session_route_invariant.py: 5 failed<br>tests/gateway/test_route_change_turn_contract.py: 76 failed, 4 passed<br>tests/hermes_cli/test_model_chat_pin.py: 1 failed | 33, 34 |
| 5 | systemd restart exits 0, darwin/launchd exits 75 | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_gateway_shutdown.py: 10 failed, 12 passed | 32, 38 |
| 6 | hygiene compaction announces in-chat on success | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_session_hygiene.py: 17 failed, 33 passed<br>tests/agent/test_compaction_announce.py: 2 failed, 95 passed | 33, 34, 38 |
| 8 | telegram polling never drops pending updates on recovery | update admission rewritten around one claim per update; the fork stale-backlog skip now runs first and still consumes the cutoff | safe by reading, tests green | tests/gateway/test_telegram_restart_parity.py: 5 passed, 1 skipped | - |
| 16 | compute-host turn isolation (supervisor, delta/control protocol, synthetic heavy turn, AC- | new build check in the host supervisor; the fork delta clock fix in synthetic_turn.py is intact | safe by reading, tests green | tests/tui_gateway/test_iso_certify_seam.py: 1 passed<br>tests/tui_gateway/test_compute_host.py: 2 passed<br>tests/tui_gateway/test_compute_host_phase1.py: 9 passed | - |
| 17 | slash commands /undo and /redo (half-turn rewind with redo branch) | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/test_undo_redo_stack.py: 18 passed<br>tests/gateway/test_undo_redo_half_turn.py: 1 passed, 15 errors<br>tests/gateway/test_undo_error_honesty.py: 10 failed, 4 passed<br>tests/gateway/test_undo_drain_guard.py: 1 warning, 8 errors<br>tests/fork_canaries/test_fork_canary_slash_registry.py: 10 passed | 34 |
| 18 | slash command /branch (alias /fork) incl. Discord context-inheriting thread spawn | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/hermes_cli/test_branch_command.py: 2 passed, 10 errors<br>tests/gateway/test_discord_branch_thread_merge.py: 1 passed, 25 errors<br>tests/fork_canaries/test_fork_canary_slash_registry.py: 10 passed | 34 |
| 19 | slash command /merge (fold a branch summary into its parent session) | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_discord_branch_thread_merge.py: 1 passed, 25 errors<br>tests/fork_canaries/test_fork_canary_slash_registry.py: 10 passed | 34 |
| 20 | slash command /fast (OpenAI Priority Processing / Anthropic Fast Mode toggle) | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_fast_command.py: 4 failed, 46 passed<br>tests/fork_canaries/test_fork_canary_slash_registry.py: 10 passed | 34 |
| 21 | discord free-response channels: scalar coercion + quoted-bot-mention exemption | as row 0; the free-response parsing is in conflicted files (lane 40) | safe by reading, tests green | tests/fork_canaries/test_fork_canary_discord_free_response.py: 9 passed<br>tests/gateway/test_discord_quoted_mention_admission.py: 10 passed | - |
| 24 | test hygiene: evict MagicMock telegram modules before the real-PTB polling suite | three test cases changed; the fork eviction helper is intact. The file skips here (PTB not importable in this environment) | must run after assembly | tests/plugins/test_telegram_polling_progress_ptb.py: 1 skipped | - |
| 26 | model/provider transitions announce once on the originating chat surface | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_route_change_turn_contract.py: 76 failed, 4 passed<br>tests/gateway/test_model_route_status_delivery.py: 13 failed, 2 passed | 09, 33 |
| 27 | reasoning-effort-only changes announce with symmetric before/after identity | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_route_change_turn_contract.py: 76 failed, 4 passed<br>tests/gateway/test_reinit_recovery_announce.py: 28 passed | 33 |
| 29 | model-provider plugin discovery never runs at import (lazy _PROVIDER_PREFIXES / URL map /  | pricing, reasoning-cap and local-model helpers added; no new import-time discovery | safe by reading, tests green | tests/providers/test_fork_canary_plugin_discovery_not_at_import.py: 2 passed | - |
| 30 | provider-registry generation seam (hermes_cli/provider_seam.py): the nine provider-registr | device-flow, Qwen and Z.ai helpers rewritten; the fork registry.insert_after, pool_state and kimi-oauth edits are intact | safe by reading, tests green | tests/fork_canaries/test_fork_canary_provider_seam.py: 4 passed<br>tests/test_provider_registry_seam.py: 34 passed | - |
| 37 | kanban notify_suppress: withhold the home session's own close echo, incl. Discord threads  | one watcher helper changed; the fork suppress rules are intact | safe by reading, tests green | tests/gateway/test_kanban_notify_suppress.py: 11 passed<br>tests/gateway/test_kanban_notify_suppress_paths.py: 21 passed<br>tests/gateway/test_kanban_home_route.py: 39 passed | - |
| 38 | kanban owner-wake: kanban events give the owning operator session a turn; one wake per eve | as row 37 | must run after assembly | tests/gateway/test_kanban_owner_wake.py: 58 passed, 97 errors | 34 |
| 39 | kanban-wake-contract: one kanban event -> exactly N owner turns across notifier + owner-wa | as row 37 | must run after assembly | tests/fork_canaries/test_fork_canary_kanban_wake_contract.py: 1 failed, 27 errors | 34 |
| 41 | delegation fallback_providers: auto / pinned-child chain contract | config migrations and backends grew by 67 and 20 names; config_home keeps the fork managed-dir handling | must run after assembly | tests/fork_canaries/test_fork_canary_delegation_fallback_contract.py: 1 error | 49 |
| 42 | internal-turn silence: a long reply beside a NO_REPLY line is delivered, not swallowed | fallback sends gained the reply-file path; the fork commentary mark is still set before the send | must run after assembly | tests/gateway/test_response_filters.py: 27 passed<br>tests/gateway/test_gateway_silence_tokens.py: 17 failed, 39 passed<br>tests/gateway/test_stream_consumer_silence.py: 12 failed, 40 passed | 04, 09, 34 |
| 48 | /queue verbs on every surface + /stop holds the queue + /queue run release + bare `rm` lis | the CLI loop mixin keeps the fork parser and run/hold handlers; upstream changed only /steer around them | safe by reading, tests green | tests/fork_canaries/test_fork_canary_queue_contract.py: 33 passed | - |
| 50 | Fork slash shortcuts: /s -> /stop, /st -> /steer, /m -> /model, /r -> /reasoning (plus /q  | the TUI command files keep all four aliases. Upstream retired /sessions in favour of /resume, which the canary still lists; docs/sync/slash-shortcuts.md is out of date | must run after assembly; two follow-ups | tests/fork_canaries/test_fork_canary_short_aliases.py: 1 failed, 24 passed<br>tests/hermes_cli/test_slash_shortcuts_doc.py: 1 failed | - |
| 55 | SessionDB periodic PASSIVE WAL checkpoint runs on its own connection, off SessionDB._lock | store files moved under persistence/sqlite. The registered test path is gone; the same 10 tests are at tests/persistence_sqlite/core/test_wal_checkpoint_strategy.py | safe; registry path to update | tests/hermes_state/test_wal_checkpoint_strategy.py: 10 passed | - |
| 59 | gateway_health._safe_profile caches the active profile name per home key (no realpath per  | one status classifier changed; the fork per-home cache is intact | safe by reading, tests green | tests/monitoring/test_gateway_health_profile_cache.py: 3 passed | - |
| 61 | Discord admission reuses one process-wide PairingStore; split-dir pairing migration runs o | PairingStore gained one method; the once-per-home migration guard is intact | safe by reading, tests green | tests/gateway/test_pairing_store_hotpath.py: 6 passed | - |
| 68 | gateway sends the reply before post-turn hooks (/goal judge, loop tick) run; a goal stoppe | as row 55 for the store; post-turn hook order is in conflicted files (lanes 04, 39, 42) | must run after assembly | tests/gateway/test_post_turn_hooks_after_delivery.py: 5 failed, 8 passed, 16 errors | 34, 39 |
| 69 | a command the busy path would reject (/model, /reasoning, /moa...) sent while /stop is sti | inbound media re-homing added; the wait-for-stop path is in conflicted files | safe by reading, tests green | tests/gateway/test_busy_slash_after_stop.py: 3 passed | - |
| 70 | /stop's durable user-stopped marker reads only the newest message row (get_messages latest | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text | must run after assembly | tests/gateway/test_stop_marker_fast_lookup.py: 1 failed, 1 passed | 05, 12 |
| 72 | mark_user_stopped / clear_user_stopped persist with the single-entry routing UPSERT (_save | 104 session_* files changed; the single-row write is in gateway/session.py (lane 34) | must run after assembly | tests/gateway/test_stop_marker_single_row_write.py: 2 failed | 34 |
| 74 | /model <effort word> (and /m high, /m med --global) sets reasoning effort instead of switc | scratch pruning and home-override storage rewritten in hermes_constants; canonical_reasoning_word and the TUI effort check are intact | safe by reading, tests green | tests/fork_canaries/test_fork_canary_model_effort_typo.py: 66 passed<br>tests/tui_gateway/test_slash_reasoning_live_mirror.py: 16 passed | - |
| 75 | Claude relay lanes replay tool-call arguments in the provider's generated key order (send- | relay accumulator observe() changed only. The key-order switch itself is in conversation_loop (lane 38) | must run after assembly | tests/agent/test_tool_args_key_order.py: 42 failed<br>tests/agent/test_canon_args_memo_parity.py: 1 failed, 11 passed | 38 |
| 76 | the gateway imports every first-party module at boot, before MCP discovery, so a checkout  | the gateway run files gained reconnect, voice, plugin-rewire and idle-exit work; the fork edits in them (platform-aware backoff, wake_kind on the heartbeat, handlers kept during the drain, stale resume-flag sweep, cooldown start at -inf) are all still in the merged text. BROKEN, fixed here: upstream added 11 top-level packages that the preload did not import, and the canary patched a function that moved to gateway/run_runtime_listener.py | must run after assembly | tests/fork_canaries/test_fork_canary_gateway_boot_preload.py: 7 passed<br>tests/gateway/test_boot_preload.py: 13 passed<br>tests/e2e/test_gateway_boot_preload_checkout_move.py: 2 failed | 34 |
| tip77 | tui_gateway/server.py overrides of split-sibling helpers are re-read when upstream changes | 70 TUI siblings changed; the canary compares sibling bodies with the overrides | safe by reading, tests green | tests/fork_canaries/test_fork_canary_tui_server_overrides.py: 1 passed | - |
| tip78 | chats keep the fork's in-process queue while upstream's session authority runs: gateway.ch | run_runtime keeps the fork rule. BROKEN, fixed by lane 04 (and by me, same change): the restart spool refused every message because upstream added a set-valued run field to MessageEvent, so messages sent during a restart were dropped | fixed, then green | tests/gateway/test_chat_queue_in_process_switch.py: 9 passed | - |
| tip81 | gh credential probes skip a gh binary that is fronted by the fleet gh-shim, which refuses  | git_credentials keeps the shim check. BROKEN, fixed here: upstream added a new `gh auth token` caller, hermes_cli/github_pr_preview.py, with no shim check | fixed, then green | tests/hermes_cli/test_gh_shim.py: 6 passed | - |
| tip83 | language servers are capped per host, not per session | workspace and server start rewritten; the host cap in client/servers is intact | safe by reading, tests green | tests/agent/lsp/test_host_cap.py: 8 passed | - |

## Part 2: the 15 rows where only upstream edited the file

| Row | Feature | What upstream changed in the clean-merged files | Result | Tests on the overlay | Waits on lane |
|---|---|---|---|---|---|
| 4 | cron-subagent approval gate reads ContextVar not raw env | approval waits and prompts moved to approval/; approval_context is now a stub. The ContextVar read is in the moved code (lane 13) | must run after assembly | tests/tools/test_cron_subagent_session.py: 1 error | 13, 49 |
| 25 | gateway runtime footer fork fields: provider_model, context_full, reasoning | follow-up acknowledgement and clarify-delivery helpers only; the footer fields are elsewhere | must run after assembly | tests/fork_canaries/test_fork_canary_runtime_footer_fields.py: 17 passed<br>tests/gateway/test_footer_consumer_in_turn.py: 7 passed<br>tests/gateway/test_footer_provider_in_turn_result.py: 3 failed<br>tests/gateway/test_footer_consumer_kwargs_isolated.py: 14 passed | 09 |
| 28 | Claude Code CLI subscription usage caps classify as a quota, not a transport fault | only RelayChatAccumulator.observe changed | safe by reading, tests green | tests/agent/test_claude_cli_usage_cap_classification.py: 24 passed | - |
| 32 | per-turn no-first-byte wall budget across the fallback chain (#1890 933500a32) | as row 28 | must run after assembly | tests/run_agent/test_fallback_wall_budget.py: did not start<br>tests/fork_canaries/test_fork_canary_fallback_recovery.py: 6 failed, 4 passed | 33 |
| 33 | relay deploy-drain sleep is credited against the no-first-byte wall budget (#1894 d4f54eae | auto-recovery ladder gained 23 names and Codex replay 4; neither touches the drain credit, which is in turn_recovery (lane 35) | must run after assembly | tests/run_agent/test_fallback_wall_budget.py: did not start<br>tests/fork_canaries/test_fork_canary_fallback_recovery.py: 6 failed, 4 passed | 33, 35 |
| 34 | same-model wall-budget skip removed; budget cut carries lane/elapsed_s/pool_headers and ba | as row 28 | must run after assembly | tests/agent/test_route_notice_contract.py: 549 passed<br>tests/run_agent/test_fallback_wall_budget.py: did not start<br>tests/fork_canaries/test_fork_canary_fallback_recovery.py: 6 failed, 4 passed | 33 |
| 40 | HTTP-200 refusal floor: banner + route-changes log name the seat, route, and Anthropic sto | as row 28 | must run after assembly | tests/agent/test_fallback_bridge_codes.py: 1 error<br>tests/agent/test_content_policy_refusal_stop_details.py: 3 passed | environment (anthropic SDK not installed) |
| 43 | whatsapp opt-in gate: a display/behaviour key in whatsapp: never auto-enables the adapter; | lock-ownership and served-profile helpers; neither writes platform entries | safe by reading, tests green | tests/fork_canaries/test_fork_canary_plugin_platform_optin.py: 24 passed<br>tests/fork_canaries/test_fork_canary_gateway_state_stale_platforms.py: 8 passed<br>tests/gateway/test_whatsapp_optin_gate.py: 31 passed | - |
| 45 | gateway persists the inbound platform_message_id on the user row (restart backfill / re-de | approval-card settle and clarify delivery only | must run after assembly | tests/gateway/test_persist_user_platform_id_threaded.py: 1 passed, 1 error | 34 |
| 46 | resume-pending guidance consumes the boot scheduler's per-session disposition (auto/always | as row 45 | safe by reading, tests green | tests/gateway/test_resume_inflight_guidance.py: 9 passed | - |
| 49 | fallback banner: one cause record per failover, a timer never becomes the cause; relay sea | as row 28 | must run after assembly | tests/agent/test_fallback_failover_cause.py: 2 failed, 19 passed<br>tests/fork_canaries/test_fork_canary_failover_cause.py: 2 failed, 3 passed | 33 |
| 51 | /goal continuation re-fires only after a turn that changed state (write-class tool call) o | as row 25 | must run after assembly | tests/gateway/test_goal_continuation_turn_effect.py: 29 failed, 10 passed<br>tests/fork_canaries/test_fork_canary_gateway_turn_wiring.py: not in this tree (fork main only) | 39 |
| 52 | turn-lease flush window: an inbound while the previous turn still holds the turn lease (sl | inbound media re-homing only | must run after assembly | tests/gateway/test_turn_lease_flush_window.py: 5 failed, 4 passed<br>tests/fork_canaries/test_fork_canary_gateway_turn_wiring.py: not in this tree (fork main only) | 04, 41 |
| 62 | async-delegation registry: stamp-keyed read cache (shared read-only object, private copy f | worker ledger and git-state hints moved to agent/subagents; the read cache is in lane 06 files | must run after assembly | tests/tools/test_async_delegation_compaction.py: 2 failed, 22 passed | 06 |
| 63 | kanban dispatcher tick hot path: memoised git toplevel/remotes per workspace, stat-keyed b | default-assignee, project-link, respawn-guard and schedule helpers; the tick hot path is in kanban_db files (lanes 21, 26) | must run after assembly | tests/hermes_cli/test_kanban_tick_hotpath.py: not run | - |

The same scan over all of fork main's registry finds 182 rows that touch a clean-merged file upstream changed. I read only the 54 above. The rest are listed in the attachment lane-50-after-assembly.md.

## Follow-ups

FOLLOWUP: agent/voice_turn_route.py line 174 (lane 14) calls steer_user_row(steer_text) without the fork's required agent argument. spoken_steer_row, the mid-turn /steer path in turn_iteration_prep, raises TypeError. Pass agent=agent, and merge the voice flag into the row's display_metadata instead of replacing it, or the gateway record on the row is lost.

FOLLOWUP: gateway/run_turn_prepare.py line 463 calls _resolve_runtime_agent_kwargs(target), but the function in gateway/run.py takes no argument (lane 32). A chat with a channel model override raises TypeError. Add upstream's optional target model to the fork function.

FOLLOWUP: agent/agent_init.py line 1283 on upstream's side passes allow_codex_gpt55_autoraise to _compression_threshold_for_model, which no longer takes it (lane 33). Keep the fork call.

FOLLOWUP: persistence/sqlite/_backend.py needs both CAPABILITY_ATTRIBUTES entries, "delegation_mirror" (lane 06) and "fork" (lane 08). With lane 08's copy alone every store open fails: unknown capability attribute 'delegation_mirror'.

FOLLOWUP: tools/openrouter_client.py must be kept, not deleted (lane 49). tools/mixture_of_agents_tool.py imports it and upstream has no replacement.

FOLLOWUP: gateway/session.py needs `_seed_chat_model_pins(entries)` (lane 34). gateway/session_persistence.py calls it on every load, but session.py only has `_seed_chat_model_pins_locked`. Every session load fails without it.

FOLLOWUP: tools/delegate_detached.py lines 616 and 645 (lane 49) import restart_safe_gateway_child_argv from terminal_backends.process_registry. It is in gateway/systemd_scope.py.

FOLLOWUP: tools/terminal_tool.py line 146 (lane 37) imports _EXECUTOR_DEADLINE_MARGIN_S from terminal_backends.process_registry, which lane 27's final branch does not define.

FOLLOWUP: gateway/kanban_watchers.py line 268 (lane 12) imports stat_db_file_identity from hermes_state_common. It is in persistence.sqlite._state.common.

FOLLOWUP: tests/agent/test_run_agent.py must come from upstream (lane 33). The fork deleted it, but about 30 upstream test files import its helpers.

FOLLOWUP: tests/gateway/test_stop_ends_background_delegations.py must come from upstream (lane 06). tests/gateway/test_stop_kills_chat_processes.py imports it.

FOLLOWUP: agent/subagents/background.py needs _update_delivery and _sync_completion, or their tests need the new names (lane 06): test_admitted_completion_sweep.py, test_async_delegation_compaction.py.

FOLLOWUP: tests/gateway/test_claim_cancel_not_orphaned.py, tests/gateway/test_loop_until_judge_after_delivery.py and tests/fork_canaries/test_fork_canary_goal_loop_gc.py: lane 39 wrote `from hermes_cli.goals.manager import manager as goals, loops`, which cannot import. Use `from hermes_cli.goals import manager as goals` and `from hermes_cli import loops`.

FOLLOWUP: Files changed by two lanes with different content; the assembler must merge them: tests/_fixtures/provider_registry_isolation.py (02, 20), session_rules/automation.py (03, 39), persistence/sqlite/conversation/sessions.py (11, 44), agent/fallback_wiring.py (14, 33), agent/shell_hooks_batch.py (37, 48), tests/gateway/test_goal_idle_wake_off_loop.py (06, 39), tests/gateway/test_completion_silence_hint.py (27, 39), tests/tools/test_rail_preflight.py (16, 17), tests/terminal_backends/test_local_shell_init.py, tests/tools/test_terminal_guard_local_script_read.py and tests/tools/test_terminal_home_deletion_guard.py (27, 37).

FOLLOWUP: docs/sync/slash-shortcuts.md is generated: run scripts/dump_slash_shortcuts.py after assembly.

FOLLOWUP: docs/sync/fork-features.json row 55 needs the test path tests/persistence_sqlite/core/test_wal_checkpoint_strategy.py; rows 2, 3, 4, 7, 41, 42, 51, 55, 61, 62, 68, 72 and 73 name product paths that moved.

FOLLOWUP: tests/gateway/test_no_sync_syscalls_on_event_loop.py: six baseline entries no longer matched on the overlay. Shrink the list on the assembled tree, not before: conflicted files decide it.

FOLLOWUP: tests/cron/test_cron_script_exit_house_page.py and tests/cron/test_cron_host_down_gate.py: the failure page uses upstream wording on the overlay ("Cron 'x' failed: its script or monitor source did not finish"). Lanes 19 and 30: check the fork house format was kept.

NO-GUARD: plugins/platforms/raft/adapter.py line 471 builds an internal wake without wake_kind. It did so on the fork too, and the producer test scans only gateway/.

NO-GUARD: evals/gateway_status_render/inflight_delegate_canary.py, tools/dev_probes/boomerang_v2_p2_live.py and docs/boomerang-v2/evidence/qa-output/inv1_probe.py are hand-run scripts with no test. Checked by compile and name lookup only.

OPERATOR-DECISION: upstream retired /sessions (it now points to /resume), but tests/fork_canaries/test_fork_canary_short_aliases.py still lists it as a command. Proposal: accept the retirement and drop "sessions" from the canary list.

OPERATOR-DECISION: eight new upstream platform coroutines can reach a blocking file write on the event loop (email x2, matrix, telegram x4, whatsapp), so tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py is red. I did not add them to the baseline. Five go through the log-hash salt, which is probably created once per process (not checked). Proposal: baseline them with a card, or move the writes off the loop.

## Checks that need no import

- The Python files in this branch have no conflict marker, compile, and define no name twice in a scope. An undefined-name check over them finds nothing.
- Function names compared with the fork copy: five are gone, all removed by upstream: _keep_imported_model (hermes_cli/setup_quick.py), and four in tests (_close_store_db, _FakeStatusAdapter, test_model_global_persists_when_config_has_flat_string_model, test_uninterrupted_zero_api_calls_surfaces_retry_hint). is_interrupted_tool_result in agent/replay_cleanup.py is now an import from session_rules.
- The undefined-name check also ran over the clean-merged Python files that both sides changed. That is how the lost imports above were found.
- Every from-import and every plain function call was compared with its target on the overlay. The misses that are not explained by a file lanes 33 and 38 had yet to push are the follow-ups above.

