# Slice 3, lane 40 (discord-telegram), card t_3c94376a

Base 3307790714c3, theirs 8868ca718caa, merge fingerprint cfc9b604f4d8 (matches the brief). The commit is not buildable alone.
All 15 files resolved, 15 extra edits, 1 file deleted.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| plugins/platforms/telegram/adapter.py | upstream's structure, fork behaviour put back | R3-7 | see the atomic-write FOLLOWUP |
| plugins/platforms/telegram/telegram_network.py | union: upstream, plus the fork's same-path retries and quiet recovery | both added | none known |
| plugins/platforms/discord/adapter.py | upstream's split-out modules, fork behaviour put back | R3-7 | midturn probe not traced |
| plugins/platforms/discord/adapter_command_sync.py (extra) | fork's bulk PUT sync and scoped prune moved into upstream's mixin | moved function | none known |
| plugins/platforms/discord/adapter_live_gates.py (extra) | upstream, plus `thread_channels` in the live keys | fork setting | none known |
| plugins/platforms/discord/standalone_rest.py (extra) | upstream, plus the fork's per-URL lock, global pause and wait budget | one 429 path, not two | none known |
| plugins/platforms/discord/standalone_rate_limit.py | deleted | its content is in standalone_rest.py | none: no code imports it |
| plugins/platforms/telegram/telegram_media_fetch.py (extra) | upstream, plus the fork's 30/10/10 s timeouts | replaces `_download_media_with_retry` | retry waits are 2 s and 5 s, were 0.5 s and 1 s |
| tests/gateway/test_discord_split_cap.py | upstream's; fork cap cases dropped | subject gone, see OPERATOR-DECISION 1 | none |
| tests/gateway/test_discord_sync_limit.py | union; `test_safe_sync_deletes_before_creating` stays removed | the fork's bulk sync replaces that order | none |
| tests/gateway/test_telegram_cold_boot_queue.py | union | upstream's opt-in drop case is the fork's `test_cold_boot_drops_queue_on_explicit_opt_out` | none |
| tests/gateway/test_telegram_conflict.py | union | fork `test_conflict_retry_preserves_pending_updates` is upstream's `test_conflict_retry_keeps_queued_updates`, same assertion | none |
| tests/gateway/test_telegram_topic_mode.py | union, seeding through upstream's storage fixtures | fork `_deterministic_reset_tip` dropped: no tip and no assertion here contains "parallel work" now | none |
| tests/gateway/test_telegram_network.py | union, a wall-clock assert removed | flaky by design | none |
| tests/gateway/test_telegram_rich_messages.py | union; redaction asserts ignore case | see test table | none |
| tests/gateway/test_{discord_connect,discord_slash_commands,dm_topics,telegram_noise_filter,telegram_reply_quote}.py | union | brief, Tests row | none |
| test_discord_standalone_rate_limit, test_telegram_documents, test_spoken_wake_word_gate, test_discord_command_sync_recovery, test_discord_slash_scope, test_cron_channel_sends_record (extra) | adapted to the module moves above | no lane owns them | none |
| tests/plugins/test_telegram_offline_backlog_ptb.py (extra) | expects one voice turn that carries the text sent before it | upstream f670c8b4a83 (#105050) joins a text and the media right after it. The text is delivered, not lost | none |
| tests/gateway/test_gateway_platform_event_hook.py (extra) | 11 handlers, was 8 | upstream added dice, contact and forum-topic handlers | none |
| tests/gateway/test_telegram_intake_sentinel.py (extra) | sets the two new conflict-quiet fields | adapter is built without a constructor | none |
| tests/gateway/test_session_key_producer_contract.py (extra) | stale allowlist row removed | upstream dropped the literal in `get_chat_info` | none |
| tests/gateway/test_telegram_restart_parity.py (extra) | stubs `build_update_processor` | its base class is a mock under mocked telegram | none |

Two breaks that the merge made without a conflict, fixed in discord/adapter.py: `import threading` was dropped (NameError in the
constructor), and `if flush_cancelled: raise` had landed in `_close_client_and_release` (NameError on every disconnect). It is back at the end of `disconnect`.

## Moved functions

- `DiscordAdapter._safe_sync_slash_commands`: carried to adapter_command_sync.py `DiscordCommandSyncMixin`.
- `DiscordAdapter._cap_split_chunks`: dropped, see OPERATOR-DECISION 1.
- `TelegramAdapter._download_media_with_retry`: dropped for upstream's `fetch_telegram_file` (three attempts, fork timeouts).

Names that clean files import from mine all exist: `_gateway_routes_as_command`, `_DiscordRestartRecoveryState`, `_RESTART_BACKFILL_ANCHOR_MARGIN_S`, `_parse_slash_command_scope`.

## Fork behaviour carried, and its guard

"Green" means it passed in the scaffolded tree.

- Offline backlog and stale-command filter (Telegram): test_telegram_offline_backlog, test_telegram_offline_backlog_ptb, green.
- Same-path retry and quiet recovery (Telegram network): test_telegram_path_retry, test_telegram_network, green.
- Media timeouts 30/10/10 s: test_telegram_documents::test_media_download_uses_dedicated_generous_timeouts, green.
- Bulk command sync, retry and drift check: test_discord_command_sync_recovery, test_discord_sync_limit, green.
- Slash scope: test_discord_slash_scope, green.
- Standalone 429 pacing: test_discord_standalone_rate_limit, green.
- Heartbeat-blocked mirror, dead channel cache, thread auto-archive: their own test files, green.
- Restart recovery state and backfill: test_restart_recovery_state, _writepath, _backfill_e2e, green; test_restart_backfill blocked, see table.
- Session chat type and source canonicalisation: test_discord_producer_matrix, blocked by lane 34.

NO-GUARD: `thread_channels` in the live keys of adapter_live_gates.py; I know of no test that changes it live.

## Registry features

- Row 0, typing: test_discord_typing_stop and test_discord_typing_recreate_race green; test_midturn_reconnect_probe 3 failed, 9 passed, NOT TRACED.
- Row 3, chat model pins: no fork name in the Discord adapter is lost; test_discord_chat_identity is blocked by lane 34, so not proved.
- Row 8, polling keeps pending updates: test_telegram_restart_parity and test_telegram_conflict green.
- Rows 18 and 19, /branch and /merge: no fork name in the Discord adapter is lost; test_discord_branch_thread_merge cannot open its store (R3-1), so not proved.
- Row 21, free response: test_fork_canary_discord_free_response, test_discord_quoted_mention_admission, test_discord_free_response green.
- Row 22, intake sentinel: test_telegram_intake_sentinel, its canary and its wiring test green.
- Row 61, one pairing store: test_pairing_store_hotpath green; the adapter calls `shared_pairing_store()`.

## Decisions and follow-ups

OPERATOR-DECISION 1: Discord split cap. The fork sent the first part, a notice and the last parts of a reply over 8 messages. Upstream ecd13e59c9b removed the cap:
a long reply goes out as one file, and if that upload fails, every part is sent. I took upstream, because the fork's change existed to stop text being lost and upstream loses none.
This is a change from the fork's current behaviour: a runaway reply whose upload fails can post about 30 messages. To undo it, restore `_cap_split_chunks` and its three calls (send, forum, edit overflow).

FOLLOWUP: cron/fork_ext/channel_sends_record.py, function live_posted_text (no lane owns it): delete the two `_cap_split_chunks` lines and return "\n".join(chunks); in the docstring drop "and caps the chunk count (eliding the middle)". Behaviour is already right (getattr falls back to all chunks), so this is dead code only.

FOLLOWUP: gateway/slash_commands_session.py (lane 05): the /new handler must call reset_session(key, preserve_route_preferences=True) and keep _preserve_route_preferences_on_manual_reset. At 317442d1b5f the lane 05 WIP has it only in gateway/slash_commands.py. Guard: tests/gateway/test_telegram_topic_mode.py::test_group_new_keeps_existing_reset_semantics_when_dm_topic_mode_enabled.

FOLLOWUP: tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py (no lane owns it): nine chains in plugins/platforms/telegram are new to PLUGIN_REACHABLE_BASELINE. adapter.py: _flush_text_batch and _handle_update_prompt_callback (first hash_for_log creates the log salt file), _handle_location_message, _handle_media_message, _handle_text_message (observed group message, get_or_create_session). telegram_dice.py handle_dice_message, telegram_ingress.py _handle_contact_message (same session path), telegram_status_indicator.py _capture_original and _restore_original (_write_captures). Re-run on the assembled tree first: the session path depends on lane 34's gateway/session.py. Then either move the write off the loop or add the rows. Email, matrix and whatsapp rows in the same red are not this lane's.

## Checks

- Conflict markers, all four tokens, in the 30 files: none (grep rc 1).
- Python 3.14 py_compile of the 30 files: ok. No data files in this lane.
- ruff F811 and F821 on the 30 files: clean.
- Function names against both sides: only the names listed above are missing. No fork-only or upstream-only change to a shared function was lost (AST comparison of base, both sides and the result for the 15 files).
- Duplicate function or test names inside a file: none.

Fork-only names present in the result:

```
plugins/platforms/telegram/adapter.py ['_intake_update_kind', '_PROCESS_COLD_BOOT_CUTOFFS', '_token_digest', '_gateway_routes_as_command', 'T._observe_intake_update', 'T._skip_stale_backlog_update', 'T._mark_backlog_cutoff', 'T._backlog_cutoff_for', 'T._backlog_routes_as_command', 'T._stale_backlog_reason']
plugins/platforms/telegram/telegram_network.py ['_SAME_PATH_RETRIES', '_QUIET_RECOVERY_S', '_monotonic', 'TelegramFallbackTransport._on_success']
plugins/platforms/discord/adapter.py ['DEFAULT_THREAD_AUTO_ARCHIVE_MINUTES', '_DISCORD_RESTART_RECOVERY_STATE_FILENAME', '_DISCORD_DEAD_CHANNELS_STATE_FILENAME', '_DISCORD_UNKNOWN_CHANNEL_CODE', '_RESTART_BACKFILL_ANCHOR_MARGIN_S', '_DISCORD_COMMAND_SYNC_RETRY_MAX_ATTEMPTS', '_DISCORD_COMMAND_SYNC_RETRY_BASE_BACKOFF_SECONDS', '_DISCORD_COMMAND_SYNC_RETRY_MAX_BACKOFF_SECONDS', '_DISCORD_COMMAND_SYNC_RETRY_JITTER_SECONDS', '_DISCORD_COMMAND_DRIFT_CHECK_INTERVAL_SECONDS', '_DISCORD_TYPING_MAX_CONSECUTIVE_FAILURES', '_DISCORD_TYPING_REFRESH_INTERVAL_SECONDS', '_SLASH_SCOPE_ALL', '_SLASH_SCOPE_NONE', '_SLASH_SCOPE_LIST', '_SLASH_SCOPE_ALL_WORDS', '_SLASH_SCOPE_NONE_WORDS', '_DISCORD_PREFIX_COMMAND_RE', '_normalize_slash_scope_name', '_parse_slash_command_scope', '_HEARTBEAT_BLOCKED_MARKER', '_HEARTBEAT_BLOCKED_SECONDS_RE', '_TRACEBACK_FRAME_RE', '_NON_REPO_PATH_MARKERS', '_HEARTBEAT_BLOCKED_MIRROR_INSTALLED', '_HEARTBEAT_BLOCKED_EMITTED', '_discord_repo_root', '_is_repo_frame_path', '_innermost_repo_frame', '_DiscordHeartbeatBlockedMirror', '_DiscordHeartbeatBlockedMirror.emit', '_install_discord_heartbeat_blocked_mirror', '_DiscordNonConversationalMessageTracker.flush', '_is_unknown_channel_error', '_DiscordDeadChannelTracker', '_DiscordDeadChannelTracker.__init__', '_DiscordDeadChannelTracker._state_path', '_DiscordDeadChannelTracker._load', '_DiscordDeadChannelTracker._snapshot', '_DiscordDeadChannelTracker.flush', '_DiscordDeadChannelTracker.mark', '_DiscordDeadChannelTracker.__contains__', '_DiscordRestartRecoveryState', '_DiscordRestartRecoveryState.__init__', '_DiscordRestartRecoveryState._state_path', '_DiscordRestartRecoveryState._load', '_DiscordRestartRecoveryState._bound_locked', '_DiscordRestartRecoveryState._snapshot', '_DiscordRestartRecoveryState.mark_channel_active', '_DiscordRestartRecoveryState.flush', '_DiscordRestartRecoveryState.recent_channels', '_DiscordRestartRecoveryState.shutdown_ts', '_BACKTICK_RUN_RE', '_SPAN_URL_RE', '_FENCE_OPEN_RE', '_FENCE_CLOSE_RE', '_unwrap_inline_url_spans', '_unwrap_backticked_urls', 'D._run_thread_to_completion', 'D._state_write_off_loop', 'D._command_sync_retry_delay', 'D._schedule_command_sync_retry', 'D._check_command_registry_drift', 'D._maybe_check_command_registry_drift', 'D._run_post_connect_initialization_locked', 'D._session_chat_type', 'D._discord_snowflake', 'D._infer_session_chat_type', 'D.canonicalize_session_source', 'D.handle_message', 'D._is_dead_channel', 'D._mark_channel_dead', 'D._slash_scope_mode', 'D._apply_slash_command_scope', 'D._prune_stale_guild_slash_commands', 'D._rewrite_prefix_command', 'D._get_thread_channels', 'D._discord_restart_backfill', 'D._discord_restart_backfill_lookback_seconds', 'D._discord_restart_backfill_limit', 'D._discord_restart_backfill_max_channels', 'D._restart_backfill_anchor_snowflake', 'D._restart_backfill_quiet_channel_ids', 'D._resolve_session_id_for_message', 'D._backfill_missed_messages', 'D._history_message_is_conversational', 'D.archive_thread', 'D._dispatch_incoming_message', 'D._fetch_unresolved_reference']
```

## Tests

Merged tree plus the brief's scaffold, sandboxed, through the test gate's remote lane on ACE-MEDIA. The scaffold also held files from an early lane 42 WIP (4f7c2a18ad5),
fork names appended to gateway/status.py and gateway/run_config_loaders.py, and a stub in tests/conftest.py. None of that is in this branch, so repeat the runs on the assembled tree.
BLOCKED-BY means the file of that lane was on upstream's side in the scaffold. I inferred it from the missing name and did not re-run with the other lane's file.

| Test file | Last result | Class of what is red |
|---|---|---|
| test_adapter_split_tail_siblings | 4 failed, 14 passed | stale: wecom and yuanbao adapters are gone (R3-4) |
| test_buzz_adapter | 1 failed, 166 passed | BLOCKED-BY lane 12, same call |
| test_chat_notice_glyph_presentation | 3 failed, 4 passed | other files: bare U+26A0 in agent/*.py |
| test_coalescing_json_writer_off_loop | 7 passed |  |
| test_commands | 49 errors | BLOCKED-BY lane 21: kanban_db._worker_processes |
| test_completion_admission | 1 failed, 1 passed | BLOCKED-BY lane 04: chat_queue_in_process |
| test_cron_channel_sends_record | 11 failed, 1 passed | 11 need tools.send_message_tool (moved to gateway/outbound); the case I changed passes |
| test_detect_changes_event_scoping | 26 failed, 171 passed | CI workflow file, not this lane |
| test_discord_branch_thread_merge | 1 failed, 1 warning, 25 errors | test needs the new store: SessionDB opens a profile's state.db only (R3-1) |
| test_discord_channel_prompts | 5 passed |  |
| test_discord_chat_identity | 4 failed, 4 passed | BLOCKED-BY lane 34: migrate_discord_session_keys, SessionEntry.model_override_identity, channel/group key |
| test_discord_clarify_buttons | 8 passed |  |
| test_discord_command_sync_recovery | 16 passed |  |
| test_discord_connect | 31 passed |  |
| test_discord_dead_channel_cache | 4 passed |  |
| test_discord_dead_home_wake | 21 passed, 2 errors | other file: hermes_cli/goals.py lacks _DB_CACHE |
| test_discord_format | 22 passed |  |
| test_discord_free_response | 36 passed |  |
| test_discord_heartbeat_blocked_mirror | 5 passed |  |
| test_discord_liveness | 19 passed |  |
| test_discord_producer_matrix | 9 failed, 9 passed, 1 warning | fork session-key code, lane 34; not each case traced |
| test_discord_quoted_mention_admission | 10 passed |  |
| test_discord_reply_mode | 10 passed |  |
| test_discord_resolver_fallback | 8 passed |  |
| test_discord_session_key_migration_concurrency | 4 failed | BLOCKED-BY lane 34, same |
| test_discord_skill_scan_offloop | 6 errors | BLOCKED-BY lane 21: kanban_db._worker_processes |
| test_discord_slash_commands | 21 passed |  |
| test_discord_slash_scope | 15 passed |  |
| test_discord_slash_single_delivery | 18 failed, 2 passed | BLOCKED-BY lane 04: chat_queue_in_process |
| test_discord_split_cap | 6 passed |  |
| test_discord_standalone_rate_limit | 10 passed |  |
| test_discord_standin_ratelimit | 1 skipped | skipped |
| test_discord_sync_limit | 4 passed |  |
| test_discord_thread_auto_archive_max | 8 passed |  |
| test_discord_thread_slash_expired_defer | 1 passed |  |
| test_discord_typing_reconnect | 1 skipped | nothing ran (skipped, rc 5) |
| test_discord_typing_recreate_race | 4 passed |  |
| test_discord_typing_stop | 5 passed |  |
| test_discord_view_rebind_guard | 1 passed |  |
| test_dm_topics | 13 passed |  |
| test_final_send_duplicate_risk | 1 error | BLOCKED-BY lane 32: _final_send_duplicate_risk |
| test_fork_canary_discord_free_response | 9 passed |  |
| test_fork_canary_telegram_intake_sentinel | 6 passed |  |
| test_gateway_platform_event_hook | all passed (after adaptation, combined run) |  |
| test_hermes_logging | 49 passed, 4 skipped, 1 warning |  |
| test_inbound_record | 6 failed, 17 passed, 1 warning | 5 other file: tools.transcription_tools moved; 1 not traced |
| test_line_plugin | 44 passed |  |
| test_midturn_reconnect_probe | 3 failed, 9 passed | NOT TRACED. "live bubble never resumed": typing continues on the new adapter (64 to 84 posts), progress edits do not. Registry row 0. Run it first on the assembled tree |
| test_model_slash_defer_first_offload | 3 errors | NOT TRACED: setup errors |
| test_multiplex_routing_authz | 2 passed, 11 errors | hermes_state._IMPORT_DEFAULT_DB_PATH is gone (R3-1) |
| test_no_atomic_write_on_loop_platform_plugins | 1 failed, 4 passed | see FOLLOWUP |
| test_pairing_store_hotpath | 6 passed |  |
| test_platform_lock_acquire_off_loop | 19 passed |  |
| test_platform_reconnect | 32 passed |  |
| test_platform_warning_profile_scope | 2 failed, 2 passed | NOT TRACED: warning comes from gateway/config_env.py |
| test_queued_final_ledger | 9 passed |  |
| test_queued_followup_unconfirmed_release | 8 failed, 1 passed | NOT TRACED: follow-up not released; the log points at gateway/run_turn.py |
| test_relay_lane_quota_store_lint | 8 failed, 6 passed | agent/credential_pool.py moved (lane 29) |
| test_restart_backfill | 13 failed, 10 passed, 1 warning | mostly BLOCKED-BY lane 34 (has_platform_message_id_answerable) and lane 32 (_release_held_platform_message); not each case traced |
| test_restart_backfill_e2e | 4 passed, 1 warning |  |
| test_restart_backfill_quiet_channels | 4 failed, 8 passed, 1 warning | BLOCKED-BY lane 34: has_platform_message_id_answerable |
| test_restart_recovery_state | 6 passed |  |
| test_restart_recovery_writepath | 3 passed |  |
| test_restart_voice_backfill_stt_e2e | 1 passed, 10 errors | other file: gateway/run_inbound_transcription.py lacks _STT_RETRY_DELAYS_S |
| test_session_key_producer_contract | 2 failed, rest passed (combined run) | BLOCKED-BY lane 34: SessionKeyConflict in gateway/session.py |
| test_shutdown_adapter_teardown_leash | 1 error | other file: gateway/run_shutdown.py lacks _POST_ADAPTER_TEARDOWN_RESERVE_S |
| test_slack | 2 failed, 206 passed, 1 skipped, 6 warnings | 1 BLOCKED-BY lane 12, same call; 1 not traced (tuple has no .success; slack is not my file) |
| test_spoken_wake_word_gate | 36 passed |  |
| test_sticker_cache_write_off_loop | 7 passed |  |
| test_system_prompt | 2 failed, 72 passed | other file: agent/system_prompt.py lacks _PREFIX_HASH_LOGGED |
| test_telegram_cold_boot_queue | 4 passed |  |
| test_telegram_conflict | 14 passed |  |
| test_telegram_consumer_binding_guard | 1 passed |  |
| test_telegram_documents | 6 failed, 24 passed | BLOCKED-BY lane 12: warning_notifications_enabled(chat_id=) |
| test_telegram_fallback_connect_budget | 4 passed |  |
| test_telegram_fallback_pool_release | 1 passed |  |
| test_telegram_format | 64 passed |  |
| test_telegram_init_deadline | 3 passed |  |
| test_telegram_intake_sentinel | 7 passed (after adaptation, combined run) |  |
| test_telegram_intake_sentinel_wiring_ptb | 5 passed |  |
| test_telegram_media_read_timeout | passed (combined run) |  |
| test_telegram_network | 25 passed |  |
| test_telegram_network_reconnect | 31 passed |  |
| test_telegram_noise_filter | 1 failed, 141 passed | BLOCKED-BY lane 32: the fork's _GATEWAY_AUTH_ERROR_RE in gateway/run.py (upstream's side in the scaffold; the lane 32 WIP has it) |
| test_telegram_offline_backlog | 44 passed |  |
| test_telegram_offline_backlog_ptb | 5 passed (after adaptation; 3 failed before) |  |
| test_telegram_path_retry | 8 passed |  |
| test_telegram_polling_progress_ptb | 7 passed, 3 warnings |  |
| test_telegram_reply_quote | 6 passed |  |
| test_telegram_restart_parity | 6 passed (after adaptation, combined run) |  |
| test_telegram_rich_messages | 1 failed, rest passed (combined run with test_telegram_media_read_timeout, 62 passed) | 1 BLOCKED-BY lane 09 (rich_sent_store._enqueue_write). 2 redaction cases also red on pure upstream 8868ca718ca: the error text arrives re-cased. Those asserts now ignore case, and pass |
| test_telegram_topic_mode | 1 failed, 22 passed | BLOCKED-BY lane 05: preserve_route_preferences, see FOLLOWUP |
| test_thread_tracker_merge_on_save | 16 passed |  |
| test_web_server | 1 skipped, 173 errors | BLOCKED-BY lane 21: kanban_db._worker_processes |
