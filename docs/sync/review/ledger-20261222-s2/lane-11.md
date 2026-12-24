# Lane 11 (gw-inbound) ledger, card t_204848b9

Ours 387f58d33da3, theirs 2bd378ed1b (v0.23.0), base 818c13be1dc4. Fingerprint matched (24cfa78d…, git 2.53.0).
Every file below was merged with ruling R4's aid: upstream's `ruff.toml`, ruff 0.15.22 safe fixes on the base and fork copies, then `git merge-file --diff3 --diff-algorithm=histogram`. The commit is not buildable alone.

## Files

| File | Choice | Residual risk |
|---|---|---|
| `tests/gateway/test_restart_resume_pending.py` | Fork's tests, upstream formatting. Upstream's only change was lint; 0 hunks after normalising. | none known |
| `gateway/run_goals.py` | Both. Upstream's failed-turn rule (a refusal is no evidence), local-session goal/loop publishing and durable `/loop` admission; fork's `/stop` re-check, dead-home settle, wake kinds and incomplete-turn accounting. A failed turn reaches the goal hook with empty text and `turn_completed=False`, so the fork's retry limit still counts it and the judge never sees the refusal. | A turn delivered through the authority runs its post-turn hooks before the reply, not after (row 68). In-process chats keep the fork order. |
| `gateway/run_busy.py` | Both. Upstream split the busy dispatcher (`_busy_slash_route`) and the interrupt/ack tail (`_busy_interrupt_and_ack`); the fork's deferred settings, the "still finishing" reply, queue verbs and steer order were put back into the split parts. | See OPERATOR-DECISION 1. |
| `gateway/run_inbound.py` | Upstream's layout (hooks and transcription moved out), fork behaviour put back. `initiate-setup` left the command table, as upstream removed the command (25bf722063). | See OPERATOR-DECISION 1. |
| `gateway/run_notifications.py` | Both. Upstream's ownership proof, refusal backoff and authority admission; fork's off-loop claims and receipts, watch folding and rate limit, refusal log limit, producer scope. | Two fork helpers dropped, see "Dropped names". |
| `gateway/run_inbound_hooks.py` (extra) | Upstream's file plus two fork deltas: a rewritten event keeps `_deferred_released`; an internal wake reaching an idle session during a drain is spooled, not refused. | none known |
| `gateway/run_inbound_transcription.py` (extra) | Upstream's file with the fork's bodies: transient retries, remote-reference refusal, `voice_diag` lines, metadata-only logs, survive-/stop. Upstream's per-clip memo and re-run after a merged note are kept and now also carry the fork's clip record. | Three test files patch the retry delay on the old module, see FOLLOWUP. |
| `gateway/run_notifications_ownership.py` (extra) | Upstream's file plus two fork deltas: a live session that is its own routing key's current session is its own owner even with an inherited `_delegate_from` (t_b9d81184); a `tool` row with no provenance is terminal, like `subagent`. | none known |
| `gateway/run_notifications_update.py` (extra) | Upstream's file with the fork's bounded update notice (24 h configured, 5 min unconfigured, 1 h with no config) and one log line per target. | none known |

## Silent faults found and fixed in text that merged with no conflict

- `run_busy.py`: `_queue_fallback` became a coroutine upstream; the fork's third call returned it un-awaited, which would have dropped a `/steer` sent as the turn ended.
- `run_busy.py`: upstream moved the `effective_mode` reassignment out of the busy handler; the fork's "steer when live" test below it read the stale value. It now reads the outcome.
- `run_busy.py`: `_busy_slash_route` had received the fork's deferred-setting lines, which use names that do not exist there (NameError on any mid-run command).
- `run_busy.py`: `_forget_cached_stt` now also drops upstream's per-clip memo; otherwise a queued voice note would reuse the failed transcription.
- `run_notifications.py`: upstream's "already committed" path relied on the `finally` to complete the durable claims, which the fork's `finally` no longer does. It now writes the receipts itself.
- `run_notifications.py`: the admission stamp is written on the caller's event, because upstream may replace the event with a re-pinned copy.
- `run_notifications.py`: an event with no producer identity no longer raises in the "already committed" lookup.

## Dropped names

- `_is_delegated_completion_target`, `_retarget_completion_at_compression_tip`, `_DELEGATED_COMPLETION_GRACE_SECONDS`: replaced by upstream's `_lookup_completion_owner` / `_classify_completion_owner` (#92611), which walks `_delegate_from` to the human session and proves the compression tip. **Behaviour change:** a completion pinned to a delegate child now goes to the human session that owns the child. The fork held it for five minutes and then dropped it. No route is ever moved onto a child in either version.
- `_free_tier_startup_line`: in the base too; upstream removed it (4920f87b3f).
- `_UPDATE_NOTIFY_MAX_ADAPTER_WAIT_SECONDS`: upstream's one-hour cap, replaced by the fork's three limits.

## Registry features

| Row | How it survived |
|---|---|
| 1 | `wake_kind` on every synthetic event: run_goals.py 186, 260, 542, 824, 1097; run_notifications.py 930, 1091; digest run_busy.py 119. |
| 2 | Upstream's ownership proof is canonical, plus the two fork deltas (run_notifications_ownership.py 93, 144, 157). |
| 3, 5, 6, 20, 26, 27, 70 | No conflict hunk of this lane holds logic of these rows; every fork-added function in the lane's files is present except the two listed above. The `/stop` timing hand-over (row 70) is kept in `_busy_stop_command`. Not exercised. |
| 17, 18, 19 | `redo`, `merge`, `resume-handoff` in the idle command table (run_busy.py 2424); `undo` and `branch` unchanged. |
| 48 | Queue verbs run_busy.py 2616; `/stop` suffix 2595; stopped-event gate run_inbound.py 1547. Active for chats only with OPERATOR-DECISION 1. |
| 51 | `_goal_turn_effect` check run_goals.py 445. |
| 52 | Flush-window gate run_inbound.py 813, called at 1571. Same condition as row 48. |
| 57 | Managers are built through the executor, run_goals.py 153 and 380. |
| 68 | `_post_turn_hooks_after_delivery` run_goals.py 548, called at run_inbound.py 1683. Same condition as row 48. |
| 69 | Bounded wait run_inbound.py 872, called at 1563; honest reply run_busy.py 2521. |
| 73 | Orphan collection run_goals.py 930 to 955. |
| 74 | `_hm_model_effort_typo` run_inbound.py 983, called at 1519. |
| 76 | Nothing in these files implements it; the new modules are plain first-party imports. |

## FOLLOWUP

- FOLLOWUP: gateway/platforms/base.py (lane 13) needs `_shared_runtime_owns_input` to return False when `gateway.run_busy.chat_queue_in_process(runner, event.source)`.
- FOLLOWUP: gateway/run_runtime_init.py (lane 09) needs `_init_runtime_settings` to set `self.chat_queue_in_process` (a bool) per OPERATOR-DECISION 1.
- FOLLOWUP: gateway/wake.py (lane 03) needs `deliver_wake` to skip `admit_route_wake` when `chat_queue_in_process(runner, source)`; the fork's `wake_kind` and card metadata are lost on that path otherwise.
- FOLLOWUP: gateway/run_plugin_injection.py (no lane) needs `_admit_plugin_injection` to return None when `chat_queue_in_process(self, source)`.
- FOLLOWUP: gateway/run_turn.py (lane 04) should keep the fork side of its two conflict hunks around `_merge_leftover_steer` (staged line 4709) and `_requeue_at_depth_cap` (4907). A union of both sides would queue a leftover steer or a capped follow-up twice. Upstream's two helpers stay in run_busy.py unused in that case.
- FOLLOWUP: gateway/run_turn.py (lane 04) `_resolve_async_delegation_session` callers must pass the proven session id and completion ids, as run_turn_prepare.py line 368 does.
- FOLLOWUP: gateway/slash_commands.py (lane 03) `_hm_cmd_initiate_setup` has no caller now.
- FOLLOWUP: tests/gateway/test_voice_stt_transient_retry.py (lines 45, 231), tests/gateway/test_voice_stt_provider_envelopes.py (38) and tests/discord/test_restart_voice_backfill_stt_e2e.py (356) must patch `_STT_RETRY_DELAYS_S` on `gateway.run_inbound_transcription`. They use `raising=False`, so the old patch does nothing and the tests really sleep.
- FOLLOWUP: tests/tools/test_session_model_mid_turn_steer.py line 220 must await `_busy_enqueue_prompt`, which is a coroutine now.
- FOLLOWUP: tests/gateway/test_unviewed_completion_notes.py lines 186 and 228 patch `_settle_durable_claim` with a plain function; it is a coroutine on the fork, and accepted completions are acknowledged through `complete_event_delivery_with_retry`.
- FOLLOWUP: tests/gateway/test_async_delegation_session_binding.py (lane 15): `test_process_child_pin_cannot_take_over_human_route`, `test_kanban_wake_dropped_by_child_refusal_pages` and the live case of `test_delegated_origin_watcher_stops_once` pin the old hold-then-drop rule. Update them to delivery to the human owner (first two) and an immediate terminal verdict (third).
- FOLLOWUP: tests/gateway/test_no_sync_fs_walk_on_loop.py lines 79 to 81 name `gateway/run_notifications.py` for `_watch_update_progress` and `_send_update_notification`; both now live in `gateway/run_notifications_update.py`.

## OPERATOR-DECISION

- OPERATOR-DECISION 1: who owns chat input. Upstream v0.23 always starts a session authority that writes every chat message, wake, heartbeat and `/loop` tick to a durable queue in state.db. The fork's queue verbs, `/stop` hold, steer placement, wake digest, flush window and restart spool work on the in-process queue, and the authority bypasses them with no conflict and no error. This lane adds the switch `chat_queue_in_process`. Unset means upstream's queue. Proposed under R6: **on** for this campaign, so chats keep today's behaviour and local and API sessions use the authority. It has no effect on ordinary chat messages until the base.py and run_runtime_init.py follow-ups are applied.
- OPERATOR-DECISION 2: accept the delegate-child delivery change under "Dropped names" (proposed), or restore the drop.
- OPERATOR-DECISION 3: an undeliverable async completion now backs off up to 60 s between tries. The fork's cap of 900 tries therefore parks it after about 15 hours, not about 30 minutes. Proposed: keep.

## Checks

- Conflict markers (all four tokens) in the nine files: 0. All nine compile. `lane-11.json` parses.
- ruff 0.15.22 with upstream's config on the nine files: "All checks passed!".
- Duplicate function or class names within one scope in the eight source files: none.
- Imports from first-party modules and `self.` attributes in the eight source files were checked by script against the staged tree: every name is found (three nested classes needed a look by eye). Calls to coroutines without `await` were listed and each hit is a task, a context manager or a returned awaitable.
- Function and class names, one-sided additions that survive (moved modules counted):

| File | Fork added | Fork missing | Upstream added | Upstream missing |
|---|---|---|---|---|
| `gateway/run_goals.py` | 24 | 0 | 2 | 0 |
| `gateway/run_busy.py` | 85 | 0 | 17 | 0 |
| `gateway/run_inbound.py` | 29 | 0 | 5 | 0 |
| `gateway/run_notifications.py` | 17 | 2 (_is_delegated_completion_target, _retarget_completion_at_compression_tip) | 10 | 0 |
| `tests/gateway/test_restart_resume_pending.py` | 23 | 0 | 0 | 0 |

- Read once in full: `run_inbound_hooks.py`, `run_inbound_transcription.py`, `run_notifications_ownership.py`. In `run_notifications_update.py` I read the header and `_send_update_notification` only; the rest is upstream's text unchanged.
- Run: a throwaway script against `run_inbound_transcription.py` with its imports stubbed. A burst of merged voice notes transcribes each clip once, a later merge transcribes only the new clip, a transient failure retries, a remote reference never reaches STT. All passed.
- Not run: every test file, including the one resolved here. The gateway import chain still holds conflict markers in the staged tree and the host's Python lacks the project's dependencies.
