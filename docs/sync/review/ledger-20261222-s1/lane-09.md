# Lane 09 ledger (CI, docs, web), parity slice 1, 2026-12-22

Card t_45ec9b34. Ours `05fb9c9f1457`, theirs `818c13be1dc4`, base `612d8e44a233`. Conflict fingerprint matched
(`04ea59d0d611...`, git 2.53.0). 33 files, 61 hunks, all resolved. No registry features and no moved functions in this lane.

The branch commit is not buildable alone. Files whose result equals the fork copy show no diff in the commit but are
listed in `resolved`; the assembler must still take them.

## Main ruling: the `ci-reviewed` label gate stays

Upstream 059efe8b29 deleted the gate because GitHub enforces its CODEOWNERS file. The fork's CODEOWNERS is a record
that is deliberately not enforced (owner ruling 2026-10-10, in its header), so upstream's replacement does nothing here.
The fork also depends on the gate: `gateway/kanban_owner_wake.py` reads its job name and annotation, `ci-local.yaml`
calls it, and `test_evaluate_needs`, `test_plumbing_runner_routing`, `test_ci_lightweight_runner_placement`,
`test_trusted_gate_ref`, `test_detect_changes_event_scoping` and `test_kanban_owner_wake` pin it. Dropping it would have
removed a review control with nothing in its place. The merge had already deleted other parts of the gate outside the
markers; the ones in my files are put back, the rest are FOLLOWUP 1 to 3 below. FOLLOWUP 1 is mandatory: without the
script the gate job crashes.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `.github/workflows/review-labels.yml` | keep fork (upstream deleted) | see the ruling | needs FOLLOWUP 1 |
| `.github/actions/detect-changes/action.yml` | fork outputs kept | feeds the gate, `test_scope`, `changed_files` | none |
| `scripts/ci/classify_changes.py` | upstream's update-path routing plus the fork lanes (`desktop`, `os_tests`, install path, built assets, media, PR-only e2e_upgrade rule) and the gate | constants, two predicates, `ci_review_files` and two result keys had been removed outside the markers; restored. `_FIXTURE_CONSUMER_LANES` also inherits `os_tests` and `desktop`, because those gate two of the corpus readers here | OPERATOR-DECISION 2 |
| `tests/ci/test_classify_changes.py` | fork file plus every upstream case and test | expected lanes merged. `test_real_update_suites_gate_the_merge...` skips the fork's `placement` and `save-durations` jobs, which run no tests | none |
| `.github/workflows/ci.yaml` | fork layout, upstream conditions | `tests-os` = hosted_os and (python or desktop_updater or e2e or e2e_upgrade). `os_tests` input is also on for `desktop_updater`, the only consumer of that lane. Desktop update E2E is no longer advisory (upstream change, the fork never touched it) but keeps the `CI_DESKTOP_JOBS` gate. `mcp_catalog` output and the `review-labels` need restored | FOLLOWUP 4, 5 |
| same file, auto-merged | required check name put back to `All required checks pass` | upstream renamed it to `... (v2)` for its own ruleset; `kanban_owner_wake.py` matches the old name exactly and `ci-local.yaml` publishes it | none |
| `.github/workflows/tests.yml` | fork sliced matrix and timeouts; `strict_acceptance` from upstream | fork CI layout | none |
| same file, auto-merged | `save-durations` cache key put back to `test-durations-<run_id>` | upstream's per-slice key landed in a fork job that has no matrix | none |
| `.github/workflows/lint.yml` | fork runners, merge_group and 10 min budget, plus upstream's `inputs.python` gate and `code-health` job | `code-health` moved from a bare `ubuntu-latest` to the plumbing variable, which `test_ci_graph_has_no_literal_hosted_linux_runner` requires. Header comment corrected | OPERATOR-DECISION 3 |
| `.github/workflows/windows-install-update-e2e.yml` | fork per-file legs; upstream `strict_acceptance` inputs; push trigger stays off | four journeys that upstream added had no leg and would never have run: `crash-cells`, `pause-custody`, `pause-durable`, `update-lock-tree`. The crash manifest step runs only in the crash leg | budgets of the four new legs are estimates, not measured on 4 vCPU. FOLLOWUP 6 |
| `.github/workflows/label-rerun.yml` | fork `ci-reviewed` job kept; upstream's superseded-head guard taken in `rerun-with-e2e` | the fork job is the verified full rerun (t_bc0052b9) | none |
| `.github/workflows/e2e-desktop-update.yml` | fork runner and timeout, upstream drops `continue-on-error` | the advisory line was base text | lane is off by default here |
| `.github/workflows/nix.yml` | fork fetch retry, with upstream's `?rev=` in both invocations | both needed | none |
| `.github/workflows/pm-bundle.yml`, `termux-verify.yml`, `install-e2e.yml` | keep fork | self-triggers removed on purpose (t_868e850a); upstream only edited the path lists | none |
| `.github/CODEOWNERS` | keep fork text | owner ruling; no @NousResearch team exists here | none |
| `scripts/run_tests.sh` | union of the env allowlist | adds `HERMES_E2E_STRICT_ACCEPTANCE` | outside the markers it now re-executes under upstream's new `scripts/run-in-hermes-env`; only `bash -n` was run |
| `scripts/run_tests_parallel.py` | upstream's `_select_files` and `--ignore` handling; fork scope and routing before it | `_select_files` now also returns the explicitly requested files that the fork's `--strict-noop` needs | none |
| `tests/ci/test_desktop_bundle_smoke.py` | upstream | 9a746d407b dropped tests that only read the workflow. The fork's one edit was the `runner=hosted` argument inside `test_signature_cache_saves_only_in_the_writable_build`, which is gone | that setup-pm cache condition has no test in this file now |
| `tests/ci/test_live_comment.py` | fork removal of two tests kept, upstream's merge-gate test added | `ci-review-comment.yml` was retired on the fork | none |
| `tests/scripts/install/test_install_sh_shell_path.py` | fork no-login-shell helper, upstream's absolute bash path | the helper sourced only `.bash_profile`, so upstream's new `.bash_login` test failed. It now picks the first file a login bash would | none |
| `tests/fixtures/resolution_allowlist.json` | union, 144 rows | no row had to be dropped: every row that does not match a site is in a file another lane still holds in conflict | FOLLOWUP 7 |
| `hermes_cli/web_server_files.py`, `hermes_cli/web_routers/files.py` | upstream's `broken_link` entry and read guard; fork wrapper kept on top | both sides fixed the dangling link. Only the fork covers link loops and links that point outside the locked root. The fork's `type`/`broken` fields are replaced by upstream's `broken_link`, and `mtime` is null | an outside reader of the old `broken` field would break; none found in the repo |
| `tests/hermes_cli/test_web_server_files.py` | union | fork assertions moved to `broken_link` | none |
| `hermes_cli/web_routers/skills.py` | both | `body.profile or profile` and `justification` | none |
| `web/src/lib/api.ts` | upstream (types moved to `api-files.ts`) | that file already has nullable `mtime` and `broken_link` | tsc not run |
| `web/src/pages/FilesPage.tsx` | upstream, plus the fork's disabled Delete button, now on `broken_link` | the server resolves the link, so Delete cannot work on it | tsc not run |
| `web/package.json` | keep fork | both check the same two projects; the fork form writes no tsbuildinfo into the cached node_modules | none |
| `website/docs/developer-guide/cron-internals.md` | both | per-job timeout and the suspend note | none |
| `website/docs/developer-guide/context-compression-and-caching.md` | fork policy text, upstream slug list | gpt-6.1-sol replaces gpt-6-terra in the example | none |
| `website/docs/user-guide/features/delegation.md` | both | `start_chat` added, fork cancellation rule kept | none |
| `website/docs/user-guide/features/hooks.md` | both | the fork table row is kept: a non-zero exit blocks a fail-closed hook even with allow JSON | assumes lane 08 keeps that behaviour in `agent/shell_hooks.py` |
| `website/docs/user-guide/configuration.md` | fork PASS-counter note, upstream tirith removal | follows the proposed tirith deletion | FOLLOWUP 7 |

## FOLLOWUP lines (files outside this lane)

1. FOLLOWUP: scripts/ci/emit_review_status.py and tests/ci/test_emit_review_status.py need `git checkout 05fb9c9f1457 -- <both>`. Mandatory, `review-labels.yml` runs the script.
2. FOLLOWUP: .github/workflows/supply-chain-audit.yml needs the fork copy back (`git checkout 05fb9c9f1457 -- <file>`); 059efe8b29 is the only upstream commit on it in this slice. Otherwise the scan no longer checks `.pth` and install-hook files, and `ci-reviewed` cannot clear a finding. ci.yaml works with either copy. The wording changes in assemble_review_comment.py and lockfile-diff.yml can stay.
3. FOLLOWUP: scripts/ci/required_results.py needs `"review-labels"` back in `PR_ONLY_JOBS`, and tests/ci/test_required_results.py needs it in `test_release_exclusion_policy`. Otherwise every release run fails on that skip.
4. FOLLOWUP: scripts/ci/evaluate_needs.py needs `tests` expected on python or e2e or e2e_upgrade, and `tests-os` expected on hosted_os and any of os_tests, desktop_updater, e2e, e2e_upgrade, with test_evaluate_needs.py (`test_tests_os_all_children_unselected_passes` pins the old desktop_updater rule). Until then a wrong skip there is not flagged; nothing fails.
5. FOLLOWUP: .github/workflows/ci-local.yaml needs the same `tests`, `tests-os` and `lint` conditions as ci.yaml. It is the disarmed fallback copy and still parses.
6. FOLLOWUP: tests/ci/test_update_ci_routing.py, tests/ci/test_update_transitive_routing.py and tests/ci/test_windows_update_crash_oracles.py need a fork adaptation. They replay upstream's CI layout. Seen in a probe: the replay passes null for `test_scope`/`changed_files` and has no `vars`, so the gate step crashes, and the e2e_upgrade cells stop on a null JSON value. By reading: `_workflow_selection` wants the suite directory in the run line (the fork passes one file per leg), and the manifest step now has an `if` on `matrix.leg`. The contracts themselves still matter, so adapt them, do not delete them.
7. FOLLOWUP: tests/fixtures/resolution_allowlist.json and website/docs/user-guide/configuration.md assume tools/tirith_security.py is deleted. If its lane keeps the file, add back three allowlist rows (`_local_tirith`, `_verify_cosign`, `verify_release_provenance`) and the four `security.tirith_*` lines. After assembly run tests/test_managed_runtime_resolution.py once to find stale rows.
8. FOLLOWUP: .coderabbit.yaml names the check `All required checks pass (v2)`; drop the suffix.

## OPERATOR-DECISION lines

1. OPERATOR-DECISION: label gate kept (above). To drop it instead: delete review-labels.yml, remove its job, need and outputs from ci.yaml, ci-local.yaml, detect-changes and classify_changes.py, remove the label job from label-rerun.yml, and retire the six fork test pins and the label code in kanban_owner_wake.py.
2. OPERATOR-DECISION: upstream widened what counts as the update path. `hermes_cli/main.py`, `hermes_cli/gateway.py`, `gateway/status.py`, `hermes_cli/backup.py` and others (107 non-test files in all, counted by running both classifiers over the tree) now start the upgrade shards and Windows legs on a pull request. The 2026-11-12 ruling was "main-only unless the diff touches the upgrade path". I took upstream's list; `vars.CI_PR_E2E_UPGRADE=off` turns the lane off on pull requests.
3. OPERATOR-DECISION: upstream's `code-health` ratchet is a new blocking job on pull requests, and `lint` now also runs for frontend-only changes. Taken as is. The parity PR itself may go red on it.

## Checks

- Conflict markers (all four tokens): 0 in all 33 files.
- Python compiles; JSON and YAML parse; `bash -n scripts/run_tests.sh` passes. tsc and actionlint not run (no node or actionlint on the host).
- Function, job, step and heading names against both sides: no duplicate function, test, job or step name. Names missing from one side:
  - fork-only names gone: seven top-level helpers/tests in test_desktop_bundle_smoke.py (upstream 9a746d407b); in api.ts the four `ManagedFile*` types (now `api-files.ts`), `AutomationBlueprint*` (now `automation-blueprints.ts`) and `Auxiliary*` (now `api-aux.ts`); the configuration.md section "Stream progress timeout (Responses routes)" (upstream 1259068415, the fork had not changed it).
  - upstream-only names gone: two test_live_comment.py tests (above); `test_main_recovers_pr_files_instead_of_fail_open` (the fork keeps the `_ci_review` name, with upstream's assertion added); two context-compression headings the fork had renamed; the unsliced `Run tests` and duration-cache steps in tests.yml; two steps that differ only by action version.
- Kept-name counts: `_managed_broken_entry` 1 definition, 1 import, 1 call; `_managed_listing_entry` 1 definition, 1 call; `_select_files` 1 definition, 1 call; `review-labels` once in the gate's needs; every classifier lane exists in the composite action's outputs.
- Windows legs cover the 10 journey files on disk exactly once.

Test files run singly, in the staged tree, with `--noconftest` and HERMES_HOME unset (Python 3.14):

| File | Result |
|---|---|
| tests/ci/test_classify_changes.py | 377 passed |
| tests/ci/test_live_comment.py | 13 passed |
| tests/scripts/install/test_install_sh_shell_path.py | 4 passed |
| tests/ci/test_desktop_bundle_smoke.py | 21 passed, 1 failed: the host has no `node` |
| tests/hermes_cli/test_web_server_files.py | not runnable as is (imports files still in conflict). With stand-ins for `web_server` and `_subprocess_compat`: 22 passed, 7 failed. The 7 need real auth, `web_server.Path`, or modules still in conflict. All listing and broken-link tests passed. Rerun after assembly |

Probe, not a test run: a script imported the replay helpers of test_update_ci_routing.py, filled in the missing outputs and set
`CI_DESKTOP_JOBS=on`. For the five Electron marker/result files, `desktop_updater` reaches the Windows hand-off tests. The
e2e_upgrade cells could not be replayed (FOLLOWUP 6).
