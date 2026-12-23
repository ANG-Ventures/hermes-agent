# NOTES: parity slice 3 lane 35 (t_5be42f0a), PARKED on operator order 2026-12-23

WIP branch on 3307790714c3. The final deliverable is still ONE commit on branch parity/s3/lane-35 (this NOTES file is not part of it).

## Files done (resolved, no conflict markers, Python compiles)
- agent/turn_recovery.py
- agent/turn_overflow.py
- agent/error_classifier.py
- tests/agent/test_error_classifier.py
- agent/turn_api_error.py
- agent/turn_api_request.py
- tests/agent/test_failed_turn_site_codes.py
- tests/agent/test_fallback_reasoning_override.py
- tests/agent/test_provider_fallback.py
- agent/error_surface.py
- agent/errors.py
- agent/turn_api_call.py
- agent/turn_retry_state.py
- agent/turn_interrupt_exit.py

agent/turn_interrupt_exit.py is the extra edit: it carries the fork's steer_wiped_on_abort warning.
Files left to resolve: none of the 13. Resolution is NOT proven; reds below may be mine.

## Left to do
1. Class every red below (my merge / stale test / red on base too / another lane's file). None is classed except where stated.
2. Finish the test sweep: 222 files under tests/ name my modules; the rows below are all that ran.
3. Write docs/sync/review/ledger-20261222-s3/lane-35.md and lane-35.json.
4. One commit on 3307790714c3 as parity/s3/lane-35, card id in the subject, push, hand back.

## Known so far
- test_error_classifier: the one red is KeyError endpoint_not_found in agent/fallback_notice.py. Lane 13 owns that file and must carry the fork's labels there: endpoint_not_found, lane_incapable, pin_refused, session_busy, relay_door_down (texts in base agent/chat_completion_helpers.py _FALLBACK_REASON_LABELS).
- Fork names my files import that the scaffold (upstream side) lacks, so those paths fail until the owner lane restores them: agent_runtime_helpers.pool_seat_exhaustion_state and note_steer_consumed (lane 33), context_compressor.split_user_originated_turn (31), turn_context.quarantine_oversized_user_prompt (28), chat_completion_helpers._dispatch_route_snapshot (14), conversation_loop._settle_unaccepted_billed_responses (38), context_engine.trigger_compare_tokens_for (no lane lists the file; check why it is missing).
- turn_api_call.py now passes turn_calls, call_route and turn_id to record_response_usage on the redirect path; this needs the merged signature in agent/turn_usage.py (another lane's file).
- turn_recovery.py no longer exports abort_turn_on_interrupt or interruptible_backoff_sleep (now in agent/turn_interrupt_exit.py). Tests still using the old path: tests/agent/test_steer_wiped_on_abort_log.py, tests/gateway/test_boomerang_wake_child_detached.py, tests/gateway/test_person_first_drain.py, tests/gateway/test_person_first_pick_paths.py, tests/plugins/blackbox/test_provider_error_turn_row.py, tests/tools/test_fork_bridge_seed_refused.py, tests/tools/test_fork_pin_kept_until_served.py. These need FOLLOWUP lines.
- Test names dropped from the fork side of test_error_classifier, test_fallback_reasoning_override and test_provider_fallback need a reason each in the ledger.

## Tests run (scaffold tree: every other lane's file on upstream's side; one file at a time through test-gate --local on msa2-3)
The last row may be a run that was killed by the park, not a real result.
    rc=1 tests/agent/test_error_classifier.py :: 1 failed, 189 passed in 66.19s (0:01:06)
    rc=1 tests/agent/test_failed_turn_site_codes.py :: 8 failed, 23 passed in 1.39s
    rc=0 tests/agent/test_provider_fallback.py :: 26 passed in 13.97s
    rc=0 tests/agent/subagents/test_delegate_fallback_matrix.py :: 20 passed in 3.30s
    rc=1 tests/agent/test_403_transient_retry.py :: 2 failed, 4 passed in 7.42s
    rc=1 tests/agent/test_413_compression.py :: 38 failed, 7 passed in 22.18s
    rc=1 tests/agent/test_413_image_shrink_recovery.py :: 12 failed, 24 passed in 8.49s
    rc=0 tests/agent/test_attended_5xx_first_retry.py :: 6 passed in 0.36s
    rc=1 tests/agent/test_aux_relay_deploy_drain.py :: 7 failed in 1.20s
    rc=0 tests/agent/test_auxiliary_error_classification.py :: 6 passed in 1.60s
    rc=1 tests/agent/test_auxiliary_error_policy.py :: 123 failed, 13 passed in 69.19s (0:01:09)
    rc=1 tests/agent/test_auxiliary_reasoning_field_rejection_retry.py :: 6 failed, 8 passed in 8.27s
    rc=1 tests/agent/test_auxiliary_reasoning_floor.py :: 3 failed, 1 passed in 3.56s
    rc=1 tests/agent/test_bedrock_anthropic_foreign_reasoning.py :: 8 failed, 9 passed in 5.69s
    rc=5 tests/agent/test_bedrock_no_sdk_retry.py :: 1 skipped in 0.13s
    rc=2 tests/agent/test_claude_cli_usage_cap_classification.py :: 1 error in 1.05s
    rc=1 tests/agent/test_codex_reasoning_only_streak.py :: 3 failed in 7.21s
    rc=0 tests/agent/test_connect_flavored_401_retry.py :: 4 passed in 3.55s
    rc=0 tests/agent/test_content_policy_refusal_stop_details.py :: 3 passed in 0.73s
    rc=0 tests/agent/test_cpa_auth_unavailable.py :: 7 passed in 2.84s
    rc=0 tests/agent/test_credit_404_fallback.py :: 2 passed in 1.28s
    rc=2 tests/agent/test_decode_error_classification.py :: 1 error in 0.71s
    rc=1 tests/agent/test_error_classifier_aux_phrasings.py :: 1 failed, 44 passed in 17.60s
    rc=1 tests/agent/test_error_classifier_byte_size.py :: 11 failed, 78 passed in 25.42s
    rc=0 tests/agent/test_error_classifier_content_policy.py :: 3 passed in 1.90s
    rc=0 tests/agent/test_error_classifier_data_policy.py :: 3 passed in 0.98s
    rc=0 tests/agent/test_error_classifier_guardrail_blocked.py :: 4 passed in 2.12s
    rc=0 tests/agent/test_error_classifier_observed.py :: 12 passed in 4.91s
    rc=0 tests/agent/test_error_classifier_permission_refusal.py :: 11 passed in 6.84s
