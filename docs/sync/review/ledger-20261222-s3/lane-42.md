# Lane 42 (gw-platform-base), card t_63dc61fa

21 files: 14 resolved, 7 deleted. 13 extra edits and 2 extra deletions. Lists are in `lane-42.json`.
Conflict fingerprint `cfc9b604...` reproduced on git 2.53.0. Four runs: gpu-box, msa2-2, msa2-1 twice.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| gateway/platforms/base.py | upstream's structure, fork behaviour put back | the delivery-ledger bracket and the chunker left this file upstream, so the fork's card masking and wake ledger rule went with them to `base_delivery_ledger.py`. Chunk tags still match `base_chunking.py` (checked on 4 texts) | largest file: 22 hunks, 1,384 added lines over upstream |
| gateway/platforms/event.py | both sides' fields kept | additive | upstream's new process-local fields broke the restart spool, see "Fixed in run 3" |
| gateway/platforms/helpers.py | both kept | additive: `CoalescingJsonWriter` beside upstream's new helpers | low |
| gateway/platforms/webhook.py | upstream's identity and refusals, the fork's outcome-based `deliver_only` on top | upstream keys a signed delivery by its body digest and answers 404 for a bad signature. The fork waits on an in-flight send, answers 409, and releases the id when a send fails | two retry stores: the in-memory id and upstream's on-disk receipt |
| gateway/platforms/api_server.py | upstream's, fork additions kept | history cap ignores notice rows; bind drain window | low |
| gateway/platforms/api_server_openai_routes.py | upstream's, E11 relabel of client-authored rows kept | client text must not pass as harness text | low |
| gateway/platforms/api_server_runs.py | upstream's, E11 relabel and log-tag handback kept | same, and t_ad30510c | low |
| gateway/platforms/api_server_turn_boundary.py | upstream's file | no fork delta left | none |
| gateway/outbound/send.py | upstream's module, fork's origin resolver re-applied | `tools/send_message_tool.py` moved here | see "Fixed in run 3" |
| plugins/platforms/matrix/adapter.py | the fork's sync cursor stays the default | both sides built "deliver what arrived while down". When `catch_up_window_seconds` is set, upstream's mechanism replaces the fork's, so only one runs | no test covers the two settings together |
| plugins/platforms/slack/adapter.py | the fork's first-and-last-parts rule inside upstream's new post budget | a reply's conclusion is at its end | with room for one part only, upstream's notice is used. If a POST fails midway, the fallback sends every unseen part, but the middle then arrives after a later part |
| plugins/platforms/whatsapp/adapter.py | upstream's, with the opt-in gate, the off-loop npm install and the quoted manual command | row 43 | low |
| plugins/platforms/line/adapter.py | the fork's first-and-last bubbles, async lock | t_784a01bd | low |
| plugins/platforms/ntfy/adapter.py | the fork's head-and-tail body, counted in bytes | t_11223645 | low |
| hermes_cli/dingtalk_auth.py | deleted | R3-4 | see config check |
| plugins/platforms/qqbot/adapter.py | deleted | R3-4 | same |
| plugins/platforms/wecom/adapter.py | deleted | R3-4 | same |
| plugins/platforms/wecom/streaming.py | deleted | R3-4 | same |
| plugins/platforms/weixin/adapter.py | deleted | R3-4 | same |
| plugins/platforms/yuanbao/adapter.py | deleted | R3-4 | same |
| tests/gateway/test_weixin_plugin.py | deleted | follows the adapter | none |

Config check for the deletions (run 1): 30 `config.yaml` files and 9 `gateway_state.json` files on the Studio. None enables or lists DingTalk, QQ, WeCom, Weixin or Yuanbao.
The `.env` files were NOT read (guard), so a platform switched on only by an env variable would not have shown.

## Extra edits (no other lane's branch touches these)

- `gateway/platforms/base_delivery_ledger.py`: card-number masking (t_abd83687) and "a wake's slash-led text is ledgered" (t_11ed88d7) moved here with upstream's code.
- `gateway/fork_ext/restart_followups.py`: see below.
- `tests/gateway/test_matrix_restart_continuity.py`: the fake now serves media through `download_mxc_capped`; upstream's adapter no longer calls `client.download_media`. This was the cause of the 3 reds from run 1.
- `tests/gateway/test_person_first_pick_paths.py`: 2 Yuanbao tests dropped (subject gone); `generation=` is upstream's `run_generation=`; `abort_turn_on_interrupt` is imported from `agent/turn_interrupt_exit.py`; row 5/6 now checks upstream's one-step settlement (`_settle_turn_end_steer`), which replaced the direct `clear_interrupt(hard_cancel=True)`.
- `tests/gateway/test_slack.py`: the over-cap test calls `_send_slash_reply`; upstream split `_send_slash_ephemeral` and it now returns a tuple.
- `tests/gateway/test_slack_slash_private_reply.py`: rows `ack-then-long` and `third-post-fails` expect the fork's first-and-last parts, not upstream's first ones.
- `tests/gateway/test_webhook_deliver_only.py`: 404 for a bad signature, body-digest identity, TTL checked against both stores.
- `tests/gateway/test_adapter_split_tail_siblings.py`, `test_shutdown_pending_flush_off_loop.py`, `test_stream_drain_interrupt_publishes_nothing.py`: only the WeCom, Weixin and Yuanbao cases dropped.
- `tests/gateway/test_cron_session_contextvar.py`, `tests/tools/test_kanban_authority_ambient_reads.py`, `tests/tools/test_send_message_origin.py`: repointed to `gateway.outbound.send`. The second also imports `terminal_backends.local` (the old `tools.environments` path is a tombstone). The third drops `test_bare_react_in_turn_routes_to_origin` (action removed upstream) and gains a test for the session-key fallback.
- Deleted: `tests/gateway/test_weixin_state_write_off_loop.py`, `tests/gateway/test_yuanbao_cron_wrapper_strip.py` (subjects gone).

## Fixed in run 3: two silent faults that the marker and name checks do not see

1. **The restart spool refused every follow-up.** `event_fields` turns every field of a `MessageEvent` into JSON. Upstream's new `_stop_revoked_confirm_keys` is a set, so it refused each event, and a message queued during a restart would have been lost. It now skips `init=False` fields that are not in `CARRIED_FLAGS`; `event_kwargs` never restored those. Caught by `test_person_first_pick_paths.py` (rows 13 and 15, and p3_1).
2. **Three dead imports in `gateway/outbound/send.py`, each hidden by an `except`.** `gateway.run._parse_session_key` is now `gateway.session.parse_session_key`; without it the session-key fallback for a bare send found no origin. `tools.approval` imports now name `approval.context`. `gateway.status.is_gateway_running` was already missing on the fork's base, so that check always said no; it now asks `get_running_pid_cached`. Nothing in the tree calls `_check_send_message` except its tests.

## Where the moved functions went

- The 19 rows of `moved_functions` in DingTalk, WeCom, Weixin, Yuanbao and QQ: dropped with the platform (R3-4). The 15 `_WEIXIN_WRITE_LANE` names go the same way.
- `_handle_react` (`tools/send_message_tool.py`): dropped. Upstream c4635985a0e removed the react and list actions because no caller passes them. The fork's rule against a bare send going to the home channel is kept for `send`.
- All names under `fork_names_clean_files_import_from_your_files` exist.

## Registry features

- Row 0 (Discord typing cadence): kept in `base.py` (`_live_typing_adapter`, `_issue_typing_token`, `_keep_typing`). Tests: `test_discord_typing_stop.py`, `test_discord_typing_recreate_race.py`, `test_midturn_reconnect_probe.py`.
- Row 1 (wake headers): the `wake_kind` field is kept in `event.py`. Test: `test_fork_canary_wake_kind_headers.py`.
- Row 7 (messaging toolset): the send path is in `gateway/outbound/send.py`; the toolset itself is lane 45's `tools/toolsets.py`, where `messaging` and `moa` are present.
- Row 43 (WhatsApp opt-in): kept. Test: `test_whatsapp_optin_gate.py`.
- Row 61 (one PairingStore): only the Yuanbao adapter was here, and it is deleted. The rest is lane 40.
- Row 68 (reply before post-turn hooks): kept in `base.py`. Test: `test_post_turn_hooks_after_delivery.py`.
- Row 78 (in-process chat queue): `base.py` reads `run_busy.chat_queue_in_process`. Test: `test_chat_queue_in_process_switch.py`.

## Fork behaviour carried, and the test that names it

Tests are named here from reading. The table at the end says which were run.

- Platform lock taken off the event loop (Matrix, Slack, WhatsApp, LINE): `test_platform_lock_acquire_off_loop.py`
- Commentary sends marked: `test_commentary_send_kind.py`
- First and last parts of an over-long reply: `test_adapter_split_tail_siblings.py`; Slack slash: `test_slack_slash_private_reply.py`
- System proxy read off the loop: `test_startup_offloads_blocking_work.py`, `test_system_proxy_detection_off_loop.py`
- `CoalescingJsonWriter`: `test_coalescing_json_writer_off_loop.py`, `test_c7_durable_state_backfill.py`
- Card numbers masked in replies: `tests/agent/test_redact_cards.py`
- A wake's text is never a command: `test_wake_text_is_never_a_command.py`
- `deliver_only` outcome: `test_webhook_deliver_only.py`
- Port drain window: `test_api_server_bind_guard.py`; notice rows outside the history cap: `test_confab_notice_truncation.py`
- E11 relabel of client rows: `tests/agent/test_route_note_ingest.py`
- Matrix messages sent while down: `test_matrix_restart_continuity.py`
- Bare send goes to the turn's own chat: `tests/tools/test_send_message_origin.py`
- Queue and steer flags on the event: `test_fork_canary_queue_contract.py`, `test_queue_idle_parity.py`

NO-GUARD: the once-per-hour limit on the webhook "Invalid signature" warning.
NO-GUARD: `session_context_handback` in `api_server_runs.py` (no test names it).
NO-GUARD: Matrix with `catch_up_window_seconds` set, where upstream's replay replaces the fork's cursor.
NO-GUARD: `get_running_pid_cached` in `_check_send_message`.

OPERATOR-DECISION: Matrix has two mechanisms for messages sent while the gateway was down. Decided: the fork's cursor stays the default, upstream's bounded replay runs only when `catch_up_window_seconds` is set.
OPERATOR-DECISION: a signed webhook that is refused now answers 404 (upstream), not 401 (fork). Decided: upstream's, because it is a security choice (it does not confirm that the route exists). A sender or probe that looks for 401 has to change.

FOLLOWUP: tests/gateway/test_no_sync_syscalls_on_event_loop.py: shrink `PER_MESSAGE_BASELINE` on the assembled tree. No new offender in my mixed tree. These entries are gone there and the test fails until they are deleted: `api_server.py _handle_cron_fire`, `api_server_bot_chat.py admit_peer_turn`, `run_inbound.py _hm_cmd_moa`, `run_profile_reconcile.py _multiplex_for_added_profile`, `session_bot.py recover_bot_deliveries`, `slash_commands.py _handle_update_command`, `feishu_comment.py _handle_drive_comment_event`, `qqbot/adapter.py _upload_local_file`, `qqbot/send.py _qqbot_upload_local_file`, `wecom/media.py _load_outbound_media`.
FOLLOWUP: docs/sync/fork-features.json: row 61 names `plugins/platforms/yuanbao/`, which is gone; row 7 names `toolsets.py` and `tools/send_message_tool.py`, now `tools/toolsets.py` and `gateway/outbound/send.py`; row 68 should also name `gateway/platforms/base_delivery_ledger.py`.
FOLLOWUP: hermes_cli/kanban_home_move.py line 45 and plugins/memory/mem0/rerank_guard.py line 57 (lane 50) need `from gateway.outbound.send import send_message_tool`. The old path has no file; it resolves only after `hermes_agent.compat.install()` has run.
FOLLOWUP: tui_gateway/session_workdir.py line 828, `_write_submit_user_row` (lane 43): `_persistence_for` is not defined there (NameError). Still so on wip 34e4099fc9f.
FOLLOWUP: agent/turn_context.py, `build_api_messages` (lane 28, ab47f98b932): 8 tests in tests/agent/test_route_note_ingest.py still pass `moa_config`, which it no longer takes. Decide whether the argument is gone on purpose, then update the test.

## Checks that need no import

Marker count is all four tokens at line start. `compiles` is `ast.parse`. Names compared with the fork base, upstream and the merge base.
`upstream-removed` counts fork-base names that upstream deleted. Names listed as `fork-missing` in the test files are the dropped platform cases and the removed react action.

```
gateway/outbound/send.py: markers=0 compiles=yes names=44 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/platforms/api_server.py: markers=0 compiles=yes names=285 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=5 fork-removed=[]
gateway/platforms/api_server_openai_routes.py: markers=0 compiles=yes names=79 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=1 fork-removed=[]
gateway/platforms/api_server_runs.py: markers=0 compiles=yes names=97 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=2 fork-removed=[]
gateway/platforms/api_server_turn_boundary.py: markers=0 compiles=yes names=3 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/platforms/base.py: markers=0 compiles=yes names=418 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=12 fork-removed=[]
gateway/platforms/base_delivery_ledger.py: markers=0 compiles=yes names=7 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/platforms/event.py: markers=0 compiles=yes names=50 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/platforms/helpers.py: markers=0 compiles=yes names=136 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/platforms/webhook.py: markers=0 compiles=yes names=87 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=5 fork-removed=[]
DELETED hermes_cli/dingtalk_auth.py upstream has it: False
plugins/platforms/line/adapter.py: markers=0 compiles=yes names=110 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
plugins/platforms/matrix/adapter.py: markers=0 compiles=yes names=230 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=23 fork-removed=[]
plugins/platforms/ntfy/adapter.py: markers=0 compiles=yes names=36 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
DELETED plugins/platforms/qqbot/adapter.py upstream has it: False
plugins/platforms/slack/adapter.py: markers=0 compiles=yes names=397 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=20 fork-removed=[]
DELETED plugins/platforms/wecom/adapter.py upstream has it: False
DELETED plugins/platforms/wecom/streaming.py upstream has it: False
DELETED plugins/platforms/weixin/adapter.py upstream has it: False
plugins/platforms/whatsapp/adapter.py: markers=0 compiles=yes names=128 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
DELETED plugins/platforms/yuanbao/adapter.py upstream has it: False
tests/gateway/test_adapter_split_tail_siblings.py: markers=0 compiles=yes names=22 dup=[] fork-missing=['TestWeCom', 'TestWeCom.test_final_stream_frame_keeps_the_end', 'TestWeCom.test_proactive_send_keeps_the_end', 'TestWeCom.test_reply_markdown_keeps_the_end', 'TestYuanbao', 'TestYuanbao.test_send_dm_keeps_the_end', '_wecom'] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_cron_session_contextvar.py: markers=0 compiles=yes names=17 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_person_first_pick_paths.py: markers=0 compiles=yes names=49 dup=[] fork-missing=['test_fix4_b_control_yuanbao_recall_notice_replaces_a_wake_head_as_on_main', 'test_fix4_b_yuanbao_recall_notice_queues_behind_a_leftover_steer'] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_shutdown_pending_flush_off_loop.py: markers=0 compiles=yes names=41 dup=[] fork-missing=['test_the_weixin_lane_is_registered_with_the_hard_exit_funnel'] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_stream_drain_interrupt_publishes_nothing.py: markers=0 compiles=yes names=10 dup=[] fork-missing=['test_wecom_drain_interrupted_stream_emits_no_check_mark'] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_webhook_deliver_only.py: markers=0 compiles=yes names=35 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
DELETED tests/gateway/test_weixin_plugin.py upstream has it: False
DELETED tests/gateway/test_weixin_state_write_off_loop.py upstream has it: False
DELETED tests/gateway/test_yuanbao_cron_wrapper_strip.py upstream has it: False
tests/tools/test_kanban_authority_ambient_reads.py: markers=0 compiles=yes names=18 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/tools/test_send_message_origin.py: markers=0 compiles=yes names=16 dup=[] fork-missing=['test_bare_react_in_turn_routes_to_origin'] upstream-missing=[] upstream-removed=0 fork-removed=[]
gateway/fork_ext/restart_followups.py: markers=0 compiles=yes names=26 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_matrix_restart_continuity.py: markers=0 compiles=yes names=84 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
tests/gateway/test_slack.py: markers=0 compiles=yes names=266 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=6 fork-removed=[]
tests/gateway/test_slack_slash_private_reply.py: markers=0 compiles=yes names=56 dup=[] fork-missing=[] upstream-missing=[] upstream-removed=0 fork-removed=[]
```

## Tests

Mixed tree: this lane's files, every other lane's pushed branch over them. One file per run through the test gate, sandboxed HOME, 16 cores.
Every red file was rerun after I refreshed the overlay with the newest tip of all lanes (lanes 06 26 30 31 34 35 38 39 43 45 46 had only a wip branch). Some green rows ran on older tips.
Not run on the bare base 3307790714c3, so no red is classed as "red on base".

| Test file | Result | Reds |
|---|---|---|
| agent/test_redact_cards | 7 failed, 104 passed, 2 skipped | 2: lane 43 `_persistence_for` (FOLLOWUP). 4: `vision_analyze` / `browser_vision` KeyError in the codex MCP tests, NOT TRACED. 1: `test_executor_masks_a_result_before_it_spills`, NOT TRACED: the tool returned an error, so the mask was not reached |
| agent/test_route_note_ingest | 33 failed, 34 passed | 8: `build_api_messages()` has no `moa_config` (FOLLOWUP). 2: `steer_user_row()` needs `agent`. The rest differ and are NOT TRACED. This file guards the E11 relabel, so rerun it on the assembled tree |
| fork_canaries/test_fork_canary_queue_contract | 33 passed |  |
| fork_canaries/test_fork_canary_wake_kind_headers | 17 passed |  |
| gateway/test_adapter_split_tail_siblings | 14 passed |  |
| gateway/test_api_server | 88 passed |  |
| gateway/test_api_server_bind_guard | 9 passed, 1 skipped |  |
| gateway/test_api_server_disconnect_drain | 5 passed |  |
| gateway/test_api_server_runs | 51 passed |  |
| gateway/test_api_server_runs_room_policy_grant | 5 passed |  |
| gateway/test_api_server_transform_llm_output | 2 passed |  |
| gateway/test_api_server_turn_boundary | 2 passed |  |
| gateway/test_c7_durable_state_backfill | 13 passed |  |
| gateway/test_chat_queue_in_process_switch | 9 passed |  |
| gateway/test_coalescing_json_writer_off_loop | 7 passed |  |
| gateway/test_commentary_send_kind | 9 passed |  |
| gateway/test_confab_notice_truncation | 5 passed |  |
| gateway/test_cron_session_contextvar | 12 passed |  |
| gateway/test_discord_typing_recreate_race | 2 failed, 2 passed | same as above. Lane 40 reports 4 passed |
| gateway/test_discord_typing_stop | 4 failed, 1 passed | under pytest the Discord adapter was imported with `discord = None` here; a plain import works. Harness or load order, cause NOT TRACED. Lane 40 reports 5 passed |
| gateway/test_line_plugin | 44 passed |  |
| gateway/test_matrix | 94 passed |  |
| gateway/test_matrix_media_gate_before_download | 2 passed |  |
| gateway/test_matrix_restart_continuity | 44 passed |  |
| gateway/test_midturn_reconnect_probe | 12 passed |  |
| gateway/test_ntfy_plugin | 26 passed |  |
| gateway/test_person_first_pick_paths | 46 passed |  |
| gateway/test_platform_lock_acquire_off_loop | 19 passed |  |
| gateway/test_post_turn_hooks_after_delivery | 29 passed |  |
| gateway/test_queue_idle_parity | 140 passed |  |
| gateway/test_shutdown_pending_flush_off_loop | 23 passed |  |
| gateway/test_slack | 209 passed |  |
| gateway/test_slack_slash_private_reply | 45 failed, 51 passed | Not from this lane's Slack adapter: the same 45 fail with upstream's adapter swapped in. Seen: queued turns never start ("Model resolution failed"), `final_response` missing from the follow-up result, `prepare()` gets `session_id`. Owner NOT TRACED; the path runs through gateway/run_turn.py (lane 41) |
| gateway/test_startup_offloads_blocking_work | 3 passed |  |
| gateway/test_stream_drain_interrupt_publishes_nothing | 6 passed |  |
| gateway/test_system_proxy_detection_off_loop | 7 passed |  |
| gateway/test_wake_text_is_never_a_command | 24 passed |  |
| gateway/test_webhook_adapter | 63 passed |  |
| gateway/test_webhook_deliver_only | 17 passed |  |
| gateway/test_webhook_offloop_delivery | 2 passed |  |
| gateway/test_webhook_replay_scope | 13 passed |  |
| gateway/test_webhook_restart_replay | 10 passed |  |
| gateway/test_whatsapp_connect | 22 passed, 3 skipped |  |
| gateway/test_whatsapp_native_delivery | 2 passed |  |
| gateway/test_whatsapp_optin_gate | 31 passed |  |
| tools/test_kanban_authority_ambient_reads | 16 passed |  |
| tools/test_send_message_origin | 9 passed |  |

`test_midturn_reconnect_probe.py` passes 12 of 12 here; lane 40 saw 3 failed.
Every other test file that names one of this lane's modules: not run (operator ruling 01:20). About 200 files name them. Among them: `tests/gateway/test_proxy_mode.py`, `test_matrix_dm_invite_recording.py` and `test_matrix_encrypted_drop_warning.py`.
