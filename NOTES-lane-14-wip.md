# Lane 14 WIP (t_221d1e13). Delete this file before the final commit on parity/s3/lane-14.

Base 3307790714, upstream 8868ca718c, conflict fingerprint matched twice (cfc9b604...; gpu-box, msa2-2).
Run 2 (msa2-2) changed NO code: it reviewed run 1's files, then was parked by the operator.

## Files done: all 15 lane files (no conflict markers, compile). Files left to resolve: none
agent/: chat_completion_helpers, interrupt_control, status_output, route_binding, stream_delivery, activity_tracking,
chat_completion_stream_monitor, stream_diag, voice_turn_route
tests/agent/: test_tool_activity_heartbeat, test_dropped_tool_call_recovery, test_stream_unmask_5xx, test_deadline,
test_non_stream_stale_timeout, test_voice_turn_route

Extra edits (go in lane-14.json extra_edits):
- agent/fallback_notice.py: in this lane's lanes.json entry. Fork FailoverReason labels added.
- agent/fallback_wiring.py: no lane lists it, so this lane takes it. restore_allowed uses hermes_time.deadline_clock().

## Settled in run 2 (do not redo)
- The two `_current_streamed_assistant_text` defs in stream_delivery.py are a property and its setter. Not a duplicate.
- Unused typing imports in route_binding, stream_delivery, stream_diag, voice_turn_route: their import lines equal
  upstream's. Leave them. Only `Dict` in chat_completion_helpers was not checked.
- Function-name comparison against both sides: no upstream name lost, no new duplicate. Fork-side names gone from
  chat_completion_helpers are moves: _cut_for_wall_budget and the stale/abort methods -> StreamingWaitMonitor;
  _fallback_chain_exhausted -> agent/fallback_cooldown.py; _FALLBACK_REASON_LABELS and _fallback_reason_text ->
  agent/fallback_notice.py; _anthropic/_chat_summary_attempt -> _planned_summary_attempt.
- The two-character warning sign (with VS16) is a deliberate fork change; the fork's form is kept.
- Read against upstream or the fork, no lost behaviour found: try_activate_fallback, route_binding, the anthropic and
  retry paths of _StreamingCall, the wall-budget cut, the summary path, interrupt_control, status_output,
  activity_tracking, stream_diag. Not read line by line: the rest of chat_completion_helpers, the six test files.

## Work left
1. FOLLOWUP lines (lane 35 files): agent/turn_recovery.py:1425 and tests/agent/test_error_classifier.py:952-960 import
   _fallback_reason_text / _FALLBACK_REASON_LABELS from chat_completion_helpers; they moved to agent/fallback_notice.py
   (fallback_reason_text, _FALLBACK_REASON_LABELS). Recheck line numbers on lane 35's result.
2. Tests that compare _rate_limited_until with time.monotonic(): the field now uses hermes_time.deadline_clock(). The two
   clocks can differ on a host that has suspended. Files: tests/agent/test_fallback_announce.py, test_fallback_policy.py,
   test_relay_error_class.py, test_fallback_restore_codex_early_reopen.py; tests/gateway/
   test_fallback_tier_bounded_overlay.py, test_fallback_tier_cached_reuse.py, test_route_change_turn_contract.py,
   test_fast_off_command_during_fallback.py; tests/run_agent/test_rate_limit_long_reset_failover.py. Find owners.
3. Run the tests (below), fix what this merge broke.
4. Write lane-14.md and lane-14.json (registry rows 3 26 27 28 32 34 40 49 75, NO-GUARD, test table), then ONE commit
   from 3307790714 on parity/s3/lane-14, without this file.

## Tests: NOT PROVEN
Run 2 ran no test. Run 1 ran only tests/agent/test_stream_unmask_5xx.py: 18 passed, 53 failed, all stopped in other lanes'
files mixed by the scaffold (turn_request_assembly.py:190, lane 28).
Run 2's scaffold used the brief's script, then laid the other lanes' pushed branches over it (29 lanes, 694 files).
`uv sync --locked` REFUSED there: the lockfile no longer matches (it asks for `uv lock`). Cause not looked at; an overlaid
pyproject.toml or uv.lock is the first thing to check. Try syncing before the overlay.
Scripts: card attachment t221-run2-tools.tgz (names.py, overlay.py, scaffold.sh). Never commit them.
