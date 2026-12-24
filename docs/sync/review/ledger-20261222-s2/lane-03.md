# Lane 03 (gw-runner-slash), slice 2 (upstream v0.23.0), card t_deb8c9e2

Ours 387f58d33d, theirs 2bd378ed1b, base 818c13be1d. The fingerprint 24cfa78d68... matched on git 2.53.0.
The lane commit does not build alone. Line numbers are in the resolved files.

## Files

All 11 files used the lint-normalising aid (ruff 0.15.22, upstream config, safe fixes on base and fork copies).

| File | Choice | Residual risk |
|---|---|---|
| gateway/slash_access.py | Union, no hunk left after normalising. Fork `admin_key` kept. | none seen |
| gateway/slash_commands_session.py | Upstream, plus the fork's branch, queue-note and off-loop code. `_BRANCH_COPIED_FIELDS` holds `display_kind` and `data_use`. | none seen |
| gateway/wake.py | Upstream's session FIFO is used only for a bare wake (no `wake_kind`, no metadata, home not deleted). Labelled wakes keep the fork's adapter path. | See OPERATOR-DECISION 1. |
| gateway/slash_commands.py | Fork bodies stay for the commands the fork overrides. Upstream's changes to the sibling copies were ported into them (list below). `/initiate-setup` dropped with upstream (25bf722063). | The overrides hide upstream's sibling versions, so each later slice must port again. |
| gateway/run_agent_cache.py | Union. Status write stays in the fork's ordered off-loop lane and also feeds upstream's running-chats peak. Lease release marks the slot free at once (`mark_release_queued`), then the fork's tracked task writes. | Needs lane 09 to drop the copy of `_persist_active_agents` in run.py. |
| gateway/stream_consumer.py | Union. Upstream's image-tag hiding, media hold-back and recovered-reply handling are in. The trailing-marker strip stays a turn-final step (fork), not a per-chunk one (upstream). | Needs lane 04 to keep both sides' helpers in response_filters.py. |
| gateway/slash_commands_model.py | Fork `/fast`, switch lock and save-after-reply kept. Upstream's `/model reset`, usage-limit offer, local-session commits and context-pin label added. | `/fast` account check is new wiring (below). |
| gateway/run_turn_runner.py | Upstream's layout. Fork changes re-applied function by function with a three-way merge. | Largest file here. Not run. |
| tests/gateway/test_choice_picker.py | Union, no hunk left after normalising. | not run |
| tests/gateway/test_stream_consumer_silence.py | Both sides' tests kept. | not run |
| tests/gateway/test_stuck_loop.py | Both kept. Git had cut upstream's test in half around the fork classes, so upstream's body goes first. | not run |

Extra edits: `gateway/run_turn_progress.py` and `gateway/session_execution.py`, taken from the staged tree, carry the moved fork code.
`gateway/slash_commands_status.py` was read and not edited: the clean merge already dropped `gateway.status.free_tier`, and its `/context` caller matches the four-value return now in slash_commands.py.

### Ported into the fork's overrides in slash_commands.py

- `/new`: stop the owner turn first; rotate under `route_owner_lock`; `move_route_wakes` after the sticky route is restored.
- `/stop`: owner-turn stop and the detached run key. The queue suffix uses the same key.
- `/context` and `/status`: `(pinned)` / `(fallback)` suffix. The free-tier line is gone.
- `/usage`: `credits_state` and the Portal wording.
- `/reasoning`: a local session's own show/hide state.
- `/model`: local sessions go through upstream's owner commit and may use `--reasoning`. Chat surfaces still refuse it (t_d61d063b). Reset also clears an armed `--once` restore.
- `/footer`: upstream's handler plus the no-write-when-unchanged line (ruling 19).

### Choices worth a second look

- `/fast ultrafast`: upstream asks the ChatGPT account's Codex catalogue. The fork's route check stays first, then the catalogue can refuse. Unknown never refuses.
- Failed model resolution: now a FAILED turn, as upstream. The log keeps the exception class only (t_470c9456), and reply and error text pass the gateway's secret redaction. `SessionRouteUnavailableError` keeps its own text.
- A one-turn or API route that replaces the resolved runtime clears `origin`, so the primary's fallback state is not applied to it.
- No model-switch note is written or read (`_pending_model_notes` count 0). The fork's per-call route note covers it, including upstream's new `/model reset`.
- Card masking runs before upstream's local viewer events in `progress_callback`. The separate `tool.start` / `tool.complete` viewer events are not masked. They go to local and API viewers, not to a chat platform.

## Moved functions (old place: `TurnRunner` in gateway/run_turn_runner.py)

New place `GatewayTurnProgressMixin` in gateway/run_turn_progress.py:

| Function | Fork lines re-applied |
|---|---|
| progress_callback | card masking, safe-restart self-loop flag |
| _progress_subagent_notice | `renders_failure_notice`, `source=` |
| _progress_edit_state, _ProgressEditState | wake header, in-flight line and repaint fields |
| _roll_progress_overflow_if_needed | stale-adapter repaint |
| _reset_progress_bubble | header kept on a fresh bubble |
| _progress_absorb | drop in-flight line, header-only guard (upstream's repeat counter kept) |
| _drain_progress_on_cancel | retire in-flight line |
| _progress_send_or_edit | stale-adapter repaint, one header in "separate" mode |
| send_progress_messages | rebind and in-flight paint on idle ticks, drain on cancel, `-inf` first edit |
| native_tool_start_callback | card masking |
| _status_live, _send_status_text | adapter resolved at send time (upstream's bot-peer check kept) |
| _status_callback_sync | whole fork body, plus upstream's bot-peer check and local viewer branch |

Fork-only methods moved with them: _fresh_progress_lines, _live_progress_adapter, _progress_transport_stale, _rebind_progress_adapter, _drop_inflight_line, _retire_inflight_line, _inflight_notice_threshold, _paint_inflight_notice, _status_adapter_now, _route_notice_chat_key, _queue_undelivered_route_notice, _flush_route_notice_outbox.

New place `GatewaySessionAgentMixin` in gateway/session_execution.py: `_build_fresh_agent`, with the turn's own `service_tier` and `provider_routing_agent_kwargs`.

Inside run_turn_runner.py, upstream split two bodies: `run_sync` to `_run_sync_scoped`, and `_approval_notify_sync` to `_render_approval_sync`. The fork lines went to the new bodies.
`_hm_cmd_initiate_setup` has no new place: removed.

## Registry features

"Kept" means the fork code is in the resolved file. None of it was run.

- row 1 wake headers: kept. wake.py:195-233 passes kind and card metadata; run_turn_progress.py:750 paints the header.
- row 3 chat model pins: kept. run_turn_runner.py:1422, called at 1716.
- row 5 restart exit codes: no lane hunk touched it. The safe-restart flag is in run_turn_progress.py `progress_callback`.
- row 6 hygiene compaction announce: kept. run_turn_progress.py:1249 (mute rules included).
- row 17 /undo and /redo: kept, slash_commands.py `_handle_undo_command`, `_handle_redo_command`.
- row 18 /branch: kept, slash_commands_session.py `_handle_branch_command`.
- row 19 /merge: kept, slash_commands.py `_handle_merge_command`.
- row 20 /fast: kept, slash_commands_model.py `_handle_fast_command`, with the account check added.
- row 25 footer fields: kept. run_turn_runner.py:1653-1661 returns provider and reasoning.
- row 26 transition announce: kept. run_turn_runner.py:1677 and slash_commands.py `_announce_model_switch`.
- row 27 effort-only announce: kept. run_turn_runner.py:561.
- row 39 kanban-wake contract: kept, because labelled wakes keep their metadata (wake.py:217).
- row 42 internal-turn silence: kept. stream_consumer.py:1182-1197, run_turn_runner.py:280.
- row 45 inbound platform_message_id: kept. run_turn_runner.py:1164.
- row 46 resume disposition: kept. run_turn_runner.py:1047.
- row 51 /goal turn effect: kept. run_turn_runner.py:1694 and 1706.
- row 52 turn-lease flush window: kept. run_agent_cache.py:672-701.
- row 69 command waits for /stop: no fork line lost in run_agent_cache.py. The rest is in lane 11's run_busy.py.
- row 70 stop stages: kept. run_agent_cache.py:44 and 1018.
- row 71 off-loop delegation cancel: kept. run_agent_cache.py:888.
- row 76 boot preload: no lane hunk touched it. gateway/boot_preload.py is outside this lane.

## Checks

- Conflict markers: 0 for each of the four tokens, in all 13 files.
- Compile: all 13 pass `py_compile`.
- Ruff with upstream's ruff.toml: 2 findings, both RUF059 (unused `home`) in fork tests in test_stuck_loop.py.
- Names against both sides: everything is present except `_hm_cmd_initiate_setup` (upstream removal) and `_fast_route_supports` (the fork had replaced it). Names that left run_turn_runner.py were found in the two new files.
- Duplicates: none. `GatewayStreamConsumer.adapter` appears twice because it is a property and its setter.
- Imports: every first-party import in the 13 files, lazy ones included, resolves by text search in the staged tree. Files that still held markers were searched as they stood.
- Calls on `self` and `runner`: every method name exists somewhere under gateway/, agent/ or plugins/.
- Locale keys: every `t()` key exists on at least one side. The fork-only ones are in FOLLOWUP 7.
- Kept-name counts: `_flush_route_notice_outbox()` 1 call, `_announce_and_persist_served_route` 1, `_stamp_idle_gap_anchor` 1, `turn_route.get("service_tier")` 1 per file in 2 files, `admit_route_wake(` 1, `move_route_wakes(` 1 per `/new` handler.
- Clean-merged files read once: run_turn_progress.py, session_execution.py, slash_commands_status.py.
- Tests: NOT RUN, all three files. They import modules that still hold markers in other lanes (gateway/run.py, response_filters.py, config.py, platforms/base.py).

## Follow-ups

FOLLOWUP: gateway/run_turn_prepare.py (lane 04) needs the fork contract of `_resolve_turn_agent_config` (`service_tier=`, `origin=`, `reasoning_config=`, and `route["service_tier"]`) and of `_resolve_session_agent_runtime` (`with_origin=`, `refuse_fallback=`). Upstream moved both there. run_turn_runner.py calls the fork form, so without this every turn fails.
FOLLOWUP: gateway/response_filters.py (lane 04) needs both sides' helpers and only one `strip_trailing_silence_marker`, the fork's strict one. In the staged tree it is defined twice.
FOLLOWUP: gateway/run_config_loaders.py (lane 04) needs to keep `provider_routing_agent_kwargs`. session_execution.py now imports it.
FOLLOWUP: gateway/run.py (lane 09) needs `_persist_active_agents` removed. The copy there hides the merged one in run_agent_cache.py. `_dispatch_runtime_status_write` must stay.
FOLLOWUP: gateway/session.py (lane 09) needs upstream's three-state `set_session_yolo`. run_agent_cache.py now passes None.
FOLLOWUP: gateway/session_messaging_picks.py needs `runner._model_switch_lock(runner._model_switch_lock_key(live.source))`. It calls the fork's per-session lock with no key, so an app pick and a chat `/model` on one session do not exclude each other.
FOLLOWUP: locales/*.yaml need the fork-only keys kept, among them gateway.merge.*, gateway.redo.*, gateway.undo.*, gateway.compress.*, gateway.fast.route_*, gateway.fast.preference_*, gateway.branch.inherits*, gateway.model.save_*, gateway.model.saving_global, gateway.model.reasoning_label, gateway.reset.*preference*.
FOLLOWUP: gateway/run_inbound.py (lane 11), hermes_cli/commands_platforms.py and tui_gateway/methods_tools.py need the `initiate-setup` entries removed. Its handler and prompt are gone.
FOLLOWUP: tests/gateway/test_inflight_tool_status.py, test_midturn_reconnect_probe.py, test_progress_bubble_reconnect.py and test_wake_progress_header.py need to patch `time` / `asyncio` on `gateway.run_turn_progress`. They patch `gateway.run_turn_runner`, where that code no longer lives.

## Operator decisions

OPERATOR-DECISION: 1. Labelled wakes sent through `deliver_wake` (the kanban ones) do not enter upstream's durable session FIFO. Its snapshot refuses unknown metadata, so they could only go in without the header, card freshness, digest and deleted-channel handling (rows 1 and 39). Proposed: keep it this way for this slice, and extend `_AUTOMATION_METADATA` in gateway/session_automation.py in a separate card. Cost until then: these wakes are not stored on disk. During a drain they are refused so the sender can retry, but one already accepted is lost if the gateway crashes. Goal and loop wakes call the FIFO from gateway/run_goals.py (lane 11), which has the same question.
