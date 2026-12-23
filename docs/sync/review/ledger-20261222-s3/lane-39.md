# Lane 39 (gw-notify-goals), card t_73425a23

12 files / 62 hunks resolved, 32 extra edits. The staged merge's fingerprint matched the brief (cfc9b604...).
The commit is not buildable alone: these files import modules that arrive with the merge.

## Resolved files

| File | Choice and why | Residual risk |
|---|---|---|
| hermes_cli/goals/manager.py | Upstream's goals package. Fork put back: compare-and-set saves, stale-verdict holds, idle check-ins, orphan GC, park announced once, judge chain, kanban handoff rejection. Store access goes through `state_meta` | Highest of the lane: 18 hunks woven by hand. Upstream d9fbbf9fcc6 removed the judge's own process park; taken |
| gateway/run_notifications.py | Upstream's structure and ledger pool. Fork put back: producer profile scope, route-aware commit check, watch folding, kanban drain, 30 minute park, wake kinds. `_settle_durable_claim` is upstream's sync staticmethod, only ever run by `_ledger.settle_claims` | `_preflight_completion_target` and `_producer_completion_scope` are folded into upstream's functions |
| gateway/run_goals.py | Upstream's tick claims, stop epoch and viewer rules. Fork put back: post-turn hooks after the send, deferred --until judge, idle-wake watcher, orphan GC, off-loop claims, goal wake header | Large hand merge |
| gateway/delivery_ledger.py | Upstream's thin caller. Prune and undelivered report moved to persistence/ | none known |
| hermes_cli/loops.py | Upstream's claimed ticks plus the fork's retire_loop and `defer_judge` | none known |
| gateway/run_notifications_ownership.py | Upstream's provenance walk plus the fork's rule that a chat's own live session is a human route (t_b9d81184) | Needs FOLLOWUP 1 to hold for a whole turn |
| gateway/run_notifications_update.py | Fork's bounded retry (24 h configured, 5 min unconfigured). Upstream's 1 h cap applies when no config is known | NO-GUARD, below |
| tests/gateway/test_update_command.py, tests/gateway/test_delivery_ledger.py, tests/hermes_cli/test_goal_dispatch.py | Union, on the new store | none known |
| tests/gateway/test_update_streaming.py, tests/hermes_cli/test_load_progress.py | Upstream's file | none known |

## Extra edits

- hermes_cli/goals/__init__.py: exports the fork's names. goals/kanban_loop.py: a card is blocked after repeated unreachable-judge results (fork). goals/progress.py: an edit's own save moves `revision`.
- session_rules/automation.py: DEFAULT_MAX_TURNS 20 (R3-2; upstream 250).
- gateway/run_notifications_ledger.py: `_submit` is now `submit`; a refused group goes through the 30 minute park.
- persistence/housekeeping/state_meta.py, its sqlite twin, the contract reference and contract test: verbs get_committed, transact, sessions_last_active.
- persistence/sqlite/gateway/_delivery_ledger.py, NEW persistence/authority/undelivered.py, coordination_obligations.py (reference), test_delivery_ledger_contract.py: the fork's bound of 100 undeliverable rows, stale failed rows abandoned, undelivered-chat read.
- NEW tests/gateway/test_completion_current_route_marker.py: guard for t_b9d81184.
- 18 fork-only test files repointed to hermes_cli.goals.manager and the new store (list in lane-39.json). Contract changes that follow upstream:
  - test_loop_until_judge_after_delivery: the turn carries the tick's claim, because upstream lets only that turn complete the tick.
  - test_goal_park_announce_once: parks through wait_on (d9fbbf9fcc6).
  - test_discord_dead_home_wake, test_goal_idle_wake_admission: stub the loop sender check upstream added.
  - test_goal_status_delivery_dedupe: stubs `_voice_realtime_controller_for_event` on a bare mixin.

## Moved functions

- `_prune_unlocked`: persistence/sqlite/gateway/_delivery_ledger.py, fork delta carried.
- `run_kanban_goal_loop`: hermes_cli/goals/kanban_loop.py, fork delta carried.
- `_send_restart_notification`: upstream's gateway/run_notifications_restart.py. The fork had not changed it.
- `_never_resendable`: `is_unresendable` in persistence/authority/undelivered.py.
- `_registry_tore_down`, `_render_background_block`: removed by upstream, unchanged in the fork.

## Checks

- Conflict markers (all four tokens) in the 44 files: 0. Python compiles: yes. No data files in the lane.
- Duplicate function or test names inside a file: none.
- Function names against both sides: every missing fork name is moved, folded or removed as listed here. Seven missing test names (5 in test_delivery_ledger, 1 each in test_update_command and test_update_streaming) are unchanged fork copies that upstream b93663dc507 removed.

## Tests

Run on msa2-4 in the staged merge with every other lane's newest pushed branch (final, else wip) laid over it. One file per process, through the test gate, sandboxed HOME, no stand-ins.

| Test file | Passed | Failed |
|---|---|---|
| tests/gateway/test_update_command.py | 37 | 0 |
| tests/gateway/test_update_streaming.py | 6 | 0 |
| tests/gateway/test_delivery_ledger.py | 55 | 0 |
| tests/hermes_cli/test_goal_dispatch.py | 61 | 0 |
| tests/hermes_cli/test_load_progress.py | 12 | 0 |
| tests/fork_canaries/test_fork_canary_goal_loop_gc.py | 30 | 0 |
| tests/fork_canaries/test_fork_canary_wake_kind_headers.py | 17 | 0 |
| tests/gateway/test_wake_progress_header.py | 26 | 0 |
| tests/gateway/test_post_turn_hooks_after_delivery.py | 29 | 0 |
| tests/gateway/test_loop_until_judge_after_delivery.py | 5 | 0 |
| tests/gateway/test_goal_continuation_turn_effect.py | 39 | 0 |
| tests/gateway/test_goal_status_delivery_dedupe.py | 7 | 0 |
| tests/gateway/test_goal_idle_wake_admission.py | 8 | 0 |
| tests/gateway/test_goal_idle_wake_gateway.py | 46 | 0 |
| tests/gateway/test_goal_idle_wake_off_loop.py | 4 | 0 |
| tests/gateway/test_goal_incomplete_backoff.py | 30 | 0 |
| tests/gateway/test_goal_no_self_chain.py | 28 | 0 |
| tests/gateway/test_goal_retry_identity.py | 2 | 0 |
| tests/gateway/test_claim_cancel_not_orphaned.py | 2 | 0 |
| tests/gateway/test_discord_dead_home_wake.py | 23 | 0 |
| tests/gateway/test_completion_silence_hint.py (lane 27's copy) | 37 | 0 |
| tests/gateway/test_completion_current_route_marker.py | 2 | 0 |
| tests/gateway/test_completion_receipt_profile_scope.py | 1 | 0 |
| tests/gateway/test_completion_owner_retry.py | 8 | 0 |
| tests/gateway/test_completion_session_boundary.py | 9 | 0 |
| tests/gateway/test_unviewed_completion_notes.py | 28 | 0 |
| tests/hermes_cli/test_goal_judge_fallback.py | 47 | 0 |
| tests/hermes_cli/test_goal_idle_wake.py | 12 | 0 |
| tests/hermes_cli/test_goal_park_announce_once.py | 10 | 0 |
| tests/hermes_cli/test_kanban_goal_mode.py | 19 | 0 |
| tests/hermes_cli/test_kanban_goal_judge_affinity.py | 5 | 0 |
| tests/hermes_cli/test_kanban_c4_board_gates.py | 19 | 0 |
| tests/hermes_cli/test_fork_kept_defaults.py | 16 | 0 |
| tests/cli/test_kanban_exit_receipt.py | 31 | 0 |
| tests/contracts/authority/test_delivery_ledger_contract.py | 22 | 0 |
| tests/contracts/housekeeping/test_state_meta_contract.py | 30 | 0 |
| tests/gateway/test_completion_delivery.py (lane 06 wip) | 90 | 14 |
| tests/gateway/test_async_delegation_session_binding.py (lane 27) | 101 | 10 |
| tests/gateway/test_completion_claim_cancellation.py (lane 06 wip) | 18 | 1 |
| tests/gateway/test_async_delegation_restart_recovery.py (lane 27) | 6 | 1 |
| tests/gateway/test_completion_ownership_proof.py (upstream's) | 0 | 1 |
| tests/gateway/test_delegate_route_owner_restore.py (session files, lane 34) | 10 | 2 |
| tests/e2e/core/platforms/test_telegram_thread_never_routes_to_delegate_child.py | 0 | 6 |

Class of each red. None is in a file this lane edits.

- test_async_delegation_session_binding, 10: 8 are a stale fixture. Pinning `runner._session_db` now makes `runner.persistence` None; without that line they pass. The other 2 are a real loss of fork behaviour, FOLLOWUP 1.
- test_completion_delivery, 14: 2 proved stale (they stub `_session_db`; with a `persistence` stub they pass). The other 12 use the same old fixtures (`_session_db`, `_ensure_session_db`, a runner without `_session_db_handle_cache`). I did NOT prove those 12 stale.
- test_completion_claim_cancellation, 1: stale. Upstream defers the group when a sibling claim fails; the test expects the error to be raised.
- test_async_delegation_restart_recovery, 1: stale fixture. Its route entry has no `session_id`, which upstream's gone-pin check reads.
- test_completion_ownership_proof, 1: expects upstream's durable queue. It passes with `runner.chat_queue_in_process = False`.
- test_delegate_route_owner_restore, 2, and the telegram e2e file, 6: not investigated. The 2 are the same with and without this lane's last ownership change.

None of these reds was run at the base 3307790714c3.

## Fork behaviour and its guard

- Durable claims are settled, off the loop: test_goal_idle_wake_off_loop.py, test_completion_claim_cancellation.py.
- A chat's own session with an inherited `_delegate_from` still gets its results: test_completion_current_route_marker.py. Proved: 2 red with the rule off, 2 green with it.
- Reply before post-turn hooks, --until judge after the send: test_post_turn_hooks_after_delivery.py, test_loop_until_judge_after_delivery.py.
- Goal continues only after a turn that changed state: test_goal_continuation_turn_effect.py. No self-chain: test_goal_no_self_chain.py.
- Idle check-ins: test_goal_idle_wake*.py. Park announced once: test_goal_park_announce_once.py.
- Orphan GC of goals and loops: test_fork_canary_goal_loop_gc.py.
- Kanban card blocked when the judge is unreachable: test_kanban_goal_mode.py.
- Undeliverable-row bound and undelivered report: test_delivery_ledger.py, test_delivery_ledger_contract.py.
- goals.max_turns unset is 20: lane 03's test_fork_kept_defaults.py.
- 30 minute park of a refused result: test_completion_delivery.py.

Except where it says proved, I did not switch the behaviour off to see the test fail.

NO-GUARD: the update notice's two time limits (24 h configured, 5 min unconfigured) and its one-line-per-target logging. No test names them.
NO-GUARD: goals/progress.py carrying `revision` over an edit. I found no test for it.

## Registry features

- Row 1 (wake headers), 51 (continuation), 57 (off the loop), 68 (reply before hooks), 73 (orphan GC): carried and run green, tests above.
- Row 2 (completion keeps the human route): carried; needs FOLLOWUP 1.
- Rows 3, 5, 6, 17, 18, 19, 20, 26, 27, 70, 76: listed only because they share these gateway files. Not exercised by a test here.

## OPERATOR-DECISION

1. A chat whose live session carries `_delegate_from` but was not created by a subagent (prod case t_b9d81184, created by gateway recovery) stays a human route, as on the fork. Upstream 417d02ef3a3 treats it as captured by a worker and moves the chat to another or a fresh session on its next message. I kept the fork's rule in the completion walk. The session half is lane 34's, FOLLOWUP 1.

## FOLLOWUP

1. gateway/session_lifecycle.py (lane 34), `is_delegate_child_row`. RUNTIME: without it a wake to such a chat is dropped and the chat loses its session. Replace the return with:

        created = row.get("created_source")
        inherited = created not in (None, "", "subagent") and bool(row.get("session_key"))
        return ((bool(config.get("_delegate_from")) and not inherited) or created == "subagent") and not chat_owned(config)

   Tried in the test tree: with it and the stale fixture line removed, test_async_delegation_session_binding is all green (111 passed). Both test_delegate_child_route_guard files (6 and 14) and test_resume_delegate_child_sticks (6) stay green; test_delegate_route_owner_restore keeps the same 2 reds.
2. tests/gateway/test_async_delegation_session_binding.py (lane 27): delete the 4 lines `runner._session_db = AsyncSessionDB(db)`. The runner already opens the same store.
3. tests/gateway/test_completion_delivery.py (lane 06): stub `GatewayRunner.persistence` (rows with attributes, `aio.sessions.get`) instead of `runner._session_db`; `_ensure_session_db` is now `_ensure_store`.
4. tests/gateway/test_completion_claim_cancellation.py (lane 06), test_batch_claim_exception_releases_prior_siblings: expect no exception (the group is deferred) instead of OSError. Not tried.
5. tests/gateway/test_async_delegation_restart_recovery.py (lane 27), test_async_injection_ack_outcome_distinguishes_delivery_from_ended_session: give the route entry a `session_id`. Not tried.
6. tests/gateway/test_completion_ownership_proof.py (no lane): set `runner.chat_queue_in_process = False` after the runner is made.
7. tests/gateway/test_goal_idle_wake_off_loop.py: lane 06's wip branch edits it too. Take THIS lane's copy; lane 06's still calls the removed async settle functions.
8. persistence/authority/coordination.py (lane 44): `CoordinationRepository` should also inherit `UndeliveredChatReads` from persistence/authority/undelivered.py. Typing only; the sqlite side has the method.
9. tests/gateway/test_completion_silence_hint.py: take lane 27's copy. This lane no longer ships it.

Seen as done in other lanes' branches, keep them: gateway/admitted_completion_sweep.py imports (lane 50), `served_profile_child_env` in hermes_cli/goal_judge_chain.py (lane 18), `is_interrupt_placeholder` in agent/conversation_loop.py (lane 38 wip), `_seed_chat_model_pins` in gateway/session.py (lane 34 wip).
