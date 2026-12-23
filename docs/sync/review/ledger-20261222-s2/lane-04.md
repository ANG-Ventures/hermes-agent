# Lane 04 (gw-turn), parity slice 2: ledger

Card t_9cde28df. Ours 387f58d33d, theirs 2bd378ed1b (v0.23.0), base 818c13be1d. The conflict fingerprint
matched (24cfa78d683c…, git 2.53.0). The commit is not buildable alone.

## Method

Upstream split `gateway/run_turn.py` into five files, so a file-level merge puts fork edits in the wrong place. I
merged per function: base and fork copies normalised with the brief's recipe (R4), then each function was merged
three ways against its upstream copy in whichever file it now lives in. Upstream's five files are the skeleton.
Fork-only functions went to the file that owns their subject.

R4 was used on all six lane files. The function comparison below covers what R4 asks for.

## Files

- `gateway/run_turn.py` (28 hunks): upstream's split kept, fork behaviour put back per function. Three helpers are new:
  `_queue_leftover_steer_behind` (the fork's inline block, moved because two callers need it),
  `_park_past_exhaustion_reset` and, in run_turn_prepare, `_resolve_policy_route`. Risk: medium, this is the live turn path.
- `gateway/run_config_loaders.py` (1): both kept. The fork's persisted `/fast` tier is read first, then upstream's local
  session policy: a persisted tier is a typed `/fast`, which that policy also ranks above config. Risk: low.
- `gateway/turn_context.py` (1): no hunk left after R4; both sides' fields present. Risk: low.
- `gateway/response_filters.py` (2): union, except `strip_trailing_silence_marker`, which both sides define. The fork's
  strict one is kept: it never deletes prose such as "No reply.". Upstream's `SilenceMarkerStreamHold` now calls it on the
  text before a held line too, so a repeated closing token is not shown mid-stream. Risk: low.
- `gateway/turn_lease.py` (3): no hunk left after R4; the fork's body plus one upstream annotation. Risk: low.
- `tests/gateway/test_suppression_contract_matrix.py` (1): no hunk left after R4; both sides present. Not run.
- `gateway/run_background.py`, `gateway/run_turn_hygiene.py`, `gateway/run_turn_persistence.py`,
  `gateway/run_turn_prepare.py` (extra_edits, new upstream files): they receive the moved functions below.

## Choices worth a second look

1. **Same-model fallback keeps the agent** (ruling 9). Upstream evicts. Upstream's `_evicted_on_fallback` mark and its
   LOCAL policy model are kept for the evictions that still happen.
2. **Compression-exhausted turn with queued work.** Upstream now hands the queue to the fresh session. Its helper
   overwrites the adapter slot, and the fork's dequeue has already put the next item there, so a plain call would lose
   that item. `_park_past_exhaustion_reset` moves it back first, releases the in-flight mark, and sends a leftover
   steer through the fork's own path so an internal one stays internal.
3. **Restart drain.** The fork still spools the follow-up for the next boot. Upstream's rule that a wake with a receipt
   still runs is added after it.
4. **Closing silence token.** The fork's surface gate stays (api_server and webhook get raw text). LOCAL is the
   exception: upstream moved Desktop, TUI and CLI turns into the gateway, so a person reads that text.
5. **Service tier.** The turn's own `service_tier` decides. Upstream's default, the runner's shared `_service_tier`
   slot, is never read. Upstream's `tier=` still works for the cold `/review`.
6. **Launch-policy sessions** (upstream, LOCAL) return early from route resolution. The fork's `with_origin`,
   `background` and `refuse_fallback` contracts are honoured there as well. The persisted-route pre-check skips LOCAL.
7. **Muted page-channel wakes** drop interim messages through the display settings, because upstream moved that drop
   into TurnRunner for heartbeats only. Side effect: an agent first built by such a wake resolves
   `delegation.gateway_mode: auto` to inline. See the FOLLOWUP for run_turn_runner.py.
8. **Internal-turn checks** use `is_machinery_display_kind`, since upstream added two machinery kinds
   (`process_complete`, `async_delegation_complete`).

## Moved functions (all 23, from `GatewayTurnMixin` in gateway/run_turn.py)

"verbatim" means the fork's body is in the new place unchanged, because upstream only moved it.

| Function | New place | Fork lines re-applied |
|---|---|---|
| `_resolve_session_agent_runtime` | run_turn_prepare | persisted-route fail-closed, cache reconciliation, `with_origin`, `background`, `refuse_fallback`, rung tier rules |
| `_resolve_turn_agent_config` | run_turn_prepare | `service_tier`, `origin`, `reasoning_config`, capability gate, `route["service_tier"]` |
| `_is_intentional_silence` | run_turn_persistence | verbatim (`internal=`) |
| `_hmwa_resolve_session` | run_turn_prepare | `_drop_wake` on 3 drops, `gate_stopped_event`, user-stopped clear, Telegram redelivery checks |
| `_hmwa_hygiene_read_config` | run_turn_hygiene | verbatim |
| `_hmwa_hygiene_settings` | run_turn_hygiene | verbatim |
| `_hmwa_hygiene_plan` | run_turn_hygiene | verbatim, plus `_HygienePlan.compress_token_threshold` |
| `_hmwa_hygiene_on_timeout` | run_turn_hygiene | repeated-failure escalation (`_hmwa_hygiene_escalate_repeated_failure` moved with it) |
| `_hmwa_hygiene_apply_result` | run_turn_hygiene | verbatim (in-chat compaction announce) |
| `_hmwa_hygiene_build_agent` | run_turn_hygiene | verbatim |
| `_hmwa_hygiene_detached_attempt` | run_turn_hygiene | `trigger_reason="session_hygiene"` beside upstream's `trigger="gateway_hygiene"` |
| `_hmwa_apply_message_timestamp` | run_turn_prepare | verbatim |
| `_hmwa_shape_agent_response` | run_turn_persistence | effective display kind, internal rule and its log, placeholder check, resume gate, gated strips |
| `_hmwa_prepend_reasoning` | run_turn_persistence | `display_scope` on both display reads |
| `_hmwa_runtime_footer_line` | run_turn_persistence | async, session args, all fork footer kwargs |
| `_hmwa_classify_turn_failure` | run_turn_persistence | safeguard-refusal log |
| `_hmwa_user_transcript_entry` | run_turn_persistence | `inbound_record.display_metadata(event)` |
| `_hmwa_persist_turn_transcript` | run_turn_persistence | returns the appended user rows, voice-note replay flag, oversized-prompt row |
| `_hmwa_deliver_turn_response` | run_turn_persistence | goal effect and chain flags, pre-send timing |
| `_hmwa_agent_error_reply` | run_turn_persistence | goal-failed mark, context-overflow reply |
| `_hmwa_discard_stale_result` | run_turn_persistence | verbatim (async, keeps the prompt size) |
| `_hmwa_prepare_turn` | run_turn_prepare | /branch pin note and commit, voice-persist barrier |
| `_run_background_task_inner` | run_background | `with_origin` route, per-turn tier, shared routing kwargs, `background_task_agent` |

Fork-only functions that moved with their subject: `_hmwa_check_persisted_route` and `RouteOrigin` to run_turn_prepare
(`RouteOrigin` is still importable from run_turn); `_hmwa_commit_branch_pin` and `_row_carries_note` to
run_turn_persistence.

## Registry features

- row 1 wake headers: response_filters.py:388 (`wake_progress_header`), run_turn.py:392 and :2422 (metadata), :1281, :2738.
- row 3 chat model pins: the persisted-route resolution in run_turn_prepare.py:120 and :551. The announcement itself is in other lanes' files.
- row 5 restart exit codes: no code of this row in my files. Its breadcrumb cleanup is kept at run_turn.py:488.
- row 6 hygiene announce: run_turn_hygiene.py:639-716, verbatim.
- rows 17 and 19 /undo, /redo, /merge: no code of these rows in my files.
- row 18 /branch: run_turn_prepare.py:880 (stage), run_turn_persistence.py:707 (commit), run_turn.py:463 (call).
- row 20 /fast: run_config_loaders.py:284-335, run_turn_prepare.py:332.
- row 25 footer: run_turn_persistence.py:317-358, all fork kwargs. The call at run_turn.py is awaited with the session args.
- rows 26 and 27 route and effort announcements: `_run_agent_bind_turn_wiring` (run_turn.py:2656) verbatim, notice mutes in
  response_filters.py:435 and :462, reasoning override persistence in run_config_loaders.py.
- row 39 kanban wake contract: `_drop_wake` run_turn_prepare.py:448, 479, 491, 520; `drop_stale` in run_turn.py.
- row 42 internal silence: `classify_internal_silence` in response_filters.py, used at run_turn_persistence.py `_hmwa_shape_agent_response` and run_turn.py `_run_agent_deliver_first_response`.
- row 51 /goal effect: run_turn_persistence.py:786-790, run_turn.py:375, 2457, 2461.
- row 52 lease flush window: turn_lease.py, the fork's body unchanged.
- row 70 /stop marker: no lookup code in my files. The marker clear is kept at run_turn_prepare.py:531.
- row 76 boot preload: no code of this row in my files. `gateway/boot_preload.py` walks the first-party roots, so it reaches the four new modules without a list.

## Checks

- Markers (all four tokens): 0 in each of the 10 files.
- `py_compile`: all 10 pass. ruff 0.15.22 `F,E9` without F401: "All checks passed!" (no undefined name, no redefinition).
  The unused imports in the four new modules are upstream's own and are left.
- Names, run_turn family against both sides: fork missing none, upstream missing none, duplicates none, new
  `_resolve_policy_route`, `_queue_leftover_steer_behind`, `_park_past_exhaustion_reset`.
- Names, the other files: missing none, duplicates none, except `TurnLeaseToken.owner_task` (a property and its setter).
- Line check: every line only one side added is in the result or was replaced on purpose. I read that list; it caught
  `_proxy_history_text`, which the first pass had dropped.
- `self.` attributes used in the six gateway files: each is defined somewhere in the staged `gateway/` tree. Lazy imports: each name exists.
- Merged-result read: I read the fork-to-result diff of every function in the run_turn family that differs from the fork.
- Ad-hoc probe, 32 of 32 pass. It imports my modules in the staged tree, with the marker-bearing modules replaced by
  mocks and the real `queue_mgmt`. It covers the silence rules, queue parking, restart drain, policy route, tier and user
  row. It is not a substitute for the suite.
- Test files: none run. `test_suppression_contract_matrix.py` imports `gateway/stream_consumer.py`, which still has markers.

## Followups

- FOLLOWUP: gateway/run_turn_runner.py (lane 03) needs four things. (a) Upstream's API request tier writes `runner._service_tier = tier`; that slot is no longer read, so it must set the local `service_tier` passed to `_resolve_turn_agent_config`. (b) Two checks `persist_user_display_kind == "internal_notification"` should use `is_machinery_display_kind`. (c) To avoid choice 7's side effect, drop interim messages there for a muted wake, as for a heartbeat, then remove the `interim_assistant_messages_enabled` line in `_run_agent_inner`. (d) Keep `with_origin=True` and the `refuse_fallback` call.
- FOLLOWUP: agent/conversation_compression.py and agent/compression_facade.py (lane 23) need to accept both `trigger` and `trigger_reason`; the hygiene call passes both.
- FOLLOWUP: gateway/run.py (lane 09) needs both keywords on the codex hygiene `_compress_context` call (conflict hunk near line 257): `trigger="gateway_hygiene", trigger_reason="session_hygiene"`.
- FOLLOWUP: gateway/run_busy.py (lane 11) needs to keep `_defer_past_exhaustion_reset` and `_take_wake_admitted_before_drain`, which run_turn.py calls. `_merge_leftover_steer` and `_requeue_at_depth_cap` have no caller now: the fork's steer queue and put-back replace them.
- FOLLOWUP: gateway/stream_consumer.py (lane 03) needs the fork's `strip_trailing_silence_marker` config gate kept; `_build_stream_consumer_config` still passes it.
- FOLLOWUP: tests/agent/test_compaction_attribution_lint.py needs `gateway/run_turn_hygiene.py` in CALLER_FILES (the call left run_turn.py, so the lint no longer sees it).
- FOLLOWUP: tests/agent/test_relay_lane_quota_store_lint.py needs the `failure_cooldown_seconds` row keyed to `gateway/run_turn_hygiene.py`.
- FOLLOWUP: tests/gateway/test_c3_followup_t_7da6cadf.py needs to read `run_turn_hygiene.py` for `_build_hyg_agent`.
- FOLLOWUP: tests/gateway/test_inbound_record.py needs to read `run_turn_persistence.py` as well for the third user-row site.
- FOLLOWUP: tests/hermes_cli/test_agent_host_shell_hook_coverage.py needs `gateway/run_background.py` and `gateway/run_turn_hygiene.py` in place of `gateway/run_turn.py`.
- FOLLOWUP: tests/gateway/test_goal_incomplete_backoff.py and tests/gateway/test_goal_status_delivery_dedupe.py need to patch `gateway.run_turn_persistence.diagnostic_wake_muted`. The old target still exists, so the patch would silently do nothing.
- FOLLOWUP: tests/gateway/test_local_viewer_events_turn.py needs its fallback-roster test to give the turn context a `source` and the runner a `_fallback_baseline_model` that returns another model. It pins upstream's evict-on-any-fallback rule, which ruling 9 replaces.
- FOLLOWUP: docs/sync/fork-features.json needs row 25's `call_site` moved to `gateway/run_turn_persistence.py::GatewayTurnPersistenceMixin._hmwa_runtime_footer_line`.

## Operator decisions

None.
