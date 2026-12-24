# Lane 13 (gw-platforms) ledger, parity slice 2 (upstream v0.23.0)

Card t_cea3ac45. Ours 387f58d33da3, theirs 2bd378ed1b8d, base 818c13be1dc4. Conflict fingerprint reproduced: `24cfa78d683c...`.
24 files resolved, 5 `extra_edits`, no deletions. Lint normalising (R4) was used on all 24; 38 hunks were left and resolved by hand.

## Read this first

- OPERATOR-DECISION: upstream's shared runtime takes over the queue for messages that arrive while a turn runs. In `base.py`, `_handle_message_while_active` now sends every busy message that is not a command to `dispatch_busy_burst` as soon as `runner.session_authority` exists, and gateway boot always creates it. I found no config key that turns it off. For those messages the code below that line does not run, including `_busy_session_handler`, which is where the fork's /queue, hold, steer and person-first handling starts. The new `gateway/session_*.py` files do not use `queue_mgmt`. I took upstream's side, because the rest of v0.23.0 is built on it, and kept the fork code in place below it. What I read is the adapter side only; whether the runner side restores the fork's behaviour belongs to lanes 09 and 11. The person-first and queue tests must run on the assembled tree before this slice lands. The alternative is to make `_shared_runtime_owns_input` return False, which keeps the fork queue but leaves busy messages out of upstream's durable queue. I did not test that alternative.

## Files

- `gateway/authz_mixin.py`: both. Upstream's `_names_receiving_bot` check, and inside it the fork's guard: a named secondary profile whose adapter slot is empty resolves to nothing, not to the primary bot.
- `gateway/config.py`: upstream structure (plugin platforms declare their own connected check), fork additions kept.
- `gateway/config_env.py`: upstream structure. The per-platform env steps moved to each plugin's `gateway_env.py`. Kept from the fork: inspect-only loads, the profile name in the disable warning, the enablement probe, the missing-token error. The fork's change to `_whatsapp` has no home in this lane; see the first follow-up.
- `gateway/display_config.py`: upstream structure (tiers live on the plugin entry) with the fork's per-channel display settings and `tool_inflight_notice_seconds`.
- `gateway/platforms/api_server.py`: upstream structure. `_SessionEventQueue` is upstream's; it does the same job as the fork's `_put_from_thread` version. git had kept both sides' flush after the run. I removed the first one, because it waits before the outcome is recorded, and a disconnect in that window would book a finished turn as cancelled.
- `gateway/platforms/api_server_openai_routes.py`: upstream structure. Parsing moved out of `_handle_responses` into `_parse_responses_input` and `_parse_conversation_history`; the fork's `relabel_client_history` moved with it.
- `gateway/platforms/api_server_turn_boundary.py`: both. Upstream's suffix flag is checked, and so is the fork's proven boundary.
- `gateway/platforms/event.py`: both field sets.
- `gateway/platforms/webhook.py`: both.
- `gateway/platforms/base.py`: both. The fork's ownership-guarded, off-loop lock release is kept and now imports from `gateway.status_scoped_locks`. The macOS proxy cache is the fork's, with `reset_macos_proxy_cache` kept as an alias. Post-delivery callbacks go through upstream's helper with the fork's per-callback time limit.
- `plugins/platforms/discord/adapter.py`: upstream's module split with the fork deltas on top.
- `plugins/platforms/telegram/adapter.py`: both (`reply_expected` and `edit_revision`). Three lint fixes in fork lines; the two messages print the same text.
- `plugins/platforms/matrix/adapter.py`, `slack/adapter.py`, `line/adapter.py`, `wecom/adapter.py`, `photon/cli.py`: both.
- `plugins/platforms/weixin/adapter.py`: upstream's move from `gateway/platforms/weixin.py`. The fork's ordered write lane replaces upstream's `asyncio.to_thread` plus lock; `ContextTokenStore.set` stays synchronous, as the fork tests expect.
- Tests: union in all seven. No test dropped.
- `extra_edits`: only the import path (`gateway.platforms.weixin` / `yuanbao` to `plugins.platforms.*.adapter`) and the text that names it.

Names missing from the result: `_ENV_STEPS`, `_whatsapp` (moved to plugins), `_SessionEventQueue._put_from_thread` (replaced). The browser-control handlers in api_server.py went with upstream's removal.

## Registry features

All of these were read in the merged code. None was tested.

- row 0 (Discord typing): survived. `_issue_typing_token`, `_typing_token_is_current`, `_keep_typing`, `_stop_typing_refresh` in base.py; `send_typing` / `stop_typing` with `token` and the 5 s refresh in discord.
- row 1 (wake kinds): survived in this lane. `MessageEvent.wake_kind`.
- row 3 (model pins, reply mismatch): `canonicalize_session_source` and `_infer_session_chat_type` are in the discord adapter. I found no announcement code in this lane's file.
- row 8 (telegram pending updates): survived. The recovery paths pass `drop_pending_updates=False`; `drop_pending_on_cold_boot` stays opt-in.
- rows 18, 19 (/branch, /merge): survived in this lane. `archive_thread` is there, and every function in the discord adapter with branch, merge or thread in its name matches the fork.
- row 21 (free-response channels): survived. `_discord_free_response_channels`, `_self_is_raw_mentioned`.
- row 22 (telegram intake sentinel): survived. `_observe_intake_update`, `_intake_last_update_id`.
- row 61 (one PairingStore): survived. `shared_pairing_store()` in the admission path.
- row 68 (reply before post-turn hooks): survived in base.py. `_fire_post_delivery_callback` and the per-callback limit. The goal checks are in lanes 09 and 11.

## Follow-ups

- FOLLOWUP: plugins/platforms/whatsapp/gateway_env.py (no lane, new upstream file) needs the fork's WHATSAPP_ENABLED opt-out rule. The fork kept it in config_env._whatsapp, which upstream replaced with this file. Upstream disables only on the exact strings false/0/no, so `off`, ` false ` and an empty value stop being an opt-out, and tests/gateway/test_whatsapp_optin_gate.py::test_set_false_env_beats_yaml_enable fails. In _enabled_flag: import `_getenv` from gateway.config and drop the `getenv` import; `raw = _getenv("WHATSAPP_ENABLED", None)`; disable when `wa_cfg is not None and raw is not None and not is_truthy_value(raw)`; else enable when `is_truthy_value(raw or "")`. I ran that version of the function on six values and it gave the fork's results.
- FOLLOWUP: tests/gateway/test_artifact_transport_off_loop.py (no lane, merged clean) should be deleted. It tests the browser-control artifact handlers, which upstream removed from api_server.py with the rest of browser control (b87977cadd).
- FOLLOWUP: gateway.status.release_scoped_lock is gone: upstream moved it to gateway/status_scoped_locks.py, and base.py now imports it from there. These tests (no lane) still patch the old place and will fail or patch nothing; repoint them to gateway.status_scoped_locks: tests/gateway/test_platform_lock_acquire_off_loop.py (10 places), tests/gateway/test_discord_connect.py lines 829, 944, 1105, tests/gateway/test_loop_io_residue_offloop.py:193, tests/gateway/test_telegram_restart_parity.py:101, tests/gateway/test_whatsapp_connect.py:217, tests/test_p2_backfill_remainder.py:68. acquire_scoped_lock stays in gateway.status; do not move those patches.
- FOLLOWUP: tests/gateway/test_no_atomic_write_on_loop_platform_plugins.py (no lane): on the staged tree its scanner reports one new site, google_chat dispatch_http_event -> _release_unadmitted -> decr -> _save -> os.replace, and no longer finds the baseline row feishu connect -> os.replace. Move the google_chat write off the loop (asyncio.to_thread) and drop the feishu row. Rerun it on the assembled tree first: files with markers were in the scan.
- FOLLOWUP: tests/gateway/test_no_sync_syscalls_on_event_loop.py (no lane): the PER_MESSAGE_BASELINE row for gateway/platforms/qqbot/adapter.py needs the new path plugins/platforms/qqbot/adapter.py. I did not run this scanner.
- FOLLOWUP: docs/sync/fork-features.json (no lane): the path gateway/platforms/yuanbao.py is now plugins/platforms/yuanbao/adapter.py.
- FOLLOWUP: ruff: the extra_edits tests have 14 findings under upstream's ruff.toml (test_person_first_pick_paths.py, test_shutdown_pending_flush_off_loop.py, test_weixin_state_write_off_loop.py). They were there before this slice; I changed only imports in those files. Fix them with the other fork files when ruff.toml starts to apply.

## Checks

    conflict markers in the 24 files: 0; all 24 compile, and so do the 5 extra_edits
    ruff 0.15.22, upstream's ruff.toml, the 24 files: 0 findings
    same, the 5 extra_edits: 14 findings, all in lines I did not change
    function names against both sides: only the names listed above are missing

Test files: NOT RUN. `tests/conftest.py` and `tests/gateway/conftest.py` still hold other lanes' markers in the staged tree, and so do `gateway/session.py`, `hermes_cli/config.py` and `utils.py`.

In their place, a throwaway script (not committed) pulled single functions out of the merged files and ran them with stand-ins: the turn boundary, the post-delivery time limit, the intake adapter choice, the Responses input relabelling and the session event queue. All gave the expected result. This says nothing about the assembled gateway.
