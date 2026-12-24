# Lane 18 ledger (ci-gates), parity slice 2, 2026-12-22

Card t_240ca1d1. Ours `387f58d33da3`, theirs `2bd378ed1b8d`, base `818c13be1dc4`. Conflict fingerprint matched
(`24cfa78d683c...`, git 2.53.0). 20 files, all resolved (19 content, 1 delete). No registry features, moved functions or
`extra_edits` in this lane. The branch commit is not buildable alone. `CODEOWNERS` and `label-rerun.yml` equal the
fork copies, so they show no diff; they are still listed in `resolved`.

Method: R4 lint normalising was not used. For the workflow files I first put upstream's Blacksmith tokens back to the
base text in the upstream copy (`useblacksmith/checkout` to the base `actions/checkout` pin, `blacksmith-*` labels to the
base labels), then ran a normal three-way merge. Upstream's Blacksmith move is the only thing this hides.

## Main decisions

1. **New upstream workflows are out of the CI graph (R5).** `ci.yaml` no longer calls `catalog-tests`,
   `remote-backends`, `blob-size-check` and `prompt-surface-diff`, and `all-checks-pass` does not need them.
2. **A catalog-only pull request keeps the Python suite.** Upstream drops the suite for such a diff because
   `catalog-tests` then gates the merge. Here nothing would have gated it. The classifier still reports the `catalog` lane.
3. **E2E lanes still run on pull requests (by path) and on main.** Upstream now forces them off outside a release or a
   dispatch. Ruling 13 and R6 keep the fork's behaviour, including `CI_PR_E2E_UPGRADE`.
4. **The upgrade shards keep the fork's narrow path list.** Upstream's additions `hermes_state_holders.py` and
   `hermes_state_fts.py` had merged into that list with no conflict; I removed them. The two new runner modules
   (`run_tests_launch.py`, `run_tests_fork_child.py`) were added, because the shards execute them.
5. **`commit` input taken everywhere.** Upstream's stable release tells each lane which commit to test. Empty means the
   triggering commit, so pull requests, the queue and main are unchanged. The two trusted-ref checkouts in `ci.yaml` keep
   the base ref first, then `inputs.commit`.
6. **Two new upstream lints report only** (`continue-on-error`): see OPERATOR-DECISION 2.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `.github/workflows/ci-review-comment.yml` | stays deleted | the fork retired it (aff7aea248) | none |
| `.github/CODEOWNERS` | keep fork | a record that is not enforced; no NousResearch team here | none |
| `.github/actions/detect-changes/action.yml` | both output sets | the classifier writes all of them | none |
| `.github/actions/setup-pm/action.yml` | upstream's "pull requests never save" defaults and shared cache keys, inside the fork's self-hosted rules | on a self-hosted runner the default stays `true`: no save runs there anyway, and `false` would switch those jobs to the GitHub uv restore that t_85cd80ac measured slower than a miss. The explicit-save outputs went with the deleted `save-pm-cache` action; no caller is left. The tools key keeps the fork's `__pycache__` pattern, which a fork test pins; it excludes the same files as upstream's | hosted pull requests now restore only. `runner` is allowed in an input default (checked in actions/runner `action_yaml.json`), but no live run was made |
| `.github/workflows/ci.yaml` | fork layout, upstream `commit` input and timing-report changes | decisions 1, 3, 5. Report retention stays 2 days | the callees must keep the `commit` input, FOLLOWUP 1 |
| `.github/workflows/tests.yml` | fork sliced matrix; upstream's messaging cases, tmux step, `keychain` extra, clean-checkout step | the artifact for the Placement job now also carries the two new runner modules, which `run_tests_parallel.py` imports. Without them the placement read breaks with no conflict shown. The `test` job keeps the fork's own `useblacksmith/checkout` pin (v1.8.3) | a self-hosted e2e image without tmux fails: that container has no sudo. `HERMES_TEST_FORKSERVER` was not taken, OPERATOR-DECISION 3 |
| `.github/workflows/tests-os.yml` | fork runners and single x64 Windows lane; upstream PowerShell warm-up, `keychain`, clean-checkout step | the arm64 Windows lanes need a larger runner the fork does not have. Three `blacksmith-12vcpu-macos-latest` values that had merged with no conflict are back to `macos-latest` | none |
| `.github/workflows/lint.yml` | fork runners, budgets and lints; upstream report directory and lints | decision 6. `lint_diff.py` still runs under `uv run --python 3.11` | FOLLOWUP 6 |
| `.github/workflows/js-tests.yml` | fork split and runner; upstream WhatsApp bridge tests, vitest history drop, Electron preparation | Electron is prepared in `check` only when `desktop` is on. `ui-tests`, a fork job, gets the history drop and the preparation too, because Electron no longer unpacks at install | the desktop jobs are off by default, so `ui-tests` was not exercised |
| `.github/workflows/supply-chain-audit.yml`, `contributor-check.yml` | fork runners, upstream `commit` | label conflicts only | none |
| `.github/workflows/label-rerun.yml` | fork | the merged header said E2E stays off on pull requests; that is false here, so the fork sentence is back | none |
| `scripts/ci/classify_changes.py` | both | decisions 2 and 4 | none |
| `scripts/ci/required_results.py`, `tests/ci/test_required_results.py` | union: `review-labels` and `prompt-surface-diff` | the mapping for `remote-backends` and `catalog-tests` stays; it is inert while `ci.yaml` does not publish those lanes | none |
| `tests/ci/test_classify_changes.py` | union | rows adapted to decisions 2 and 4. The two rows that required `remote-backends` and `catalog-tests` to gate `ci.yaml` are replaced by `test_workflows_new_to_the_fork_gate_nothing` | none |
| `tests/ci/test_update_ci_routing.py` | union | upstream's `test_pull_requests_and_main_pushes_never_run_e2e` pins the opposite of decision 3. Replaced by `test_pull_requests_and_main_pushes_run_the_e2e_lanes_the_classifier_sets`; the fork's `test_pull_requests_never_run_strict` stays | none |
| `tests/ci/test_stable_release_graph.py`, `test_termux_input_archive.py` | both imports | both are used | none |
| `tests-js/setup-pm-cache.test.mjs` | upstream `value` helper with the fork's default runner context | both sets of tests need it | none |

## New workflows on the fork (R5, for the operator)

`blob-size-check`, `catalog-tests`, `prompt-surface-diff`, `remote-backends`: no longer called. They have only
`workflow_call`, so nothing starts them until FOLLOWUP 2 adds the manual trigger. `docs-search-monitor` and
`windows-desktop-attach-e2e` still start themselves (schedule, `workflow_run`, push) until FOLLOWUP 2.

## FOLLOWUP lines

1. FOLLOWUP: every workflow `ci.yaml` calls must keep upstream's `commit` input when lane 14 resolves it: rust-tests, bootstrap-installer, e2e-desktop, e2e-desktop-core, e2e-desktop-update, docs-site-checks, history-check, uv-lockfile-check, infographic-check, profile-artifact-check, icons-freshness-check, case-collision-check, lazy-deps-guard, lockfile-diff, docker-lint; also windows-install-update-e2e, called by tests-os.yml. A missing one stops the whole CI run at startup. `tests/ci/test_update_ci_routing.py` catches it.
2. FOLLOWUP: .github/workflows/{blob-size-check,catalog-tests,prompt-surface-diff,remote-backends}.yml need `workflow_dispatch` added and the fork runner variable. docs-search-monitor.yml and windows-desktop-attach-e2e.yml need `workflow_dispatch` as their only trigger. Until then test_public_workflow_allowlist_lint, test_workflow_trigger_storm_lint and test_ci_overflow_workflow_contract are red.
3. FOLLOWUP: Blacksmith labels and `useblacksmith/checkout` arrived with no conflict in skills-index-freshness, install-e2e-red, install-e2e-macos-run, windows-bundle-sdk, stable-release, archive-inputs, bootstrap-installer-build, canary-release, the workflows in line 2, evals/desktop_gateway_ticket_native/workflow.yml and the setup-pm README example. test_runner_label_lint is red until they go.
4. FOLLOWUP: .github/workflows/warm-selfhosted-cache.yml needs `"keychain"` added to its `extras`. It must equal the `test` job's list (test_warm_job_writes_the_keys_the_slices_restore).
5. FOLLOWUP: tests/ci/test_stable_release_commit_threading.py needs a fork adaptation. The fork-only callees vault-page-target.yml, router-core-lints.yml and review-labels.yml take no `commit`: add the input, the checkout ref and the pass-through in ci.yaml, or exempt them. `CONTROLLER_REFERENCES` needs rows for the fork lines in tests.yml (ci-executed-sha, GH_REF, CI_HEAD_SHA, BASE_SHA, the save-durations `if`) and for `cancel-in-progress` lines that test main. I left BASE_SHA and ci-executed-sha as they were because test_flake_quarantine_workflow.py pins them.
6. FOLLOWUP: 14 detached spawns and 15 direct config reads in fork code break upstream's two new lints, and tests/scripts/test_check_detached_spawns.py fails on the first group. Counted with stand-ins for files other lanes hold, so count again at assembly. Files, spawns: agent/shell_hook_dispatcher.py, agent/shell_hooks_batch.py, cron/script_runner.py, cron/script_runner_rearm.py, hermes_cli/{goal_judge_chain,kanban_overlap,kanban_pr_freshness,kanban_resources,kanban_survivor,kanban_work_obligations,kanban_worktree_add}.py, plugins/context_engine/lcm/escalation.py, tools/delegate_detached.py, tools/spawn_nofork.py. Files, config reads: cron/lanes.py, cron/scheduler_preflight.py, hermes_cli/{kanban_board_select,kanban_native_worker,kanban_skill_resolve,kanban_worker_pool,kanban_worker_route,process_bootstrap}.py, plugins/context_engine/lcm/config.py, plugins/memory/mem0/live_e2e_capture.py.
7. FOLLOWUP: .gitignore needs `/ci-junit/`, `/ci-overflow/` and `/test_durations.base.json`. The new clean-checkout step warns about them on every slice. It only warns; it cannot fail a job in its current mode.
8. FOLLOWUP: .github/workflows/README.md is new from upstream and describes upstream's CI: E2E off on pull requests, the four extra jobs, Blacksmith. It needs a fork note at the top.
9. FOLLOWUP: tests/ci/test_prompt_surface.py compares a committed snapshot of the system prompt and tools with the code. The snapshot in tests/fixtures/prompt_surface/ is upstream's, so regenerate it at assembly. Not run here.

## OPERATOR-DECISION lines

1. OPERATOR-DECISION: whether to adopt `catalog-tests`, `remote-backends`, `blob-size-check` and `prompt-surface-diff` later. Adopting `catalog-tests` is what would let a catalog-only pull request skip the Python suite.
2. OPERATOR-DECISION: "Forbid detached spawns" and "Forbid config.yaml readers" are blocking upstream and report-only here until the fork lines in FOLLOWUP 6 are fixed or marked. Blocking now would turn `lint` red on the parity pull request.
3. OPERATOR-DECISION: `HERMES_TEST_FORKSERVER`: unset on the fork, `1` upstream. It starts each Linux test file from a preloaded process, which is faster but changes how every slice runs. Kept unset.

## Checks

- Conflict markers, all four tokens: 0 in all 19 files. Python compiles, YAML parses.
- actionlint 1.7.12 on the eight workflow files, shellcheck off: one finding, `if: false` on e2e-desktop, which is deliberate and old.
- Name comparison against both sides (functions, classes, constants, inputs, outputs, jobs, steps): no fork-only name is missing and no name is duplicated. Upstream-only names missing: the four jobs and two `detect` outputs of decision 1, the renamed gate step in `detect`, checkout steps that differ only by action, one CODEOWNERS line, and the test named above.
- Kept-name counts in classify_changes.py: each new constant and `_is_catalog_data` is defined once.

Tests were run one file at a time with `--noconftest`, HERMES_HOME unset, Python 3.14. The staged tree still holds markers
in modules these tests import, so most ran in a **probe copy** where other lanes' files were replaced by stand-ins (one
side's text, with a `commit` input added where it was missing). Rerun them after assembly.

| File | Where | Result |
|---|---|---|
| tests/ci/test_required_results.py | staged tree and probe | 93 passed |
| tests/ci/test_classify_changes.py | probe | 416 passed |
| tests/ci/test_update_ci_routing.py | probe | 113 passed |
| tests/ci/test_termux_input_archive.py | probe | 4 passed |
| tests/ci/test_stable_release_graph.py | probe | 52 passed, 2 failed, on the stand-ins for desktop-bundled-release.yml and nix.yml |
| tests-js/setup-pm-cache.test.mjs | probe, vitest 5.1.2 | 14 passed |

Tests that read my files, in the probe: clean_worktree 9, detect_changes_event_scoping 186, trusted_gate_ref 10,
flake_quarantine_workflow 7, evaluate_needs 40, e2e_vm_lane_routing 55, e2e_tmux_required 6, js_tests_vitest_history 1,
messaging_gated_selection 1, workflow_job_graph 2: all passed. Red: main_push_concurrency 1 (FOLLOWUP 4),
stable_release_commit_threading 4 (FOLLOWUP 5 and lane 14's files), overflow_workflow_contract 1, trigger_storm 1 and
public_workflow_allowlist 5 (FOLLOWUP 2), runner_label_lint 1 (FOLLOWUP 3), and ci_priv_routing 12 and
plumbing_runner_routing 1 on the docker-lint.yml stand-in.
