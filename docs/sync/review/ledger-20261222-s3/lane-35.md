# Lane 35 (turn-recovery): ledger, parity slice 3

Card t_5be42f0a. Ours 3307790714c3, theirs 8868ca718caa. Conflict fingerprint reproduced (cfc9b604).
13 files, 58 hunks, all resolved by hand. Nothing deleted. The commit is not buildable alone.

## Files

Product files start from upstream's structure with the fork's behaviour put back.

- agent/turn_recovery.py: upstream's split kept (interrupt exit, codex soft failures and failure copy live in their own
  modules). Fork put back: pool-capacity wait, relay drain and door waits, session_busy wait, loopback relay restart wait,
  cpa transient 429, long-reset failover, Retry-After policy for an exhausted seat, safeguard_refusal result and breaker
  record, turn handoff at the cut, persistent-reasoning rule, display_reason. A plan limit still falls back (slice 2 ruling).
  Risk: the largest file of the lane; the order of the fork waits before upstream's fallback branch matters.
- agent/turn_overflow.py: upstream's recovery plus the fork's oversized-ask quarantine, unexplained-rejection rules,
  fallback-rung ceiling and trigger_reason. `split_user_originated_turn` now comes from session_rules.turns, where the
  function moved. Risk: low, the 413 file is green.
- agent/error_classifier.py: union. The fork's relay, pool, pin, drain and byte-cap verdicts run before upstream's new tables.
  Risk: a 413 worded as Anthropic's body cap is `body_too_large` here and `payload_too_large` upstream.
- agent/turn_api_error.py: upstream's flow; fork seed/pin refusal guards, ledger stash, quota window, relay-quota
  hand-off, body byte remediation, capacity wait and wait notices put back. `api_messages` is a verdict field again.
- agent/turn_api_request.py: upstream's builder; fork request-shape stamp, wall-budget arm and byte preflight. Upstream's
  in-flight cache warming now starts after the preflight, so a refused body is never warmed.
- agent/turn_api_call.py: upstream's call; fork dispatch route, prompt pressure, sign-grant revoke, terminal byte check,
  billed-response settlement and refusal breaker guard. Needs `turn_calls`, `call_route`, `turn_id` in record_response_usage.
- agent/turn_retry_state.py: union of fields. Three flags upstream removed have no reader left.
- agent/error_surface.py: upstream's file plus fork codes oversized_user_message, endpoint_not_found, lane_incapable.
- agent/errors.py: union (ProviderStreamParseError kept).
- tests/agent/test_error_classifier.py, test_fallback_reasoning_override.py, test_provider_fallback.py,
  test_failed_turn_site_codes.py: union, see Names.

Extra edits (no other lane's pushed branch touches these files):

- agent/turn_interrupt_exit.py (in the lane table): carries the fork's steer_wiped_on_abort warning.
- tests/agent/test_steer_wiped_on_abort_log.py, tests/gateway/test_person_first_drain.py: new import path; the fake agent is
  now stopped by the user, because only that drops a steer.
- tests/agent/test_error_classifier_byte_size.py: 2 rows and 1 assertion expect the fork's body_too_large.
- tests/agent/test_error_classifier_aux_phrasings.py: the weekly usage limit row expects rate_limit (registry row 28).
- tests/agent/test_fallback_failover_cause.py, test_relay_quota_retry_handoff.py: the fake clock also covers
  agent.turn_interrupt_exit; fake pool entries got the fields upstream's cooldown code reads.
- tests/agent/test_refusal_breaker.py: fake turn got `history` and `compression_count`; per-turn message uids are left out of
  the equality check.

## moved_functions

- `_NONRETRYABLE_LABELS`: agent/turn_failure_copy.py. The fork's pin_refused label is a FOLLOWUP for lane 38.
- `abort_turn_on_interrupt`: agent/turn_interrupt_exit.py, with the fork's warning.
- Every other name under fork_names_clean_files_import_from_your_files still exists in its file, except
  `interruptible_backoff_sleep` and `abort_turn_on_interrupt`; their importers are edited here or listed as FOLLOWUP.

## Registry features

- row 28 (CLI usage caps are a quota): kept in error_classifier. test_claude_cli_usage_cap_classification.
- row 32 (no-first-byte wall budget): arm() kept in build_api_request. test_fallback_wall_budget.
- row 33 (drain sleep credited): note_excused_wait kept in turn_recovery. test_fallback_wall_budget, test_fork_canary_fallback_recovery.
- row 36 (long relay quota advances the chain): kept in turn_api_error. test_relay_quota_retry_handoff, same canary.
- row 49 (one cause per failover): kept in turn_api_error. test_fallback_failover_cause, test_fork_canary_failover_cause.

## Fork behaviour and the test that covers it

I did not remove each behaviour to watch its test fail; these are the tests that name it.

- pool-capacity wait: test_pool_capacity_503_retry. Door wait: test_relay_door_503. Pin refusal: test_pin_refused_503.
- cpa transient 429: test_cpa_transient_429_retry. Long reset: test_rate_limit_long_reset_failover.
- safeguard_refusal: test_safeguard_refusal_no_fallback. Breaker: test_refusal_breaker.
- oversized ask and byte caps: test_413_compression, test_error_classifier_byte_size.
- steer warning: test_steer_wiped_on_abort_log.
- fallback-rung ceiling (`_leave_fallback_rung`): test_same_pool_fallback, the test_b_ cases.
- NO-GUARD: the `stamp_request_shape` call in build_api_request.
- loopback relay restart wait: test_local_relay_restart_wait. Turn handoff at the cut: test_turn_handoff_wiring.
  Sign-grant revoke: test_delegate_sign_grant. display_reason: test_fallback_reason_threading.
- session_busy wait: test_fallback_bridge_codes.

## FOLLOWUP

- FOLLOWUP: agent/turn_failure_copy.py (lane 38), dict `_NONRETRYABLE_LABELS`: add `FailoverReason.pin_refused: "The relay refused the pinned seat (a pinned request is never re-routed)"`. Missing in lane-38-wip a472932270d7. Without it the refusal gets the generic 'rejected the request' line.
- FOLLOWUP: agent/conversation_loop.py (lane 38): keep what lane-38-wip a472932270d7 has now, my files depend on it: `_settle_unaccepted_billed_responses`; `_LoopState` fields `_turn_calls`, `_call_route`, `_dispatched_pressure`, `thinking_spinner`, `api_messages`; `refusal_breaker_guard` before each request; the return on build_api_request action "return". No edit needed if the final lane 38 branch still has them.
- FOLLOWUP: session_rules/turns.py (lane 33): keep `split_user_originated_turn` there; agent/turn_overflow.py imports it from there.
- FOLLOWUP: tests/plugins/blackbox/test_provider_error_turn_row.py (lane 33 edits it): at line 101 change `agent.turn_recovery.interruptible_backoff_sleep` to `agent.turn_interrupt_exit.interruptible_backoff_sleep`. With that edit: 3 passed.
- FOLLOWUP: tests/run_agent/test_rate_limit_long_reset_failover.py (lanes 14 and 33 both edit it; take lane 33's) and tests/run_agent/test_cpa_transient_429_retry.py (lane 33): after `patch("agent.turn_recovery.time", clock),` add `patch("agent.turn_interrupt_exit.time", clock),`. The backoff sleep moved there. Without it 1 test red in each file, with it 25 and 8 passed.
- FOLLOWUP: tests/run_agent/test_pool_capacity_503_retry.py, test_same_pool_fallback.py, test_relay_door_503.py, test_pin_refused_503.py, test_fallback_wall_budget.py (lane 33): the same added patch line. The last three also pass without it; the first two were run only with it.
- FOLLOWUP: tests/gateway/test_person_first_pick_paths.py (lanes 41 and 42), test_row05_row06_*: import abort_turn_on_interrupt from agent.turn_interrupt_exit; `agent = MagicMock(_tool_interrupt_reason="explicit stop requested")`; `del agent._settle_turn_end_steer`; make the call under `patch("agent.provider_outage_budget.close_on_user_stop")`. Same edit as in my tests/gateway/test_person_first_drain.py.
- FOLLOWUP: tests/gateway/test_boomerang_wake_child_detached.py (lane 49), line 334: import interruptible_backoff_sleep from agent.turn_interrupt_exit; `_BackoffChild` needs `def _drain_pending_steer(self): return None`.
- FOLLOWUP: tests/tools/test_fork_bridge_seed_refused.py line 100 and tests/tools/test_fork_pin_kept_until_served.py line 71 (lane 49): patch target `agent.turn_recovery.interruptible_backoff_sleep` becomes `agent.turn_interrupt_exit.interruptible_backoff_sleep`.

## OPERATOR-DECISION

- OPERATOR-DECISION: a local ValueError/TypeError from building the request does not walk the fallback chain. Kept the fork's
  policy (#195, #605) over upstream 79007efc48. Test: test_malformed_provider_stream_failover.
- OPERATOR-DECISION: an unread steer is dropped, and logged, only on the user's own Stop. Any other interrupt hands it back as
  the next turn. This is upstream's rule and it CHANGES the fork's behaviour, which dropped the steer on every hard abort.
  To keep the fork's rule instead, settle_turn_end in agent/turn_interrupt_exit.py is the place.

## Names (both sides compared)

- Fork-only names missing: `_log_steer_wiped_on_abort` (now `_steer_wiped_log_args`) and `_inbox_logger`, both in
  agent/turn_interrupt_exit.py.
- Other names missing from ours existed at the merge base and upstream moved or removed them: `_MODEL_NOT_FOUND_PATTERNS`
  (error_classifier_missing_model), `_from_cause_chain`, `_status_of`, the codex soft-failure group (turn_recovery_codex),
  `_OVERFLOW_REASONS`, three TurnRetryState flags. The fork had edited only `_NONRETRYABLE_LABELS` and
  `abort_turn_on_interrupt`, both answered above.
- Tests missing from ours: 23 names in test_error_classifier, 3 in test_fallback_reasoning_override, 2 in
  test_provider_fallback. Upstream removed them and the fork had not changed any of them.
- Missing from theirs: test_request_too_large_message_only_is_payload_too_large; the fork's ..._is_body_too_large replaces it.

## Checks on the delivered files

- Conflict markers (all four tokens): 0 in 21 files. Compile: 21 of 21. No data files in this lane.
- Duplicated function or test names: none.
- Every name my files import from the tree exists once the other lanes' branches are laid over it.

## Tests

Run on msa2-3 on 2026-12-23, one file at a time through test-gate, sandboxed HOME, HERMES_HOME unset. The tree was my staged
merge with every other lane's pushed branch laid over it (final branch if there was one, else -wip; lanes 02, 05, 06, 13, 19,
26, 30, 31, 34, 38, 39, 42, 43, 45 and 46 were -wip). The blackbox and run_agent rows include the FOLLOWUP edits above.
All rows below are green; no red is left in the files I ran.

| test file | result |
|---|---|
| tests/agent/test_403_transient_retry.py | 6 passed |
| tests/agent/test_413_compression.py | 45 passed |
| tests/agent/test_413_image_shrink_recovery.py | 36 passed |
| tests/agent/test_aux_relay_deploy_drain.py | 7 passed |
| tests/agent/test_auxiliary_error_policy.py | 136 passed |
| tests/agent/test_auxiliary_reasoning_field_rejection_retry.py | 14 passed |
| tests/agent/test_auxiliary_reasoning_floor.py | 4 passed |
| tests/agent/test_banner_quota_cause_and_seat_bound.py | 19 passed |
| tests/agent/test_bedrock_anthropic_foreign_reasoning.py | 17 passed |
| tests/agent/test_claude_cli_usage_cap_classification.py | 24 passed |
| tests/agent/test_codex_reasoning_only_streak.py | 3 passed |
| tests/agent/test_decode_error_classification.py | 15 passed |
| tests/agent/test_error_classifier.py | 190 passed |
| tests/agent/test_error_classifier_aux_phrasings.py | 45 passed |
| tests/agent/test_error_classifier_byte_size.py | 89 passed |
| tests/agent/test_failed_turn_site_codes.py | 31 passed |
| tests/agent/test_fallback_bridge_codes.py | 46 passed |
| tests/agent/test_fallback_failover_cause.py | 21 passed |
| tests/agent/test_fallback_reason_threading.py | 13 passed |
| tests/agent/test_fallback_reasoning_override.py | 6 passed |
| tests/agent/test_payload_too_large_retry_label.py | 13 passed |
| tests/agent/test_pool_exhaustion_scope_label.py | 9 passed |
| tests/agent/test_provider_fallback.py | 26 passed |
| tests/agent/test_refusal_breaker.py | 25 passed |
| tests/agent/test_relay_quota_retry_handoff.py | 50 passed |
| tests/agent/test_safeguard_refusal_no_fallback.py | 14 passed |
| tests/agent/test_steer_wiped_on_abort_log.py | 6 passed |
| tests/agent/test_turn_handoff_wiring.py | 10 passed |
| tests/fork_canaries/test_fork_canary_failover_cause.py | 5 passed |
| tests/fork_canaries/test_fork_canary_fallback_recovery.py | 10 passed |
| tests/gateway/test_person_first_drain.py | 42 passed |
| tests/plugins/blackbox/test_provider_error_turn_row.py | 3 passed |
| tests/run_agent/test_cpa_transient_429_retry.py | 8 passed |
| tests/run_agent/test_fallback_wall_budget.py | 46 passed |
| tests/run_agent/test_local_relay_restart_wait.py | 14 passed |
| tests/run_agent/test_malformed_provider_stream_failover.py | 5 passed |
| tests/run_agent/test_pin_refused_503.py | 21 passed |
| tests/run_agent/test_pool_capacity_503_retry.py | 22 passed |
| tests/run_agent/test_rate_limit_long_reset_failover.py | 25 passed |
| tests/run_agent/test_relay_door_503.py | 26 passed |
| tests/run_agent/test_same_pool_fallback.py | 14 passed |
| tests/run_agent/test_wall_budget_cross_session.py | 12 passed |
| tests/tools/test_delegate_sign_grant.py | 42 passed |

Not run: the rest of the 222 test files that name my modules (operator ruling 01:20), and the FOLLOWUP files of lanes 41, 42
and 49. The first run on this host had more reds, because other lanes' files were still on upstream's side; I re-ran every
file that was red then and it is green now.
