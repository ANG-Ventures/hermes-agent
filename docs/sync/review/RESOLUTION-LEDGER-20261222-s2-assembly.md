# Slice 2 assembly ledger (card t_5d8a6cc1)

Ours 387f58d33da3, theirs 2bd378ed1b8d (v0.23.0). Lane ids are `lane:line` in `ledger-20261222-s2/lane-NN.md`.

## Step 4: follow-ups

| id | follow-up | status | how |
|---|---|---|---|
| 01:62 | agent/client_lifecycle.py (lane 20) needs its two `hermes_cli.copilot_auth` imports gone (`_apply_copilot_token`, `_try_refresh_copilot_client_credent | already satisfied | lane 20 removed both imports; grep for copilot_auth in agent/ hermes_cli/ tools/ gateway/ gives 0 |
| 01:63 | hermes_cli/model_setup_flows.py and hermes_cli/models.py (lane 10) need their `hermes_cli.copilot_auth` imports gone (3 sites). | already satisfied | lane 10; same grep |
| 01:64 | agent/agent_runtime_helpers.py line 105 (lane 20) still names the deleted `setup_choose` tool. Registry row 77 names no deleted path. | already satisfied | lane 20; the name is left only in a metrics list of old tool names |
| 01:65 | tools/browser_use_cli.py and the fork browser modules (lane 02): `browser.backend` unset means Browser Use mode whenever browser-harness is importable | already satisfied | lane 02 (`is_browser_use_cli_mode` reads an explicit backend only); test added: tests/tools/test_builtin_browser_offered_by_default.py |
| 01:66 | tests/fixtures/resolution_allowlist.json (this lane's file): if lane 02 restores fork browser modules that hold a bare which() (`_chromium_installed`, | applied | rows for the restored bare which() sites; tests/test_managed_runtime_resolution.py |
| 01:67 | tools/set_theme_tool.py needs "the Hermes desktop app" changed to "the desktop app" in its description (fork brand lint, tests/tools/test_tool_descrip | applied | set_theme and manage_catalog texts; test_tool_description_brand_leak.py passes |
| 01:68 | the fork tools session_model and skill_search need a shorter first sentence: upstream's test_builtin_catalog_lines_are_whole_first_sentences flags bot | applied | first sentences shortened; test_tool_search.py passes |
| 01:69 | gateway stop paths (lanes 03, 04, 11): keep the fork rule that /stop leaves background units running (t_8c4608e6); upstream's /stop ends them. | already satisfied | lanes 03, 04 and 11 kept it; tests/gateway/test_stop_keeps_background_delegations.py |
| 01:70 | tests/fixtures/prompt_surface/** pins upstream's tool surface with browser_exec; regenerate or re-pin at assembly. | applied | snapshot regenerated with scripts/ci/prompt_surface.py |
| 01:71 | hermes_cli/github_api.py `_gh_cli_token` runs `gh auth token` without the gh-shim check. It did so before this slice too. | applied | shim check added to github_api._gh_cli_token |
| 01:72 | docs/sync/fork-features.json has no row for the gh-shim check, the ACP refusal marker or the LSP host cap. | applied | three registry rows added |
| 02:69 | pm/packages.py needs the fork's agent-browser recipe back, with its pm/lock.json entry and the agent-browser parts of pm/cli.py, pm/install.py and pm/ | applied | recipe, lock entry and tests restored; proven on a clean store: agent-browser 0.26.0 installed, ran `--version`, and the tool found it |
| 02:70 | toolsets.py (lane 01) needs the fork's browser names kept in the core list (10 browser_* tools, browser_lease_release, 5 browser_vault_*), and must no | already satisfied | lane 01; read in toolsets.py |
| 02:71 | model_tools.py (lane 01) needs the fork's browser rewriters back: _rewrite_browser_navigate, the browser_type and browser_vault_list / browser_vault_f | already satisfied | lane 01; read in model_tools.py |
| 02:72 | hermes_cli/config_migrations_browser.py (no lane) needs steps to be no-ops on fork configs (R1): keep browser.backend and browser.camofox, do not move | applied | from lane-12-unowned.patch (FORK_KEEPS_BROWSER_TOOLS), with its test |
| 02:73 | hermes_cli/config_defaults.py (lane 12) needs browser.backend (empty, meaning the built-in tools) and the browser.camofox section kept; hermes_cli/cli | already satisfied | lane 12 kept both keys; camofox defaults restored in cli_config_load.py |
| 02:74 | agent/chat_completion_helpers.py (lane 20) cleanup_task_resources reads headed mode from browser.headed only; it must also honour AGENT_BROWSER_HEADED | already satisfied | lane 20 reads tools.browser_tool_cloud._is_headed_mode |
| 02:75 | hermes_cli/tools_config.py (lane 01), tools_config_providers.py, tools_config_post_setup.py, nous_subscription.py, setup_summary.py, doctor_tools.py,  | applied | agent-browser picker row and post-setup hook restored, availability checks repaired; tests/hermes_cli/test_tools_picker_agent_browser.py |
| 02:76 | tests/cli/test_chrome_launcher_keychain_guard.py (no lane) fails on tools/browser_launcher.py, which passes the two flags through constants and leaves | applied | the test skips the text scan for browser_launcher.py and pins its real argv instead |
| 02:77 | tests/tools/test_browser_vault_plugin_isolation.py, tests/tools/test_bot_desktop_browser_fence.py and tests/tools/test_browser_cdp_tool.py (no lane) c | applied | repointed at the fork's five vault tools; the fork's own lease cases kept in test_builtin_browser_bot_desktop_fence.py |
| 02:78 | about 20 tests/tools/test_browser_*.py files merged to upstream's version and now test only the new session modules (cleanup, cdp_override, headed_mod | applied | fork copies restored as tests/tools/test_builtin_browser_*.py; the cdp copy dropped (it patched a retired seam, upstream's copy covers the merged guard) |
| 02:79 | tools/web_tools_truncate.py (lane 07), plugins/web/firecrawl/provider.py, agent/file_safety.py and the locales tips lost hints that name browser_navig | applied | firecrawl and file_safety texts, and eight tips in 17 locales, back to the fork's tools; web_tools_truncate says "open it in the browser" |
| 03:113 | gateway/run_turn_prepare.py (lane 04) needs the fork contract of `_resolve_turn_agent_config` (`service_tier=`, `origin=`, `reasoning_config=`, and `r | already satisfied | lane 04; signature read, and run_sync tests pass |
| 03:114 | gateway/response_filters.py (lane 04) needs both sides' helpers and only one `strip_trailing_silence_marker`, the fork's strict one. In the staged tre | already satisfied | lane 04; one definition, the strict one |
| 03:115 | gateway/run_config_loaders.py (lane 04) needs to keep `provider_routing_agent_kwargs`. session_execution.py now imports it. | already satisfied | lane 04 |
| 03:116 | gateway/run.py (lane 09) needs `_persist_active_agents` removed. The copy there hides the merged one in run_agent_cache.py. `_dispatch_runtime_status_ | already satisfied | lane 09 |
| 03:117 | gateway/session.py (lane 09) needs upstream's three-state `set_session_yolo`. run_agent_cache.py now passes None. | already satisfied | lane 09 |
| 03:118 | gateway/session_messaging_picks.py needs `runner._model_switch_lock(runner._model_switch_lock_key(live.source))`. It calls the fork's per-session lock | applied | the lock takes its key |
| 03:119 | locales/*.yaml need the fork-only keys kept, among them gateway.merge.*, gateway.redo.*, gateway.undo.*, gateway.compress.*, gateway.fast.route_*, gat | applied | fork-only keys restored in the locales |
| 03:120 | gateway/run_inbound.py (lane 11), hermes_cli/commands_platforms.py and tui_gateway/methods_tools.py need the `initiate-setup` entries removed. Its han | applied | entries removed (run_inbound.py by lane 11) |
| 03:121 | tests/gateway/test_inflight_tool_status.py, test_midturn_reconnect_probe.py, test_progress_bubble_reconnect.py and test_wake_progress_header.py need t | applied | four files patch gateway.run_turn_progress |
| 04:125 | gateway/run_turn_runner.py (lane 03) needs four things. (a) Upstream's API request tier writes `runner._service_tier = tier`; that slot is no longer r | applied | (a) turn-local tier, (b) is_machinery_display_kind, (c) mute_interim_messages on the turn context, (d) read; test_wake_chrome_alerts_mute.py |
| 04:126 | agent/conversation_compression.py and agent/compression_facade.py (lane 23) need to accept both `trigger` and `trigger_reason`; the hygiene call passe | already satisfied | lane 23 accepts both keywords |
| 04:127 | gateway/run.py (lane 09) needs both keywords on the codex hygiene `_compress_context` call (conflict hunk near line 257): `trigger="gateway_hygiene",  | already satisfied | lane 09 |
| 04:128 | gateway/run_busy.py (lane 11) needs to keep `_defer_past_exhaustion_reset` and `_take_wake_admitted_before_drain`, which run_turn.py calls. `_merge_le | already satisfied | lane 11 kept both; the two helpers without callers stay in run_busy.py |
| 04:129 | gateway/stream_consumer.py (lane 03) needs the fork's `strip_trailing_silence_marker` config gate kept; `_build_stream_consumer_config` still passes i | already satisfied | lane 03 |
| 04:130 | tests/agent/test_compaction_attribution_lint.py needs `gateway/run_turn_hygiene.py` in CALLER_FILES (the call left run_turn.py, so the lint no longer  | applied | test or registry edited as asked |
| 04:131 | tests/agent/test_relay_lane_quota_store_lint.py needs the `failure_cooldown_seconds` row keyed to `gateway/run_turn_hygiene.py`. | applied | test or registry edited as asked |
| 04:132 | tests/gateway/test_c3_followup_t_7da6cadf.py needs to read `run_turn_hygiene.py` for `_build_hyg_agent`. | applied | test or registry edited as asked |
| 04:133 | tests/gateway/test_inbound_record.py needs to read `run_turn_persistence.py` as well for the third user-row site. | applied | test or registry edited as asked |
| 04:134 | tests/hermes_cli/test_agent_host_shell_hook_coverage.py needs `gateway/run_background.py` and `gateway/run_turn_hygiene.py` in place of `gateway/run_t | applied | test or registry edited as asked |
| 04:135 | tests/gateway/test_goal_incomplete_backoff.py and tests/gateway/test_goal_status_delivery_dedupe.py need to patch `gateway.run_turn_persistence.diagno | applied | test or registry edited as asked |
| 04:136 | tests/gateway/test_local_viewer_events_turn.py needs its fallback-roster test to give the turn context a `source` and the runner a `_fallback_baseline | applied | test or registry edited as asked |
| 04:137 | docs/sync/fork-features.json needs row 25's `call_site` moved to `gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_runtime_footer_li | applied | test or registry edited as asked |
| 05:29 | gateway/run_bootstrap.py (lane 09) needs `_unclean_exit = await record_startup_async()` in place of the sync `record_startup()`. The kill-attribution  | applied | in another form: the sync record_startup() runs through asyncio.to_thread, because upstream's own test patches the sync name. The loop is not blocked, which is what the line asks for |
| 05:30 | gateway/run_bootstrap.py (lane 09) needs the fork's `_wake_handler` and `request_handlers={"wake": _wake_handler}` carried into `_start_gateway_start_ | already satisfied | lane 09 carries the wake verb; test_control_socket_wake.py sends over the real socket |
| 05:31 | plugins/model-providers/kimi-coding/__init__.py (no lane, merged clean) line 98 still calls `get_version_info()`, whose import upstream replaced with  | applied | same fix as 10:46 |
| 05:32 | tests/hermes_cli/test_gateway_service_foreign_definition_guard.py (no lane) lines 165 and 228 patch `gateway_cli._refuse_temp_home_service_write`, whi | applied | patched hermes_cli.gateway_service_owner |
| 05:33 | tests/cron/test_store_pair.py (no lane) lines 246, 427 and 739 patch `gw.ensure_gateway_service`, which moved. Patch `hermes_cli.gateway_setup_service | applied | patched hermes_cli.gateway_setup_service |
| 06:59 | `tests/fork_canaries/test_fork_canary_tui_server_overrides.py` needs three new digests (same value on Python 3.11, 3.13 and 3.14): `compute_host_bridg | applied | three digests recorded |
| 06:60 | `hermes_cli/cli_enter_burst.py` needs `float("-inf")` instead of `0.0` as the two `_tui_last_text_change` fallbacks (fork behaviour; matters only in t | applied | -inf fallbacks |
| 06:61 | other lanes must keep these fork names, which this lane's files or the other `tui_gateway` files import: | already satisfied | all names present; read by grep in the five lanes' files |
| 06:67 | `tests/tui_gateway/test_kanban_notify_poller.py` has a stub `accept(rid, sid, sess, text)` without `**kwargs`. Once it takes them, pass `report_owners | applied | stub takes **kwargs; the kanban poll passes report_ownership_refusal=False |
| 06:68 | `tui_gateway/methods_browser.py` (lane 02) merged clean to upstream's version, which has no `browser.manage` `use` action. Under R1 the fork keeps its | applied | `/browser use` restored in methods_tools.py, its contract, the TUI command and the locales; connect and disconnect reach the built-in tools through the live override |
| 06:69 | `hermes_cli/web_server_app.py::http_lifespan` (the web app served inside the gateway) does not install the `serve` checkout hold. I did not check whet | already satisfied | checked: a turn from the web app inside the gateway goes through runner._handle_message, which takes the gateway's own hold (gateway/run_inbound.py) |
| 07:108 | tools/skill_search.py needs `st._find_all_skills(` -> `st.find_all_skills(` (line 386) and `st._skill_search_dirs()` -> `st.skill_search_dirs()` (line | applied | plus a test that calls the real tool |
| 07:109 | tests/tools/test_skill_manage_library_fallback.py needs `"_skill_search_dirs"` -> `"skill_search_dirs"` at lines 139, 157, 220 and 235. | applied | test repointed |
| 07:110 | tests/tools/test_skill_search.py needs `st._find_all_skills()` -> `st.find_all_skills()` at lines 597, 946 and 947. | applied | test repointed |
| 07:111 | tests/tools/test_web_keyed_fallbacks.py extract tests must patch `tools.web_tools_extract` instead of `web_tools`: `_rescue_extract` at lines 76, 91 a | applied | test repointed |
| 07:112 | tests/tools/test_web_extract_budget.py line 265: patch `tools.web_tools_extract._rescue_eligible`. | applied | test repointed |
| 07:113 | tests/tools/test_web_extract_local_pdf.py line 187: patch `_rescue_eligible` on `tools.web_tools_extract`. | applied | test repointed |
| 07:114 | tests/tools/test_web_extract_timeout.py take upstream's copy: lines 38-40 go back to patching `wte`. | applied | test repointed |
| 07:115 | tests/fixtures/prompt_surface/tools/*.json regenerate with scripts/ci/prompt_surface.py at assembly. At least text_to_speech.json and skill_manage.jso | applied | same as 01:70 |
| 08:59 | tools/process_registry.py (lane 15) needs `spawn_local` to accept BOTH `durable_output` (fork) and `restore_login_path` (upstream), and must keep the  | already satisfied | lane 15; test added: tests/tools/test_terminal_background_real_local.py starts a real command |
| 08:60 | names this lane imports that exist on one side only. agent/tool_dispatch_helpers.py (lane 01) keeps fork `EXECUTE_CODE_UNTRUSTED_KEY`; cron/lifecycle_ | already satisfied | lanes 01, 22 and 23; names read |
| 08:61 | tests/hermes_cli/test_terminal_limits_config.py needs the `_disk_warning_gb` / `DISK_USAGE_WARNING_THRESHOLD_GB` / `disk_warning_gb` assertions remove | applied | key dropped by lane 12, assertions removed |
| 08:62 | tests/gateway/test_completion_silence_hint.py line 169 needs `"process(action"` changed to `"process_manage(action"`. The rule it pins is kept; only t | applied |  |
| 09:49 | `gateway/stuck_loop_counts.py` (no lane) has no caller after this merge. Delete it, or leave it for upstream's sake. | not applicable | kept for upstream's sake: tests/gateway/test_stuck_loop.py imports it, and the fork runner has its own copy |
| 09:50 | `hermes_cli/process_bootstrap.py` (no lane) needs `config_exists(config_path)` in place of `config_path.exists()` in `load_and_bridge_config`. Upstrea | applied |  |
| 09:51 | `tests/gateway/test_stderr_log_handler_off_loop.py` (no lane) needs `RUN_PY` pointed at `gateway/run_bootstrap.py`. It reads the source for the queued | applied |  |
| 10:44 | hermes_cli/auth_plugin_providers.py needs `_insert_row` to call `registry.insert_after(after, pconfig)` in place of `registry.clear()` + `registry.upd | applied | registry.insert_after |
| 10:46 | plugins/model-providers/kimi-coding/__init__.py line 98 needs `LazyHeaders({... "User-Agent": lambda: hermes_user_agent("HermesAgent")})` for the kimi | applied | lazy headers form |
| 10:48 | hermes_state_dbfile.py line 414 needs `import weakref` (clean merge, undefined name). | applied | import added |
| 10:50 | hermes_cli/cli_init_mixin.py line 475 uses an undefined name `e` (clean merge). | already satisfied | `e` is bound there: the closure runs inside the except block |
| 10:52 | agent/client_lifecycle.py still names `copilot_default_headers`, which left hermes_cli/models.py with Copilot (lane 20). | already satisfied | lane 20 |
| 10:54 | providers/__init__.py (lane 17): it must keep both the fork seam facades and upstream `_PROFILES_BY_MODULE` / `_register`; user plugins fail to load w | already satisfied | lane 17; both present |
| 10:56 | tests/hermes_cli/test_model_registry_placeholder_catalog.py calls `update_provider_cache_entry`, deleted upstream. The behaviour is kept in `models._s | applied | test edited as asked |
| 10:58 | tests/hermes_cli/test_kanban_read_startup.py lines 162-163 pin `codex_oauth_user_agent` / `CODEX_OAUTH_USER_AGENT`; pin `hermes_user_agent()` instead. | applied | test edited as asked |
| 10:60 | tests/agent/test_gpt62_astra_call_sites.py lines 216-224 import `_github_reasoning_efforts_for_model_id`, deleted with Copilot; drop those two tests. | applied | test edited as asked |
| 10:62 | tests/hermes_cli/test_model_cache_plugin_fingerprint.py `test_providers_outside_the_generic_probe_keep_file_mtimes` uses the deleted Copilot provider  | applied | test edited as asked |
| 10:64 | tests/providers/test_registry_home_scope.py fixture restores with `PROVIDER_REGISTRY.clear()`, which the seam refuses; save `provider_seam.current()`  | applied | test edited as asked |
| 10:66 | tests/test_provider_registry_seam.py `test_t5_...` compares raw storage with a facade read; it fails when it is the first read in the process, on the  | applied | test edited as asked |
| 10:68 | NEW TEST offered, not committed because it is outside this lane: test_seam_per_home_catalogs.py (4 tests for the composition in auth.py and models.py) | applied | committed as tests/hermes_cli/test_seam_per_home_catalogs.py |
| 11:56 | gateway/platforms/base.py (lane 13) needs `_shared_runtime_owns_input` to return False when `gateway.run_busy.chat_queue_in_process(runner, event.sour | applied | switch wired, default on; tests/gateway/test_chat_queue_in_process_switch.py |
| 11:57 | gateway/run_runtime_init.py (lane 09) needs `_init_runtime_settings` to set `self.chat_queue_in_process` (a bool) per OPERATOR-DECISION 1. | applied | switch wired, default on; tests/gateway/test_chat_queue_in_process_switch.py |
| 11:58 | gateway/wake.py (lane 03) needs `deliver_wake` to skip `admit_route_wake` when `chat_queue_in_process(runner, source)`; the fork's `wake_kind` and car | applied | switch wired, default on; tests/gateway/test_chat_queue_in_process_switch.py |
| 11:59 | gateway/run_plugin_injection.py (no lane) needs `_admit_plugin_injection` to return None when `chat_queue_in_process(self, source)`. | applied | switch wired, default on; tests/gateway/test_chat_queue_in_process_switch.py |
| 11:60 | gateway/run_turn.py (lane 04) should keep the fork side of its two conflict hunks around `_merge_leftover_steer` (staged line 4709) and `_requeue_at_d | already satisfied | lane 04 kept the fork side |
| 11:61 | gateway/run_turn.py (lane 04) `_resolve_async_delegation_session` callers must pass the proven session id and completion ids, as run_turn_prepare.py l | already satisfied | lane 04; call sites read |
| 11:62 | gateway/slash_commands.py (lane 03) `_hm_cmd_initiate_setup` has no caller now. | applied | handler removed |
| 11:63 | tests/gateway/test_voice_stt_transient_retry.py (lines 45, 231), tests/gateway/test_voice_stt_provider_envelopes.py (38) and tests/discord/test_restar | applied | test edited as asked |
| 11:64 | tests/tools/test_session_model_mid_turn_steer.py line 220 must await `_busy_enqueue_prompt`, which is a coroutine now. | applied | test edited as asked |
| 11:65 | tests/gateway/test_unviewed_completion_notes.py lines 186 and 228 patch `_settle_durable_claim` with a plain function; it is a coroutine on the fork,  | applied | test edited as asked |
| 11:66 | tests/gateway/test_async_delegation_session_binding.py (lane 15): `test_process_child_pin_cannot_take_over_human_route`, `test_kanban_wake_dropped_by_ | applied | test edited as asked |
| 11:67 | tests/gateway/test_no_sync_fs_walk_on_loop.py lines 79 to 81 name `gateway/run_notifications.py` for `_watch_update_progress` and `_send_update_notifi | applied | test edited as asked |
| 12:85 | hermes_cli/config_migrations_browser.py needs the R1 no-op for step 52 (in the patch, with a test). | applied | patch |
| 12:86 | tools/process_registry_wait_policy.py needs its code fallback set to False. It reads the user config without defaults, so `config_defaults.py` alone h | applied | patch |
| 12:87 | hermes_cli/cli_tui_runtime_mixin.py needs its `_show_browser_backend_notice()` call back (in the patch). | applied | patch |
| 12:88 | locales/*.yaml need the fork's `/browser use` keys back: status_browser_use, status_browser_use_note, status_chrome, status_use_off_hint, usage_use, u | applied | ten keys in 17 locales; the claim that the files were still in conflict was not true after the pre-pass |
| 12:89 | tools/delegate_tool_config.py (lane 15) needs `gateway_delegation_inline` to fall back to "background", not "auto". Same reason as 2: checked with an  | already satisfied | lane 15 |
| 12:90 | hermes_state_messages.py (lane 21) must keep `require_user_role` on `rewind_to_message`, or half-turn undo fails. | already satisfied | lane 21 |
| 13:47 | plugins/platforms/whatsapp/gateway_env.py (no lane, new upstream file) needs the fork's WHATSAPP_ENABLED opt-out rule. The fork kept it in config_env. | already satisfied | the lane's version is in the file; the opt-out test runs nine values |
| 13:48 | tests/gateway/test_artifact_transport_off_loop.py (no lane, merged clean) should be deleted. It tests the browser-control artifact handlers, which ups | applied | deleted |
| 13:49 | gateway.status.release_scoped_lock is gone: upstream moved it to gateway/status_scoped_locks.py, and base.py now imports it from there. These tests (n | applied |  |
| 13:50 | tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py (no lane): on the staged tree its scanner reports one new site, google_chat dispatch_ht | applied | google_chat write moved off the loop. The feishu row stays: the scanner finds that write again on the assembled tree |
| 13:51 | tests/gateway/test_no_sync_syscalls_on_event_loop.py (no lane): the PER_MESSAGE_BASELINE row for gateway/platforms/qqbot/adapter.py needs the new path | applied | the resolve now shows in adapter.py and in upstream's send.py; both rows listed |
| 13:52 | docs/sync/fork-features.json (no lane): the path gateway/platforms/yuanbao.py is now plugins/platforms/yuanbao/adapter.py. | applied |  |
| 13:53 | ruff: the extra_edits tests have 14 findings under upstream's ruff.toml (test_person_first_pick_paths.py, test_shutdown_pending_flush_off_loop.py, tes | not applicable | the blocking lint uses the fork's rules again (16:82), and those files pass it |
| 14:52 | .github/workflows/ci.yaml (lane 18) must pass both `hosted_os` and `commit` to bootstrap-installer.yml. All other callees in this lane accept `commit` | already satisfied | lane 18 |
| 14:53 | .github/workflows/archive-inputs.yml needs `archive-inputs` back to ubuntu-24.04 (merged clean with a Blacksmith label). | applied | label or trigger set as asked |
| 14:54 | .github/workflows/bootstrap-installer-build.yml needs `windows-x64` back to windows-latest and `macos-arm64` back to macos-latest (merged clean with B | applied | label or trigger set as asked |
| 14:55 | .github/workflows/canary-release.yml needs `tag` and `prune` back to ubuntu-24.04 (merged clean with Blacksmith labels). | applied | label or trigger set as asked |
| 14:56 | .github/workflows/install-e2e-macos-run.yml needs line 104 (`runner:`) and `gui-e2e` (line 115) back to macos-latest (merged clean with Blacksmith lab | applied | label or trigger set as asked |
| 14:57 | .github/workflows/install-e2e-red.yml needs `track` back to ubuntu-latest (merged clean with a Blacksmith label). | applied | label or trigger set as asked |
| 14:58 | .github/workflows/skills-index-freshness.yml needs `check-freshness` back to ubuntu-latest and the new job `check-catalog-cors` on ubuntu-latest (merg | applied | label or trigger set as asked |
| 14:59 | .github/workflows/stable-release.yml needs `admit`, `transitions-darwin-arm64`, `transitions-win32`, `candidate-manifest`, `bootstrap-version`, `accep | applied | label or trigger set as asked |
| 14:60 | .github/workflows/blob-size-check.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes its  | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:61 | .github/workflows/catalog-tests.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes its jo | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:62 | .github/workflows/prompt-surface-diff.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes  | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:63 | .github/workflows/remote-backends.yml is new and call-only on a Blacksmith label. R5: a runner variable whose pool has docker (check its steps; ci-pri | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:64 | .github/workflows/docs-search-monitor.yml is new, on ubuntu-latest, and starts itself (`schedule`, `workflow_run`). R5: keep workflow_dispatch only. I | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:65 | .github/workflows/windows-desktop-attach-e2e.yml is new, starts on `push` to wine2e-desktop/** and names a Blacksmith Windows label. R5: workflow_disp | applied | start-by-hand only, runner variable, not called by ci.yaml |
| 14:66 | clean-merged files that name a hosted label unchanged from the fork tip, no edit needed: attribution-merge-group.yml, cancel-superseded-pr-ci.yml, ci- | not applicable | no edit asked |
| 14:67 | .github/workflows/stable-release-publication.yml `reconcile` moved from ubuntu-24.04 to ubuntu-latest in a clean merge (upstream's manifest-list fix). | not applicable | no edit asked |
| 14:68 | tests/ci/test_stable_release_commit_threading.py checks only checkouts whose action name starts with `actions/checkout`, so it skips every `useblacksm | applied | both checkout names; 80 uses at 25227e61ff9d and 1 at 75c49b6ed30c, all 40-hex pins |
| 14:69 | at assembly, once ci.yaml, tests.yml and js-tests.yml have no markers, run scripts/ci_runner_label_lint.py and scripts/lints/public-workflow-allowlist | applied | label lint: 72 workflows, 0 unservable; allowlist lint: 0 findings; blacksmith-N labels are left only in .github/actionlint.yaml, a list of label names |
| 15:48 | hermes_cli/config_defaults.py (lane 12) needs `delegation.gateway_mode: "background"` (line 1659 in the staged file) and `terminal.process_wait_auto_n | already satisfied | lane 12 |
| 15:49 | cli-config.yaml.example line 538 shows `process_wait_auto_notify: true`; it should be false or commented out. | applied |  |
| 15:50 | website/docs/user-guide/features/delegation.md (lane 16), website/docs/user-guide/configuration.md and website/docs/user-guide/features/tools.md descr | applied |  |
| 15:51 | tests/gateway/test_gateway_delegation_mode.py and tests/tools/test_process_wait_auto_notify.py (no lane) pin upstream's defaults. The cases that leave | applied | explicit values |
| 15:52 | tests/tools/test_delegation_route_fields.py (no lane) captures children by patching `tools.delegate_tool._run_batch`, which the fork's path does not c | applied | children captured at _run_single_child |
| 15:53 | tools/terminal_tool.py (lane 08) must keep the fork's `release_delegate_shell_scope`; `delegate_tool.py` imports it when a child ends. | already satisfied | lane 08 |
| 16:76 | tests/test_run_tests_parallel_timeout_verdict.py needs line 280 changed from `assert "where no tests ran" in proc.stdout` to `assert "FAILED AT IMPORT | applied |  |
| 16:77 | .github/workflows/tests.yml must keep the fork matrix wiring (arm, blacksmith, last-n, per-slice runs-on, ptb selector): 8 workflow-contract tests in  | already satisfied | lane 18 |
| 16:78 | scripts/run_tests_launch.py: the runner reads the private `_ForkedPytest._out` path to detect a silent hang under the fork server. If upstream renames | not applicable | a remark, no edit asked |
| 16:79 | cron/jobs.py (lane 22) must keep BOTH the fork half-tick re-arm (`_next_interval_slot`) and upstream extra fires (`cron/extra_fire.py`); the merged so | already satisfied | lane 22; both present |
| 16:80 | hermes_cli/config.py (lane 12): test_config_roundtrip_properties.py injects read faults at `utils.fast_safe_load`; config reads must go through it. | already satisfied | lane 12 |
| 16:81 | website/docs/reference/slash-commands.md says `/queue move` is refused for prompts the gateway holds (upstream) and works on every platform (fork). Wh | NOT DONE | the page says `/queue move` is refused for prompts the gateway holds. With `chat_queue_in_process` on (the ruling) chat prompts are in the fork queue, where move works; one sentence of docs is stale for that case |
| 16:82 | ruff.toml: the assembler must restore what pyproject.toml loses (list below). | applied | the blocking job runs `ruff check --config pyproject.toml .`: all the fork's rules and exemptions hold again. A bare `ruff check` reads upstream's ruff.toml and shows about 7,000 findings in fork files |
| 16:83 | uv.lock: regenerate with the pinned uv 0.13.5. uv 0.13.0 fails on upstream's own pyproject too (sherpa-onnx-core has no android wheel). | applied | uv 0.13.5, 356 packages |
| 17:31 | 12 upstream tests (no lane) do `monkeypatch.setattr(providers, "_PROVIDER_LIST_CACHE", None)`, which raises AttributeError: the fork keeps that memo o | applied | tests/provider_generation.py saves and restores the seam generation |
| 17:32 | 9 upstream tests (no lane) assign `providers._PROVIDER_LIST_CACHE = None`. It does not raise, but it creates the attribute and can turn test_provider_ | applied | tests/provider_generation.py saves and restores the seam generation |
| 17:33 | tests/agent/test_auxiliary_named_custom_providers.py (no lane) test_main_resolves_plugin_provider_alias removes registry rows in teardown and hits `Ty | applied | tests/provider_generation.py saves and restores the seam generation |
| 17:34 | tests/agent/test_token_memo_lru_budget.py (no lane) counts calls of `_estimate_message_tokens_without_images`, which the fork's dense/sparse estimator | applied | test edited as asked |
| 17:35 | tests/agent/test_preserved_thinking_flag.py (no lane) has two fork assertions upstream's contract changed: test_binding_controls_never_sent_without_ad | applied | test edited as asked |
| 17:36 | tests/agent/test_aux_cache_isolation.py (TestRuntimeMainIsolation) and tests/agent/test_fallback_syncs_aux_runtime.py (no lane) read `_RUNTIME_MAIN_PR | applied | test edited as asked |
| 17:37 | tests/agent/test_aux_resolver_api_mode.py (no lane) stubs a profile as a SimpleNamespace without `name`, `ambient_credentials`, `auth_type` or `env_va | applied | test edited as asked |
| 17:38 | tests/agent/test_invalid_context_length_warning.py (no lane) line 21 patches `agent.agent_init.query_ollama_num_ctx`, which moved. Patch `agent.agent_ | applied | test edited as asked |
| 17:39 | tests/agent/transports/test_codex_transport_cron_scope.py (no lane) line 82 expects the system prompt in `instructions`; the fork sends it as a `devel | applied | test edited as asked |
| 18:58 | every workflow `ci.yaml` calls must keep upstream's `commit` input when lane 14 resolves it: rust-tests, bootstrap-installer, e2e-desktop, e2e-desktop | already satisfied | lane 14, plus 18:62 |
| 18:59 | .github/workflows/{blob-size-check,catalog-tests,prompt-surface-diff,remote-backends}.yml need `workflow_dispatch` added and the fork runner variable. | applied | same as 14:60 to 14:65 |
| 18:60 | Blacksmith labels and `useblacksmith/checkout` arrived with no conflict in skills-index-freshness, install-e2e-red, install-e2e-macos-run, windows-bun | applied | labels gone; useblacksmith/checkout kept by ruling |
| 18:61 | .github/workflows/warm-selfhosted-cache.yml needs `"keychain"` added to its `extras`. It must equal the `test` job's list (test_warm_job_writes_the_ke | applied |  |
| 18:62 | tests/ci/test_stable_release_commit_threading.py needs a fork adaptation. The fork-only callees vault-page-target.yml, router-core-lints.yml and revie | applied | the three fork callees take `commit` and pass it to the checkout; five fork reference rows added |
| 18:63 | 14 detached spawns and 15 direct config reads in fork code break upstream's two new lints, and tests/scripts/test_check_detached_spawns.py fails on th | not applicable | by ruling (report only). Counted on the assembled tree: 17 detached spawns. tests/scripts/test_check_detached_spawns.py stays red until they are marked |
| 18:64 | .gitignore needs `/ci-junit/`, `/ci-overflow/` and `/test_durations.base.json`. The new clean-checkout step warns about them on every slice. It only w | applied |  |
| 18:65 | .github/workflows/README.md is new from upstream and describes upstream's CI: E2E off on pull requests, the four extra jobs, Blacksmith. It needs a fo | applied |  |
| 18:66 | tests/ci/test_prompt_surface.py compares a committed snapshot of the system prompt and tools with the code. The snapshot in tests/fixtures/prompt_surf | applied | same as 01:70 |
| 19:60 | hermes_cli/cli_agent_setup_mixin.py needs `_init_agent` to keep building the in-process `run_agent.AIAgent` when `HERMES_KANBAN_TASK` is set (lane 12) | already satisfied | lane 12; test added: tests/hermes_cli/test_kanban_worker_real_spawn_env.py starts a child through the real _default_spawn |
| 19:61 | hermes_cli/config_defaults.py needs `worktrees.archive_dirty: False` (lane 12, R6; see the operator decision). | already satisfied | lane 12 |
| 19:62 | hermes_cli/worktree_sweep.py needs `_DEFAULTS["archive_dirty"] = False` (merged clean, no lane): it is the value used when the config cannot be read. | applied |  |
| 19:63 | tests/hermes_cli/test_kanban_core_functionality.py needs the fork's argv assertions back (line 719 expects upstream's `kanban_worker_client`; the fork | applied | fork argv assertions |
| 19:64 | tests/gateway/test_kanban_multiplex_served_profile_parity.py line 77 expects `kanban_worker_client`; the fork spawns the CLI. Merged clean, no lane. | applied | fork argv assertions |
| 19:65 | tests/plugins/test_kanban_model_override.py line 159 (`test_spawn_resolves_claimed_task_policy`) expects `kanban_worker_client`; the fork passes the o | applied | fork argv assertions |
| 19:66 | tests/cron/test_cron_kanban_env_isolation.py line 395 patches `_worker_argv`, which the fork's `_default_spawn` does not call; patch `_resolve_hermes_ | applied | fork argv assertions |
| 20:103 | agent/credential_auth_recovery.py needs both `agent._swap_credential(...) is False` checks replaced with `not _swap_installed(agent, ...)`, imported f | applied | _swap_installed at both sites |
| 20:104 | agent/message_sanitization.py needs `close_interrupted_tool_sequence` to accept BOTH `interrupted_assistant_tail` and `stopped` and keep both behavior | already satisfied | lane 23 |
| 20:105 | agent/prompt_builder.py needs to keep the fork's `steer_user_row(steer_text, *, agent)` (lane 23). `agent_runtime_helpers.py` passes `agent=`. | already satisfied | lane 23 |
| 20:106 | tools/delegate_tool.py needs the `child.steer` wrapper (line 361 in the staged tree) to accept and forward `ticket=None` (lane 15). `gateway/session_q | applied | ticket accepted and forwarded |
| 20:107 | tests/run_agent/test_run_agent_api_kwargs.py needs `test_reasoning_sent_for_copilot_gpt5` removed (upstream removed it with Copilot). | applied | test edited as asked |
| 20:108 | tests/run_agent/test_run_agent_misc.py needs `test_aiagent_uses_copilot_acp_client` removed (same reason). | applied | test edited as asked |
| 20:109 | tests/run_agent/test_run_agent_init_memory.py needs to import `sanitize_context` from `agent.memory_context`. | applied | test edited as asked |
| 20:110 | tests/agent/test_memory_provider_unavailable_warning.py needs to use `agent.agent_init_memory_provider` instead of `agent.agent_init`. | applied | test edited as asked |
| 20:111 | tests/agent/test_codex_context_policy.py needs to import `_build_codex_gpt5_autoraise_notice` from `agent.agent_init_compression_notice`. | applied | test edited as asked |
| 20:112 | tests/agent/test_invalid_context_length_warning.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed. | applied | test edited as asked |
| 20:113 | tests/agent/test_session_affinity_header.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed. | applied | test edited as asked |
| 20:114 | tests/agent/test_usage_pricing.py needs its `agent.agent_init.query_ollama_num_ctx` patch removed (lane 17). | applied | test edited as asked |
| 21:38 | agent/runtime_session_store.py and agent/runtime_session_compression.py (no lane, new upstream modules) need the fork's keyword arguments on the worke | applied | tests/agent/test_runtime_session_store_fork_fields.py |
| 21:39 | agent/runtime_session_lifecycle.py (no lane) needs `display_metadata_patch=None` on `set_message_api_content` and `set_user_message_content`, `clear_a | applied | same test |
| 21:40 | hermes_state_mutation_transcript.py (no lane) `rewind_in_transaction` needs a `require_user_role=True` keyword that skips the 'must be a user message' | applied | require_user_role |
| 21:41 | tests/cron/test_store_pair.py (no lane) lines 989-1001 patch and call `backup._load_cron_jobs_doc` and `backup.restore_cron_prompt_fields_if_degraded` | applied | test edited as asked |
| 21:42 | tests/test_hermes_state_core.py (no lane) `TestListCronJobRuns._seed_run` (line 2754) needs upstream's id shape `cron_{job_id}_20261011_{idx:06d}`, an | applied | test edited as asked |
| 21:43 | tests/test_hermes_state_search.py (no lane) line 1788 `test_optimize_settle_refuses_pending_backfill` should be deleted. Upstream moved it to tests/he | applied | test edited as asked |
| 22:56 | gateway/session_cron.py needs '_capped' added to RUN_JOB_FLAGS (line 158, today only '_model_unreachable' and '_quota_hold_seconds'). Agent jobs now r | applied | capped run booked as capped |
| 22:58 | cron/scheduler_authority.py reconcile_pending needs the same capped handling as _run_one_job_body: after _apply_agent_failure_marker, pop '_capped', s | applied | recovery path too, with a test |
| 22:60 | tests/cron/test_execution_ledger.py line 198 needs idx_executions_prunable_finish_v2 and idx_executions_terminal_finish_v2 added to the set of indexes | applied | test edited as asked |
| 22:62 | tests/cron/test_cron_lanes.py::test_script_lane_skips_bot_chat_drain_and_dead_owner_reap needs to patch cron.scheduler_authority.reconcile_pending and | applied | test edited as asked |
| 22:64 | tests/cron/test_registry_rewind.py line 94 needs datetime.timezone.utc (or datetime.UTC) of its own: it reads jobs.timezone, and cron/jobs.py no longe | applied | test edited as asked |
| 22:66 | tests/cron/test_cron_capped_run.py needs its stubs moved from cron.scheduler._deliver_result to cron.delivery_queue.enqueue (execution_id, job, conten | applied | test edited as asked |
| 22:68 | Other fork test files outside every lane still call run_job(job) for an agent job without an owner, or stub _deliver_result for one. Candidates by sta | applied | every named file run; cron_owner fixture added to test_codex_execution_paths, test_scheduler (wake gate), test_cron_never_runs_on_fable, test_init_fallback_job_chain, test_cron_fallback_alert_e2e; the others passed unchanged |
| 23:80 | agent/agent_init.py (lane 20) needs `initialize_for_agent(say=agent._emit_startup_warning, **_memory_provider_init_kwargs(agent, platform))`; without  | already satisfied | lane 20 passes say= |
| 23:81 | agent/agent_runtime_helpers.py (lane 20) needs `steer_user_row(steer_text, agent=agent)`; `agent` is a required keyword on the fork. | already satisfied | lane 20 |
| 23:82 | hermes_cli/config_defaults.py (lane 12) needs `memory.prefetch_spill_enabled: True`, see OPERATOR-DECISION. | already satisfied | lane 12 |
| 23:83 | cli-config.yaml.example (lane 16) needs `prefetch_spill_enabled: true` and its comment to match. | already satisfied | lane 16 |
| 23:84 | tui_gateway/server.py (lane 06) needs a check that `_reload_session_history_from_db` (/undo, /redo) runs inside the session's profile scope; otherwise | applied | the memory call now runs in the session's profile scope. Open, and on the fork tip too: /undo in a second profile reads the launch profile's state.db |
| 23:85 | tests/agent/test_turn_context.py needs the order in `test_memory_turn_start_runs_before_compaction_hooks_and_prefetch` changed to on_turn_start, pre_l | applied | test edited as asked |
| 23:86 | tests/agent/test_memory_provider_instance_claim.py needs `_emit_startup_warning` on `_stub_agent`, and its `no_tool_injection` fixture to patch agent. | applied | test edited as asked |
| 23:87 | tests/agent/test_image_replay.py line 133 needs `preflight_compressed` dropped; the fork reads `agent._last_compaction_in_place`. | applied | test edited as asked |
| 23:88 | tests/hermes_state/test_runtime_worker_metadata.py lines 116 and 122 need `preflight_compressed` dropped, and `_last_compaction_in_place = False` set  | applied | test edited as asked |
| 23:89 | tests/gateway/test_canonical_resume_display_projection.py line 44 needs `steer_user_row(..., agent=None)`. | applied | test edited as asked |

A row that says "test edited as asked" is backed by the result table at the end.

## Step 5: operator decisions

The ruling column quotes the RULING lines of that lane in s2-assembly-notes.md.

- **01:76** - OPERATOR-DECISION 1: `hermes tools` browser picker. Upstream's rows (taken) set up Chromium for browser_exec and drop the Camofox and Browser Use rows; the hook that installed the agent-browser CLI, which the fork's browser_* tools need, is gone from hermes_cli/tools_config_post_setup.py. Existing hosts are unaffected. A NEW host would need agent-browser installed another way, or the row and hook restored.
  - Notes: RULING: the tools setup picker must still be able to set up the fork's browser tools on a NEW host (ruling R1). MANDATORY: restore the picker row and the post-setup hook that installs the agent-browser CLI, beside upstream's rows; test that the hook is reachable from the picker. Plus the lane's 16 FOLLOWUP lines.
- **02:81** OPERATOR-DECISION: `browser.backend` unset. Before the merge, unset meant browser_exec wherever browser-harness was importable (or BROWSER_USE_API_KEY was set), else the built-in tools. Now unset always means the built-in tools, as R1 asks. A host that runs browser_exec today through the unset default changes to the built-in tools; it keeps browser_exec by setting browser.backend: browser-use. The Studio runtime has 
  - Notes: RULING: browser.backend unset always means the fork's built-in tools: YES (R1). Rollout checks off-Studio hosts for one that runs browser_exec through the unset default.
- **03:125** OPERATOR-DECISION: 1. Labelled wakes sent through `deliver_wake` (the kanban ones) do not enter upstream's durable session FIFO. Its snapshot refuses unknown metadata, so they could only go in without the header, card freshness, digest and deleted-channel handling (rows 1 and 39). Proposed: keep it this way for this slice, and extend `_AUTOMATION_METADATA` in gateway/session_automation.py in a separate card. Cost unt
  - Notes: RULING: labelled wakes (kanban, and the same question for goal and loop wakes in lane 11) stay on the fork's adapter path and do NOT enter upstream's durable session queue in this slice; only a bare wake uses it. This keeps the header, card freshness, digest and deleted-channel handling exactly as today. Extending upstream's queue metadata to carry them is a separate project after the campaign (listed on the closeout card). Lane 11 follows the same ruling.
- **05:37** - OPERATOR-DECISION: `hermes gateway stop` and `hermes gateway restart` now refuse (exit 1) when sessions, cron jobs or delegations are live and there is no terminal, unless `--yes`/`--interrupt` is passed. The fork's current behaviour is to proceed. No config key controls it. I took upstream's side because it is a safety refusal with an explicit flag. A grep of `~/.hermes/{scripts,fleet,hooks,bin}` on the Studio fou
  - Notes: RULING: gateway stop and restart refusing (exit 1) when sessions, cron jobs or delegations are live and there is no terminal, unless --yes or --interrupt: TAKE UPSTREAM'S. It is a safety refusal with an explicit flag, and no Studio script runs either command bare. Rollout card checks the other hosts' scripts.
- **07:103** 1. OPERATOR-DECISION: images per request. Not a config key: `OUTBOUND_IMAGE_LIMIT` stays 20, but upstream uses 100 when every image is known to be within 2000 px. The fork retires the oldest 8 screenshots at image 21; the merged code does so at image 101 or at 96 MB. Taken, because it is upstream's fix for needless cache rewrites (8b1ccb67d3). Effect: long screenshot sessions send more images per request. To keep tod
  - Notes: RULING 1: images per request: TAKE UPSTREAM'S (limit 100 when every image is known to be within 2000 px, else 20; retire at image 101 or 96 MB). It is upstream's fix for needless prompt-cache rewrites. Effect to state at rollout: long screenshot sessions carry more images per request. / RULING 2: skill description limit on edits: TAKE UPSTREAM'S (an edit or patch that changes a description to one over 60 characters is refused; body edits of skills with a long description still work). It matches the fleet's own rule for new skills. Effect: 976 of 1,553 shared skills have a description over 60 and can only be reworded shorter. For the closeout skills note.
- **07:104** 2. OPERATOR-DECISION: skill descriptions. The fork applies the 60-character limit only when a skill is created. Upstream (df92e33081) also refuses an edit or patch that changes a description to one over 60. Body edits of skills with a long description still work. On the Studio 976 of 1,553 shared skills are over 60 now, so agents could no longer reword those except to shorten them. Taken, because upstream's tests in 
  - Notes: RULING 1: images per request: TAKE UPSTREAM'S (limit 100 when every image is known to be within 2000 px, else 20; retire at image 101 or 96 MB). It is upstream's fix for needless prompt-cache rewrites. Effect to state at rollout: long screenshot sessions carry more images per request. / RULING 2: skill description limit on edits: TAKE UPSTREAM'S (an edit or patch that changes a description to one over 60 characters is refused; body edits of skills with a long description still work). It matches the fleet's own rule for new skills. Effect: 976 of 1,553 shared skills have a description over 60 and can only be reworded shorter. For the closeout skills note.
- **08:66** - OPERATOR-DECISION 1: `terminal.persistent_shell` was read but never used; exported variables always carried over. Upstream makes it work for ssh backends (default true, so no change by default). On the Studio only the chiron and tiresias profiles set it to false, and both use the local backend, so nothing changes for them today. If either runs over ssh (for example a kanban placement on a pool host), its exports st
  - Notes: RULINGS: (1) terminal.persistent_shell now really works for ssh backends: TAKE UPSTREAM'S (default true = today's effective behaviour). (2) TERMINAL_LOCAL_PERSISTENT default false to true: TAKE UPSTREAM'S (the old value was unused, exports already carried over). Both keep today's effective behaviour by default; the two profiles that set the key false are handled at rollout.
- **08:67** - OPERATOR-DECISION 2: `TERMINAL_LOCAL_PERSISTENT` default goes from false to true. The old value was also unused, so the effective behaviour (exports carry over) is unchanged. I did not check whether any host sets this variable to false; one that does would now lose carry-over.
  - Notes: RULINGS: (1) terminal.persistent_shell now really works for ssh backends: TAKE UPSTREAM'S (default true = today's effective behaviour). (2) TERMINAL_LOCAL_PERSISTENT default false to true: TAKE UPSTREAM'S (the old value was unused, exports already carried over). Both keep today's effective behaviour by default; the two profiles that set the key false are handled at rollout.
- **09:86** OPERATOR-DECISION: who owns a chat message that arrives while a turn runs. Measured: the shared runtime takes every plain one, and the fork's busy handler and queue manager do not see it (table above). Forcing `_shared_runtime_owns_input` to False sends it back to the fork handler, but is not enough alone, for the reasons above. No mechanism is chosen or applied here. If the choice is lane 11's switch, this lane's pa
  - Notes: RULING 1: busy-message ownership: the mechanism is lane 11's switch chat_queue_in_process, default ON (see lane 11). This lane's part, MANDATORY: the line in gateway/run_runtime_init.py that sets the attribute. The lane measured that forcing the shared runtime not to own input is NOT enough alone: read its table and its reasons, and make each one a test on the assembled tree. / RULING 2: a chat message that arrives after shutdown begins keeps the FORK's contract: queued, spooled, answered after the restart. Merged code drops it (the drain removes the adapters' handlers first). MANDATORY fix in gateway/run_runtime.py or run_shutdown.py, with the fork's restart-spool tests green and one new case: a message sent after the drain starts is answered once after the restart. / RULING 3: upstream's low-disk question to each home channel must not fire on the fleet: sessions.auto_prune stays at the fork's True (lane 12). The assembler proves with a test that with the fork default the question is never posted; if the code treats a default as unset, make the fork default count as set.
- **09:87** OPERATOR-DECISION: a chat message that arrives after shutdown begins. Fork: queued, spooled, answered after the restart. Merged: dropped, because `drain_gateway_runtime` in `gateway/run_runtime.py` (no lane) removes the adapters' handlers first. Keeping the fork contract needs a change there or at `run_shutdown.py:2156`, whichever queue wins.
  - Notes: RULING 1: busy-message ownership: the mechanism is lane 11's switch chat_queue_in_process, default ON (see lane 11). This lane's part, MANDATORY: the line in gateway/run_runtime_init.py that sets the attribute. The lane measured that forcing the shared runtime not to own input is NOT enough alone: read its table and its reasons, and make each one a test on the assembled tree. / RULING 2: a chat message that arrives after shutdown begins keeps the FORK's contract: queued, spooled, answered after the restart. Merged code drops it (the drain removes the adapters' handlers first). MANDATORY fix in gateway/run_runtime.py or run_shutdown.py, with the fork's restart-spool tests green and one new case: a message sent after the drain starts is answered once after the restart. / RULING 3: upstream's low-disk question to each home channel must not fire on the fleet: sessions.auto_prune stays at the fork's True (lane 12). The assembler proves with a test that with the fork default the question is never posted; if the code treats a default as unset, make the fork default count as set.
- **09:89** OPERATOR-DECISION: new upstream behaviour, on by default. When the disk holding `state.db` runs low and `sessions.auto_prune` is unset, the gateway posts one question to each served profile's home channel, then snoozes. Fork today: no such message. It is taken as upstream has it (`run.py:10175`); nothing is pruned without an answer. To silence it, set `sessions.auto_prune` explicitly in the fleet configs.
  - Notes: RULING 1: busy-message ownership: the mechanism is lane 11's switch chat_queue_in_process, default ON (see lane 11). This lane's part, MANDATORY: the line in gateway/run_runtime_init.py that sets the attribute. The lane measured that forcing the shared runtime not to own input is NOT enough alone: read its table and its reasons, and make each one a test on the assembled tree. / RULING 2: a chat message that arrives after shutdown begins keeps the FORK's contract: queued, spooled, answered after the restart. Merged code drops it (the drain removes the adapters' handlers first). MANDATORY fix in gateway/run_runtime.py or run_shutdown.py, with the fork's restart-spool tests green and one new case: a message sent after the drain starts is answered once after the restart. / RULING 3: upstream's low-disk question to each home channel must not fire on the fleet: sessions.auto_prune stays at the fork's True (lane 12). The assembler proves with a test that with the fork default the question is never posted; if the code treats a default as unset, make the fork default count as set.
- **10:72** OPERATOR-DECISION: `PREFERRED_SILENT_DEFAULT_MODEL` (models_catalog_static.py). Fork `z-ai/glm-5.2`, upstream `z-ai/glm-5.3`. Kept at the fork value (R6), with its `default` label. It is the model used when nobody picked one and the remote catalog names none. `website/static/api/model-catalog.json` must carry the same default when it is regenerated.
  - Notes: RULING: the silent default model stays at the fork's value (z-ai/glm-5.2); the regenerated model catalog JSON must carry the same default.
- **11:71** - OPERATOR-DECISION 1: who owns chat input. Upstream v0.23 always starts a session authority that writes every chat message, wake, heartbeat and `/loop` tick to a durable queue in state.db. The fork's queue verbs, `/stop` hold, steer placement, wake digest, flush window and restart spool work on the in-process queue, and the authority bypasses them with no conflict and no error. This lane adds the switch `chat_queue_
  - Notes: RULING 1 (this is the MECHANISM for the busy-message contract ruled under lane 13; no separate card): chats keep the fork's in-process queue through the lane's new switch chat_queue_in_process. Changed from the lane's proposal in one point: the DEFAULT in fork code is ON (an unset key keeps today's behaviour on every profile and host; setting it false opts a profile into upstream's durable queue). Local and API sessions use upstream's session authority. The switch does nothing for ordinary chat messages until two follow-ups are applied, both MANDATORY: gateway/platforms/base.py (lane 13: the shared runtime must not own input when the switch is on) and gateway/run_runtime_init.py (lane 09: set the attribute). Also gateway/wake.py (lane 03) and gateway/run_plugin_injection.py (no lane) as the lane's ledger lists. PROOF REQUIRED before the slice lands: the fork's busy-session, queue-verb, stop-hold, steer, person-first and restart-spool tests green on the assembled tree, and one end-to-end case through the real adapter path: a message arriving during a turn reaches the fork's busy handler. / RULING 2: a background result pinned to a delegate child goes to the human session that owns it instead of being dropped after 5 minutes: YES. / RULING 3 (changes the lane's proposal): an undeliverable background result must still be parked after about 30 minutes, as today. Upstream's backoff (up to 60 s between tries) with the fork's cap of 900 tries would park it after about 15 hours; set the cap by elapsed time (30 minutes) rather than by count, with a test.
- **11:72** - OPERATOR-DECISION 2: accept the delegate-child delivery change under "Dropped names" (proposed), or restore the drop.
  - Notes: RULING 1 (this is the MECHANISM for the busy-message contract ruled under lane 13; no separate card): chats keep the fork's in-process queue through the lane's new switch chat_queue_in_process. Changed from the lane's proposal in one point: the DEFAULT in fork code is ON (an unset key keeps today's behaviour on every profile and host; setting it false opts a profile into upstream's durable queue). Local and API sessions use upstream's session authority. The switch does nothing for ordinary chat messages until two follow-ups are applied, both MANDATORY: gateway/platforms/base.py (lane 13: the shared runtime must not own input when the switch is on) and gateway/run_runtime_init.py (lane 09: set the attribute). Also gateway/wake.py (lane 03) and gateway/run_plugin_injection.py (no lane) as the lane's ledger lists. PROOF REQUIRED before the slice lands: the fork's busy-session, queue-verb, stop-hold, steer, person-first and restart-spool tests green on the assembled tree, and one end-to-end case through the real adapter path: a message arriving during a turn reaches the fork's busy handler. / RULING 2: a background result pinned to a delegate child goes to the human session that owns it instead of being dropped after 5 minutes: YES. / RULING 3 (changes the lane's proposal): an undeliverable background result must still be parked after about 30 minutes, as today. Upstream's backoff (up to 60 s between tries) with the fork's cap of 900 tries would park it after about 15 hours; set the cap by elapsed time (30 minutes) rather than by count, with a test.
- **11:73** - OPERATOR-DECISION 3: an undeliverable async completion now backs off up to 60 s between tries. The fork's cap of 900 tries therefore parks it after about 15 hours, not about 30 minutes. Proposed: keep.
  - Notes: RULING 1 (this is the MECHANISM for the busy-message contract ruled under lane 13; no separate card): chats keep the fork's in-process queue through the lane's new switch chat_queue_in_process. Changed from the lane's proposal in one point: the DEFAULT in fork code is ON (an unset key keeps today's behaviour on every profile and host; setting it false opts a profile into upstream's durable queue). Local and API sessions use upstream's session authority. The switch does nothing for ordinary chat messages until two follow-ups are applied, both MANDATORY: gateway/platforms/base.py (lane 13: the shared runtime must not own input when the switch is on) and gateway/run_runtime_init.py (lane 09: set the attribute). Also gateway/wake.py (lane 03) and gateway/run_plugin_injection.py (no lane) as the lane's ledger lists. PROOF REQUIRED before the slice lands: the fork's busy-session, queue-verb, stop-hold, steer, person-first and restart-spool tests green on the assembled tree, and one end-to-end case through the real adapter path: a message arriving during a turn reaches the fork's busy handler. / RULING 2: a background result pinned to a delegate child goes to the human session that owns it instead of being dropped after 5 minutes: YES. / RULING 3 (changes the lane's proposal): an undeliverable background result must still be parked after about 30 minutes, as today. Upstream's backoff (up to 60 s between tries) with the fork's cap of 900 tries would park it after about 15 hours; set the cap by elapsed time (30 minutes) rather than by count, with a test.
- **12:63** OPERATOR-DECISION 1: these are held at today's behaviour. Say which to move to upstream's value.
  - Notes: RULING 1: all nine defaults in the lane's table stay at the fork's values. None moves in this campaign; the table goes to the closeout note as candidates. / RULING 2: NOT accepted as merged. Half-turn undo and redo in the classic CLI are fork features and must keep working. Contract: in the classic CLI, undo N counts half-turns as today and redo restores what undo removed. The mechanism is a card of its own on the assembled tree (owed by the operator: either the shared gateway gets a redo verb that reuses the gateway's existing redo, or the classic CLI keeps the in-process agent as kanban workers do). The slice does not land with redo answering unavailable.
- **12:79** OPERATOR-DECISION 2: outside kanban workers, the classic CLI and `-q` now run on the shared gateway. There, `/undo N` counts user turns, not half-turns, and `/redo` says it is unavailable, because the gateway has no verb to restore rewound rows. Accept, or card a gateway redo verb.
  - Notes: RULING 1: all nine defaults in the lane's table stay at the fork's values. None moves in this campaign; the table goes to the closeout note as candidates. / RULING 2: NOT accepted as merged. Half-turn undo and redo in the classic CLI are fork features and must keep working. Contract: in the classic CLI, undo N counts half-turns as today and redo restores what undo removed. The mechanism is a card of its own on the assembled tree (owed by the operator: either the shared gateway gets a redo verb that reuses the gateway's existing redo, or the classic CLI keeps the in-process agent as kanban workers do). The slice does not land with redo answering unavailable.
- **13:8** - OPERATOR-DECISION: upstream's shared runtime takes over the queue for messages that arrive while a turn runs. In `base.py`, `_handle_message_while_active` now sends every busy message that is not a command to `dispatch_busy_burst` as soon as `runner.session_authority` exists, and gateway boot always creates it. I found no config key that turns it off. For those messages the code below that line does not run, includ
  - Notes: RULING (the contract; the mechanism is chosen by a dedicated card once lanes 09 and 11 are back): messages that arrive while a turn runs must behave EXACTLY as on the fork today: the queue verbs, hold, steer, the person-first order, the restart spool, the queue acknowledgement text. Upstream's shared runtime now takes every busy non-command message before the fork's handler runs (no config key). Lane 13 took upstream's side on the adapter and left the fork code in place below it; that is accepted as a starting state ONLY. The slice does not land until the fork's busy-session, person-first and queue tests pass on the assembled tree. First candidate mechanism: the shared runtime does not own input (the fork queue keeps it) and busy messages stay out of upstream's durable queue, as the labelled wakes do by lane 03's ruling. A dedicated card measures what else of v0.23.0 depends on the shared runtime owning input.
- **14:73** - OPERATOR-DECISION: R5 says no hosted label, but the fork tip itself runs these jobs on literal hosted labels with no variable. I put back the fork's exact value and did not invent a variable, because a variable could move signing and publishing jobs onto our own hosts. Files: desktop-bundled-release.yml, desktop-bundle-smoke.yml, docker.yml, install-e2e.yml, live-providers.yml, nix.yml, plugin-catalog-ci.yml, pm-bu
  - Notes: RULING 1: the 13 workflows the fork tip already runs on literal hosted labels keep the fork's exact value (no variable invented: a variable could move signing and publishing jobs onto our own hosts). / RULING 2: upstream's switch of the checkout action to the Blacksmith-published one (57 uses, one pin 25227e61ff9d) is KEPT: it is pinned by full commit sha, takes the ordinary checkout path off Blacksmith, the fork already uses the same action in tests.yml, and reverting 57 lines would conflict again at every later slice. Condition for the assembler: every use of it in the merged tree is pinned to a 40-hex sha (grep and paste the count), and tests/ci/test_stable_release_commit_threading.py is widened to check both action names (today it skips every step that uses the new one and passes without looking).
- **14:74** - OPERATOR-DECISION: upstream replaced `actions/checkout` with `useblacksmith/checkout` (pinned to 25227e61ff9d) in most workflows, and this lane keeps that. Its source takes the ordinary checkout path when BLACKSMITH_VM_ID is unset, and the fork's tests.yml already uses the same action at another pin. It does put a third-party action in jobs that hold release-signing and Docker Hub secrets. Proposed: keep for this s
  - Notes: RULING 1: the 13 workflows the fork tip already runs on literal hosted labels keep the fork's exact value (no variable invented: a variable could move signing and publishing jobs onto our own hosts). / RULING 2: upstream's switch of the checkout action to the Blacksmith-published one (57 uses, one pin 25227e61ff9d) is KEPT: it is pinned by full commit sha, takes the ordinary checkout path off Blacksmith, the fork already uses the same action in tests.yml, and reverting 57 lines would conflict again at every later slice. Condition for the assembler: every use of it in the merged tree is pinned to a 40-hex sha (grep and paste the count), and tests/ci/test_stable_release_commit_threading.py is widened to check both action names (today it skips every step that uses the new one and passes without looking).
- **15:43** - OPERATOR-DECISION: `delegation.gateway_mode`. Upstream default `auto`, kept at `background` when unset. `auto` would make a chat whose interim messages are off wait inside the turn for its subagents and get one answer, instead of a status line and a later message. Setting the key to `auto` or `inline` works.
  - Notes: RULINGS: delegation.gateway_mode stays background and terminal.process_wait_auto_notify stays off when unset, as the lane kept them.
- **15:44** - OPERATOR-DECISION: `terminal.process_wait_auto_notify`. Upstream default true, kept off when unset. When on, the second unchanged wait or poll turns on a completion message and tells the model to stop waiting. On the fork that message is off by default (`display.background_process_agent_notify`), so the model would stop and never be woken. When the operator sets the key to true, the promoted process is marked as re
  - Notes: RULINGS: delegation.gateway_mode stays background and terminal.process_wait_auto_notify stays off when unset, as the lane kept them.
- **16:87** OPERATOR-DECISION: 1. worktrees.archive_dirty (key owned by another lane; this lane only carries the example text). Fork today: the stale-worktree sweep never removes a dirty or unpushed tree. Upstream: true, idle dirty or unpushed trees are archived to refs/hermes/archive and removed, archives deleted after 30 days. It touches kanban worker trees. If the fork keeps the old behaviour, the example comment should say s
  - Notes: RULINGS: (1) the example config must say archive_dirty false and why (the key stays off by lane 19's ruling). (2) the uv exclude-newer window: upstream's 3 days is taken for this campaign because the lock file is upstream's and the fork's exemption list no longer matches its pins; going back to a 14 day wait is a closeout question (it is a supply-chain setting, listed for Ace in the closeout note).
- **16:88** OPERATOR-DECISION: 2. [tool.uv] exclude-newer in pyproject.toml. Fork and base: 14 days with per-package exemptions. Upstream: 3 days, only certifi exempt, applied when the lock is made and not on installs. Taken as upstream has it, because the old exemption list no longer matches the pins. It shortens the wait before a new release can enter the lock.
  - Notes: RULINGS: (1) the example config must say archive_dirty false and why (the key stays off by lane 19's ruling). (2) the uv exclude-newer window: upstream's 3 days is taken for this campaign because the lock file is upstream's and the fork's exemption list no longer matches its pins; going back to a 14 day wait is a closeout question (it is a supply-chain setting, listed for Ace in the closeout note).
- **17:43** - OPERATOR-DECISION: signed thinking on hosts other than direct Anthropic. The fork sends none to MiniMax, Bedrock, Vertex and Foundry; upstream v0.23.0 replays it there, and on models that do not keep prior thinking it replays the whole in-flight tool loop instead of only the latest turn. Measured on both trees with one three-step history: those four hosts go from no signed block to all three, an unset base URL goes
  - Notes: RULING: signed thinking replayed on MiniMax, Bedrock, Vertex and Foundry and across the in-flight tool loop: upstream's, as the lane took it (extension of the slice 1 ruling for direct Anthropic calls). The fork's flagged relays keep their own window; the assembler names the test that proves a flagged relay's request is unchanged.
- **18:70** 1. OPERATOR-DECISION: whether to adopt `catalog-tests`, `remote-backends`, `blob-size-check` and `prompt-surface-diff` later. Adopting `catalog-tests` is what would let a catalog-only pull request skip the Python suite.
  - Notes: RULINGS: (1) upstream's four new workflows (catalog-tests, remote-backends, blob-size-check, prompt-surface-diff) are NOT adopted in this campaign: start-by-hand only, out of ci.yaml, as lane 14 has them. Adoption is a closeout question. (2) upstream's two new lints (detached spawns, config.yaml readers) stay report-only until the fork lines they flag are fixed or marked; blocking them is a closeout card. (3) HERMES_TEST_FORKSERVER stays unset.
- **18:71** 2. OPERATOR-DECISION: "Forbid detached spawns" and "Forbid config.yaml readers" are blocking upstream and report-only here until the fork lines in FOLLOWUP 6 are fixed or marked. Blocking now would turn `lint` red on the parity pull request.
  - Notes: RULINGS: (1) upstream's four new workflows (catalog-tests, remote-backends, blob-size-check, prompt-surface-diff) are NOT adopted in this campaign: start-by-hand only, out of ci.yaml, as lane 14 has them. Adoption is a closeout question. (2) upstream's two new lints (detached spawns, config.yaml readers) stay report-only until the fork lines they flag are fixed or marked; blocking them is a closeout card. (3) HERMES_TEST_FORKSERVER stays unset.
- **18:72** 3. OPERATOR-DECISION: `HERMES_TEST_FORKSERVER`: unset on the fork, `1` upstream. It starts each Linux test file from a preloaded process, which is faster but changes how every slice runs. Kept unset.
  - Notes: RULINGS: (1) upstream's four new workflows (catalog-tests, remote-backends, blob-size-check, prompt-surface-diff) are NOT adopted in this campaign: start-by-hand only, out of ci.yaml, as lane 14 has them. Adoption is a closeout question. (2) upstream's two new lints (detached spawns, config.yaml readers) stay report-only until the fork lines they flag are fixed or marked; blocking them is a closeout card. (3) HERMES_TEST_FORKSERVER stays unset.
- **19:47** OPERATOR-DECISION: `worktrees.archive_dirty`. Fork's effective value: off (no such feature). Upstream: True. Proposed: False, through the two follow-ups below. Until they are applied the assembled tree archives and removes.
  - Notes: RULING 1: kanban workers keep the FORK's launch (the dispatcher spawns the CLI, which builds the in-process agent), not upstream's gateway-run worker client. The spawn environment carries pool placement, the browser lease and capability modes; upstream's path drops it. This is only true if lane 12's file keeps the in-process agent when the kanban task variable is set (see below): the assembler proves it with a test that spawns a worker through the real default spawn and reads placement and capability from the child's environment. / RULING 2: worktrees.archive_dirty stays OFF (the fork has no such feature today; upstream's True would archive and remove dirty worktrees). Retention days stays upstream's 30 (inert while archiving is off).
- **19:48** OPERATOR-DECISION: `worktrees.archive_retention_days`. Fork: none. Upstream: 30. Proposed: leave 30; it matters only once archiving is on, or for archives a person makes on session exit.
  - Notes: RULING 1: kanban workers keep the FORK's launch (the dispatcher spawns the CLI, which builds the in-process agent), not upstream's gateway-run worker client. The spawn environment carries pool placement, the browser lease and capability modes; upstream's path drops it. This is only true if lane 12's file keeps the in-process agent when the kanban task variable is set (see below): the assembler proves it with a test that spawns a worker through the real default spawn and reads placement and capability from the child's environment. / RULING 2: worktrees.archive_dirty stays OFF (the fork has no such feature today; upstream's True would archive and remove dirty worktrees). Retention days stays upstream's 30 (inert while archiving is off).
- **20:98** OPERATOR-DECISION: a Nous usage-window 402 no longer falls back to another model. The fork fell back; upstream ends the turn with a limit card. I took upstream's. To keep the fork's, drop the `usage_window` guard in `turn_recovery.py` and the classifier verdict.
  - Notes: RULING 1 (REVERSES the lane's choice): a usage-window 402 keeps the FORK's behaviour and falls back to the next model in the chain. A plan limit on one provider must not end a turn on a fleet that runs fallback chains for exactly that. The assembler drops the usage_window guard in agent/turn_recovery.py (the classifier verdict may stay as a label) and adds a test: a 402 usage-window answer on the first route, a healthy second route, the turn completes on the second. / RULING 2: data_policy_denied ends the turn (upstream's), no fallback: sending the same content to another provider after a data-policy refusal is the wrong default.
- **20:99** OPERATOR-DECISION: a `data_policy_denied` error no longer falls back to another model. The fork classified it as `format_error` and fell back; upstream ends the turn. I took upstream's.
  - Notes: RULING 1 (REVERSES the lane's choice): a usage-window 402 keeps the FORK's behaviour and falls back to the next model in the chain. A plan limit on one provider must not end a turn on a fleet that runs fallback chains for exactly that. The assembler drops the usage_window guard in agent/turn_recovery.py (the classifier verdict may stay as a label) and adds a test: a 402 usage-window answer on the first route, a healthy second route, the turn completes on the second. / RULING 2: data_policy_denied ends the turn (upstream's), no fallback: sending the same content to another provider after a data-policy refusal is the wrong default.
- **22:72** OPERATOR-DECISION: `hermes cron tick` with no ready gateway. Fork today: it runs agent jobs itself. Upstream, taken here: it holds them, records why, and they fire at the first tick once the gateway is ready. This affects any boot catch-up that calls `cron tick --lane agent` before the gateway is up. Agent jobs now run inside the gateway, so the old behaviour would start a stray gateway.
  - Notes: RULINGS: (1) cron tick with no ready gateway holds agent jobs until the gateway is ready: upstream's, taken (running them outside would start a stray gateway). (2) a one-shot missed by more than 2 minutes keeps the fork's 6 hour late fire, as the lane kept it.
- **22:74** OPERATOR-DECISION: one-shot missed by more than 2 minutes. Upstream skips it unless the job sets catch_up. Kept here: the fork's `cron.oneshot_catchup_s` (6 h) late fire, with catch_up false on a job opting out (R6).
  - Notes: RULINGS: (1) cron tick with no ready gateway holds agent jobs until the gateway is ready: upstream's, taken (running them outside would start a stray gateway). (2) a one-shot missed by more than 2 minutes keeps the fork's 6 hour late fire, as the lane kept it.
- **23:93** OPERATOR-DECISION: `memory.prefetch_spill_enabled`. Fork today: recalled memory over `hooks.output_spill.max_chars` (10,000) is written to a file and shortened in the prompt. Upstream's new key defaults to False, which raises that limit to 100,000 characters per turn, replayed on every later turn. R6 keeps the fork's value, but the default is set in lane 12's file. My reader treats a missing key as True; until the la
  - Notes: RULING: memory.prefetch_spill_enabled stays TRUE (today's behaviour: recalled memory over 10,000 characters is spilled to a file). MANDATORY: hermes_cli/config_defaults.py (lane 12) carries the key as True; until then the effective value is upstream's False. Plus the 14 FOLLOWUP lines of the lane ledger; two are call-signature breaks in lane 20's files, each needs a test through the real call.

## Step 7: audits

- `audit-s2/symbol-fidelity.txt`: 14 of 15,443 fork production symbols and 23 of 25,208 fork test names absent; every one renamed, centralised or an accepted deletion; 0 real losses.
- `audit-s2/moved-functions.txt`: 137 rows, 80 complete, 57 partial; each partial row read.
- `audit-s2/upstream-tests-absent.txt`: 157 upstream test names absent, 12 of them new in this slice (5 for the agent-browser retirement the fork reversed; the others replaced or renamed by a lane or a ruling).
- `audit-s2/import-sweep.txt`: import sweep of the final tree.

## Test files run one at a time

Latest result per file. A file run early was not run again after later edits elsewhere.

- `tests/acp_adapter/test_acp_mcp_discovery.py`: 4 passed
- `tests/acp_adapter/test_title_thread_shutdown.py`: 3 passed
- `tests/agent/lsp/test_client_e2e.py`: 14 passed
- `tests/agent/lsp/test_host_cap.py`: 8 passed
- `tests/agent/test_account_usage_fetch.py`: 10 passed
- `tests/agent/test_acp_refusal_marker.py`: 4 passed, 1 warning
- `tests/agent/test_anthropic_adapter.py`: 110 passed
- `tests/agent/test_anthropic_preserved_thinking_replay.py`: 44 passed
- `tests/agent/test_anthropic_signed_platform_replay.py`: 18 passed
- `tests/agent/test_api_content_sidecar.py`: 28 passed
- `tests/agent/test_aux_alias_home_scope.py`: 2 passed
- `tests/agent/test_aux_cache_isolation.py`: 13 passed
- `tests/agent/test_aux_resolver_api_mode.py`: 3 passed
- `tests/agent/test_aux_runtime_main_context_only.py`: 3 passed
- `tests/agent/test_auxiliary_named_custom_providers.py`: 29 passed
- `tests/agent/test_codex_context_policy.py`: 68 passed
- `tests/agent/test_codex_xai_oauth_recovery.py`: 14 passed
- `tests/agent/test_compaction_attribution_lint.py`: 14 passed
- `tests/agent/test_compaction_score_same_request.py`: 5 passed
- `tests/agent/test_compression_review.py`: 10 passed
- `tests/agent/test_compression_stall_deterministic_fallback.py`: 6 passed
- `tests/agent/test_credits_usage_window.py`: 128 passed
- `tests/agent/test_endpoint_profile_seams.py`: 5 passed
- `tests/agent/test_fallback_syncs_aux_runtime.py`: 2 passed
- `tests/agent/test_fork_custom_toolsets.py`: 6 passed
- `tests/agent/test_gpt62_astra_call_sites.py`: 43 passed
- `tests/agent/test_i18n.py`: 71 passed
- `tests/agent/test_image_eviction_policy.py`: 34 passed
- `tests/agent/test_image_replay.py`: 8 passed
- `tests/agent/test_invalid_context_length_warning.py`: 2 passed
- `tests/agent/test_kanban_turn_recovery.py`: 111 passed
- `tests/agent/test_memory_provider.py`: 72 passed
- `tests/agent/test_memory_provider_instance_claim.py`: 12 passed, 2 skipped
- `tests/agent/test_memory_provider_unavailable_warning.py`: 5 passed
- `tests/agent/test_moa_slot_request_headers.py`: 2 passed
- `tests/agent/test_models_dev_provider_capabilities.py`: 3 passed
- `tests/agent/test_openai_ultrafast.py`: 50 passed, 1 warning
- `tests/agent/test_preserved_thinking_flag.py`: 23 passed
- `tests/agent/test_provider_hook_policy.py`: 4 passed
- `tests/agent/test_provider_wire_seams.py`: 8 passed
- `tests/agent/test_reasoning_gate_claimed_hosts.py`: 2 passed
- `tests/agent/test_redact_conninfo_password.py`: 18 passed
- `tests/agent/test_relay_lane_quota_store_lint.py`: 14 passed
- `tests/agent/test_run_agent_codex_responses.py`: 68 passed
- `tests/agent/test_runtime_session_store_fork_fields.py`: 8 passed
- `tests/agent/test_runtime_session_store_surface_parity.py`: 40 passed
- `tests/agent/test_session_affinity_header.py`: 2 passed
- `tests/agent/test_setup_beat_card_round.py`: 3 passed
- `tests/agent/test_stream_serving_provider.py`: 2 passed
- `tests/agent/test_thinking_cache_prefix_stability.py`: 19 passed
- `tests/agent/test_token_memo_lru_budget.py`: 5 passed
- `tests/agent/test_tool_guardrails.py`: 32 passed
- `tests/agent/test_turn_context.py`: 29 passed
- `tests/agent/test_turn_retry_state.py`: 1 passed
- `tests/agent/test_usage_pricing.py`: 171 passed
- `tests/agent/test_usage_unknown_null_container_exports.py`: 4 passed
- `tests/agent/test_usage_unknown_persisted_export.py`: 56 passed, 1 warning
- `tests/agent/test_verification_evidence.py`: 80 passed
- `tests/agent/test_verification_stop_caching.py`: 3 passed
- `tests/agent/transports/test_codex_transport_cron_scope.py`: 10 passed
- `tests/agent/transports/test_provider_wire_snapshot.py`: 63 passed
- `tests/ci/test_classify_changes.py`: 416 passed
- `tests/ci/test_prompt_surface.py`: 2 passed
- `tests/ci/test_required_results.py`: 93 passed
- `tests/ci/test_stable_release_commit_threading.py`: 6 passed
- `tests/ci/test_stable_release_graph.py`: 54 passed
- `tests/ci/test_termux_input_archive.py`: 4 passed
- `tests/ci/test_update_ci_routing.py`: 113 passed
- `tests/cli/test_chrome_launcher_keychain_guard.py`: 4 passed
- `tests/cron/test_canonical_firer_give_up.py`: 1 passed
- `tests/cron/test_canonical_receipt_bookkeeping.py`: 9 passed
- `tests/cron/test_cleanup_timeout.py`: 4 passed
- `tests/cron/test_codex_execution_paths.py`: 3 passed
- `tests/cron/test_cron_capped_run.py`: 10 passed
- `tests/cron/test_cron_created_delivery.py`: 9 passed
- `tests/cron/test_cron_failure_deliver.py`: 25 passed
- `tests/cron/test_cron_fallback_alert.py`: 31 passed
- `tests/cron/test_cron_fallback_alert_e2e.py`: 2 passed
- `tests/cron/test_cron_incidents.py`: 17 passed
- `tests/cron/test_cron_job_env.py`: 12 passed
- `tests/cron/test_cron_journal_terminal_exits.py`: 3 passed
- `tests/cron/test_cron_kanban_env_isolation.py`: 15 passed
- `tests/cron/test_cron_lanes.py`: 28 passed
- `tests/cron/test_cron_never_runs_on_fable.py`: 8 passed
- `tests/cron/test_cron_recover_pause.py`: 2 passed
- `tests/cron/test_cron_script.py`: 49 passed, 1 skipped
- `tests/cron/test_cron_script_kwargs_isolated.py`: 7 passed
- `tests/cron/test_cron_session_workdir.py`: 2 passed
- `tests/cron/test_cron_stop_and_missed_policy.py`: 11 passed
- `tests/cron/test_cron_workdir.py`: 16 passed
- `tests/cron/test_execution_ledger.py`: 26 passed
- `tests/cron/test_fire_claim_lost_after_delivery.py`: 6 passed
- `tests/cron/test_init_fallback_job_chain.py`: 2 passed
- `tests/cron/test_manual_run_standdown_keeps_claim.py`: 3 passed
- `tests/cron/test_monitor_kind.py`: 18 passed
- `tests/cron/test_oneshot_restart_catchup.py`: 11 passed
- `tests/cron/test_oneshot_shutdown_replay.py`: 26 passed
- `tests/cron/test_parallel_pool.py`: 5 passed
- `tests/cron/test_preflight_config.py`: 11 passed
- `tests/cron/test_registry_rewind.py`: 10 passed
- `tests/cron/test_run_error_diagnostics.py`: 2 passed
- `tests/cron/test_run_job_now.py`: 10 passed
- `tests/cron/test_run_one_job.py`: 12 passed
- `tests/cron/test_runtime_state_split.py`: 125 passed
- `tests/cron/test_scheduler.py`: 274 passed, 21 warnings
- `tests/cron/test_scheduler_completion_verification.py`: 3 passed
- `tests/cron/test_scheduler_provider.py`: 32 passed
- `tests/cron/test_script_claim_heartbeat.py`: 20 passed
- `tests/cron/test_sessiondb_init_hang.py`: 7 passed
- `tests/cron/test_shutdown_interrupt.py`: 25 passed
- `tests/cron/test_store_pair.py`: 50 passed
- `tests/cron/test_ticker_execution_ledger.py`: 6 passed
- `tests/discord/test_restart_voice_backfill_stt_e2e.py`: 11 passed
- `tests/e2e/core/delivery/test_cron_virtual_clock_soak.py`: 5 passed, 1 xfailed
- `tests/e2e/core/upgrade/test_config_roundtrip_properties.py`: 341 passed, 1 warning
- `tests/e2e/core/upgrade/test_upgrade_path.py`: 7 skipped
- `tests/e2e/core/windows/test_cron_scripts.py`: 2 skipped
- `tests/fork_canaries/test_fork_canary_cron_cross_vendor.py`: 14 passed
- `tests/fork_canaries/test_fork_canary_delegation_fallback_contract.py`: 20 passed
- `tests/fork_canaries/test_fork_canary_discord_free_response.py`: 9 passed
- `tests/fork_canaries/test_fork_canary_failover_cause.py`: 5 passed
- `tests/fork_canaries/test_fork_canary_fallback_recovery.py`: 10 passed
- `tests/fork_canaries/test_fork_canary_gateway_boot_preload.py`: 7 passed
- `tests/fork_canaries/test_fork_canary_gateway_state_stale_platforms.py`: 8 passed
- `tests/fork_canaries/test_fork_canary_goal_loop_gc.py`: 30 passed
- `tests/fork_canaries/test_fork_canary_kanban_wake_contract.py`: 28 passed
- `tests/fork_canaries/test_fork_canary_model_effort_typo.py`: 66 passed
- `tests/fork_canaries/test_fork_canary_plugin_platform_optin.py`: 31 passed
- `tests/fork_canaries/test_fork_canary_provider_seam.py`: 4 passed
- `tests/fork_canaries/test_fork_canary_queue_contract.py`: 33 passed
- `tests/fork_canaries/test_fork_canary_relay_lane_headers.py`: 29 passed
- `tests/fork_canaries/test_fork_canary_runtime_footer_fields.py`: 17 passed
- `tests/fork_canaries/test_fork_canary_short_aliases.py`: 25 passed
- `tests/fork_canaries/test_fork_canary_slash_registry.py`: 10 passed
- `tests/fork_canaries/test_fork_canary_telegram_intake_sentinel.py`: 6 passed
- `tests/fork_canaries/test_fork_canary_tui_server_overrides.py`: 1 passed
- `tests/fork_canaries/test_fork_canary_wake_kind_headers.py`: 17 passed
- `tests/fork_canaries/test_fork_canary_warm_wire_contract.py`: 4 passed
- `tests/gateway/test_admitted_completion_sweep.py`: 26 passed
- `tests/gateway/test_api_server_jobs.py`: 20 passed, 20 warnings
- `tests/gateway/test_async_delegation_session_binding.py`: 95 passed
- `tests/gateway/test_buzz_adapter.py`: 174 passed
- `tests/gateway/test_c3_followup_t_7da6cadf.py`: 7 passed
- `tests/gateway/test_canonical_resume_display_projection.py`: 2 passed, 1 warning
- `tests/gateway/test_chat_queue_in_process_switch.py`: 9 passed
- `tests/gateway/test_choice_picker.py`: 4 passed
- `tests/gateway/test_completion_claim_cancellation.py`: 19 passed
- `tests/gateway/test_completion_delivery.py`: 104 passed
- `tests/gateway/test_completion_silence_hint.py`: 37 passed
- `tests/gateway/test_compress_abort_honesty.py`: 39 passed
- `tests/gateway/test_control_socket_wake.py`: 34 passed
- `tests/gateway/test_discord_connect.py`: 25 passed
- `tests/gateway/test_gateway_delegation_mode.py`: 20 passed
- `tests/gateway/test_goal_incomplete_backoff.py`: 30 passed
- `tests/gateway/test_goal_status_delivery_dedupe.py`: 7 passed
- `tests/gateway/test_inbound_record.py`: 23 passed
- `tests/gateway/test_inflight_tool_status.py`: 21 passed
- `tests/gateway/test_kanban_multiplex_served_profile_parity.py`: 2 passed
- `tests/gateway/test_local_create_env_refs.py`: 5 passed
- `tests/gateway/test_local_viewer_events_submit.py`: 9 passed
- `tests/gateway/test_local_viewer_events_turn.py`: 23 passed
- `tests/gateway/test_local_viewer_vault_prompt.py`: 15 passed
- `tests/gateway/test_loop_io_residue_offloop.py`: 12 passed
- `tests/gateway/test_midturn_reconnect_probe.py`: 12 passed
- `tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py`: 5 passed
- `tests/gateway/test_no_sync_fs_walk_on_loop.py`: 4 passed
- `tests/gateway/test_no_sync_syscalls_on_event_loop.py`: 32 passed
- `tests/gateway/test_one_turn_route_publish.py`: 19 passed
- `tests/gateway/test_platform_lock_acquire_off_loop.py`: 19 passed
- `tests/gateway/test_progress_bubble_reconnect.py`: 6 passed
- `tests/gateway/test_restart_resume_pending.py`: 55 passed
- `tests/gateway/test_satellite_per_platform_borrow.py`: 9 passed
- `tests/gateway/test_stderr_log_handler_off_loop.py`: 2 passed
- `tests/gateway/test_stream_consumer_silence.py`: 52 passed
- `tests/gateway/test_stuck_loop.py`: 12 passed
- `tests/gateway/test_suppression_contract_matrix.py`: 78 passed, 2 xfailed
- `tests/gateway/test_telegram_restart_parity.py`: 6 passed
- `tests/gateway/test_tui_session_reads.py`: 12 passed
- `tests/gateway/test_unviewed_completion_notes.py`: 35 passed
- `tests/gateway/test_update_command.py`: 33 passed
- `tests/gateway/test_voice_stt_provider_envelopes.py`: 10 passed
- `tests/gateway/test_voice_stt_transient_retry.py`: 24 passed
- `tests/gateway/test_wake_chrome_alerts_mute.py`: 9 passed
- `tests/gateway/test_wake_kind_producer_contract.py`: 2 passed
- `tests/gateway/test_wake_progress_header.py`: 26 passed
- `tests/gateway/test_whatsapp_connect.py`: 18 passed, 3 skipped
- `tests/gateway/test_whatsapp_optin_gate.py`: 31 passed
- `tests/hermes_cli/test_agent_host_shell_hook_coverage.py`: 12 passed
- `tests/hermes_cli/test_api_key_providers.py`: 56 passed
- `tests/hermes_cli/test_auth_registry_home_scope.py`: 1 passed
- `tests/hermes_cli/test_auth_registry_profile_rows.py`: 3 passed
- `tests/hermes_cli/test_backup.py`: 140 passed
- `tests/hermes_cli/test_browse_schema_drift.py`: 29 passed
- `tests/hermes_cli/test_catalog_json.py`: 7 passed
- `tests/hermes_cli/test_cli_preloaded_skills.py`: 4 passed
- `tests/hermes_cli/test_config.py`: 173 passed, 4 skipped
- `tests/hermes_cli/test_config_backups.py`: 4 passed
- `tests/hermes_cli/test_config_browser_env_first_stamp.py`: 9 passed
- `tests/hermes_cli/test_config_migration_52_browser.py`: 25 passed
- `tests/hermes_cli/test_cron_parser_builder.py`: 5 passed
- `tests/hermes_cli/test_dashboard_param_clamps.py`: 8 passed
- `tests/hermes_cli/test_desktop_build_lock.py`: 14 passed
- `tests/hermes_cli/test_doctor.py`: 68 passed, 8 skipped
- `tests/hermes_cli/test_external_process_auth_status.py`: 14 passed, 1 skipped
- `tests/hermes_cli/test_finite_chat_delegation.py`: 6 passed
- `tests/hermes_cli/test_gateway.py`: 30 passed, 10 skipped
- `tests/hermes_cli/test_gateway_service.py`: 128 passed, 3 skipped
- `tests/hermes_cli/test_gateway_service_foreign_definition_guard.py`: 36 passed
- `tests/hermes_cli/test_gateway_service_owner.py`: 88 passed
- `tests/hermes_cli/test_gh_shim.py`: 5 passed
- `tests/hermes_cli/test_inventory_pricing.py`: 25 passed
- `tests/hermes_cli/test_kanban_cli.py`: 16 passed
- `tests/hermes_cli/test_kanban_core_functionality.py`: 24 passed
- `tests/hermes_cli/test_kanban_db.py`: 204 passed, 1 skipped
- `tests/hermes_cli/test_kanban_decompose.py`: 8 passed
- `tests/hermes_cli/test_kanban_gateway_restart_handoff.py`: 5 passed, 1 skipped
- `tests/hermes_cli/test_kanban_per_profile_cap.py`: 2 passed
- `tests/hermes_cli/test_kanban_read_startup.py`: 18 passed
- `tests/hermes_cli/test_kanban_worker_real_spawn_env.py`: 1 passed
- `tests/hermes_cli/test_kanban_worker_spawn_toolsets.py`: 5 passed
- `tests/hermes_cli/test_mcp_startup.py`: 21 passed
- `tests/hermes_cli/test_model_cache_plugin_fingerprint.py`: 3 passed
- `tests/hermes_cli/test_model_catalog.py`: 30 passed
- `tests/hermes_cli/test_model_registry_placeholder_catalog.py`: 6 passed
- `tests/hermes_cli/test_model_switch_openai_api_mode.py`: 6 passed
- `tests/hermes_cli/test_nous_subscription.py`: 28 passed
- `tests/hermes_cli/test_profile_model_id_seam.py`: 2 passed
- `tests/hermes_cli/test_profile_setup_login_seams.py`: 6 passed
- `tests/hermes_cli/test_provider_plugin_alias_identity.py`: 11 passed
- `tests/hermes_cli/test_prune_advisor.py`: 11 passed
- `tests/hermes_cli/test_pty_session.py`: 41 passed, 1 warning
- `tests/hermes_cli/test_real_home_tripwire.py`: 34 passed
- `tests/hermes_cli/test_relay_shared_metrics.py`: 102 passed
- `tests/hermes_cli/test_runtime_api_mode_profile_default.py`: 4 passed
- `tests/hermes_cli/test_safe_mode.py`: 2 passed
- `tests/hermes_cli/test_seam_per_home_catalogs.py`: 4 passed
- `tests/hermes_cli/test_service_manager.py`: 19 passed
- `tests/hermes_cli/test_setup_model_provider.py`: 2 passed
- `tests/hermes_cli/test_static_models_home_scope.py`: 1 passed
- `tests/hermes_cli/test_stream_json.py`: 7 passed
- `tests/hermes_cli/test_terminal_limits_config.py`: 7 passed
- `tests/hermes_cli/test_tools_config.py`: 48 passed, 6 skipped
- `tests/hermes_cli/test_tools_picker_agent_browser.py`: 5 passed
- `tests/hermes_cli/test_update_launchd_restart_verification.py`: 11 passed
- `tests/hermes_cli/test_update_zip_completion.py`: 29 passed, 2 skipped
- `tests/hermes_cli/test_web_server.py`: 192 passed
- `tests/hermes_cli/test_web_server_files.py`: 44 passed, 2 skipped
- `tests/hermes_state/test_fts_layout_drift.py`: 19 passed
- `tests/hermes_state/test_runtime_worker_metadata.py`: 3 passed
- `tests/plugins/config_backends/test_remote_unavailable_consumers.py`: 13 passed
- `tests/plugins/image_gen/test_openrouter_compat_provider.py`: 54 passed
- `tests/plugins/test_kanban_model_override.py`: 18 passed
- `tests/plugins/test_teams_duplicate_job_claim.py`: 1 passed
- `tests/plugins/test_teams_pipeline_plugin.py`: 19 passed
- `tests/pm/test_agent_browser_package.py`: 3 passed
- `tests/pm/test_browser_one_choice.py`: 5 passed
- `tests/pm/test_chromium.py`: 6 passed
- `tests/pm/test_declined_extras.py`: 7 passed
- `tests/pm/test_download_mirrors.py`: 13 passed
- `tests/pm/test_install_default_closure.py`: 14 passed
- `tests/pm/test_plugin_declarations.py`: 11 passed
- `tests/pm/test_plugin_survival_contract.py`: 17 passed, 12 warnings
- `tests/providers/test_profile_host_seams.py`: 6 passed
- `tests/providers/test_profile_miss_ttl.py`: 5 passed
- `tests/providers/test_provider_list_memo_identity.py`: 2 passed
- `tests/providers/test_registry_home_scope.py`: 3 passed
- `tests/run_agent/test_run_agent_api_kwargs.py`: 85 passed
- `tests/run_agent/test_run_agent_init_memory.py`: 17 passed
- `tests/run_agent/test_run_agent_misc.py`: 48 passed
- `tests/run_agent/test_usage_window_402_falls_back.py`: 2 passed
- `tests/scripts/desktop_update/test_desktop_update_windows_timestamp.py`: 1 skipped
- `tests/scripts/install/test_install_sh_shell_path.py`: 4 passed
- `tests/scripts/test_check_detached_spawns.py`: 1 failed, 25 passed
- `tests/scripts/test_fresh_source_install.py`: 1 failed, 2 passed
- `tests/test_hermes_logging.py`: 46 passed, 4 skipped
- `tests/test_hermes_state_core.py`: 164 passed
- `tests/test_hermes_state_search.py`: 161 passed
- `tests/test_managed_runtime_resolution.py`: 8 passed
- `tests/test_p2_backfill_remainder.py`: 5 passed
- `tests/test_proc_cwd.py`: 2 passed
- `tests/test_provider_registry_seam.py`: 34 passed
- `tests/test_run_tests_parallel_timeout_verdict.py`: 11 passed
- `tests/tools/test_bot_desktop_browser_fence.py`: 5 passed
- `tests/tools/test_bot_desktop_placement.py`: 22 passed
- `tests/tools/test_browser_camofox.py`: 21 passed
- `tests/tools/test_browser_cdp_tool.py`: 45 passed
- `tests/tools/test_browser_pm.py`: 17 passed
- `tests/tools/test_browser_profile_live_cdp.py`: 5 passed
- `tests/tools/test_browser_profile_scope_edges.py`: 23 passed, 1 skipped
- `tests/tools/test_browser_real_profile.py`: 69 passed, 1 skipped
- `tests/tools/test_browser_snapshot_threshold.py`: 9 passed
- `tests/tools/test_browser_tool_real_profile.py`: 31 passed
- `tests/tools/test_browser_vault_plugin_isolation.py`: 11 passed
- `tests/tools/test_builtin_browser_bot_desktop_fence.py`: 6 passed
- `tests/tools/test_builtin_browser_cdp_override.py`: 17 passed
- `tests/tools/test_builtin_browser_cleanup.py`: 8 passed
- `tests/tools/test_builtin_browser_cloud_fallback.py`: 3 passed
- `tests/tools/test_builtin_browser_cloud_provider_cache.py`: 6 passed
- `tests/tools/test_builtin_browser_command_timeout_race.py`: 2 passed
- `tests/tools/test_builtin_browser_env_loopback_no_proxy.py`: 9 passed
- `tests/tools/test_builtin_browser_eval_ssrf.py`: 12 passed
- `tests/tools/test_builtin_browser_eval_supervisor_path.py`: 8 passed
- `tests/tools/test_builtin_browser_hardening.py`: 8 passed
- `tests/tools/test_builtin_browser_headed_mode.py`: 5 passed
- `tests/tools/test_builtin_browser_hybrid_routing.py`: 9 passed
- `tests/tools/test_builtin_browser_lightpanda.py`: 38 passed
- `tests/tools/test_builtin_browser_lightpanda_serve.py`: 26 passed, 1 skipped
- `tests/tools/test_builtin_browser_offered_by_default.py`: 3 passed
- `tests/tools/test_builtin_browser_open_timeout.py`: 10 passed
- `tests/tools/test_builtin_browser_orphan_reaper.py`: 20 passed
- `tests/tools/test_builtin_browser_real_profile_pin.py`: 4 passed
- `tests/tools/test_builtin_browser_secret_exfil.py`: 9 passed
- `tests/tools/test_builtin_browser_ssrf_local.py`: 20 passed
- `tests/tools/test_builtin_browser_supervisor_capture.py`: 2 passed
- `tests/tools/test_builtin_browser_supervisor_healthcheck.py`: 2 passed
- `tests/tools/test_builtin_browser_use_session_expiry.py`: 3 passed
- `tests/tools/test_builtin_browser_windows_headless.py`: 3 passed, 1 skipped
- `tests/tools/test_cronjob_tools.py`: 140 passed
- `tests/tools/test_delegate_child_cache_ttl.py`: 28 passed
- `tests/tools/test_delegation_profile_route.py`: 18 passed
- `tests/tools/test_delegation_route_fields.py`: 15 passed
- `tests/tools/test_file_tools_live.py`: 25 passed
- `tests/tools/test_kanban_descendant_scope.py`: 4 passed
- `tests/tools/test_mcp_tool_issue_948.py`: 19 passed
- `tests/tools/test_process_wait_auto_notify.py`: 5 passed
- `tests/tools/test_send_message_tool.py`: 43 passed
- `tests/tools/test_session_model_mid_turn_steer.py`: 39 passed
- `tests/tools/test_skill_manage_library_fallback.py`: 14 passed
- `tests/tools/test_skill_manager_tool.py`: 89 passed
- `tests/tools/test_skill_search.py`: 78 passed
- `tests/tools/test_skill_usage.py`: 31 passed
- `tests/tools/test_ssh_environment.py`: 2 failed, 59 passed, 14 skipped
- `tests/tools/test_startup_latency_regressions.py`: 12 passed
- `tests/tools/test_terminal_background_real_local.py`: 2 passed
- `tests/tools/test_tool_description_brand_leak.py`: 5 passed
- `tests/tools/test_tool_search.py`: 47 passed
- `tests/tools/test_web_extract_budget.py`: 24 passed
- `tests/tools/test_web_extract_local_pdf.py`: 16 passed, 2 skipped
- `tests/tools/test_web_extract_timeout.py`: 3 passed
- `tests/tools/test_web_keyed_fallbacks.py`: 6 passed
- `tests/tui_gateway/test_change_watcher.py`: 31 passed, 1 warning
- `tests/tui_gateway/test_change_watcher_sessions.py`: 3 passed
- `tests/tui_gateway/test_compute_host.py`: 1 passed
- `tests/tui_gateway/test_kanban_notify_poller.py`: 12 passed
- `tests/tui_gateway/test_tui_gateway_server.py`: 693 passed
- `tests/tui_gateway/test_tui_gateway_server_browser_manage.py`: 22 passed, 1 warning
- `tests/tui_gateway/test_undo_redo.py`: 4 passed
