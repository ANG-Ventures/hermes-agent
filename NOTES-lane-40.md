# Lane 40 (t_3c94376a) parked notes. WIP only: delete this file from the final parity/s3/lane-40 commit.

Final branch = ONE commit on 3307790714c with the files below (not this history, not this file). No rebase.

## Files done (marker-free, compile, ruff F821/F811 clean on both plugin dirs)
All 15 lane files. Extra edits outside the lane:
- plugins/platforms/discord/{adapter_command_sync,adapter_live_gates,standalone_rest}.py, standalone_rate_limit.py DELETED (429 pacing moved to standalone_rest)
- plugins/platforms/telegram/telegram_media_fetch.py
- tests/plugins/platforms/test_discord_standalone_rate_limit.py
- tests/gateway/test_{telegram_documents,spoken_wake_word_gate,discord_command_sync_recovery,discord_slash_scope}.py, tests/cron/test_cron_channel_sends_record.py (adapted to upstream's API; no lane owns them)

## Silent auto-merge breaks fixed in discord/adapter.py
- `import threading` was dropped (NameError in the constructor)
- `if flush_cancelled: raise` had landed in `_close_client_and_release` (NameError on every disconnect); now at the end of `disconnect`

## How tests were run
Merged tree + scaffold, `test-gate --remote` on ACE-MEDIA (msa2-4 refused local admission on memory). Scaffold also used
parity/s3/lane-42-wip (4f7c2a18ad5) files, fork-only names appended to gateway/status.py and gateway/run_config_loaders.py,
and a TEST_PLACEMENT_ROOT_RECEIPT stub in tests/conftest.py. None of that is in this branch.
Needs `uv sync --locked --extra all --extra messaging --group dev --python 3.14`.

## Lane test files, last result
PASS: discord_split_cap 6, discord_sync_limit 4, telegram_cold_boot_queue 4, telegram_conflict 14, discord_connect 31,
discord_slash_commands 21, dm_topics 13, telegram_network 25, telegram_reply_quote 6
RED:
- telegram_topic_mode 22/23: test_group_new_keeps_existing_reset_semantics expects reset_session(..., preserve_route_preferences=True). Probably lane 05 (gateway/slash_commands_session.py); not confirmed
- telegram_noise_filter 141/142: test_telegram_final_response_maps_credential_resolution_errors gets the generic text. Cause not found
- telegram_rich_messages 58/61: 2 redaction tests also fail on pure upstream (8868ca718ca), pass on the fork base (whose file has 38 tests);
  test_rich_send_success_survives_index_persistence_failure needs rich_sent_store._enqueue_write (lane 09)

## Other test files: 91 fork-changed files naming these modules were run once; 40 were not rc=0 (3 of those collected or ran nothing)
Passing after adaptation: spoken_wake_word_gate 36, discord_command_sync_recovery 16, discord_slash_scope 15
Red, looks like MINE or a stale test, still to do:
- tests/plugins/test_telegram_offline_backlog_ptb.py: 3 fail, fork base passes 5/5. Probe: the offline text is NOT lost, it is
  merged into the voice event (one VOICE event, text "offline question"). Suspect claim_pending_text/absorb_claimed_text
  (telegram_text_photo_pairing). Decide: keep them separate or adapt the test. Only the cold-boot case was probed
- test_gateway_platform_event_hook: 11 handlers, test says 8 (upstream added dice, contact, forum-topic). Adapt the counts
- test_telegram_intake_sentinel: __new__-built adapter lacks _polling_conflict_quiet_since. Set it in the test
- test_session_key_producer_contract: drop the stale TelegramAdapter.get_chat_info allowlist row; its 2 SessionKeyConflict fails are separate, untraced
- test_telegram_restart_parity cold boot: StopIteration from build_update_processor under the mocked telegram; untraced
- test_no_atomic_write_on_loop_platform_plugins: new telegram/adapter.py rows (_flush_text_batch, _handle_location_message, _handle_media_message) go through session/log-salt code; email rows are not ours; untraced
- test_platform_warning_profile_scope, test_midturn_reconnect_probe, test_queued_followup_unconfirmed_release: untraced
Red on a name missing from another file in the scaffold (candidates for BLOCKED-BY; re-run on the assembled tree):
- restart_backfill*, : SessionStore.has_platform_message_id_answerable (gateway/session.py, lane 34); also GatewayRunner._release_held_platform_message / _note_held_platform_message
- telegram_documents 24/30, buzz_adapter, slack: warning_notifications_enabled(chat_id=) (gateway/warning_notifications.py; no owner looked up). slack also has a tuple/.success failure, untraced
- cron_channel_sends_record 1/12: tools.send_message_tool gone
- completion_admission, discord_slash_single_delivery: gateway.run_busy.chat_queue_in_process
- discord_chat_identity, discord_session_key_migration_concurrency, discord_producer_matrix: fork session-key code (migrate_discord_session_keys, group/channel key)
- commands, discord_skill_scan_offloop, web_server: hermes_cli.kanban_db._worker_processes
- others: see the error named in the card thread or re-run

## Left
1. The red list above. 2. Moved-function, import, signature-break and registry-feature rows of lane 40 in LANES-20261222-s3.json: answer each in the ledger.
3. Ledger must explain: TelegramAdapter._download_media_with_retry dropped for upstream fetch_telegram_file (retry delays 2 s/5 s, was 0.5/1 s; same timeouts);
   split cap removed (upstream delivers every chunk), fork cap tests dropped; wall-clock assert removed from test_telegram_network.
4. FOLLOWUP: cron/fork_ext/channel_sends_record.py still does getattr(_cap_split_chunks); harmless (falls back to all chunks), docstring stale.
5. git merge --abort, one commit on 3307790714c, push parity/s3/lane-40, hand back.
