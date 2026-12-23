# Lane 24 (ci-scripts), card t_93cc5f44: PARKED notes

Parked on the operator's order. This is a wip branch on 3307790714c3, not the deliverable.
Merge fingerprint matched the brief (cfc9b604...). Work was on ace-ai in
/Volumes/fleet-scratch/workspaces/default/t_93cc5f44 (repo = staged merge, tt = scaffolded test tree, lane = this branch).

## Files done: all 20 of the lane are resolved and in this branch
Checked: no conflict markers, Python compiles, both action.yml parse, run_tests.sh passes bash -n, no duplicate
function or test name. Name comparison against both sides: only `CANARY_BODY_BUDGET` (release.py) is gone, on purpose.

## Files left: no source file. Still to write or do
1. ledger lane-24.md and manifest lane-24.json (this NOTES file is not part of the deliverable).
2. Class the reds listed under "Not classed yet".
3. Final branch parity/s3/lane-24: ONE commit on 3307790714c3, subject names t_93cc5f44, message says not buildable alone.

## Choices to put in the ledger
- setup-pm/action.yml: upstream's node cache (npm or pnpm) plus the fork's self-hosted restore-only rule and
  save-on-self-hosted. README: both paragraphs.
- detect-changes/action.yml: upstream's TSV rows go to the classifier; the fork's impact and overflow consumers get
  plain paths through CHANGED_PATHS, a renamed file under both names.
- run-workspace-checks.mjs: upstream's options and --shard, plus the fork's repeatable --skip (no match = error).
- required_results.py: PR_ONLY_JOBS = ("review-labels",), DEFERRED_JOBS empty. Upstream folded the other PR-only jobs
  into repo-guards (d7244125e9b). moved_functions row PR_ONLY_JOBS: kept, reduced to the fork's one job.
- release.py: upstream's _canary_notes (#154321) replaces the fork's CANARY_BODY_BUDGET cap (f4c7309a8ad).
- classify_changes.py: upstream's tables and deflake outputs; fork keeps the narrow e2e_upgrade PR list, os_tests,
  desktop, mcp_catalog, ci_review and ci_review_files. The review gate follows eslint/prettier to oxlint/oxfmt and
  also covers oxlint-plugins/. run_tests_pooled.py and run_tests/ added to the e2e_upgrade PR list.
- run_tests_parallel.py: upstream's helpers, slots, pooled, split and slice weights; fork's quota clamp, idle detector,
  venue routing, junit, result file and noop guard put back into them. --junit-dir switches off --pooled and
  --split-over. Runner options go before a literal "--". The core smoke path follows the moved resume test.
- run_tests.sh: union of the passed-through variables. Footgun lint: fork's multi-line AST rule kept.
  Shebang lint: pinned router-core copies still skipped.
- test_classify_changes.py and test_required_results.py: the sparse-checkout tests are adapted, because the fork's
  detect and gate jobs check out the whole trusted base ref.

## Follow-ups in other lanes' files ("tried" = applied in the test tree and the named test went green)
- .github/workflows/tests.yml (lane 47): the "Upload local matrix for placement" list also needs
  scripts/run_tests/slots.py, scripts/run_tests/split.py, scripts/worker_slots.py. Tried.
- tests/ci/test_trusted_gate_ref.py `_world`: also copy scripts/ci/desktop_core_deflake.py, hermes_agent/__init__.py
  and hermes_agent/compat into the seed. Tried, 10 passed.
- 19 `text=True` calls without encoding=, found by the fork's lint rule, need encoding="utf-8" (and errors="replace"
  where absent). Tried; the lint is then clean and test_code_health_cli.py passes 51. Files:
  bots/desktop/sandbox_host.py, agent/command_token_source.py, agent/verify/runner.py,
  plugins/platforms/photon/adapter.py, plugins/platforms/discord/adapter.py, scripts/pre_push.py,
  scripts/check_packaged_imports.py, scripts/check_tool_discovery.py, scripts/gen_serve_handler_ledger.py,
  scripts/check_detached_spawns.py, scripts/run_tests_launch.py, scripts/bundles/hpkg_packages.py,
  scripts/ci/setup_toolchain.py, scripts/ci/skills_index_watchdog_issue.py, scripts/ci/pr_diff_report.py,
  scripts/ci/lint_baseline.py, scripts/move/generate_shims.py (2), scripts/move/renames.py.
- .github/workflows/ci.yaml (lane 47): e2e-desktop-core must be gated on desktop_core_deflake too. Not tried.
- remote-backends.yml names tests/tools/test_ssh_environment.py, now tests/terminal_backends/. windows-venv-e2e.yml
  names tests/tools/test_process_registry_windows_live.py, which is not at that path. Not tried.
- tests/scripts/test_release_canary_git.py: drop the fork's two changelog-cap tests
  (test_oversized_canary_changelog_publishes_the_frame_instead_of_failing,
  test_canary_changelog_within_budget_is_published_whole). Upstream's own tests in that file cover the cap.

## Tests run (one file at a time, test gate, sandboxed HOME, HERMES_HOME unset)
The test tree had other lanes' files on upstream's side, but .github/workflows from 3307790714c3 unless noted.
PyYAML was added to the venv by hand.

Green: ci/test_required_results 97, ci/test_detect_changes_event_scoping 225, ci/test_test_impact 27,
ci/test_plugin_scope_dependents 10, ci/test_flake_quarantine 62, ci/test_flake_quarantine_workflow 7,
ci/test_main_push_concurrency_and_selfhosted_cache 43, ci/test_repo_guard_checks 30, ci/test_plumbing_runner_routing 40,
ci/test_uv_python_install_retried 2, scripts/test_run_tests_parallel 46, _stdio 2, _timeout_scaling 3,
test_run_tests_require_paths 4, _shell 3, _worker_slots 3, _pooled 5, run_tests/test_split 4, run_tests/test_precompile 4,
test_run_tests_parallel_{arm_routing 34, call_site_skip_gate 12, cpu_sizing 18, hang_detector 5, junit_result 3,
last_n 20, noop_guard 8, runner_routing 33, timeout_retry 4, timeout_verdict 11}, scripts/test_footgun_* (15, 5, 39),
test_bash_shebangs 2, test_check_no_tmp_literals 27, test_fresh_source_install 3, test_canary_release_pipeline 21,
test_release_{build_commit 6, changelog 1, channel_build 4, entrypoint 63, publishable 6, revision_anchor 1, tags 3},
test_job_groups 9, test_hermes_python 4. JS: run-workspace-checks 16 (node 26, pnpm 12), setup-pm-post 3.
Not proved: install/test_install_ps1_native_calls, 11 skipped (Windows only).

Green only with upstream's workflows: ci/test_cache_write_scopes 12, ci/test_messaging_gated_selection 1,
scripts/test_release_failure_report 21, scripts/test_release_waiver 12, tests-js/setup-pm-cache 16.

Red, class known:
- ci/test_classify_changes: 466 passed, 3 failed: the ci.yaml, remote-backends.yml and windows-venv-e2e.yml follow-ups.
- test_run_tests_parallel_blacksmith: 113 passed, 1 failed: upstream workflows name blacksmith (lanes 46, 47).
- test_ci_overflow_workflow_contract: 49 passed, 1 failed after the tests.yml follow-up:
  plugin-catalog-trusted-tier.yml has a workflow_run trigger (lane 47 extra).
- scripts/test_release_canary_git: 17 passed, 2 failed: the two superseded fork tests.
- scripts/test_pre_push: 16 passed, 1 failed; the same test is red on pure upstream 8868ca718caa on this host.

Not classed yet:
- scripts/test_commit_release_pipeline: 1 failed (test_a_commit_of_this_tree_builds_as_a_claim), also with upstream's
  workflows; green on pure upstream. It reads git HEAD, which is the fork commit in the test tree. Cause not confirmed.
- ci/test_update_ci_routing 89 failed, ci/test_stable_release_graph 138 failed, ci/test_tree_guard_routing 5 failed,
  scripts/test_workflow_trigger_storm_lint 1 failed: run with the fork's workflows only. Next: repeat with upstream's.
- test_tests_tree_layout 1 failed, tests/gateway/test_config.py errors: output not read yet.
- Not run: the remaining files that merely mention the lane's modules (release, docker_preview, desktop release tests).

## Guards (mutation pass: 19 mutants, 11 killed, 8 survived the test files tried)
Killed: self-hosted saves off (test_main_push_concurrency_and_selfhosted_cache); options before "--"
(test_run_tests_parallel); runs_on routing (runner_routing); dedicated lane files (call_site_skip_gate); smoke path
(arm_routing, test_plugin_scope_dependents); multi-line footgun rule; pinned shebang copies; ci_review_files at the
cap, oxlint plugins, runner files in e2e_upgrade (test_classify_changes); review-labels skip (test_required_results).
NO-GUARD, checked by hand and working: CHANGED_PATHS split (the awk line only), --idle-timeout reaching the pool,
--junit-dir overriding pooled and split, quota clamp applied in main(), os_tests reading the tree in the CLI.
NO-GUARD, read in the code only: a red chunk keeps its file red in the manifest, a runner crash records rc -1,
run_tests.sh passing HERMES_TEST_WORKERS_FORCE and CI_TEST_IDLE_TIMEOUT.
