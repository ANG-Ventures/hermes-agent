# Lane 04 gw-busy-inbound (t_99e30ce9)

Ours 3307790714c3, theirs 8868ca718caa, conflict fingerprint cfc9b604... matched the brief. 7 files, 42 hunks, all resolved.
The commit is not buildable alone.

## Files

| File | Choice and why | Residual risk |
|---|---|---|
| gateway/run_busy.py | Upstream's structure with the fork's busy rules put back: in-process chat queue, queue verbs, hold, steer, restart spool, ack text. `/stop` ends the turn only (R3-5). `/steer` with media queues the message through `_busy_enqueue_prompt`. | Its end-to-end turn tests need run_turn (41), run.py and run_agent_cache (32). |
| gateway/run_inbound.py | Same. The pending-setup `/stop` does not sweep processes either. Internal wakes get no sender label and no @-expansion, and do not clear the turn origin when steered. | Same. |
| gateway/run_inbound_transcription.py | `_enrich_inbound_voice` lives here now (upstream e037a64e844) with the fork's /stop hand-off, diagnostics and inbound record. `ClipMemo` keeps upstream's (transcript, note) pairs plus the fork's per-clip records. `transcribe_one_clip` is a module function (upstream's mention gate calls it) with the fork's retries. The two log lines that carry a clip path are debug, as the fork's privacy rule needs. | The after-/stop persistence path was not exercised (store API is other lanes'). |
| gateway/run_inbound_hooks.py | Both sides kept. | Low. |
| gateway/session_state.py | Both sides; the fork's legacy dict views stay for its tests. `TurnLeaseTokenView` and `legacy_lease_token_property` dropped, as upstream did. | test_turn_lease.py still reads the dropped view (FOLLOWUP). |
| tests/gateway/test_session_race_guard.py | Union. | None: green. |
| tests/gateway/test_retry_replacement.py | Union. Upstream's `test_gateway_undo_prefills_live_carrier_text_and_keeps_scaffold` is replaced by the fork's `test_gateway_undo_keeps_composite_carrier_intact` (the fork's undo differs). | 7 reds wait for the rewind code. |

Extra edits (files no lane owns):
- gateway/fork_ext/restart_followups.py: `event_fields` skips init=False fields that are not in `CARRIED_FLAGS`. Upstream's new `MessageEvent._stop_revoked_confirm_keys` is a set, JSON refuses it, so WITHOUT this the restart spool refuses EVERY parked message. `event_kwargs` already ignored such fields.
- gateway/queue_mgmt.py: upstream's new reset reason `handoff_moved` is classed as automatic (waiting messages are kept).
- tests/gateway/test_stop_keeps_chat_processes.py: new, the R3-5 test. Replaces upstream's test_stop_kills_chat_processes.py (listed as deleted).
- tests/gateway/test_busy_voice_note_transcribed_once.py: upstream's new file; sets `runner.chat_queue_in_process = False`, because it covers the authority's durable queue.

## Moved function
`GatewayInboundMixin._enrich_inbound_voice` -> `gateway/run_inbound_transcription.py::GatewayInboundTranscriptionMixin._enrich_inbound_voice`: carried, see above.

## Fork names gone, with reason
- `_busy_egress_command`, `_hm_cmd_egress`, `approval_input_words`, `_SLASH_CONFIRM_CMD_CHOICES`, `_SLASH_CONFIRM_TEXT_INPUT_KEYS`, `_slash_confirm_text_choices`: upstream removed them.
- `_hm_cmd_moa`: upstream moved it to a mixin.
- `TurnLeaseTokenView`, `legacy_lease_token_property`: see session_state.
All 10 names under `fork_names_clean_files_import_from_your_files` are still in run_busy.py. No file of the staged tree and no lane branch (wip or final, read 2026-12-23) imports a name that these five modules lack.

## Fork behaviour carried, and the test that guards it
- /stop leaves background processes running, busy and pending setup: test_stop_keeps_chat_processes[busy], [pending_setup]. Checked by putting the sweep back in `_busy_stop_command` (which pending setup reaches too in this tree): both went red. [idle] guards lane 05's file.
- In-process chat queue switch: test_chat_queue_in_process_switch. Queue verbs and hold: test_gateway_queue_mgmt.
- Restart spool stores a message again: test_person_first_pick_paths row15 (red before the edit, green after); test_restart_followups_real_stop_e2e covers it end to end but is blocked by run_shutdown.
- Busy ack text: test_busy_session_ack. Wake digest: test_wake_budget_and_digest.
- STT retry and path-free logs: test_voice_stt_transient_retry (with its import moved). It caught the INFO path log this lane had taken from upstream; fixed.
- Queue instead of dispatch in the turn-lease flush window: test_turn_lease_flush_window (cannot run a turn yet).

## Registry features
For every row below, the comparison above shows no fork function of these five files lost beyond the listed names. That is a presence check, not a behaviour proof, except where a green test is named.
- 3, 26, 27 (model and effort announcements), 5 (exit codes), 6 (compaction notice), 76 (boot preload): no hunk of this lane changed them; the logic is in other lanes' files.
- 17 undo/redo, 18 branch, 19 merge, 20 fast, 74 `/model <effort>`: dispatch kept here, handlers are in lane 05 and its neighbours. Undo is partly covered by test_retry_replacement.
- 48 queue verbs and hold: kept, test_gateway_queue_mgmt green (79).
- 52 lease flush window: kept, test blocked (see table).
- 68 reply before post-turn hooks: kept; needs `stop_epoch` in lane 39.
- 69 command waits for /stop: kept (`_STOP_SETTLE_WAIT_S` = 120), test_busy_slash_after_stop green (3).
- 70, 72 stop marker: the caller is kept here; the writer is lane 32 and the store lanes.
- 78 in-process queue: kept, test_chat_queue_in_process_switch green (9).

## FOLLOWUP
The exact list is `followups` in lane-04.json (14 lines). The ones that break behaviour if missed:
- FOLLOWUP: gateway/slash_commands.py (05) must not take the /stop process sweep.
- FOLLOWUP: gateway/run_agent_cache.py (32) must keep `invoke_timing` and release a lease only once.
- FOLLOWUP: gateway/run.py (32) needs `_BusySteerOutcome.demoted_for_startup_resume` and must drop `legacy_lease_token_property`.
- FOLLOWUP: gateway/run_goals.py (39) `_post_turn_hooks_after_delivery` must take `stop_epoch`.

## NO-GUARD
- NO-GUARD: a message that cancels a clarify follows the chat's busy mode when the chat is on the in-process queue.
- NO-GUARD: `/steer` with media goes through `_busy_enqueue_prompt`.
- NO-GUARD: an internal wake gets no sender label, no @-expansion, and does not clear the turn origin.
No test was found for these three; none was written.

## OPERATOR-DECISION
- OPERATOR-DECISION: a message that cancels a clarify forces an interrupt only when the chat is NOT on the in-process queue. Upstream 177dbc1bcbf always interrupts. Kept the fork's current behaviour.

## Checks
- Conflict markers (all four tokens): 0 in every file. Python compiles: all 11 files. lane-04.json parses.
- Function names against both sides: as listed above. Duplicate names in one scope: 0. Undefined names (ruff F821): 0.

## Tests
Run in the staged tree with other lanes' files on upstream's side or on local stand-ins. NOT a merged-tree result.
Run 1 = first run of this card, not repeated after the last edits.

| Test file | Result | Class of the reds |
|---|---|---|
| test_stop_keeps_chat_processes | 3 passed | |
| test_gateway_queue_mgmt | 79 passed | |
| test_session_race_guard | 10 passed | |
| test_chat_queue_in_process_switch | 9 passed | |
| test_wake_budget_and_digest | 15 passed | |
| test_busy_slash_after_stop | 3 passed | |
| test_busy_voice_note_transcribed_once, test_busy_voice_interrupt_before_stt | 8 passed | |
| test_voice_inbound_accounting (import moved) | 12 passed | |
| test_busy_session_ack 14, test_inbound_sender_prefix_brackets 7, test_compression_hold_per_attempt 37, relay/test_wire_voice_media 10, fork canary queue contract 33 | passed, run 1 | |
| test_voice_stt_transient_retry (import moved) | 18 passed, 6 failed | stale: upstream 07baa6840d2 adds the path line |
| test_retry_replacement | 11 passed, 7 failed, run 1 | session store lanes: rewind code |
| test_restart_followups_real_stop_e2e | 1 passed, 16 failed | run_shutdown stand-in: `keep_restart_durable` |
| test_abandoned_turn_process_cleanup | 11 passed, 2 failed, run 1 | another lane: every kill fails, `agent.delegation_context.spare_dispatched_workers` is missing (on lane-49-wip2) |
| test_stop_clears_pending_clarify (import moved) | 1 passed, 2 failed | lane 32: `_interrupt_and_clear_session` stand-in |
| test_stop_turn_lease_leak | 6 passed, 1 failed | stale fake adapter |
| test_messaging_stop_new_cancel_queued | 1 passed, 1 failed | session store: `reset_session(preserve_route_preferences=)` |
| test_stop_holds_internal_wakes | 8 passed, 1 failed | `hermes_cli.model_switch.format_switch_target` missing |
| test_stop_keeps_background_delegations (import moved) | 2 passed, 2 failed | stale: spawn module names moved |
| test_voice_stt_cancelled_by_stop, test_voice_restart_cancel_recovery (import moved) | 2 passed 17 failed 1 error; 11 failed | mostly session store: `get_messages_as_conversation(include_timestamp=)` |
| test_inbound_record, test_steer_inbound_record (import moved) | 2 passed 21 failed; 5 passed 6 failed | record not attached at adapter intake (Telegram adapter); steer row writers in agent/ |
| test_person_first_drain, test_person_first_pick_paths | 18 passed 24 failed; 8 passed 40 failed, run 1 | the reds read are in run_turn (41): drain order, claim, arguments; also message_metadata and turn_recovery names and the absorbed-message mark in platforms/base (42). Row15 is green now |
| test_choice_picker, test_fast_command, test_local_viewer_events_turn | red, run 1 | names missing in hermes_cli.models and agent.agent_init; choice_picker also has 5 reds on the reasoning picker text (lane 05) |
| test_kanban_wake_coalescing | 4 failed, run 1 | gateway wake (12): `deliver_wake(wake_kind=)` |
| test_goal_no_self_chain | red, run 1 | goals package (39) |
| test_async_delegation_receipt_hygiene, test_boomerang_wake_child_detached | not importable | tools.async_delegation / tools.delegate_tool moved |
| test_queued_followups_steer_when_turn_goes_live, test_queued_followup_steer_refs | not importable | agent_runtime_helpers (33) |
| test_queued_final_ledger | 7 passed, 2 failed, run 1 | Telegram adapter attribute missing |

Red and NOT classified, so a fault of this lane is not excluded; run these first on the whole tree:
test_deferred_settings, test_depth_cap_internal_wake_survives, test_messaging_slash_command_fifo, test_busy_boomerang,
test_turn_lease_flush_window (these five never get a first turn to run or settle), test_drain_idle_wake_spool,
test_watch_notification_queue_pressure, test_internal_event_pin_wiring, test_google_chat, test_drain_active_work_report,
test_queued_followup_turn_clock_and_leftover_steer, test_queued_followup_unconfirmed_release,
test_queue_idle_parity (4 of 140, `/set_home`), test_person_first_stop_hold_matrix (timed out),
test_queue_release_real_adapter (did not finish), test_kanban_wake_release_log (no yaml module in this venv).
Not run: the rest of the 83 test files that name these modules (operator ruling 01:20: the repair wave runs them).
