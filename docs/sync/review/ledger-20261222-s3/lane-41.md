# Lane 41 (gw-turn), card t_924a99ac

9 files / 62 hunks resolved, 10 extra edits in files no lane owns. Staged-merge fingerprint cfc9b604... matched the brief (run 1).
The commit is not buildable alone: these files import modules that arrive with the merge.
gateway/run_turn.py, run_turn_prepare.py, run_turn_hygiene.py and run_turn_persistence.py have NOT been executed by any test.

## Resolved files

| File | Choice and why | Residual risk |
|---|---|---|
| gateway/run_turn.py | Upstream structure: run_preagent_setup, follow-up event and scope, supersede checks, private-reply rotation, bind_status_adapter, bubble cleanup module. Fork put back: queue drain contract, in-flight claims, clock re-stamp, inbox log, wake headers, internal silence | Highest of the lane. Drain and follow-up are hand-woven; not run |
| gateway/run_turn_prepare.py | Upstream's turn-local set_pending_fallback, primary-auth failure and _serving_channel_config. Fork put back: fail-closed persisted route, RouteOrigin, with_origin, refuse_fallback, background, tier by argument | _resolve_policy_route returns 4 values (primary route last); not run |
| gateway/run_turn_hygiene.py | Upstream's flow. Fork put back: agent built off the event loop (hermes-agent 1236), message limit 400, repeated-failure escalation, success announce | Conflicts with the moved branch (see FOLLOWUP); not run |
| gateway/run_turn_persistence.py | Upstream's settlement and refusal rewind. Fork put back: async footer with fork fields, reset and rotation, goal turn effect, silence verdict | _hmwa_runtime_footer_line and _hmwa_discard_stale_result stay async (sync upstream); not run |
| gateway/response_filters.py | Both. Fork short-note rule plus upstream's damaged-marker and notification_no_reply rules; one duplicate _strip_code_wrap removed | Run: see Tests |
| gateway/turn_context.py | Upstream's live _status_adapter property; fork mute_interim_messages and leftover_claimed kept. A resolver that raises falls back to the pinned adapter (fork) | The property was exercised by hand and by the edited test |
| tests/gateway/test_response_filters.py | Union | none known |
| tests/gateway/test_session_hygiene.py | Union; _hyg_event and _hyg_runner kept for their importer | not run |
| tests/gateway/test_session_hygiene_turnhold_adoption.py | Upstream's file whole. The fork's only delta (#1753, no 5 s wall clock) is moot: upstream has no elapsed assert | not run |

## Extra edits

| File | Change |
|---|---|
| gateway/run_turn_context_overflow.py | Upstream's file plus the fork's `context_overflow is False` verdict |
| gateway/run_turn_final_reconcile.py | Upstream's file plus the fork's card mask in edit_preview_to_final |
| gateway/run_turn_setup_guard.py | Upstream's file plus the fork's persisted-route refusal between session resolve and prepare |
| tests/agent/test_redact_cards.py | Calls edit_streamed_message at its new home |
| tests/gateway/test_person_first_pick_paths.py | Drain argument is run_generation (was generation) |
| tests/gateway/test_pre_agent_fallback_notice.py | Upstream's version plus the fork's persisted-route stub |
| tests/gateway/test_boomerang_parent_routing.py, test_reasoning_persistent.py, test_reasoning_persistent_run_sync.py | Assert the turn-local pending fallback, not the dead runner attribute |
| tests/gateway/test_status_adapter_late_binding.py | Asserts bind_status_adapter with a lambda, and live / gap / raising resolver behaviour. The moved branch edits other parts of this file |

Unused `_pre_agent_fallback_notice = None` stubs stay in test_yolo_command.py, test_local_viewer_events_submit.py and test_goal_incomplete_backoff.py. They have no effect.

## Moved functions and names gone from run_turn.py

- is_context_overflow_failure_result: gateway/run_turn_context_overflow.py, fork verdict carried.
- _run_agent_edit_streamed_message: run_turn_final_reconcile.edit_streamed_message, fork mask carried.
- _hmwa_stop_typing_for_turn: run_turn_persistence.py. _run_still_current_fn: run_turn_prepare.py.
- _run_agent_start_streaming_tts: upstream's gateway/run_voice.py. _run_agent_schedule_bubble_cleanup: run_turn_bubble_cleanup.register_bubble_cleanup.
- _run_agent_stream_consumer_task: dropped; upstream starts the consumer from run_turn_runner.py.
- _park_past_exhaustion_reset (fork): renamed _park_past_failed_settlement; also covers content_policy_blocked.

## Fork behaviour and its guard

- Card number masked on the in-place final edit: tests/agent/test_redact_cards.py::test_final_reconciliation_edit_is_masked. Proved: red with the mask line removed, green with it.
- Explicit no-overflow verdict beats text matching: tests/agent/test_failed_turn_site_codes.py (lane 35). Not run.
- Wake headers from producer metadata: tests/fork_canaries/test_fork_canary_wake_kind_headers.py. Run, green.
- Long internal reply beside NO_REPLY is delivered: tests/gateway/test_response_filters.py. Run.
- Adapter resolved per send: tests/gateway/test_status_adapter_late_binding.py. Not run whole.
- Person-first drain, in-flight records, leftover steer: tests/gateway/test_person_first_drain.py, test_person_first_pick_paths.py. Not run.
- Persisted route fails closed: tests/gateway/test_session_model_override_persistence.py. Not run.
- Footer fork fields: tests/gateway/test_footer_consumer_in_turn.py, test_footer_consumer_kwargs_isolated.py. Not run.
- Goal continuation needs a turn that changed state: tests/gateway/test_goal_continuation_turn_effect.py. Not run.
- Hygiene limit and announce: tests/gateway/test_session_hygiene.py. Not run.

NO-GUARD: hygiene agent built off the event loop. I found no test on this base that fails without it.
NO-GUARD: the persisted-route refusal's new position inside run_preagent_setup. The existing test covers the check, and I did not confirm that it covers the call.
NO-GUARD: parking a leftover steer after content_policy_blocked with the fork's queue records. test_leftover_steer_hosts.py covers upstream's shape only.
NO-GUARD: refuse_fallback by name; test_reasoning_persistent.py covers it through the command.

## OPERATOR-DECISION

1. A lone leftover /steer that names a gateway command (for example "/help") is still discarded, as on the fork. Upstream delivers it as literal text. Kept the fork's behaviour under the slice 2 rule "messages that arrive during a turn behave exactly as on the fork". Upstream's test_leftover_steer_hosts.py expects the other way.

## FOLLOWUP

- FOLLOWUP: gateway/run_voice.py (no lane, merges clean): keep _run_agent_start_streaming_tts; upstream moved it there from run_turn.py and run_turn.py still calls it. The fork body and upstream body are the same code.
- FOLLOWUP: gateway/run_config_loaders.py (lane 32): keep provider_routing_agent_kwargs; gateway/session_execution.py imports it. Present in lane 32 wip.
- FOLLOWUP: gateway/run.py (lane 32): keep SessionRouteUnavailableError, _compose_inbound_user_turn, _endpoint_url_for_display, _footer_context_tokens, _resolve_footer_message_stats, and import is_context_overflow_failure_result from gateway.run_turn_context_overflow (gone from run_turn). All present in lane 32 wip.
- FOLLOWUP: gateway/display_config.py (lane 32): keep display_scope. Present in lane 32 wip.
- FOLLOWUP: gateway/run_busy.py (lane 04): keep leftover_steer_display_metadata, leftover_steer_is_internal, _adapter_drains_after_turn, _return_steer_on_receipt, _defer_past_exhaustion_reset, _discard_pending_command. All present in lane 04 final.
- FOLLOWUP: gateway/session.py and gateway/session_context.py (lane 34): keep PersistedSessionRouteLookup and restore_session_vars. Present in lane 34 wip.
- FOLLOWUP: agent/agent_init.py (lane 33): keep _SERVICE_TIER_OVERRIDE_KEYS; run_turn_prepare.py imports it. Present in lane 33 wip.
- FOLLOWUP: agent/conversation_loop.py (lane 38): keep is_interrupt_placeholder. agent/message_sanitization.py (lane 31): keep is_exact_interrupt_placeholder. agent/message_metadata.py (lane 31): keep exporting OVERSIZED_USER_PROMPT and WITHHELD_PROMPT. gateway/kanban_watchers.py (lane 12): keep _needs_input_channels. All present in their wips.
- FOLLOWUP: tests/agent/test_failed_turn_site_codes.py (lane 35): import is_context_overflow_failure_result from gateway.run_turn_context_overflow. Done in lane 35 wip.
- FOLLOWUP: gateway/run_turn_progress.py and run_turn_runner.py (lane 09): use take_pending_fallback and ctx._status_adapter. Done in lane 09 final.
- FOLLOWUP: ASSEMBLY, merge with the moved integration branch: gateway/run_turn_hygiene.py will conflict at the hygiene agent build. Take the branch line `await self._build_agent_off_loop(_build_hyg_agent, context="session hygiene build")` over this lane's asyncio.to_thread, and its attempt.session_id guards. The branch also awaits _hmwa_runtime_footer_line in test_bot_peer_runtime_notices.py, test_finite_viewer_final_send.py and test_room_allow_silence.py; those three are red at 3307790714c3 already, so they are left alone here.
- FOLLOWUP: ASSEMBLY, tests/gateway/test_leftover_steer_hosts.py (new upstream file, unchanged here): see OPERATOR-DECISION 1. Under the fork contract its cases where a lone or parked leftover steer is "/help" are expected red; change the text to a non-command such as "!ls", or assert that it is discarded. Its interrupt-then-steer case has the same "/help" text.

## Registry features

All rows below list the shared turn files. "Carried" means the code is in the resolved files; only rows 1 and 42 were exercised by a test in this lane.

- row 1, wake headers name their kind from producer metadata: '🔔 kanban wake · review · t_X', '🔔 goal wake · check-in 1/3', loop/delegation/process/restart/wat
- row 3, chat model pins and cross-session reply mismatch announcements
- row 5, systemd restart exits 0, darwin/launchd exits 75
- row 6, hygiene compaction announces in-chat on success
- row 17, slash commands /undo and /redo (half-turn rewind with redo branch)
- row 18, slash command /branch (alias /fork) incl. Discord context-inheriting thread spawn
- row 19, slash command /merge (fold a branch summary into its parent session)
- row 20, slash command /fast (OpenAI Priority Processing / Anthropic Fast Mode toggle)
- row 25, gateway runtime footer fork fields: provider_model, context_full, reasoning
- row 26, model/provider transitions announce once on the originating chat surface
- row 27, reasoning-effort-only changes announce with symmetric before/after identity
- row 39, kanban-wake-contract: one kanban event -> exactly N owner turns across notifier + owner-wake + notify_suppress (t_0ea2883c
- row 42, internal-turn silence: a long reply beside a NO_REPLY line is delivered, not swallowed
- row 51, /goal continuation re-fires only after a turn that changed state (write-class tool call) or a human message
- row 70, /stop's durable user-stopped marker reads only the newest message row (get_messages latest=True limit=1), and every stop logs PHASE=stop_stages (per-s
- row 76, the gateway imports every first-party module at boot, before MCP discovery, so a checkout moved under it cannot mix code versions

Rows 5, 17, 18, 19, 70 and 76 have their main code outside this lane; no fork function of theirs was dropped from these files (see the name comparison).

## Tests

Run on this branch (base plus lane 41), without the other lanes, sandboxed HOME, HERMES_HOME unset. Plain `scripts/run_tests.sh` stopped at import: `session_rules` is a new upstream package. The figures below are from direct pytest with upstream's session_rules/__init__.py and display_kinds.py on PYTHONPATH.

| Test file | Result | Reds |
|---|---|---|
| tests/gateway/test_response_filters.py | 26 passed, 1 failed | import |
| tests/gateway/test_wake_progress_header.py | 22 passed, 4 failed | import |
| tests/gateway/test_wake_chrome_alerts_mute.py | 6 passed, 3 failed | import |
| tests/fork_canaries/test_fork_canary_wake_kind_headers.py | 17 passed | |
| tests/agent/test_redact_cards.py::test_final_reconciliation_edit_is_masked | 1 passed | |
| tests/gateway/test_c3_followup_t_7da6cadf.py | 7 passed | |
| tests/gateway/test_status_adapter_late_binding.py (run_tests.sh, no overlay) | 2 passed, 3 failed | 2 import, 1 needs lane 09's _status_adapter_now in the scanned file |
| tests/gateway/test_completion_silence_hint.py, test_gateway_silence_tokens.py | not run | import |
| every other test that names these modules | not run | `import gateway.run_turn` fails |

"import" = `registered_trait` missing from gateway/platform_registry.py: other files of the merge are not on this branch. Every red in the table except the _status_adapter_now one shows that error. Not run means blocked by other lanes' files (operator ruling 01:20).

## Static checks

- ruff F821, F811, F823 on the nine gateway files: none.
- Names imported from files that lanes 04, 12, 20, 28, 31, 32, 33, 34, 36, 38 and 42 own: each was found in that lane's pushed branch.
- Marker, compile, duplicate and name comparison output. `missing from` lists names one side has and the result lacks; signature lists are changed parameters. The one duplicate is a property and its setter.

```
gateway/response_filters.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : ['_strip_code_wrap']
  missing from theirs : []
  signature diffs vs theirs : ['is_intentional_silence_agent_result']
gateway/run_turn.py compiles markers [] dups []
  missing from ours : ['GatewayTurnMixin._hmwa_stop_typing_for_turn', 'GatewayTurnMixin._park_past_exhaustion_reset', 'GatewayTurnMixin._run_agent_edit_streamed_message', 'GatewayTurnMixin._run_agent_schedule_bubble_cleanup', 'GatewayTurnMixin._run_agent_start_streaming_tts', 'GatewayTurnMixin._run_agent_stream_consumer_task', 'GatewayTurnMixin._run_still_current_fn', 'is_context_overflow_failure_result']
  signature diffs vs ours : ['GatewayTurnMixin._format_session_info', 'GatewayTurnMixin._mcp_reload_refresh_cached_agents', 'GatewayTurnMixin._run_agent_drain_pending', 'GatewayTurnMixin._run_agent_cleanup_turn_tasks', 'GatewayTurnMixin._run_agent_inner']
  missing from theirs : []
  signature diffs vs theirs : ['GatewayTurnMixin._reset_notice_session_info', 'GatewayTurnMixin._format_session_info', 'GatewayTurnMixin._run_agent_drain_pending']
gateway/run_turn_context_overflow.py compiles markers [] dups []
  no file in ours
  missing from theirs : []
  signature diffs vs theirs : []
gateway/run_turn_final_reconcile.py compiles markers [] dups []
  no file in ours
  missing from theirs : []
  signature diffs vs theirs : []
gateway/run_turn_hygiene.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : ['GatewayTurnHygieneMixin._hmwa_hygiene_on_turn_hold', 'GatewayTurnHygieneMixin._hmwa_hygiene_on_timeout']
  missing from theirs : []
  signature diffs vs theirs : ['GatewayTurnHygieneMixin._hmwa_hygiene_on_timeout', 'GatewayTurnHygieneMixin._hmwa_hygiene_apply_result']
gateway/run_turn_persistence.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : ['GatewayTurnPersistenceMixin._hmwa_compression_exhaustion_reset', 'GatewayTurnPersistenceMixin._hmwa_rotate_exhausted_session']
  missing from theirs : []
  signature diffs vs theirs : ['GatewayTurnPersistenceMixin._is_intentional_silence', 'GatewayTurnPersistenceMixin._hmwa_shape_agent_response', 'GatewayTurnPersistenceMixin._hmwa_runtime_footer_line', 'GatewayTurnPersistenceMixin._hmwa_discard_stale_result']
gateway/run_turn_prepare.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : ['_resolve_policy_agent_runtime', 'GatewayTurnPrepareMixin._resolve_session_agent_runtime']
  missing from theirs : []
  signature diffs vs theirs : ['GatewayTurnPrepareMixin._resolve_session_agent_runtime', 'GatewayTurnPrepareMixin._resolve_turn_agent_config']
gateway/run_turn_setup_guard.py compiles markers [] dups []
  no file in ours
  missing from theirs : []
  signature diffs vs theirs : []
gateway/turn_context.py compiles markers [] dups ['TurnContext._status_adapter']
  missing from ours : []
  signature diffs vs ours : []
  missing from theirs : []
  signature diffs vs theirs : []
tests/agent/test_redact_cards.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
tests/gateway/test_boomerang_parent_routing.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
tests/gateway/test_person_first_pick_paths.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
tests/gateway/test_pre_agent_fallback_notice.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  missing from theirs : []
  signature diffs vs theirs : -
tests/gateway/test_reasoning_persistent.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
tests/gateway/test_reasoning_persistent_run_sync.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
tests/gateway/test_response_filters.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  missing from theirs : []
  signature diffs vs theirs : -
tests/gateway/test_session_hygiene.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  missing from theirs : []
  signature diffs vs theirs : -
tests/gateway/test_session_hygiene_turnhold_adoption.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  missing from theirs : []
  signature diffs vs theirs : -
tests/gateway/test_status_adapter_late_binding.py compiles markers [] dups []
  missing from ours : []
  signature diffs vs ours : -
  no file in theirs
```
