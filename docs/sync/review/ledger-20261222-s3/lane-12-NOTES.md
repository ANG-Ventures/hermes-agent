# Lane 12 (t_e4eb0c02) WIP NOTES. Not for assembly.

Parked 2026-12-23 on the operator's order. Base 3307790714c3, theirs 8868ca718caa.

## Files done: all 16 lane files are resolved, no markers, all compile
gateway/: run_shutdown, wake, shutdown_watchdog, kanban_watchers, kanban_watchers_dispatcher,
kanban_watchers_notifier, lifecycle_ledger, run_background, warning_notifications.
tests/gateway/: test_kanban_multiplex_served_profile_parity, test_kanban_notifier, test_loop_liveness_watchdog,
test_restart_resume_pending, test_background_command, test_gateway_shutdown, test_stuck_loop.

## extra_edits (nobody owns them; in this branch, must be listed in lane-12.json)
- gateway/restart_when_idle.py: upstream's module with the fork restart contract put back (admission closes at the
  request, wait capped by restart_after_turn_timeout, busy_policy=interrupt intent, early-death reset t_889c49cd,
  requester logging). `_restart_committed` replaces upstream's reading of `_draining`.
- gateway/run_shutdown_home_notice.py: page-channel mute, per-profile notice text.
- gateway/stuck_loop_counts.py and gateway/fork_ext/restart_codec.py: one file format for upstream strikes and the
  fork replay breaker, both under the runner's lock.

## Files left
None to resolve. Left to do: finish the tests, write lane-12.md and lane-12.json, make the ONE final commit on branch
parity/s3/lane-12 from 3307790714c3 (without this NOTES file and lane-12-wip-tools/).

## Tests run (scaffold tree: other lanes' files are upstream text, fork text or their wip pushes)
Last result in the fork-hybrid scaffold (va/):
- test_kanban_notifier: 23 passed
- test_loop_liveness_watchdog: 28 passed
- test_stuck_loop: 10 passed, 2 failed
- test_restart_resume_pending: 48 passed, 34 failed
- test_background_command: 1 passed, 5 failed
- test_kanban_multiplex_served_profile_parity: 1 passed, 1 failed
- test_gateway_shutdown: 9 passed, 13 failed
Most error lines are names missing in other lanes' files (gateway/session*.py lane 34; run.py, run_startup.py lane 32;
hermes_state_common.py lane 07). NOT classified one by one. Not explained yet, could be lane 12's own, all in
test_gateway_shutdown: "planned service exit must not spawn a restart helper" (systemctl show), "shutdown_event set:
True armed: 0", "stop ended: RuntimeError", "assert False".
A second scaffold (vb/, upstream tree + fork-added files) does not collect yet: agent.auxiliary_error_shapes missing.

## Not run
- The registry tests; the fork restart tests test_restart_interrupt_intent_followups, test_restart_task_dies_before_stop,
  test_restart_cascade, test_stop_phase_raise_sets_shutdown_event, test_restart_interrupt_resume_count_e2e,
  test_c5_session_races; upstream's test_cancel_pending_restart, test_restart_missing_interpreter, telegram
  test_idle_restart, test_kanban_dispatcher_live_caps. Upstream tests of the open-admission wait may need changing.

## Check or put in the ledger
- FOLLOWUP gateway/kanban_boomerang_wake.py: imports tools.delegate_tool_registry, moved to agent.subagents.registry;
  stop() reaches it through interrupt_wake_children. Other gateway files import tools.async_delegation / delegate_*.
- FOLLOWUP gateway/turn_setup_io.py:61 calls GatewayRunner._get_or_create_pool without make_pool (run.py is lane 32).
- Upstream 817088ebc3c marks kanban-wake turns as unattended for approvals (default deny). Check and tell the operator.
- `_running_agents_ts` is gone upstream; run_shutdown reads SessionState.turn.started_ts instead.
- _active_async_delegation_count does not hold a restart for delegations the next boot recovers: my call, review it.

## Tools
lane-12-wip-tools/: paths are hard-coded to the first run's workspace. Order: scaf.py, overlay.py, cft2.py (on a
--merge checkout of tests/conftest.py), static.py, fix.py, then t.sh <files>. Scaffold edits must never be committed.
