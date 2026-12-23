# Lane 24 (ci-scripts), card t_93cc5f44

Base 3307790714c3, theirs 8868ca718caa. Merge fingerprint matched the brief (cfc9b604...).
20 of 20 files resolved (56 hunks). No file deleted, no extra edit, no new file. The commit is not buildable alone.

## Files

| file | choice | why | residual risk |
|---|---|---|---|
| tests/ci/test_classify_changes.py | union | cases of both sides. The sparse-checkout tests are adapted: the fork's detect and gate jobs check out the whole trusted base. Renamed cases are listed under Checks | none |
| scripts/run_tests_parallel.py | upstream structure, fork behaviour | upstream's helpers, slots, pooled, split and slice weights; the fork's quota clamp, idle detector, venue routing, dedicated lanes, junit, result file and no-op guard put back into them. --junit-dir switches off --pooled and --split-over. Runner options go before a literal --. The core smoke path follows the moved resume test | the largest merge of the lane: see the NO-GUARD lines |
| scripts/ci/classify_changes.py | upstream structure, fork lanes | upstream's tables, entries and deflake outputs; the fork keeps the narrow e2e_upgrade PR list (operator ruling 2026-12-22), os_tests, desktop, mcp_catalog, ci_review, ci_review_files, built-asset and media rules, and the Python suite on a catalog-only diff. The review gate follows eslint/prettier to oxlint/oxfmt and also covers oxlint-plugins/. run_tests_pooled.py and run_tests/ added to the e2e_upgrade PR list | import-derived update paths start the upgrade shards on push:main only |
| .github/actions/setup-pm/action.yml | both | upstream's node cache (npm or pnpm) and pull-request save defaults; the fork's self-hosted rule (restore only), save-on-self-hosted, host seed, ZFS hardlink mode and the __pycache__ exclusion put back | only a real self-hosted job proves the seed copy |
| .github/actions/detect-changes/action.yml | both | upstream's TSV rows (path, old path, status) and PR-files fallback feed the classifier; the fork's merge_group base ref, SHA guards, test_scope, changed_files and review outputs kept. The fork's two consumers get plain paths (CHANGED_PATHS), a renamed file under both names | a pull_request payload without a full SHA pair never calls the API, so it runs every lane and does not raise upstream's deflake error |
| .github/scripts/run-workspace-checks.mjs | both | upstream's options and --shard; the fork's repeatable --skip, where a skip that matches nothing is an error | none |
| scripts/ci/required_results.py | upstream, one fork job | moved_functions row PR_ONLY_JOBS: kept here, reduced to ("review-labels",). Upstream folded the other PR-only jobs into repo-guards (d7244125e9b); DEFERRED_JOBS is empty | none |
| scripts/release.py | upstream | byte-equal to upstream. The fork's only delta was the CANARY_BODY_BUDGET cap (f4c7309a8ad); upstream's _canary_notes (#154321) solves the same fault | none |
| tests/scripts/test_run_tests_shell.py | both | the fork's UV_LINK_MODE test kept | none |
| .github/actions/setup-pm/README.md | both | both paragraphs kept | none |
| scripts/check-windows-footguns.py | both | upstream's rules; the fork's multi-line AST rule and vendored-copy exclusions kept | the rule reports 19 upstream calls, see FOLLOWUP |
| scripts/check_bash_shebangs.py | both | the fork's skip of the pinned router-core copies kept | none |
| scripts/check_no_tmp_literals.py | both | upstream's table plus the fork's rows | a count can drift when another lane edits a listed file |
| scripts/run_tests.sh | both | union of the passed-through variables, plus the fork's git alternates step | none |
| tests-js/setup-pm-cache.test.mjs | both | runner context added to upstream's evaluator, the fork's self-hosted cases kept | none |
| tests/ci/test_required_results.py | union | as above; review-labels is the one permitted skip | none |
| tests/ci/workflow_steps.py | both | the fork's -o faulthandler_timeout= is accepted | none |
| tests/scripts/install/test_install_ps1_native_calls.py | both | upstream's tests, the fork's 180 s slow_test mark | Windows only, not run |
| tests/scripts/test_footgun_subprocess_encoding.py | both | the fork's multi-line tests kept | none |
| tests/scripts/test_fresh_source_install.py | both | the fork's 200 s slow_test mark and hermes_test_context.py in the copied list | none |

Registry features: the lane table lists none for this lane.

## Fork behaviour carried, and the test that fails without it

Found by a mutation pass: the behaviour was removed in the test tree and the named test went red.

- setup-pm saves stay off on self-hosted: tests/ci/test_main_push_concurrency_and_selfhosted_cache.py::test_setup_pm_self_hosted_never_saves_and_seeds_tools_from_the_host
- runner options before a literal `--`: tests/scripts/test_run_tests_parallel.py::test_fork_server_files_still_run_under_w_error[literal-double-dash]
- runs_on routing in the slice matrix: tests/test_run_tests_parallel_runner_routing.py::test_cli_stamps_every_slice_and_splits_at_the_cap
- dedicated-lane files left out of the slices: tests/test_run_tests_parallel_call_site_skip_gate.py::test_generate_slices_leaves_ptb_files_to_their_lane
- core smoke file at its new path: tests/test_run_tests_parallel_arm_routing.py::test_real_cli_scoped_plugin_preserves_core_smoke
- multi-line text=True rule: tests/scripts/test_footgun_subprocess_encoding.py::TestMultilineSubprocessCalls
- pinned router-core copies skipped: tests/scripts/test_bash_shebangs.py::test_byte_pinned_router_core_copies_are_not_scanned
- ci_review_files at the compare cap: tests/ci/test_classify_changes.py::test_ci_review_files_are_named_even_at_the_compare_cap
- oxlint plugins need review: tests/ci/test_classify_changes.py::test_classify, the "desktop oxlint plugin" case
- runner files start e2e_upgrade on a PR: tests/ci/test_classify_changes.py::test_e2e_upgrade_runs_on_a_pr_that_touches_the_upgrade_path
- review-labels may skip on a release: tests/ci/test_required_results.py::test_release_exclusion_policy

NO-GUARD, no test found that fails; each was run by hand and works:

- NO-GUARD: detect-changes CHANGED_PATHS split. By hand, the awk line only: a renamed row gives both paths.
- NO-GUARD: --idle-timeout reaches the pool. By hand: a 25 s silent test was killed as a hang after 5 s with --idle-timeout 4.
- NO-GUARD: --junit-dir overrides --pooled and --split-over. By hand: note printed, two files gave two junit files.
- NO-GUARD: quota clamp in main(). By hand: -j 5000 became 32 workers on 32 CPUs; HERMES_TEST_WORKERS_FORCE=1 -j 40 kept 40.
- NO-GUARD: the classifier CLI reads the tree for os_tests. By hand: tests/tools/builtin/files/test_cwd.py gave os_tests=true.

NO-GUARD, read in the code only, not run:

- NO-GUARD: a red chunk keeps its file red in the manifest (run_tests_parallel.py).
- NO-GUARD: a runner crash records rc -1 (run_tests_parallel.py).
- NO-GUARD: run_tests.sh passes HERMES_TEST_WORKERS_FORCE and CI_TEST_IDLE_TIMEOUT.

Not mutated, so no guard is claimed: the setup-pm ZFS link step, run-workspace-checks --skip, the mcp_catalog and desktop lanes, the vendored-copy exclusions in the footgun lint.

## Follow-ups (the JSON has the same list, one entry per file)
- FOLLOWUP: .github/workflows/tests.yml, step 'Upload local matrix for placement', path list: lane 47: add scripts/run_tests/slots.py, scripts/run_tests/split.py and scripts/worker_slots.py (run_tests_parallel.py imports them now). On lane 47's wip (31049f2ad5b) only scripts/worker_slots.py is still missing. Test: tests/test_ci_overflow_workflow_contract.py::test_placement_runs_no_checkout_and_its_artifact_carries_everything_it_runs. Applied in the test tree: green.
- FOLLOWUP: .github/workflows/windows-venv-e2e.yml, the run_tests.sh line naming tests/tools/test_process_registry_windows_live.py: change the path to tests/terminal_backends/test_process_registry_windows_live.py (moved by ea4f6723681). Test: tests/ci/test_classify_changes.py::test_windows_venv_e2e_runs_only_test_files_that_exist; it is the only red left in that file with lane 46 and 47 wip workflows. Not applied.
- FOLLOWUP: tests/ci/test_update_ci_routing.py, test_pr_deflake_requires_a_known_file_list: lane 46: the fork's detect step calls the compare API only for a full base/head SHA pair, so the test must supply one. Replace the ctx line with: pr = {"base": {"sha": "a" * 40}, "head": {"sha": "b" * 40}}; ctx = {"github": {"event_name": "pull_request", "repository": "owner/repo", "event": {"pull_request": pr}}}. Applied on lane 46's wip file: the [1-error] case goes green, the other three stay green.
- FOLLOWUP: .github/workflows/ci.yaml, job e2e-desktop-core: lane 47: gate it on desktop_core_deflake too, as upstream does, and hand it deflake_specs. Tests: tests/ci/test_classify_changes.py (green with lane 47's wip) and tests/ci/test_update_ci_routing.py::test_pr_desktop_core_deflake_runs_only_for_pr_touched_core_specs_and_never_on_push_or_release (still red with it). Not applied.
- FOLLOWUP: tests/ci/test_trusted_gate_ref.py, _world, the seed copies: after the existing copies add: for dep in ("scripts/ci/desktop_core_deflake.py", "hermes_agent/__init__.py", "hermes_agent/compat"): (seed / dep).parent.mkdir(parents=True, exist_ok=True); then shutil.copytree(ROOT / dep, seed / dep, ignore=shutil.ignore_patterns("__pycache__")) if it is a directory, else shutil.copy(ROOT / dep, seed / dep). classify_changes.py imports these now. Applied: 10 passed.
- FOLLOWUP: tests/scripts/test_release_canary_git.py, test_oversized_canary_changelog_publishes_the_frame_instead_of_failing and test_canary_changelog_within_budget_is_published_whole: delete both fork tests: their subject, CANARY_BODY_BUDGET (f4c7309a8ad), is replaced by upstream's _canary_notes (#154321), which upstream's own tests in this file cover. They are the 2 reds in 19.
- FOLLOWUP: 19 `text=True` calls in 18 files need encoding="utf-8", and errors="replace" where absent. Each call is quoted in the JSON. Files: bots/desktop/sandbox_host.py, agent/command_token_source.py, agent/verify/runner.py, plugins/platforms/photon/adapter.py, plugins/platforms/discord/adapter.py, scripts/pre_push.py, scripts/check_packaged_imports.py, scripts/check_tool_discovery.py, scripts/gen_serve_handler_ledger.py, scripts/check_detached_spawns.py, scripts/run_tests_launch.py, scripts/bundles/hpkg_packages.py, scripts/ci/setup_toolchain.py, scripts/ci/skills_index_watchdog_issue.py, scripts/ci/pr_diff_report.py, scripts/ci/lint_baseline.py, scripts/move/generate_shims.py, scripts/move/renames.py.

OPERATOR-DECISION: none.

## Tests

One file at a time through the test gate on ace-ai, sandboxed HOME, HERMES_HOME unset. Test tree: this lane's files, other
lanes' files on upstream's side, .github/workflows from 3307790714c3 unless noted. PyYAML was added to the venv by hand.
Counts are passed / failed. "Lane 46+47 wip" means their wip workflows (bc3f44f99a5, 31049f2ad5b) laid over the tree.

Green (passed):

| test files | passed |
|---|---|
| tests/ci/test_required_results.py | 97 |
| tests/ci/test_detect_changes_event_scoping.py | 225 (197 with lane 46+47 wip) |
| tests/ci/: test_test_impact, test_plugin_scope_dependents, test_flake_quarantine, test_flake_quarantine_workflow | 27, 10, 62, 7 |
| tests/ci/: test_main_push_concurrency_and_selfhosted_cache, test_repo_guard_checks, test_plumbing_runner_routing, test_uv_python_install_retried | 43, 30, 40, 2 |
| tests/scripts/: test_run_tests_parallel, _stdio, _timeout_scaling | 46, 2, 3 |
| tests/scripts/: test_run_tests_require_paths, _shell, _worker_slots, _pooled, run_tests/test_split, run_tests/test_precompile | 4, 3, 3, 5, 4, 4 |
| tests/test_run_tests_parallel_: arm_routing, call_site_skip_gate, cpu_sizing, hang_detector, junit_result | 34, 12, 18, 5, 3 |
| tests/test_run_tests_parallel_: last_n, noop_guard, runner_routing, timeout_retry, timeout_verdict | 20, 8, 33, 4, 11 |
| tests/scripts/: test_footgun_subprocess_encoding, test_footgun_prefilter, test_footgun_encoding_direction | 15, 5, 39 |
| tests/scripts/: test_bash_shebangs, test_check_no_tmp_literals, test_fresh_source_install, test_canary_release_pipeline | 2, 27, 3, 21 |
| tests/scripts/test_release_: build_commit, changelog, channel_build, entrypoint, publishable, revision_anchor, tags | 6, 1, 4, 63, 6, 1, 3 |
| tests/scripts/: test_job_groups, test_hermes_python | 9, 4 |
| JS: run-workspace-checks, setup-pm-post | 16, 3 |
| tests/ci/test_tree_guard_routing.py, with upstream's or lane 46+47 wip workflows | 5 |
| with upstream's workflows only: tests/scripts/test_release_failure_report, test_release_waiver, tests/ci/test_messaging_gated_selection, tests-js/setup-pm-cache | 21, 12, 1, 16 |

Red, or not run:

| test file | result | class |
|---|---|---|
| tests/ci/test_classify_changes.py | 468 / 1 with lane 46+47 wip; 466 / 3 with the fork's workflows | another lane's file: windows-venv-e2e.yml names a moved test (FOLLOWUP) |
| tests/ci/test_update_ci_routing.py | 112 / 4 with lane 46+47 wip and lane 46's copy of the test | 1 is the ctx FOLLOWUP (then 113 / 3). The other 3 fail on jobs the wip workflows do not reach (canary E2E, tests-os arm64, desktop deflake): lanes 46 and 47, unfinished. Upstream's copy of the test has 12 reds: the same ctx case, and 11 that expect upstream's wide e2e_upgrade list, stale by the operator ruling of 2026-12-22 |
| tests/ci/test_stable_release_graph.py | 150 / 0 with upstream's workflows; 148 / 2 with lane 46+47 wip | another lane's file: no e2e-desktop-perf job, no workflow_run trigger on the reconciler |
| tests/scripts/test_workflow_trigger_storm_lint.py | 12 / 0 with lane 46+47 wip; 11 / 1 without | another lane's file: plugin-catalog-review-relay.yml and plugin-catalog-trusted-tier.yml, fixed in the wip |
| tests/test_run_tests_parallel_blacksmith.py | 113 / 1 | another lane's file: workflow files other than tests.yml name blacksmith (lanes 46, 47; ruling R5) |
| tests/test_ci_overflow_workflow_contract.py | 49 / 1 with lane 46+47 wip | another lane's file: tests.yml (FOLLOWUP) |
| tests/ci/test_cache_write_scopes.py | 12 / 0 with upstream's workflows; 10 / 2 with lane 46+47 wip | another lane's file: docker.yml and sandbox-image.yml steps (lane 46) |
| tests/ci/test_trusted_gate_ref.py | 10 / 0 after the FOLLOWUP | stale seed list in the test |
| tests/scripts/test_code_health_cli.py | 51 / 0 after the text=True FOLLOWUPs | other files' calls |
| tests/scripts/test_release_canary_git.py | 17 / 2 | stale fork tests, superseded by upstream #154321 (FOLLOWUP) |
| tests/scripts/test_pre_push.py | 16 / 1 | same test red on pure upstream 8868ca718caa on this host |
| tests/scripts/test_commit_release_pipeline.py | 10 / 1 | test tree only: it reads scripts/releases/commit_claim_build.txt from HEAD, HEAD there is the fork commit, and the file is staged but not committed. Expected green once the merge is committed; not proved |
| tests/test_tests_tree_layout.py | 1 / 1 | another lane's file: fork-only test directories are not declared in it (lane 02) |
| tests/gateway/test_config.py | 90 errors | blocked by lane 02: tests/conftest.py has no TEST_PLACEMENT_ROOT_RECEIPT |
| tests/scripts/install/test_install_ps1_native_calls.py | 11 skipped | Windows only, not proved |
| other release, docker_preview and desktop release tests that only mention these modules | not run | left to the repair wave (operator ruling 01:20) |

## Checks
```
$ grep for the four conflict tokens at line start in the 20 files
0 hits
py_compile: 14 files ok
bash -n scripts/run_tests.sh: ok
node --check: 2 files ok
yaml setup-pm parses
yaml detect-changes parses
names against both sides (fork-only missing | upstream-only missing | in both but missing | duplicates):
tests/ci/test_classify_changes.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/run_tests_parallel.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/ci/classify_changes.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
.github/scripts/run-workspace-checks.mjs | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/ci/required_results.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/release.py | fork-only missing: ['CANARY_BODY_BUDGET='] | upstream-only missing: [] | common base missing: [] | dup: []
tests/scripts/test_run_tests_shell.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/check-windows-footguns.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/check_bash_shebangs.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/check_no_tmp_literals.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
scripts/run_tests.sh | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests-js/setup-pm-cache.test.mjs | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests/ci/test_required_results.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests/ci/workflow_steps.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests/scripts/install/test_install_ps1_native_calls.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests/scripts/test_footgun_subprocess_encoding.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
tests/scripts/test_fresh_source_install.py | fork-only missing: [] | upstream-only missing: [] | common base missing: [] | dup: []
cases fork-only missing ['bootstrap-installer eslint config → ci_review', 'eslint config → ci_review', 'prettier config → ci_review', 'shared eslint config → ci_review', 'shared package eslint config → ci_review', 'ui-tui eslint config → ci_review', 'web eslint config → ci_review']
cases upstream-only missing ['installer suite → python + windows_arm64', 'shared build data → frontend + both update suites', 'shared oxlint config → frontend', 'web oxlint config → frontend']
common missing []
106 126 118 148
```

Explained names: CANARY_BODY_BUDGET is dropped on purpose (see release.py). Test cases with another name: the 7 fork eslint/prettier
review cases are now oxlint/oxfmt cases, because upstream deleted those configs; upstream's `installer suite`, `shared build data`,
`shared oxlint config` and `web oxlint config` cases are kept under names that state the fork's lanes.
