# Lane 39 (t_73425a23) parked 2026-12-23, operator order. WIP: not reviewed, not the final lane commit.

Base 3307790714c3, theirs 8868ca718, prepass 8bab25f607. Files here are copies out of the staged merge (list: changed.txt).
The t73_*.py scripts are a record of how hunks were resolved. Do NOT re-run them on these files. Some paths in the helpers are absolute to the old workspace.
Delete this folder before the final commit.

## Done (resolved)
All 12 lane files. Also edited:
- hermes_cli/goals/{__init__,kanban_loop,progress}.py, session_rules/automation.py (DEFAULT_MAX_TURNS 20, fork value)
- gateway/run_notifications_ledger.py: `_submit` is now `submit`; a refused group goes through `_requeue_refused_async_group` (30 min park)
- persistence state_meta: verbs get_committed, transact, sessions_last_active (interface, sqlite, reference, contract test)
- persistence/sqlite/gateway/_delivery_ledger.py: fork prune (undelivered bound 100, stale failed -> abandoned) and list_undelivered_chats
- NEW persistence/authority/undelivered.py. persistence/authority/coordination.py is lane 44's: my edits there were taken out.
  FOLLOWUP lane 44: CoordinationRepository should inherit UndeliveredChatReads.
- 19 fork-only test files outside the lane list, repointed from hermes_cli.goals to hermes_cli.goals.manager.
  tests/gateway/test_goal_no_self_chain.py is the lane's broken_test_importer; the other 18 need listing as extra_edits.

## Tests run (one file per process)
Before the overlay of other lanes, and BEFORE the move to undelivered.py:
- test_delivery_ledger_contract 22 passed, test_state_meta_contract 30 passed

With the overlay (overlay.py, other lanes' wip branches):
- test_load_progress 12 passed, test_update_command 37 passed, test_update_streaming 6 passed
- test_delivery_ledger: collection error; test_delivery_ledger_contract 12 passed 10 errors; test_state_meta_contract 15 passed 15 errors.
  All three show ImportError register_live_writer from persistence/sqlite/_state/dbfile.py: lane 08's _holder.py imports it, dbfile.py is lane 07's, and lane 07 had no wip branch.
- test_goal_no_self_chain 11 passed 17 errors (goals._DB_CACHE; repointed since, not re-run)
- test_goal_dispatch 41 passed 20 failed (mostly load_goal returned None; cause NOT confirmed, the same store import error is a guess)

gateway.run imported with the full overlay. After persistence/ was put back to upstream's side it did not (RewindWouldOrphanError missing from hermes_state, lane 08).

## Left
1. Re-run the two contract files and test_delivery_ledger after the undelivered.py move. Nothing was run after it.
2. Get a test tree where the store opens (lane 07 pushed, or a test-tree-only stand-in for register_live_writer); then test_goal_dispatch, the 19 repointed files, and the rest of testlist.txt (805 candidates by grep).
3. Function-name comparison against both sides for every lane file. Not done.
4. Answer moved_functions: _prune_unlocked (carried), run_kanban_goal_loop (check the fork delta in kanban_loop.py).
5. Check run_goals.py callers in lanes 04, 34, 41 (stop_epoch, _post_turn_hooks_after_delivery).
6. test_goal_idle_wake_off_loop.py awaits _settle_durable_claim(s): now a sync staticmethod plus _ledger.settle_claims. Adapt it. Check test_completion_delivery.py too.
7. gateway/run.py `_claim_completion_notification` (lane 32) is no longer called by run_notifications.py; run.py still uses it.
8. Default-value test for goals.max_turns unset = 20 (R3-2). Registry rows, ledger lane-39.md, lane-39.json.
9. Final single commit on branch parity/s3/lane-39 with the card id in the subject.
