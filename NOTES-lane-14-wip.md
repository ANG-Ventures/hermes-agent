# Lane 14 WIP (t_221d1e13). Delete this file before the final commit on parity/s3/lane-14.

Base 3307790714, upstream 8868ca718c, conflict fingerprint matched (cfc9b604...).

## Files done: all 15 lane files have no conflict markers and compile
agent/: chat_completion_helpers, interrupt_control, status_output, route_binding, stream_delivery, activity_tracking,
chat_completion_stream_monitor, stream_diag, voice_turn_route
tests/agent/: test_tool_activity_heartbeat, test_dropped_tool_call_recovery, test_stream_unmask_5xx, test_deadline,
test_non_stream_stale_timeout, test_voice_turn_route

Two files outside the 15 are also edited (check both against lanes.json before the final commit):
- agent/fallback_notice.py (new from upstream): reason labels added for the fork's FailoverReason members
- agent/fallback_wiring.py: restore_allowed compares _rate_limited_until with hermes_time.deadline_clock(), as its
  writers now do

## Files left to resolve: none. Work left
1. agent/stream_delivery.py defines StreamDeliveryMixin._current_streamed_assistant_text twice: keep one.
2. agent/chat_completion_helpers.py no longer has _fallback_reason_text / _FALLBACK_REASON_LABELS (now
   fallback_reason_text / _FALLBACK_REASON_LABELS in agent/fallback_notice.py). Still imported from the old place by
   agent/turn_recovery.py:1425 and tests/agent/test_error_classifier.py:952-960 (both lane 35): alias or FOLLOWUP.
3. Read this lane's lanes.json entry: extra_edits, broken_test_importers, call_signature_breaks, fork names.
4. Seam-read the functions both sides changed (try_activate_fallback, _StreamingCall retry loop, per-attempt stamps).
5. Unused imports (ruff): Dict in chat_completion_helpers, route_binding (+Tuple), stream_delivery, stream_diag,
   voice_turn_route (+List). Check whether other files import them from here before removing.

## Tests: NOT PROVEN
Only tests/agent/test_stream_unmask_5xx.py was run, in a scaffolded tree: 18 passed, 53 failed. In each run all 53
shared one error, in turn: missing commit_steer_refs_at_injection, missing uid_list, then
_canonicalize_api_tool_calls() arity at agent/turn_request_assembly.py:190. Those names are in other lanes' files,
mixed by the scaffold, so the lane 14 code behind them has not been reached. The other five test files never ran.
