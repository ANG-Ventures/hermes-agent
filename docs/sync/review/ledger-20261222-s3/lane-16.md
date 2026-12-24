# Lane 16, media (card t_88e86c34)

Base 3307790714c3, upstream 8868ca718caa, merge fingerprint cfc9b604 (matched). All 20 files resolved, none deleted, 7 extra edits.
The commit is not buildable alone. Tests ran in a half-merged scaffold tree, never in this commit.

## Files
- agent/lsp/manager.py: upstream's resolve_server/start_edit_check structure; fork's per-host cap, crash backoff and slot release put back into it. The cap answers in resolve_server (reason `host cap`) and again before the spawn. Risk: medium, the cap probe takes and frees a slot file on each resolve.
- agent/lsp/eventlog.py: union: upstream's probe-failed bucket and the fork's host-cap bucket, log_spawned, log_server_crashed, log_host_cap_reached. Risk: low.
- tests/agent/lsp/test_client_e2e.py: upstream's, byte for byte.
- tests/agent/lsp/test_workspace.py: union; three fork cases kept (tripwire gitfile, live worktree gitfile, home dotfiles repo).
- agent/verify/runner.py: upstream plus the fork's explicit utf-8 decode in both subprocess calls. Risk: low.
- plugins/video_gen/fal/__init__.py: upstream's visual/controls path plus the fork's coerced-parameter report and duration parser. The requested duration is captured before upstream rewrites it. _render_visual gained an optional last argument `coerced`. Risk: low.
- tools/video_generation_tool.py: upstream; only the fork's wording (`the CLI's tool manager`) kept in two description strings. Risk: low.
- speech/transcription/cloud.py: upstream's module; the fork's Mistral error envelope kept: HTTP status and exception type only, `transient` flag for the gateway's retry, response body never shown. Upstream's `detail` argument of _cloud_failure had no other caller, so it is dropped. The label is upstream's (`Mistral Voxtral`). See OPERATOR-DECISION 1. Risk: low.
- tools/tts_tool.py: upstream plus voice_temp_dir and the fork's profile-neutral, provider-neutral schema text. The fork's dynamic rewrite of output_path is gone: upstream no longer rewrites it, and the static text is already the neutral one. Risk: low.
- tools/vision_tools.py: upstream plus: card OCR refusal on image reads (with the alpha-dropped view), masked image_url in meta, secret masks on the analysis text, path aliases (#314), video-capable provider routing (#209) and yt-dlp page URLs (#211). The aliases are also declared as `compat_args`, because upstream's new required-argument check would refuse them before the handler runs. Risk: medium, _materialize_video joins both sides.
- tests/speech/test_voice_mode.py: union; the fork's short runtime folder for sockets and the platform pins kept.
- tests/agent/test_image_routing.py: union; four fork cases kept.
- tests/agent/test_save_url_image.py: upstream plus the fork's try/finally in the server fixture.
- tools/computer_use/cua_backend_capture.py: upstream's, byte for byte: no line the fork added since the merge base is missing from it. Risk: low.
- tools/computer_use/cua_backend_daemon.py: upstream plus PrivateDaemonOffScreen and _refuse_off_screen_host, imports moved to bots.desktop. Risk: low.
- tools/computer_use/tool.py: upstream plus the bypass cap for a placed worker and the SCREEN_RAIL_ABSENT answer. With upstream's device_task (the user's own computer) the placement probe is skipped. Risk: medium, the interplay with device_task has no test of its own.
- tests/computer_use/test_live_smoke_window_elements.py: upstream's with the fork's one delta: real mcp 2.x models instead of SimpleNamespace.
- tests/tools/test_computer_use_window_elements.py: upstream's, byte for byte, as the manifest note says.
- tests/computer_use/live_cua_0_9_smoke.py: upstream's, byte for byte. Manual smoke script, pytest collects no test from it.
- tests/tools/test_computer_use.py: upstream's, byte for byte. The fork's TestElementTokenAttachment left this file; its three fork-side cases (index_stripped_when_schema_is_token_only, index_kept_when_schema_accepts_both, refused_when_token_only_schema_has_no_token_for_index) are present under the same names in upstream's tests/tools/test_computer_use_element_tokens.py (22 passed).

## Extra edits
- tests/agent/lsp/test_crash_backoff.py: fork test; now drives start_edit_check/resolve_server instead of the removed snapshot_baseline/enabled_for.
- tests/agent/lsp/test_host_cap.py: same change; the capped case now asserts the reason `host cap`.
- tests/plugins/video_gen/test_fal_param_coercion.py: mock handle gained iter_events, which upstream's client path calls.
- tests/tools/test_rail_preflight.py: bots.desktop, approval.context and the device_task argument. ALSO IN LANE 17'S MANIFEST: see FOLLOWUP.
- tests/gateway/test_voice_stt_provider_envelopes.py: broken importer from the manifest: speech.transcription paths, `Mistral Voxtral` wording.
- tests/speech/test_transcription_tools.py: new upstream file, no fork copy, in no lane's list. One Mistral case changed to the fork's envelope (OPERATOR-DECISION 1). Take the whole file.
- tests/tools/test_vision_path_alias_args.py: new, 18 lines: the path aliases pass upstream's argument check.

## Registry
- Row 83 (language servers are capped per host, not per session): kept, in agent/lsp/manager.py (_has_capacity, the slot taken before _spawn_client, release on every exit path) and agent/lsp/eventlog.py (log_host_cap_reached). Tests: tests/agent/lsp/test_host_cap.py, 7 of 8 green, the last waits for lane 03.

## Moved functions
- LSPService.enabled_for: replaced by resolve_server(path).runnable. The fork's cap and crash checks moved into resolve_server. No caller of enabled_for on the LSP service is left in the staged tree.
- LSPService._mark_broken_for_file: replaced by upstream's _detach_broken and _mark_broken_for_file_async. The fork's slot release is in both. No caller of the old name is left.

## Names that clean files import from mine
All present: CRASH_BACKOFF_SECONDS, DEFAULT_MAX_SERVERS_PER_HOST, _sent_duration_seconds, _coerced_params, voice_temp_dir, _alpha_dropped_copy, PrivateDaemonOffScreen.

## OPERATOR-DECISION
1. Mistral STT errors. Upstream now shows the provider's own refusal text (`Mistral Voxtral STT error (HTTP 401): Unauthorized`). The fork hides the response body on purpose and returns a `transient` flag for the gateway's retry. I kept the fork's behaviour with upstream's provider name (`Mistral Voxtral transcription failed: SDKError (HTTP 401)`) and changed upstream's one test case to match. To take upstream's text instead, change _transcribe_mistral and that case, and keep the flag.

## FOLLOWUP
- FOLLOWUP: hermes_cli/config_defaults.py (DEFAULT_CONFIG["lsp"]): lane 03: keep the fork key max_servers_per_host (its WIP has it). Without it the cap still defaults to 3 in agent/lsp/manager.py, but tests/agent/lsp/test_host_cap.py::test_config_default_cap_reaches_the_service is red (KeyError).
- FOLLOWUP: providers/base.py (ProviderProfile): lane 20: keep the fork field native_images_over_aux_vision (its WIP has it). Without it tests/agent/test_image_routing.py::TestDecideImageInputMode::test_profile_native_images_over_aux_vision_lifts_the_aux_rule is red (TypeError).
- FOLLOWUP: gateway/run_inbound_transcription.py (_STT_RETRY_DELAYS_S, _STT_CLIPS and the retry loop; gateway/run_inbound.py re-imports _STT_CLIPS): lane 04: keep them (its WIP has them). They read the `transient` flag that speech/transcription/cloud.py now returns for Mistral. Test: tests/gateway/test_voice_stt_provider_envelopes.py, 4 gateway cases red until then.
- FOLLOWUP: gateway/platforms/base.py (the auto-TTS reply path (`tts_reply_<hex>`, upstream line 217, fork lines 549 to 551)): lane 42: build the path with tools.tts_tool.voice_temp_dir() instead of os.path.join(tempfile.gettempdir(), "hermes_voice"). The fixed folder belongs to whichever user made it first, and every other user on the host then gets EACCES. hermes_cli/voice.py and hermes_cli/cli_voice_mixin.py already call voice_temp_dir.
- FOLLOWUP: tests/tools/test_rail_preflight.py (backend_for_call stub in _computer_use): assembler: lanes 16 and 17 both list this file as an extra edit. TAKE LANE 16'S COPY. It is lane 17's copy (compared with parity/s3/lane-17) plus one parameter, `device_task=None`, which upstream's _backend_for_call now receives.

## Guards
Measured: the same test files run in a control tree that holds upstream's copy of my 20 files. These are red there and green here.
- Per-host cap, spawn log, slot release: tests/agent/lsp/test_host_cap.py (the file does not import with upstream's copy).
- Crash backoff and crash log: tests/agent/lsp/test_crash_backoff.py (the file does not import with upstream's copy).
- fal coerced report and duration parser: tests/plugins/video_gen/test_fal_param_coercion.py, 5 cases.
- Private daemon refused off screen: tests/tools/test_rail_preflight.py::test_placed_worker_never_starts_the_private_daemon_on_the_dispatcher, both modes.
- Bypass capped for a placed worker: test_rail_preflight.py::test_placed_bypass_is_capped_to_standard_and_starts_on_the_shared_daemon and ::test_placed_configured_bounded_still_refuses_under_bypass.
- SCREEN_RAIL_ABSENT answer: test_rail_preflight.py::test_computer_use_placed_worker_without_desktop_gets_screen_message and ::test_computer_use_placed_private_daemon_refusal_is_the_screen_rail.
- Card OCR on image reads, alpha-dropped view: tests/agent/test_redact_cards.py, 8 cases (test_vision_analyze_*, test_alpha_dropped_copy_drops_a_trns_colour_key, test_cancelled_image_read_leaves_no_flattened_copy).
- Masked image_url in meta: test_redact_cards.py::test_native_vision_meta_image_url_is_masked_before_the_clip.
- Path aliases: tests/tools/test_vision_path_alias_args.py, 3 cases.

By reading only, not measured:
- Mistral envelope: tests/gateway/test_voice_stt_provider_envelopes.py, 6 cases (the control tree lacked an unrelated gateway name, so its reds prove nothing).
- Secret masks on the vision analysis text: tests/agent/test_redact_whole_vault.py::test_vision_analysis_text_is_masked. That file is 26 red in both trees, so this is unproven until the redaction files are merged.
- NO-GUARD: video provider routing (#209), _resolve_video_provider_model: no test names it.
- NO-GUARD: yt-dlp page URLs (#211) and their private-address check: no test names them.
- NO-GUARD: voice_temp_dir is per user: no test names it.
- NO-GUARD: neutral wording in the text_to_speech and video_generate schemas: no test asserts it.
- NO-GUARD: utf-8 decode in agent/verify/runner.py: I found no test for it.

## Checks (on the committed files)
```
$ grep for the four conflict tokens over the 27 files
none
$ parse and compile the 27 files (no data files in this lane)
27 compile
$ ruff --select E9,F, without F401 (unused import)
none
$ imports inside the staged tree resolve (module and name exist)
all resolve
$ function, class and module names against base, fork and upstream; duplicates inside a file
agent/lsp/manager.py: merged 67; nothing lost, nothing back, no duplicate
agent/lsp/eventlog.py: merged 35; nothing lost, nothing back, no duplicate
tests/agent/lsp/test_client_e2e.py: merged 15; nothing lost, nothing back, no duplicate
tests/agent/lsp/test_workspace.py: merged 13; nothing lost, nothing back, no duplicate
agent/verify/runner.py: merged 21; nothing lost, nothing back, no duplicate
plugins/video_gen/fal/__init__.py: merged 61; nothing lost, nothing back, no duplicate
tools/video_generation_tool.py: merged 30; nothing lost, nothing back, no duplicate
speech/transcription/cloud.py: merged 23; nothing lost, nothing back, no duplicate
tools/tts_tool.py: merged 57; nothing lost, nothing back, no duplicate
tools/vision_tools.py: merged 86; nothing lost, nothing back, no duplicate
tests/speech/test_voice_mode.py: merged 110; nothing lost, nothing back, no duplicate
tests/agent/test_image_routing.py: merged 75; nothing lost, nothing back, no duplicate
tests/agent/test_save_url_image.py: merged 9; nothing lost, nothing back, no duplicate
tools/computer_use/cua_backend_capture.py: merged 44; nothing lost, nothing back, no duplicate
tools/computer_use/cua_backend_daemon.py: merged 46; nothing lost, nothing back, no duplicate
tools/computer_use/tool.py: merged 132; nothing lost, nothing back, no duplicate
tests/computer_use/test_live_smoke_window_elements.py: merged 3; nothing lost, nothing back, no duplicate
tests/tools/test_computer_use_window_elements.py: merged 13; nothing lost, nothing back, no duplicate
tests/computer_use/live_cua_0_9_smoke.py: merged 6; nothing lost, nothing back, no duplicate
tests/tools/test_computer_use.py: merged 133; fork-added lost ['TestElementTokenAttachment.test_index_kept_when_schema_accepts_both', 'TestElementTokenAttachment.test_index_stripped_when_schema_is_token_only', 'TestElementTokenAttachment.test_refused_when_token_only_schema_has_no_token_for_index']; upstream-added lost []; base names gone though upstream keeps []; base names back though upstream removed []; dup []
```

## Tests
Host msa2-4, one pytest process per file, sandboxed HOME, HERMES_HOME unset. The number is the pass that gave the LAST result: 1 = all files that name my modules; 2 = the reds again with some missing fork names filled in; 3 = stopped by the operator's park after 16 files; 4 = 2026-12-23, my own test files, the extra edits and the two redaction files. Passes 1 and 2 ran before the last small fixes to my files and were not repeated (ruling of 01:20 PST).

169 files exit 0, 44 do not.

### Not green
CONTROL-RED = the same cases are red in the control tree, which holds upstream's copy of my files. So the red is not shown to be mine; I did not trace its cause.

| file | pass | result | class |
|---|---|---|---|
| tests/agent/lsp/test_host_cap.py | 4 | 1 failed, 7 passed | BLOCKED-BY lane 03 (config key, FOLLOWUP) |
| tests/agent/test_auxiliary_client.py | 3 | 2 failed, 216 passed | CONTROL-RED |
| tests/agent/test_image_routing.py | 4 | 1 failed, 73 passed | BLOCKED-BY lane 20 (profile field, FOLLOWUP) |
| tests/agent/test_models_dev_provider_capabilities.py | 2 | 3 failed | CONTROL-RED |
| tests/agent/test_redact_cards.py | 4 | 38 failed, 73 passed, 2 skipped | CONTROL-RED |
| tests/agent/test_redact_whole_vault.py | 4 | 26 failed, 7 passed | CONTROL-RED |
| tests/agent/test_run_agent_providers_streaming.py | 2 | 1 error | CONTROL-RED |
| tests/agent/test_vision_routing.py | 2 | 1 failed, 18 passed | CONTROL-RED |
| tests/computer_use/live_cua_0_9_smoke.py | 4 | no tests ran | nothing to run here (skipped or no tests) |
| tests/e2e/core/platforms/test_discord_vc_spoken_reply_with_attachment.py | 2 | 1 skipped | nothing to run here (skipped or no tests) |
| tests/gateway/test_base_auto_tts_output_format.py | 2 | 1 failed, 4 passed | CONTROL-RED |
| tests/gateway/test_discord_voice_mixer.py | 2 | 1 skipped | nothing to run here (skipped or no tests) |
| tests/gateway/test_steer_order_behind_queue.py | 2 | 28 failed, 10 passed | CONTROL-RED |
| tests/gateway/test_vision_enrichment_persistence.py | 2 | 15 failed, 13 passed | CONTROL-RED |
| tests/gateway/test_voice_stt_provider_envelopes.py | 4 | 4 failed, 6 passed | BLOCKED-BY lane 04 (_STT_CLIPS, FOLLOWUP); the 6 cases on my file pass |
| tests/hermes_cli/test_audio_playback_guard.py | 2 | 1 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_browser_connect_media_permissions.py | 2 | 13 errors | CONTROL-RED |
| tests/hermes_cli/test_chat_turn_streaming_tts_arming.py | 2 | 3 errors | CONTROL-RED |
| tests/hermes_cli/test_cli_custom_provider_vision.py | 2 | 2 errors | CONTROL-RED |
| tests/hermes_cli/test_cli_parser_lazy_imports.py | 2 | 3 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_config_migration_60_lsp.py | 2 | 6 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_install_cua_driver.py | 2 | 19 passed, 11 skipped, 1 error | CONTROL-RED |
| tests/hermes_cli/test_managed_vision_capability.py | 2 | 8 errors | CONTROL-RED |
| tests/hermes_cli/test_owned_agent_subprocs.py | 2 | 11 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_sdk_machines.py | 2 | 1 error | CONTROL-RED |
| tests/hermes_cli/test_sdk_profile_services.py | 2 | 9 errors | BLOCKED-BY kanban_db_dispatch names (_RESPAWN_GUARD_*); counts differ from control, not a comparison |
| tests/hermes_cli/test_tts_provider_config_schema.py | 2 | 1 error | CONTROL-RED |
| tests/hermes_cli/test_update_cua_pm.py | 2 | 3 skipped, 4 errors | CONTROL-RED |
| tests/hermes_cli/test_voice_wrapper.py | 2 | 19 errors | CONTROL-RED |
| tests/hermes_cli/test_web_routers_audio_redaction.py | 2 | 11 errors | CONTROL-RED |
| tests/hermes_cli/test_web_server_speak_stream.py | 2 | 16 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_web_server_tts_lease.py | 2 | 9 passed, 1 error | CONTROL-RED |
| tests/hermes_cli/test_webapp_socket_tickets.py | 2 | 37 errors | BLOCKED-BY kanban_db_dispatch names (_RESPAWN_GUARD_*); counts differ from control, not a comparison |
| tests/hermes_cli/test_webapp_voice_relay.py | 2 | 2 errors | CONTROL-RED |
| tests/plugins/test_telegram_update_admission.py | 2 | 1 skipped | nothing to run here (skipped or no tests) |
| tests/run_agent/test_run_agent_providers.py | 2 | rc 4 | not run: pytest could not collect it |
| tests/speech/test_tts_streaming.py | 2 | 1 skipped | nothing to run here (skipped or no tests) |
| tests/tools/builtin/files/test_lint.py | 2 | 4 failed, 5 passed, 1 skipped | CONTROL-RED |
| tests/tools/test_browser_console.py | 2 | 7 failed, 4 passed | CONTROL-RED |
| tests/tools/test_browser_use_cli.py | 2 | 2 failed, 92 passed | CONTROL-RED |
| tests/tools/test_code_execution_packaged_git.py | 2 | 2 failed, 1 passed, 1 skipped | CONTROL-RED |
| tests/tools/test_model_tools.py | 2 | 2 failed, 47 passed | CONTROL-RED |
| tests/tools/test_rail_preflight.py | 4 | 10 failed, 29 passed | 10 red, all outside my files: 8 in the browser tools (old tools.bot_desktop / tools.terminal_scope imports or tool not registered, lanes 17 and 45), 1 in the turn loop (lane 38), 1 in the kanban park call (cause not traced, red in control too) |
| tests/tools/test_zombie_process_cleanup.py | 2 | 1 failed, 11 passed | CONTROL-RED |

### Green
- tests/agent/lsp/test_backend_gate.py (1: 2 passed)
- tests/agent/lsp/test_broken_set.py (1: 5 passed)
- tests/agent/lsp/test_client_e2e.py (4: 14 passed)
- tests/agent/lsp/test_crash_backoff.py (4: 5 passed)
- tests/agent/lsp/test_custom_servers.py (1: 2 passed, 1 warning)
- tests/agent/lsp/test_eventlog.py (1: 3 passed)
- tests/agent/lsp/test_install_and_lint_fixes.py (3: 4 passed)
- tests/agent/lsp/test_install_strategy_manual.py (3: 12 passed)
- tests/agent/lsp/test_late_verdict_freshness.py (3: 1 passed)
- tests/agent/lsp/test_lifecycle.py (1: 3 passed)
- tests/agent/lsp/test_lsp_owned_server.py (1: 4 passed)
- tests/agent/lsp/test_manager_locking.py (1: 1 passed)
- tests/agent/lsp/test_multi_root.py (1: 2 passed)
- tests/agent/lsp/test_native_defaults.py (1: 4 passed)
- tests/agent/lsp/test_nested_root_client_key.py (1: 1 passed)
- tests/agent/lsp/test_python_discovery.py (3: 2 passed)
- tests/agent/lsp/test_root_policy.py (1: 2 passed)
- tests/agent/lsp/test_server_preference.py (1: 4 passed)
- tests/agent/lsp/test_service.py (3: 6 passed)
- tests/agent/lsp/test_stale_diagnostics.py (3: 2 passed)
- tests/agent/lsp/test_windows_binary_resolution.py (1: 1 passed, 1 skipped)
- tests/agent/lsp/test_workspace.py (4: 12 passed)
- tests/agent/lsp/test_workspace_release.py (3: 9 passed)
- tests/agent/lsp/test_workspace_trust.py (3: 2 passed)
- tests/agent/lsp/test_write_never_waits_on_lsp.py (3: 5 passed)
- tests/agent/test_grid_sweep_cli_tui_stream_diagnostics.py (3: 16 passed)
- tests/agent/test_hold_stream_exits.py (3: 10 passed)
- tests/agent/test_image_shrink_recovery.py (1: 17 passed)
- tests/agent/test_save_url_image.py (4: 3 passed)
- tests/approval/test_approval_preapproved_only.py (2: 12 passed)
- tests/bots/desktop/test_bot_desktop_lease.py (1: 9 passed)
- tests/computer_use/test_cua_atexit_teardown.py (1: 1 passed)
- tests/computer_use/test_cua_no_overlay.py (1: 14 passed, 1 skipped)
- tests/computer_use/test_cua_perf_knobs.py (1: 1 passed)
- tests/computer_use/test_live_smoke_window_elements.py (4: 6 passed)
- tests/gateway/test_auto_voice_reply_format.py (2: 14 passed)
- tests/gateway/test_base_auto_tts_profile_scope.py (2: 3 passed)
- tests/gateway/test_base_topic_sessions.py (2: 3 passed)
- tests/gateway/test_discord_background_completion_voice.py (2: 4 passed)
- tests/gateway/test_docker_vision_retry.py (2: 17 passed)
- tests/gateway/test_local_closed_retirement.py (2: 10 passed)
- tests/gateway/test_send_voice_reply_notify.py (2: 1 passed)
- tests/gateway/test_sticker_injection_framing.py (2: 2 passed)
- tests/gateway/test_user_device_computer_use.py (1: 1 skipped)
- tests/gateway/test_vision_memory_leak.py (2: 1 passed)
- tests/gateway/test_voice_command.py (2: 51 passed, 7 skipped, 20 warnings)
- tests/plugins/video_gen/test_fal_controls.py (1: 2 passed)
- tests/plugins/video_gen/test_fal_creative.py (1: 22 passed)
- tests/plugins/video_gen/test_fal_kling.py (1: 49 passed)
- tests/plugins/video_gen/test_fal_kling_wiring.py (1: 2 passed)
- tests/plugins/video_gen/test_fal_muse_video.py (1: 174 passed)
- tests/plugins/video_gen/test_fal_param_coercion.py (4: 5 passed)
- tests/plugins/video_gen/test_fal_plugin.py (1: 166 passed)
- tests/plugins/video_gen/test_fal_reference_parity.py (1: 54 passed)
- tests/plugins/video_gen/test_fal_references.py (1: 26 passed)
- tests/plugins/video_gen/test_fal_video_ops.py (1: 42 passed)
- tests/pm/test_packaged_npm.py (1: 45 skipped)
- tests/session_rules/test_safe_continuation.py (1: 60 passed)
- tests/speech/test_audio_container.py (1: 16 passed)
- tests/speech/test_elevenlabs_tts_errors.py (1: 2 passed)
- tests/speech/test_pre_transcription_hook.py (1: 17 passed)
- tests/speech/test_transcription.py (1: 21 passed)
- tests/speech/test_transcription_dotenv_fallback.py (1: 5 passed)
- tests/speech/test_transcription_tools.py (4: 80 passed)
- tests/speech/test_tts_lease_owner.py (1: 26 passed)
- tests/speech/test_tts_lifecycle_leases.py (1: 18 passed)
- tests/speech/test_tts_macos_output.py (1: 1 passed, 1 skipped)
- tests/speech/test_tts_prepare_spoken.py (1: 10 passed)
- tests/speech/test_tts_speaker_failure_notice.py (1: 3 passed)
- tests/speech/test_voice_client_config.py (1: 18 passed)
- tests/speech/test_voice_mode.py (4: 42 passed, 26 skipped)
- tests/speech/test_voice_output_profile_scope.py (1: 2 passed, 1 skipped)
- tests/speech/test_wake_word.py (1: 69 passed, 4 skipped)
- tests/test_windows_subprocess_no_window_flags.py (1: 15 passed, 3 skipped)
- tests/tools/test_async_bridge.py (1: 6 passed, 1 warning)
- tests/tools/test_browser_computer_use_profile_cache_keys.py (1: 2 passed)
- tests/tools/test_clipboard.py (1: 41 passed)
- tests/tools/test_codex_video_analyze.py (1: 6 passed, 3 skipped)
- tests/tools/test_computer_use.py (4: 82 passed)
- tests/tools/test_computer_use_approval_isolation.py (1: 4 passed)
- tests/tools/test_computer_use_ax_walk_bound.py (1: 5 passed)
- tests/tools/test_computer_use_backend_lifecycle.py (1: 13 passed)
- tests/tools/test_computer_use_backend_plugins.py (1: 5 passed)
- tests/tools/test_computer_use_capture_fence.py (1: 2 passed)
- tests/tools/test_computer_use_capture_routing.py (1: 11 passed)
- tests/tools/test_computer_use_capture_self_window.py (1: 4 passed)
- tests/tools/test_computer_use_cua_0_10_permissions.py (1: 8 passed)
- tests/tools/test_computer_use_cua_0_9.py (1: 12 passed)
- tests/tools/test_computer_use_cua_backend_linux.py (1: 5 passed)
- tests/tools/test_computer_use_cua_daemon_owner.py (1: 3 passed, 1 warning)
- tests/tools/test_computer_use_cua_macos_identity.py (1: 13 passed)
- tests/tools/test_computer_use_cua_standard_daemon.py (1: 11 passed, 7 skipped)
- tests/tools/test_computer_use_delivery_ladder.py (1: 14 passed)
- tests/tools/test_computer_use_device_target.py (1: 1 passed)
- tests/tools/test_computer_use_element_tokens.py (4: 22 passed)
- tests/tools/test_computer_use_fullscreen_capture.py (1: 13 passed)
- tests/tools/test_computer_use_idle_release.py (1: 8 passed)
- tests/tools/test_computer_use_input_target_guard.py (1: 33 passed)
- tests/tools/test_computer_use_native_platform.py (1: 8 skipped)
- tests/tools/test_computer_use_notebook.py (1: 2 passed)
- tests/tools/test_computer_use_observation.py (1: 4 passed)
- tests/tools/test_computer_use_program.py (1: 36 passed)
- tests/tools/test_computer_use_run_steps.py (1: 3 passed)
- tests/tools/test_computer_use_screenshot_dedup.py (1: 12 passed)
- tests/tools/test_computer_use_window_elements.py (4: 24 passed, 1 skipped)
- tests/tools/test_computer_use_zero_bounds.py (1: 3 passed)
- tests/tools/test_computer_use_zero_delivery_verdict.py (1: 3 passed)
- tests/tools/test_config_null_guard.py (1: 4 passed)
- tests/tools/test_delegate_native_vision.py (1: 2 passed)
- tests/tools/test_docker_staged_notes.py (2: 21 passed)
- tests/tools/test_fal_direct_profile_key.py (1: 6 passed)
- tests/tools/test_generation_source_confinement.py (1: 6 passed)
- tests/tools/test_hosted_deny_by_default.py (2: 26 passed)
- tests/tools/test_image_source_unicode_space.py (1: 2 passed)
- tests/tools/test_managed_media_gateways.py (1: 4 passed)
- tests/tools/test_multiplex_tool_cache_scope.py (1: 5 passed)
- tests/tools/test_persist_on_release.py (1: 7 passed)
- tests/tools/test_sandbox_scope_conformance.py (2: 31 passed)
- tests/tools/test_spawn_site_child_env.py (1: 6 passed)
- tests/tools/test_startup_latency_regressions.py (1: 13 passed)
- tests/tools/test_strict_provider_selection.py (1: 28 passed)
- tests/tools/test_tool_schema_profile_stability.py (1: 2 passed)
- tests/tools/test_tts_command_providers.py (1: 64 passed, 2 skipped)
- tests/tools/test_tts_container_repair.py (1: 7 passed, 1 skipped)
- tests/tools/test_tts_deepinfra.py (1: 3 passed)
- tests/tools/test_tts_dotenv_fallback.py (1: 5 passed)
- tests/tools/test_tts_failure_preserves_existing.py (1: 3 passed)
- tests/tools/test_tts_gemini.py (1: 13 passed)
- tests/tools/test_tts_importers.py (1: 10 passed)
- tests/tools/test_tts_instructions.py (1: 7 passed)
- tests/tools/test_tts_kittentts.py (1: 2 passed)
- tests/tools/test_tts_long_form_chunking.py (1: 12 passed)
- tests/tools/test_tts_managed_gateway_selection.py (1: 3 passed)
- tests/tools/test_tts_max_text_length.py (1: 5 passed)
- tests/tools/test_tts_minimax_region.py (1: 11 passed)
- tests/tools/test_tts_mistral.py (1: 12 passed)
- tests/tools/test_tts_openai_config.py (1: 11 passed)
- tests/tools/test_tts_openai_format_fallback.py (1: 13 passed)
- tests/tools/test_tts_opus_routing.py (1: 2 passed)
- tests/tools/test_tts_output_dir_profile_scope.py (1: 1 passed)
- tests/tools/test_tts_output_timestamp.py (1: 1 passed)
- tests/tools/test_tts_path_traversal.py (1: 7 passed)
- tests/tools/test_tts_piper.py (1: 9 passed)
- tests/tools/test_tts_plugin_dispatch.py (1: 19 passed)
- tests/tools/test_tts_provider_authority.py (1: 2 passed)
- tests/tools/test_tts_requirements_passive.py (1: 3 passed)
- tests/tools/test_tts_response_body_cap.py (1: 2 passed)
- tests/tools/test_tts_speed.py (1: 15 passed)
- tests/tools/test_tts_voice_selection.py (1: 9 passed)
- tests/tools/test_tts_write_safety.py (1: 2 passed)
- tests/tools/test_tts_xai_speech_tags.py (1: 8 passed)
- tests/tools/test_video_analyze.py (1: 9 passed)
- tests/tools/test_video_generate_schema.py (1: 8 passed, 49 subtests passed)
- tests/tools/test_video_generation_dispatch.py (1: 19 passed)
- tests/tools/test_video_generation_dynamic_schema.py (1: 5 passed)
- tests/tools/test_video_generation_tool_surface_matrix.py (1: 117 passed)
- tests/tools/test_vision_history_budget.py (2: 11 passed)
- tests/tools/test_vision_native_fast_path.py (1: 22 passed)
- tests/tools/test_vision_path_alias_args.py (4: 4 passed)
- tests/tools/test_vision_region.py (1: 10 passed)
- tests/tools/test_vision_scale_disclosure.py (1: 10 passed)
- tests/tools/test_vision_tools.py (1: 36 passed)
- tests/tools/test_voice_cli_integration.py (1: 31 passed)
- tests/tui_gateway/test_fd_listener_owner.py (1: 22 passed)
- tests/tui_gateway/test_image_ref_message.py (1: 4 passed)
- tests/tui_gateway/test_tui_gateway_server_runtime_fallback_and_tts.py (2: 43 passed)
- tests/tui_gateway/test_turn_tts_profile_context.py (1: 7 passed)
- tests/verify/test_environment_and_runner.py (1: 28 passed)
- tests/verify/test_ledger_and_nudge_integration.py (1: 15 passed)
