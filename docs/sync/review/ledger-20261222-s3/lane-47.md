# Lane 47 (ci-checks), card t_33bd578b

30 files resolved (15 kept, 15 deleted). Merge of 3307790714c3 and 8868ca718caa, fingerprint cfc9b604f4d8 matched.
This commit is not buildable alone: it needs lanes 24 and 46.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| .github/workflows/ci.yaml | both | Upstream's folded graph (repo-guards, timing report inside all-checks-pass) with the fork's trusted-ref detect and gate, draft skip, plumbing runner, merge_group, desktop switch, OS and e2e gates. Upstream's catalog-tests, remote-backends and desktop-perf calls are left out (R5). | The gate needs the lane 24 outputs below. |
| .github/workflows/tests.yml | both | Fork's slicing, placement, overflow and PTB jobs; upstream's `packages: pnpm`, `vercel` extra and one retry of a failed e2e file. `e2e` stays one job, as the overflow ledger budgets one. | Needs the lane 24 runner flags. |
| .github/workflows/lint.yml | both | Upstream's one-job layout and `just check` guard run, with every fork-only guard kept as a step. ruff reads the fork's pyproject rules. Code health and the ty diff report only, as before. See the OPERATOR-DECISION on guards. | A pull request now runs the guards on changed files (`--changed`); a push runs the whole tree. |
| .github/workflows/tests-os.yml | both | Upstream's steps, with two macOS slices on the standard runner. The Windows arm64 lane is left out: the org has no such runner. The arm64 build-dependency step went with it. | None known. |
| .github/workflows/js-tests.yml | both | Upstream's `--shard` matrix replaces the fork's separate ui-tests job. Three shards with desktop on, one with it off; the desktop units are skipped by name when off. | Red until lane 24 accepts `--skip` with `--shard`. |
| .github/workflows/js-autofix.yml | both | Upstream's pnpm and `just` steps with the fork's hand-start trigger, labels and ang-fleet-workers App token. | None known. |
| .github/CODEOWNERS | fork | Ruling of 2026-10-10: a record only, not enforced. | None. |
| .github/workflows/README.md | both | Upstream's text with the fork's venues and folded jobs. | Prose only. |
| .github/workflows/catalog-tests.yml | fork | Same file as upstream, plus the fork's hand-start trigger (R5) and runner label. | None. |
| .github/workflows/docs-search-monitor.yml | both | Upstream's apps/docs paths and probe; hand-start only (R5). | None. |
| .github/workflows/docs-site-checks.yml | both | Upstream's Fumadocs build in apps/docs with the fork's runner label. | Not run. |
| .github/workflows/e2e-desktop-core.yml | both | Upstream's shards and deflake lane, fork's labels and desktop switch. | Off by default (CI_DESKTOP_JOBS). |
| .github/workflows/e2e-desktop-update.yml | both | Upstream's change, fork's label. | Off by default. |
| .github/workflows/remote-backends.yml | both | Upstream's moved test path, fork's trigger and label. | Hand-start only. |
| .github/workflows/rust-tests.yml | fork | Fork's main concurrency key, hosted/ci-priv runner and empty apt source repair; upstream only changed the runner label here. | None. |
| .github/workflows/blob-size-check.yml | deleted | Step of repo-guards, on a manual run only (R5). | None known. |
| .github/workflows/case-collision-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/ci-review-comment.yml | deleted | The fork deleted it on purpose (aff7aea2487). Already absent at the base. | None known. |
| .github/workflows/contributor-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/docker-lint.yml | deleted | Shellcheck is a step of repo-guards; hadolint is its own job there because it needs Docker. | None known. |
| .github/workflows/e2e-desktop.yml | deleted | Upstream removed the visual workflow (3fb4f802bdb); it was `if: false` here. | None known. |
| .github/workflows/history-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/icons-freshness-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/infographic-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/lazy-deps-guard.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/lockfile-diff.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/profile-artifact-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |
| .github/workflows/prompt-surface-diff.yml | deleted | Step of repo-guards, on a manual run only (R5). | None known. |
| .github/workflows/supply-chain-audit.yml | deleted | Steps of repo-guards. The fork's .pth and install-hook check is `scan_supply_chain.py --startup-files`. A critical finding is an output that the review-label gate blocks on, as before. | None known. |
| .github/workflows/uv-lockfile-check.yml | deleted | Upstream folded it into repo-guards.yml (d7244125e9b). | None known. |

## Extra edits

Not in the lane entry, and owned by no lane: warm-selfhosted-cache.yml and everything under scripts/, docs/ and tests/.

- .github/actionlint.yaml: Merged file taken as staged (new upstream labels).
- .github/ci/public-workflow-allowlist.txt: The three deleted workflows removed.
- .github/workflows/catalog-core-imports.yml: Fork runner label; started by hand only (R5).
- .github/workflows/catalog-dead-repos.yml: Fork runner label; started by hand only (R5).
- .github/workflows/ci-local.yaml: Copied again from ci.yaml; its jobs are equal to ci.yaml's.
- .github/workflows/codeql-canaries.yml: Fork runner label; started by hand only (R5).
- .github/workflows/codeql.yml: Fork runner label; started by hand only (R5).
- .github/workflows/language-packs-pin.yml: Fork runner label; started by hand only (R5).
- .github/workflows/nix.yml: Hosted label; hand-start only.
- .github/workflows/plugin-catalog-review-relay.yml: Fork runner label; started by hand only (R5).
- .github/workflows/plugin-catalog-trusted-tier.yml: Fork runner label; started by hand only (R5).
- .github/workflows/repo-guards.yml: New home of the folded checks, with the plumbing runner label (R3-9, R5).
- .github/workflows/warm-selfhosted-cache.yml: Took `packages: pnpm` and `vercel`, because the warm job must use the same setup-pm inputs as the tests.yml slice job.
- docs/ci/runner-venues.md: Workflow list updated.
- scripts/ci/evaluate_needs.py: Job table follows the folded graph; the e2e-desktop exemption is gone with its workflow.
- scripts/ci/scan_supply_chain.py: Upstream's file plus `--startup-files`.
- tests/ci/test_check_ci_budgets.py: Upstream's test; fork job names exempted and five upstream-only budgets listed.
- tests/ci/test_ci_priv_routing.py: Job and file names follow the folded graph.
- tests/ci/test_evaluate_needs.py: Three e2e-desktop tests dropped with the workflow; cases follow the new job names.
- tests/ci/test_plumbing_runner_routing.py: Job and file names follow the folded graph.
- tests/ci/test_repo_guard_checks.py: Upstream's test plus two cases for `--startup-files`.
- tests/ci/test_trusted_gate_ref.py: The fixture also copies desktop_core_deflake.py, which the classifier now imports.
- tests/scripts/test_public_workflow_allowlist_lint.py: Job and file names follow the folded graph.
- tests/test_ci_lightweight_runner_placement.py: Job and file names follow the folded graph.

## Registry features

None listed for this lane.

## Fork behaviour carried, and the test that fails without it

- Trusted-ref detect and gate: tests/ci/test_trusted_gate_ref.py
- Runner labels, plumbing and ci-priv routing: tests/ci/test_plumbing_runner_routing.py, tests/ci/test_ci_priv_routing.py, tests/test_ci_lightweight_runner_placement.py
- Main concurrency keyed by run, self-hosted cache: tests/ci/test_main_push_concurrency_and_selfhosted_cache.py, tests/ci/test_ci_concurrency_cancel.py
- Overflow placement and slicing: tests/test_ci_overflow_workflow_contract.py
- Install-hook and .pth check: tests/ci/test_repo_guard_checks.py (test_startup_files_are_reported_until_reviewed)
- Public workflow allowlist: tests/scripts/test_public_workflow_allowlist_lint.py
- NO-GUARD: the report-only state of the code-health, ty and new-guard steps in lint.yml
- NO-GUARD: blob size and prompt surface on manual runs only (repo-guards.yml)
- NO-GUARD: the desktop `--skip` list in js-tests.yml
- NO-GUARD: the empty apt source repair in rust-tests.yml

## Follow-ups

- FOLLOWUP: .github/scripts/run-workspace-checks.mjs (lane 24) needs: argument parsing: accept the fork's repeatable `--skip <pkg>::<script>` together with upstream's `--shard i/n`. Drop the skipped units before `shardUnits()` runs, and keep the error for a skip that matches no unit. js-tests.yml passes both.
- FOLLOWUP: scripts/ci/classify_changes.py (lane 24) needs: keep the fork outputs `ci_review`, `ci_review_files`, `test_scope`, `changed_files`, `desktop`, `os_tests`, `mcp_catalog`, and take upstream's `desktop_core_deflake`, `desktop_core_deflake_specs`. ci.yaml reads all of them.
- FOLLOWUP: .github/actions/detect-changes/action.yml (lane 24) needs: declare the same outputs. Upstream's copy lacks the seven fork ones; the fork's lacks the two deflake ones.
- FOLLOWUP: scripts/run_tests_parallel.py (lane 24) needs: keep `--test-scope`, `--self-hosted-slots`, `--self-hosted-labels`, `--arm-hosted-slices` and `_CORE_SMOKE_TESTS`. tests.yml and scripts/ci_overflow_request.py use them.
- FOLLOWUP: .github/actions/setup-pm/action.yml (lane 24) needs: keep the fork's self-hosted cache steps and the `save-on-self-hosted` input, and take upstream's `packages` input (tests.yml and warm-selfhosted-cache.yml pass `packages: pnpm`).
- FOLLOWUP: tests/ci/test_required_results.py (lane 24) needs: `test_gate_scripts_run_from_the_gate_jobs_sparse_checkout` expects a sparse checkout in all-checks-pass. The fork's gate has none: it checks out the trusted base ref in full. Drop that test or read a full checkout as valid.
- FOLLOWUP: scripts/ci/required_results.py (lane 24) needs: take upstream's list but keep `review-labels` as a job that may skip on a release run (it is PR-only, and upstream has no such job). The fork's other names (history-check, lockfile-diff, prompt-surface-diff, supply-chain, e2e-desktop) are gone from ci.yaml.
- FOLLOWUP: scripts/check-windows-footguns.py (lane 24) needs: keep upstream's `run_all(root, *, read_text=None)`. scripts/code_health/guard_runner.py calls it, and without it `just check --only footguns` ends in AttributeError.
- FOLLOWUP: scripts/check_bash_shebangs.py (lane 24) needs: keep the fork's version of the scan: upstream's reports 9 hits in .github/router-core/lint-spawn-site.py, the fork's reports 0.
- FOLLOWUP: scripts/check_no_tmp_literals.py (lane 24) needs: rebuild `_BASELINE` on the assembled tree with `--print-baseline`. The docs moved from website/ to apps/docs/, so old keys no longer match (106 hits with the fork's script, 200 with upstream's). The step blocks.
- FOLLOWUP: tests/ci/test_stable_release_commit_threading.py (lane 46) needs: keep the fork row `("ci-executed-sha::${GITHUB_SHA}", ...)` in CONTROLLER_REFERENCES; tests.yml still prints that line.
- FOLLOWUP: .github/workflows/{sign-pm-inputs,deploy-docs-vercel,desktop-deps-warm,docker-preview,canary-release,deploy-site,docker,pm-bundle,stable-release-publication,windows-bundle-sdk,windows-install-update-e2e,sandbox-image}.yml (lane 46) needs: dispatch or workflow_call triggers only: no push, schedule, workflow_run, pull_request or issue_comment. They are not on the public workflow allowlist, and lint.yml blocks on it. The first four are red with every other file on the fork's side too.
- FOLLOWUP: .github/workflows/{desktop-release-publish,desktop-release-win32-bundle,install-e2e-macos-bundled,install-e2e-windows-bundled,install-e2e,install-e2e-run,install-e2e-macos-run,install-e2e-windows-run,bootstrap-installer-build,desktop-bundled-release,desktop-bundle-smoke,windows-bundle-sdk,windows-install-update-e2e}.yml (lane 46) needs: replace the blacksmith and larger-runner labels (scripts/ci_runner_label_lint.py names each job).
- FOLLOWUP: tests/cli/test_chrome_launcher_keychain_guard.py:152 (lane 17) needs: add `@pytest.mark.platforms("macos")` or `# os-marker: ok - <why>`. The os-marker-fakes guard blocks.
- FOLLOWUP: AGENTS.md + gateway/AGENTS.md (no owner) needs: the chain is 30,992 characters and the cap is 30,600. Cut at least 392 characters once the text is final. The agents-md step blocks.

## Operator decisions

- OPERATOR-DECISION: which of upstream's new guards block on the fork. Taken: a guard that blocked here before still blocks (footguns, config-writers, os-marker-fakes, no-tmp, shebangs, agents-md). detached-spawns and config-readers stay report only, as they were. install-root, backend-imports, dotenv-readers, profile-create-entry, tool-discovery, packaged-imports, shims and the CodeQL pin check are new and report only. Upstream guards that passed on both scaffold trees block: desktop-design-tokens (run on the fork-side tree only), line endings, Dockerfile downloads, retired shims.
- OPERATOR-DECISION: ci_budgets.json keeps upstream's numbers, measured on upstream's runners. The step only warns.

## Tests

Single files, sandboxed HOME, HERMES_HOME unset, Python 3.14, on a scaffold tree with other lanes on upstream's side.

| Test file | Passed | Failed | Class of the failures |
|---|---|---|---|
| tests/ci/test_combined_check_jobs.py | 2 | 0 |  |
| tests/ci/test_plumbing_runner_routing.py | 28 | 0 |  |
| tests/ci/test_ci_priv_routing.py | 41 | 0 |  |
| tests/ci/test_clean_worktree_check.py | 9 | 0 |  |
| tests/ci/test_ci_concurrency_cancel.py | 7 | 0 |  |
| tests/ci/test_evaluate_needs.py | 32 | 0 |  |
| tests/ci/test_repo_guard_checks.py | 36 | 0 |  |
| tests/ci/test_live_comment.py | 16 | 0 |  |
| tests/ci/test_js_tests_vitest_history.py | 1 | 0 |  |
| tests/ci/test_check_ci_budgets.py | 7 | 0 |  |
| tests/test_ci_lightweight_runner_placement.py | 13 | 0 |  |
| tests/ci/test_trusted_gate_ref.py | 6 | 4 | BLOCKED-BY lane 24 (`ci_review`). 10 of 10 pass with the fork's classifier in place. |
| tests/ci/test_main_push_concurrency_and_selfhosted_cache.py | 23 | 9 | BLOCKED-BY lane 24 (setup-pm) for 8; the ninth (warm job inputs) was mine and is fixed. 32 of 32 pass with the fork's setup-pm in place. |
| tests/test_ci_overflow_workflow_contract.py | 41 | 9 | BLOCKED-BY lane 24 (run_tests_parallel.py) for 8, lane 46 (sandbox-image.yml workflow_run) for 1. 49 of 50 pass with the fork's lane 24 files in place. |
| tests/ci/test_required_results.py | 96 | 1 | Upstream test of a sparse checkout the fork's gate does not use; lane 24 file, see follow-ups. |
| tests/ci/test_stable_release_commit_threading.py | 7 | 1 | BLOCKED-BY lane 46 (allow row). |
| tests/scripts/test_public_workflow_allowlist_lint.py | 3 | 5 | BLOCKED-BY lane 46 (workflow triggers). |

Not run: tests/ci/test_classify_changes.py, test_stable_release_graph.py, test_update_ci_routing.py, test_windows_update_crash_oracles.py (conflicted, other lanes). No workflow ran on GitHub.

## Checks before the push

- Conflict markers (all four tokens) in every changed file: 0
- YAML files parsed: 25. Python files compiled: 10. lane-47.json parses.
- ci-local.yaml jobs equal to ci.yaml jobs: yes
- Function names against both sides: no upstream name lost. Fork names gone: the three e2e-desktop tests in test_evaluate_needs.py (subject deleted); test_allowlist_is_exactly_the_ruled_eleven is now ..._ruled_set. No duplicated function or test name in a file.
- workflow_trigger_storm_lint.py: 0 findings. ci_runner_label_lint.py: every remaining error is in a lane 46 file.
