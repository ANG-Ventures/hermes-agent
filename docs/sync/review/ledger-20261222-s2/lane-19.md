# Lane 19 (kanban) ledger, parity slice 2

Card t_d20019d9. Conflict set reproduced with git 2.53.0; fingerprint 24cfa78d683cc7b68d1a6d226f70483e1bbf2d01c84508fd6da7bd2b96dceb53 matched. 21 files resolved, 2 extra edits, 0 deletions. The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| hermes_cli/gitlock.py | combined | Upstream's scan of pack and commit-graph dirs; the fork's skip of `.tmp-*` packs a midx has adopted (t_81c1f1b8). Smoke: adopted pack kept, the other temp files removed. | none found |
| hermes_cli/kanban.py | lint-normalised, no hunk left | Import wording only. | none found |
| hermes_cli/kanban_db_notify.py | lint-normalised, no hunk left | Typing only. | none found |
| hermes_cli/kanban_pr_acceptance.py | combined | Fork query without `branchProtectionRule` (the App token cannot read it, t_b5b407c8), in upstream's f-string style. The query text was compared equal to the fork's. | not run against GitHub |
| hermes_cli/loops.py | lint-normalised, no hunk left | Typing only. | none found |
| hermes_cli/worktree_gc.py | combined | Fork `--no-optional-locks` (t_fbeea95b) plus upstream `--untracked-files=normal`. | none found |
| tests/e2e/core/kanban/_helpers.py | combined | Fork pins plus upstream's `dispatch_in_gateway: false`. | not run |
| tests/hermes_cli/test_kanban_cli.py | both kept | Two tests added at one spot. | not run |
| tests/hermes_cli/test_kanban_per_profile_cap.py | fork | Both sides added the same memory-sample seam; the fork's also restores `sys.modules`. | not run |
| tests/hermes_cli/test_kanban_worker_spawn_toolsets.py | fork, plus upstream tests that still apply | The fork's argv tests stay. Upstream's run-id and claim-lock assertions and its owner-policy test are added. Dropped: upstream `test_default_spawn_does_not_pass_mutable_launch_overrides`, which asserts the opposite of the fork's launch; `test_default_spawn_model_override_survives_real_cli_parse` covers the fork's contract. | not run |
| tests/tools/test_kanban_descendant_scope.py | both kept | The `kanban_pins` fixture mark (t_65791cd2) was put on upstream's added test. | not run |
| hermes_cli/kanban_db_connect.py | combined | Upstream `poll_until`; the fork's holder read, warning and stamp. Smoke: a second opener warned with the holder and went on after the timeout. | none found |
| tools/kanban_tools_schemas.py | combined | Upstream's shorter text; the fork's `SCHEDULED_UNTIL` contract stays. | none found |
| hermes_cli/goals.py | lint-normalised, no hunk left | Typing only. | none found |
| hermes_cli/worktree_ops.py | combined | Fork: no repack when the store pins `maintenance.auto=false`, no optional locks, skip a dir with no `.git`. Upstream: commit-graph upkeep, hidden index edits count as dirty, the sweep call. | archive default, see OPERATOR-DECISION |
| tests/agent/test_kanban_turn_recovery.py | both kept | Upstream's owner-route tests, then the fork's CLI-route tests with colliding names prefixed `test_cli_` / `cli_`. | not run; the CLI-route half needs the lane 12 follow-up |
| tests/hermes_cli/test_kanban_db.py | combined | The fork's import-root test stays (its launch); upstream's proxy isolation taken. | not run |
| tests/hermes_cli/test_kanban_gateway_restart_handoff.py | combined | The fork's launcher prefix and argv; upstream's env assertions and scope cleanup. The board assertion is `None`: the fork's worker derives its board from the database pin. | not run |
| agent/kanban_turn_recovery.py | combined | Upstream's explicit `task_id` threaded through the fork's `persist_pending` and second claim check. | none found |
| hermes_cli/kanban_db.py | combined | `_ctx_*` moved to kanban_db_context.py and re-exported. `gc_worker_logs` keeps the fork loop, because upstream's `unlink_files_older_than` would delete the deletion audit (t_63fb42f9). Upstream's `_to_epoch` coercion taken. The dependency-block hook now fires after the commit (d4283a9c9c). A worker's quoted words no longer count as a protocol violation (0431192d69). | largest file; see the smoke list |
| hermes_cli/kanban_db_dispatch.py | combined | Worker launch stays the fork's CLI (R6, see Worker launch). Upstream's owner checks added to the four reclaim paths and to the fork's live crash sweep `detect_crashed_workers`. `_set_worker_pid` takes `claim_lock`. The respawn guard uses `_rows_since` (a text timestamp no longer breaks it) and fails closed on an unreadable PR comment. Log rotation comes from kanban_worker_log.py. | `_reclaim_dead_workers` and `_worker_argv` have no production caller on the fork, before or after this merge; kept because tests use them |
| hermes_cli/kanban_db_context.py | extra edit: upstream file, fork bodies | All fork changes to the six `_ctx_*` functions carried, plus `_ctx_cap_lines`. The late `_kb` import moved to the end of the file, so either module can be imported first (both orders run). | none found |
| hermes_cli/kanban_worker_log.py | extra edit | Upstream plus the fork's refusal to rotate the deletion audit. Smoke: audit kept with `backup_count=0`, a plain log rotated. | none found |

## Worker launch

Upstream v0.23.0 no longer runs a kanban worker in the process the dispatcher spawns. It spawns `hermes_cli.kanban_worker_client`, which hands the claim to the profile's gateway, and the gateway runs the agent. The spawn environment does not travel with it. On the fork that environment carries pool placement (`TERMINAL_SSH_*`), the browser lease and the capability modes, so a worker placed on a pool host would run its tools on the gateway's host. The fork's own launch stays (R6). The client module and the gateway side come in unused by the dispatcher; upstream's owner checks find no owner events for a fork worker and do nothing.

This holds only with the lane 12 follow-up below.

## Worktree defaults (R6)

The fork has no `worktrees` config section today: a dirty or unpushed tree is never removed.

- `archive_dirty` (upstream True): the startup and cron sweep snapshots an idle dirty or unpushed tree under `<repo>/.worktrees` to `refs/hermes/archive/<tree>` and removes it. Trees named `t_<hex>` are skipped, so a kanban worker's own workspace is not touched, and kanban workspace reclaim does not call the sweep. Two things do change for workers: a delegated child's worktree is archived and removed when the child finishes (tools/subagent_worktree.py; the branch is kept), and a hand-made tree with another name, such as `kb-t_...`, becomes eligible once idle.
- `archive_retention_days` (upstream 30): archive refs older than this are deleted, and with them the only copy of uncommitted edits from a removed tree. It has no effect on trees that were never archived.
- One change applies with any setting: kanban worktree cleanup uses `_worktree_is_dirty`, which now also counts untracked files hidden by git config and skip-worktree edits. It keeps more, never less.

OPERATOR-DECISION: `worktrees.archive_dirty`. Fork's effective value: off (no such feature). Upstream: True. Proposed: False, through the two follow-ups below. Until they are applied the assembled tree archives and removes.
OPERATOR-DECISION: `worktrees.archive_retention_days`. Fork: none. Upstream: 30. Proposed: leave 30; it matters only once archiving is on, or for archives a person makes on session exit.

## Registry features

- Row 47, human review lane reads with the ambient login: survived, hermes_cli/kanban_pr_acceptance.py lines 110-144.
- Row 51, /goal continuation only after a state-changing turn: survived, hermes_cli/goals.py lines 86 and 2382-2387.
- Row 63, dispatcher tick hot path: survived. Board-home config cache hermes_cli/kanban_db.py lines 15204-15237; fork-free macOS process read line 20339; orphan sweep window hermes_cli/kanban_db_dispatch.py lines 767-849. The git toplevel/remotes cache is in hermes_cli/kanban_pr_gate.py, which is not a lane 19 file.
- Row 68, no stale continuation: the goals.py half survived, `pause_if_unchanged` line 1819 and the baseline check line 2182.
- Row 73, goal/loop orphan GC: survived, hermes_cli/goals.py lines 870-1063 and hermes_cli/loops.py lines 362-384.

## Follow-ups

FOLLOWUP: hermes_cli/cli_agent_setup_mixin.py needs `_init_agent` to keep building the in-process `run_agent.AIAgent` when `HERMES_KANBAN_TASK` is set (lane 12). Upstream always builds `GatewayAgent`, which drops the spawn environment that carries pool placement, browser lease and capability modes. Without this the fork's worker launch kept here does not protect the workers.
FOLLOWUP: hermes_cli/config_defaults.py needs `worktrees.archive_dirty: False` (lane 12, R6; see the operator decision).
FOLLOWUP: hermes_cli/worktree_sweep.py needs `_DEFAULTS["archive_dirty"] = False` (merged clean, no lane): it is the value used when the config cannot be read.
FOLLOWUP: tests/hermes_cli/test_kanban_core_functionality.py needs the fork's argv assertions back (line 719 expects upstream's `kanban_worker_client`; the fork asserts `--accept-hooks` before `chat`). Merged clean, no lane.
FOLLOWUP: tests/gateway/test_kanban_multiplex_served_profile_parity.py line 77 expects `kanban_worker_client`; the fork spawns the CLI. Merged clean, no lane.
FOLLOWUP: tests/plugins/test_kanban_model_override.py line 159 (`test_spawn_resolves_claimed_task_policy`) expects `kanban_worker_client`; the fork passes the override in argv. Merged clean, no lane.
FOLLOWUP: tests/cron/test_cron_kanban_env_isolation.py line 395 patches `_worker_argv`, which the fork's `_default_spawn` does not call; patch `_resolve_hermes_argv` instead. Merged clean, no lane.

## Checks

- Conflict markers (all four tokens, line start): 0 in 23 files. `py_compile`: 23 of 23.
- Lint normalising (R4): used on all 21 files with upstream's ruff.toml and safe fixes. The table below is the name comparison R4 asks for (functions, classes, methods, imports and module-level names).
- Definitions counted once each: `_set_worker_pid`, `_rows_since`, `_worker_argv`, `_propagate_module_import_root` in the dispatcher; the eight `_ctx_*` functions in kanban_db_context.py, 0 left in kanban_db.py.
- Extra edits read whole: every `_kb.<name>` used by kanban_db_context.py exists in kanban_db.py, and both call sites pass the fork's extra arguments.

| File | Fork-only names missing | Upstream-only names missing | Duplicates |
|---|---|---|---|
| hermes_cli/gitlock.py | none | none | none |
| hermes_cli/kanban.py | none | none | none |
| hermes_cli/kanban_db_notify.py | none | none | none |
| hermes_cli/kanban_pr_acceptance.py | none | none | none |
| hermes_cli/loops.py | none | none | none |
| hermes_cli/worktree_gc.py | none | none | none |
| tests/e2e/core/kanban/_helpers.py | none | none | none |
| tests/hermes_cli/test_kanban_cli.py | none | none | none |
| tests/hermes_cli/test_kanban_per_profile_cap.py | none | none | none |
| tests/hermes_cli/test_kanban_worker_spawn_toolsets.py | none | `test_default_spawn_does_not_pass_mutable_launch_overrides` (dropped, see above) | none |
| tests/tools/test_kanban_descendant_scope.py | none | none | none |
| hermes_cli/kanban_db_connect.py | none | none | none |
| tools/kanban_tools_schemas.py | none | none | none |
| hermes_cli/goals.py | none | none | none |
| hermes_cli/worktree_ops.py | none | none | none |
| tests/agent/test_kanban_turn_recovery.py | none | none | none |
| tests/hermes_cli/test_kanban_db.py | none | none | none |
| tests/hermes_cli/test_kanban_gateway_restart_handoff.py | none | none | none |
| agent/kanban_turn_recovery.py | none | none | none |
| hermes_cli/kanban_db.py | `_ctx_cap_lines` (moved to kanban_db_context.py, re-exported) | `import:unlink_files_older_than` (fork loop kept, see above) | none |
| hermes_cli/kanban_db_dispatch.py | none | none | none |

## Tests

No test file was run. tests/conftest.py still holds conflict markers in the staged tree, so no file here qualifies.

Instead, throwaway scripts ran the merged modules against a temporary home on the slice 1 tip plus this lane's files and the few upstream modules they import. That is not the assembled tree. Seen to work:
- spawn argv is the fork's CLI with model and toolsets, and the import root is first on PYTHONPATH; the pid write refuses a foreign claim lock
- stale-claim release, runtime limit, stale heartbeat and orphan reconcile each release the card
- crash sweep: plain crash, quoted "protocol violation" (streak 0), lost managed worker with exit 0 (crash, not a violation), managed exit 75 (rate limited), clean exit without a board call (streak 1)
- respawn guard: recent success, the same with a text timestamp, active PR, rate-limit cooldown
- both block kinds fire their hook outside the transaction
- turn recovery names the bound task and does not re-enter when the transcript save fails
- no repack on an owner-pinned store; hidden untracked files count as dirty
