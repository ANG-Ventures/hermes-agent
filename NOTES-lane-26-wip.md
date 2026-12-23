# Lane 26 WIP (t_f79c617d): remove this file before the final commit

Base 3307790714c3, theirs 8868ca718caa, fingerprint cfc9b604... matched. Final branch: parity/s3/lane-26 (one commit).

## Files done (all 17, plus extra edit kanban_db_respawn_guard.py): no markers, all compile
hermes_cli: kanban_db_dispatch, kanban_db_respawn_guard, kanban_parser, kanban_pr_acceptance, kanban_db_notify,
kanban_db_workspace, kanban_ops. tools: kanban_tools, kanban_tools_schemas.
tests/hermes_cli: test_kanban_{gateway_restart_handoff,goal_mode,review_lifecycle,review_lifecycle_complete,
worker_spawn_toolsets,cli_dispatch_passthrough,per_profile_cap}, test_signal_handler_kanban_worker (kept, fork side).
tests/tools/test_kanban_tools.py (union).

## Files left: none to resolve. Work left: PROOF and LEDGER
NOT PROVEN. Only test_signal_handler_kanban_worker passed (1). The last run of the other 8 files was red, mostly because
the test tree lacked other lanes' names: hermes_state_guard (167 errors), hermes_state._production_state_roots (24).
Not yet classed, could be ours:
- goal_mode: judge-unreachable tests get 'stopped', want 'paused_judge_unreachable' (fork goal loop is in
  hermes_cli/goals/kanban_loop.py now; no lane owns that file: who carries the fork's loop?). Also judge_goal()
  lacks completion_handoff, cli._goal_loop_run_id is missing (cli.py is lane 10), and
  test_goal_handoff_predicate_is_defined_exactly_once.
- test_kanban_tools: reasoning_effort enum mismatch; KANBAN_GUIDANCE lacks scripts/lib/episode_pager.py.
Then: brief's per-file checks 2-6 (names against both sides, moved_functions, importers, registry rows 47, 63, 79),
the ledger, and the test results.

## Decisions to put in the ledger
- check_respawn_guard, its window and PR URL regex live in kanban_db_respawn_guard.py with the fork's guard body plus
  upstream's _blocker_evidence and infrastructure handling; dispatch re-exports them (kanban_db reads kbd._RESPAWN_*).
- _open_worker_log is kanban_worker_log.open_task_worker_log. Default assignee goes through _kbda.fill_default_assignee.
- Claims pass expect_assignee (upstream) through gated_claim; kanban_db.py (lane 21) must keep that argument.
- resolve_dispatch_caps feeds CLI and daemon; the per-profile dict form is kept. configured_max_in_progress was
  replaced: check its remaining callers and tests.
- _worker_profile_scope keeps bind_home=False (model_policy.py uses it). refuse_unresolved_model is skipped for
  delegation units and native lanes.
- CLI schedule --until is an alias of --at; tool `until` uses kb.parse_wake_at (one wake field).
- Goal turn default text says 20 (fork value). Create redacts title and body (upstream).

## Test setup used
Brief's scaffold.sh 26, then fork-side 3-way merges (git merge-file --ours) of the other lanes' kanban files.
In that tree only: kanban_db.py `from toolsets` -> `from tools.toolsets`, fork side of agent/delegation_context.py,
hermes_cli/gateway_service_owner.py, gateway/session_context.py, and fork-only names appended to agent/redact.py,
agent/error_classifier.py, hermes_cli/goals/manager.py. Next stand-ins needed: hermes_state_guard,
hermes_state._production_state_roots and _default_db_path, model_switch.resolve_model_pair_for_storage.
uv: ~/.hermes-worker/tools/uv-*/uv. Gate: test-gate --local, limited to 16 cores with taskset.

## FOLLOWUPS for other lanes
- lane 21 kanban_db.py: `from toolsets` -> tools.toolsets; `tools.environments.local` -> terminal_backends.local.
- lane 06 KANBAN_OWNER_PID_ENV/_PENDING; lane 11 INSTALL_DISABLED_ENV; lane 34 is_cron_session and
  resolve_current_session_id; lane 35 _POOL_EXHAUSTED_PATTERNS; lane 13 redact_sensitive_json;
  lane 39 goal_judge_available and kanban_handoff_rejection. My files or their callers import these.
