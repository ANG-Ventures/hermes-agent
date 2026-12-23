# Lane 41 (gw-turn) WIP, card t_924a99ac

Not final: Python compiles, NOT TESTED. No test has graded these files (the first try, test_response_filters.py, died at import: 27 errors,
`provider_routing_agent_kwargs` missing from gateway/run_config_loaders.py, lane 32's file on upstream's side in the scaffold).
Do not merge this branch. The final branch is parity/s3/lane-41: ONE commit on 3307790714c3, without this file. Staged-merge fingerprint matched the brief.

## Files done (marker-free)
All 9 lane files: gateway/run_turn.py, run_turn_prepare.py, run_turn_hygiene.py, run_turn_persistence.py, response_filters.py, turn_context.py,
tests/gateway/test_response_filters.py, test_session_hygiene.py, test_session_hygiene_turnhold_adoption.py (upstream's side whole).
Extra edits: gateway/run_turn_context_overflow.py (lane table); gateway/run_turn_setup_guard.py and gateway/run_turn_final_reconcile.py (owned by no lane).

## Files left
No conflicted file. Left: tests, name comparison against both sides, duplicate-name check, registry rows, ledger lane-41.md, lane-41.json, final branch.

## Choices to carry into the ledger
- moved is_context_overflow_failure_result: upstream's run_turn_context_overflow.py, with the fork's `context_overflow is False` verdict put back.
- moved _run_agent_edit_streamed_message: dropped for upstream's run_turn_final_reconcile.edit_streamed_message; the fork's card mask
  (mask_reply_text, t_abd83687) now sits in edit_preview_to_final, which run_notifications.py also calls.
- setup: upstream's run_preagent_setup; the fork's _hmwa_check_persisted_route runs inside it, between session resolve and prepare.
- route: pending fallback is upstream's turn-local set_pending_fallback, never runner._pre_agent_fallback_notice. Kept with_origin,
  refuse_fallback, background (implies record_notice=False), persisted_route_lookup, RouteOrigin. _resolve_policy_route returns 4 values
  (primary route last). Managed-OAuth early returns also honour with_origin. Channel config: upstream's _serving_channel_config.
- _resolve_turn_agent_config keeps service_tier/origin/reasoning_config/tier; the runner's shared tier is never read.
- hygiene agent is built with asyncio.to_thread (#1236); hard_msg_limit default 400 in _hygiene_default_settings; escalation and announce kept.
- drain: fork queue contract kept. The parameter is now `run_generation` (was `generation`). _park_past_failed_settlement replaces
  _park_past_exhaustion_reset and also covers content_policy_blocked; lone leftovers wait in the slot or go back on the receipt.
  Upstream's _merge_leftover_steer is not called. A headerless leftover naming a command is still discarded (fork tests pin it).
- follow-up: upstream's _follow_up_turn_event/_scope, supersede checks, private-reply rotation; fork's in-flight claim, clock re-stamp,
  inbox log, leftover-steer text as-is and timestamp composition kept. Same-model fallback keeps the cached agent (slice 1 ruling 7).
- status adapter: upstream's bind_status_adapter; the _current_status_adapter field is gone. The _status_adapter property survives a raising resolver.
- internal silence: fork short-note rule + upstream damaged-marker and notification_no_reply rules; duplicate _strip_code_wrap removed.
- LOCAL `silenced` verdict is applied after the fork computes _intentional_silence.

## Test edits still to make (files no lane owns, so extra edits)
- tests/gateway/test_person_first_pick_paths.py about lines 203 and 352: drain call `generation=` -> `run_generation=`.
- tests/agent/test_redact_cards.py about line 1364: call run_turn_final_reconcile.edit_streamed_message.
- tests/gateway/test_status_adapter_late_binding.py: assert bind_status_adapter in place of _current_status_adapter.
- tests/gateway/test_leftover_steer_hosts.py: "/help" leftovers and steer-first order contradict the fork queue contract.
- fork tests that set or read runner._pre_agent_fallback_notice: use take_pending_fallback (grep tests/gateway).
- check callers in tests of _hmwa_discard_stale_result and _hmwa_runtime_footer_line: both are async here, sync upstream.

## FOLLOWUP lines so far
- gateway/run_turn_progress.py, run_turn_runner.py (lane 09): use take_pending_fallback and ctx._status_adapter. Lane 09's wip already does.
- gateway/run_config_loaders.py (lane 32): keep provider_routing_agent_kwargs; gateway/session_execution.py imports it.
- gateway/run_busy.py (lane 04): keep _adapter_drains_after_turn, _return_steer_on_receipt, _defer_past_exhaustion_reset, _discard_pending_command.
- tests/agent/test_failed_turn_site_codes.py (lane 35): import is_context_overflow_failure_result from gateway.run_turn_context_overflow.

## Test recipe
Resolved files copied into the staged merge, then the brief's scaffold.sh 41, then marker-free files of other lanes' branches laid on top
(04 and 09 tried; 32 is needed for `import gateway.run`). uv 0.13.5 sync worked. scripts/run_tests.sh <one file> with a sandbox HOME.
