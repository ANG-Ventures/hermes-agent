# Lane 14 ledger: ci-workflows-rest (parity slice 2, 2026-12-22)

Card t_cc4b5c8b. Base 387f58d33da3, upstream 2bd378ed1b8d (v0.23.0), merge-base 818c13be1dc4.
The conflict fingerprint matched the brief (`24cfa78d...`, git 2.53.0). 30 files resolved, 0 extra edits, 0 deleted.
"Outside the markers" means git merged the line cleanly to upstream's runner and I put the fork's value back.

"Concurrency joined" means a run on main or a run given a `commit` input gets its own group and is never cancelled. Every other ref keeps one group per ref and cancels the older run. The fork had the first rule, upstream the second.

## Files

- `.github/workflows/case-collision-check.yml`: fork runner line kept (plumbing variable, hosted fallback); upstream's `commit` input and checkout ref kept. Residual: none.
- `.github/workflows/desktop-bundle-smoke.yml`: fork Windows labels, with upstream's comment on why that leg is not on Blacksmith. Outside the markers: `validate` back to ubuntu-24.04, `macos` to macos-15. Upstream dropped the Intel Mac target, so the fork's x64 branch of that label went with it. Residual: upstream adds a manual trigger; nothing starts by itself.
- `.github/workflows/docs-site-checks.yml`: fork runner line kept (big-plumbing variable first, t_08dc2e4e); upstream's `commit` input kept. Residual: none.
- `.github/workflows/history-check.yml`: fork runner variable and 360-minute ceiling kept; upstream's `commit` input kept. Residual: none.
- `.github/workflows/icons-freshness-check.yml`: fork runner line kept (plumbing variable, hosted fallback); upstream's `commit` input and checkout ref kept. Residual: none.
- `.github/workflows/infographic-check.yml`: fork runner line kept (plumbing variable, hosted fallback); upstream's `commit` input and checkout ref kept. Residual: none.
- `.github/workflows/install-e2e.yml`: upstream dropped the pull-request exclusion with the pull_request trigger. The fork's draft guard stays, as on the sibling jobs; the workflow is dispatch or call only, so it never fires. Upstream's locked-Node step, `commit` input and HERMES_TESTED_COMMIT are in. Residual: none.
- `.github/workflows/lazy-deps-guard.yml`: fork runner line kept (plumbing variable, hosted fallback); upstream's `commit` input and checkout ref kept. Residual: none.
- `.github/workflows/live-providers.yml`: the fork removed the self-triggers on purpose (t_868e850a), so upstream's `push: tags` stays out. Outside the markers: runner back to ubuntu-latest. Residual: none.
- `.github/workflows/pm-bundle.yml`: fork label for win32-x64. Outside the markers: darwin-arm64 from a Blacksmith Mac back to macos-15. Upstream's removal of darwin-x64 accepted. Residual: the commented-out Linux legs still name Blacksmith labels in comments.
- `.github/workflows/profile-artifact-check.yml`: fork runner line kept (plumbing variable, hosted fallback); upstream's `commit` input and checkout ref kept. Residual: none.
- `.github/workflows/termux-verify.yml`: fork `if` and ubuntu-24.04 on `r2-provisioned`. Outside the markers: three more jobs back to ubuntu-24.04 or ubuntu-24.04-arm. Residual: none.
- `.github/workflows/windows-install-update-e2e.yml`: fork one-file-per-leg matrix and windows-latest kept; concurrency joined (below); upstream's `commit` input and leftover-install check kept. The merge brought three journey files that no leg listed, so they would never have run: added legs damaged-checkout, elevated-attach and old-gateway (13 legs, 13 files). Residual: the budgets of the new legs are estimates from their install counts, not measured. An upgrade-path pull request now starts 13 Windows runners instead of 10.
- `.github/workflows/windows-venv-e2e.yml`: fork windows-latest kept; upstream's `commit` input kept. Residual: none.
- `.github/workflows/deploy-site.yml`: fork runner variable and ceiling kept on both jobs. Residual: none.
- `.github/workflows/e2e-desktop-core.yml`: concurrency joined; fork runner variable and ceiling kept. Residual: none.
- `.github/workflows/e2e-desktop-update.yml`: concurrency joined; fork runner variable and ceiling kept. Residual: none.
- `.github/workflows/lockfile-diff.yml`: concurrency joined; fork runner variable and ceiling kept. Residual: none.
- `.github/workflows/nix.yml`: fork runner and its one retry on a fetch failure kept; both `nix flake check` calls now use upstream's `env.CANDIDATE_COMMIT` instead of `github.sha`, so the retry tests the same commit. Outside the markers: `detect` back to ubuntu-latest. Residual: none.
- `.github/workflows/plugin-catalog-ci.yml`: fork draft guard and ubuntu-latest kept on both jobs; upstream's new validation steps are in. Residual: none.
- `.github/workflows/rust-tests.yml`: concurrency joined; fork ci-priv routing kept. Residual: none.
- `.github/workflows/skills-index.yml`: fork runner variable kept on both jobs; `build-index` keeps upstream's timeout. Residual: none.
- `.github/workflows/uv-lockfile-check.yml`: concurrency joined; fork plumbing variable kept. Residual: none.
- `.github/workflows/e2e-desktop.yml`: concurrency joined; fork ci-priv routing kept; the visual-diff upload takes upstream's condition (also runs for a stable commit) and the fork's v7.0.2 pin. Residual: none.
- `.github/workflows/js-autofix.yml`: fork side: runner variable, and the fleet App token minted before the only checkout in `apply-patch`. Upstream's extra checkout before the token is left out, because it would leave the job token in the git config. Residual: none.
- `.github/workflows/sandbox-image.yml`: fork `docker/*` action pins kept; upstream's builder actions exist for Blacksmith hosts. Outside the markers: the four matrix rows use ubuntu-latest and ubuntu-24.04-arm. The fork tip still had upstream's 32-core labels there, harmless only because the jobs are limited to the upstream repository. Residual: none.
- `.github/workflows/bootstrap-installer.yml`: both inputs kept (`hosted_os` and `commit`); concurrency joined; fork runner lines and the `hosted_os` condition kept. Residual: the caller must pass both inputs (followup).
- `.github/workflows/docker-lint.yml`: concurrency joined; fork v3.5.0 hadolint pins with upstream's step names. Upstream folded shellcheck into the hadolint job (c098e0b80c) and renamed it `lint-docker-and-shell`. The fork's two jobs stay: hadolint needs docker (ci-priv or hosted), shellcheck runs on the pool, and two fork tests name the `hadolint` job. The shellcheck checkout gains upstream's `ref: inputs.commit`, which the merge had not added. Residual: none.
- `.github/workflows/desktop-bundled-release.yml`: fork Windows and Linux labels and azure/login v3.1.0 pins with upstream's new `skip-signed` conditions. `stable-store` takes upstream's new shape (runs beside `stable-publish`, `skip-store`, not a release gate) on windows-latest. Outside the markers: 16 jobs back to ubuntu-24.04 or ubuntu-24.04-arm. The fork's R2 skip step survived. Upstream's removal of the Intel Mac jobs accepted. Residual: none seen.
- `.github/workflows/docker.yml`: fork labels and `docker/*` pins at all eight builder steps; the draft guard on `merge` joined with upstream's comment. Upstream's CANDIDATE_COMMIT threading and pinned Python are in. Outside the markers: `mode`, `detect` and `release-phase-gate` back to ubuntu-latest. Residual: none.

## Registry features

None in this lane. No moved functions, no extra edits, no files to restore from the fork.

## Workflows new to the fork

None among this lane's files. Seven new workflow files arrive in the slice: blob-size-check, catalog-tests, docs-search-monitor, prompt-surface-diff, remote-backends and windows-desktop-attach-e2e merged clean (followups below); ci-review-comment.yml is a conflict in lane 18.

## Followups

- FOLLOWUP: .github/workflows/ci.yaml (lane 18) must pass both `hosted_os` and `commit` to bootstrap-installer.yml. All other callees in this lane accept `commit`.
- FOLLOWUP: .github/workflows/archive-inputs.yml needs `archive-inputs` back to ubuntu-24.04 (merged clean with a Blacksmith label).
- FOLLOWUP: .github/workflows/bootstrap-installer-build.yml needs `windows-x64` back to windows-latest and `macos-arm64` back to macos-latest (merged clean with Blacksmith labels).
- FOLLOWUP: .github/workflows/canary-release.yml needs `tag` and `prune` back to ubuntu-24.04 (merged clean with Blacksmith labels).
- FOLLOWUP: .github/workflows/install-e2e-macos-run.yml needs line 104 (`runner:`) and `gui-e2e` (line 115) back to macos-latest (merged clean with Blacksmith labels). `bundled-e2e` is macos-15 because upstream dropped Intel.
- FOLLOWUP: .github/workflows/install-e2e-red.yml needs `track` back to ubuntu-latest (merged clean with a Blacksmith label).
- FOLLOWUP: .github/workflows/skills-index-freshness.yml needs `check-freshness` back to ubuntu-latest and the new job `check-catalog-cors` on ubuntu-latest (merged clean with Blacksmith labels).
- FOLLOWUP: .github/workflows/stable-release.yml needs `admit`, `transitions-darwin-arm64`, `transitions-win32`, `candidate-manifest`, `bootstrap-version`, `acceptance` and `publication` back to ubuntu-24.04 (merged clean with Blacksmith labels). `complete` is now ubuntu-latest, was ubuntu-24.04; upstream moved it to a hosted runner on purpose.
- FOLLOWUP: .github/workflows/blob-size-check.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes its job and its `needs` entry from ci.yaml.
- FOLLOWUP: .github/workflows/catalog-tests.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes its job and its `needs` entry from ci.yaml.
- FOLLOWUP: .github/workflows/prompt-surface-diff.yml is new and call-only on a Blacksmith label. R5: runner variable, add workflow_dispatch, and lane 18 removes its job and its `needs` entry from ci.yaml.
- FOLLOWUP: .github/workflows/remote-backends.yml is new and call-only on a Blacksmith label. R5: a runner variable whose pool has docker (check its steps; ci-priv is the class with a docker daemon), add workflow_dispatch, and lane 18 removes its job and its `needs` entry from ci.yaml.
- FOLLOWUP: .github/workflows/docs-search-monitor.yml is new, on ubuntu-latest, and starts itself (`schedule`, `workflow_run`). R5: keep workflow_dispatch only. Its job is limited to the upstream repository, but the public-trigger lint reads triggers, not conditions.
- FOLLOWUP: .github/workflows/windows-desktop-attach-e2e.yml is new, starts on `push` to wine2e-desktop/** and names a Blacksmith Windows label. R5: workflow_dispatch only, windows-latest.
- FOLLOWUP: clean-merged files that name a hosted label unchanged from the fork tip, no edit needed: attribution-merge-group.yml, cancel-superseded-pr-ci.yml, ci-local.yaml, ci-placement-probe.yml, fork-canary-lane.yml, install-e2e-windows-run.yml, override-lint.yml, regression-test-lint.yml, windows-bundle-sdk.yml; and as the fallback of a runner variable: flake-quarantine-digest.yml, fleet-ci-fail-alert.yml, fleet-sast.yml, fleet-secret-scan.yml, review-labels.yml, router-core-lints.yml, vault-page-target.yml, warm-selfhosted-cache.yml.
- FOLLOWUP: .github/workflows/stable-release-publication.yml `reconcile` moved from ubuntu-24.04 to ubuntu-latest in a clean merge (upstream's manifest-list fix). Either label works here; no edit proposed.
- FOLLOWUP: tests/ci/test_stable_release_commit_threading.py checks only checkouts whose action name starts with `actions/checkout`, so it skips every `useblacksmith/checkout` step and passes without looking at them. I checked this lane's files for both names; the test should accept both.
- FOLLOWUP: at assembly, once ci.yaml, tests.yml and js-tests.yml have no markers, run scripts/ci_runner_label_lint.py and scripts/lints/public-workflow-allowlist-lint.py. The label lint accepts Blacksmith Ubuntu labels, so also search for `blacksmith-[0-9]`.

## Operator decisions

- OPERATOR-DECISION: R5 says no hosted label, but the fork tip itself runs these jobs on literal hosted labels with no variable. I put back the fork's exact value and did not invent a variable, because a variable could move signing and publishing jobs onto our own hosts. Files: desktop-bundled-release.yml, desktop-bundle-smoke.yml, docker.yml, install-e2e.yml, live-providers.yml, nix.yml, plugin-catalog-ci.yml, pm-bundle.yml, sandbox-image.yml, termux-verify.yml, bootstrap-installer.yml (`windows`), windows-install-update-e2e.yml, windows-venv-e2e.yml. Two of them can run on a pull request: bootstrap-installer.yml (behind `hosted_os`) and windows-install-update-e2e.yml (narrow upgrade path list). The others start by hand or from a release. Proposed: accept as is.
- OPERATOR-DECISION: upstream replaced `actions/checkout` with `useblacksmith/checkout` (pinned to 25227e61ff9d) in most workflows, and this lane keeps that. Its source takes the ordinary checkout path when BLACKSMITH_VM_ID is unset, and the fork's tests.yml already uses the same action at another pin. It does put a third-party action in jobs that hold release-signing and Docker Hub secrets. Proposed: keep for this slice.

## Checks

- Markers: 0 of the four tokens in the 30 files.
- YAML: all 30 parse with a loader that rejects duplicate keys (0 found). Every `needs`, `needs.<job>` and `inputs.<name>` reference resolves. Calls to other local workflows pass only inputs the callee has, where the callee had no markers.
- Runner labels: 0 `blacksmith-<n>` or `-32-core` labels left outside comments. `ci_runner_label_lint.py` on the fork tip with these 30 files laid over it: `66 workflows, 0 unservable label reference(s)`.
- Self-starting triggers: `public-workflow-allowlist-lint.py` on the same tree: `0 finding(s)`. No file in this lane starts by itself.
- Line survival: every line the fork added since the merge-base is present, except the concurrency, nix and leg-count lines rewritten above. Every line upstream added is present, except runner labels, the Blacksmith docker actions, the docker-lint job name and those same rewritten lines.
- Concurrency: evaluated the nine joined expressions for a main push, a commit run and a branch push; all behave as described above.
- Checkouts: in every file with a `commit` input, every checkout step uses it.
- actionlint 1.7.7: no finding on a line I wrote. It does not know YAML anchors or `cache-mode`, both upstream's, and it counts 11 manual inputs in desktop-bundled-release.yml against an old limit of 10; that input list is upstream's, unedited. On this branch alone it also reports `commit` as unknown in the three install-e2e run workflows, because upstream's copies of those merged clean and are not in this commit; in the staged merge they matched.
- Test files: none in this lane, and no pytest run. I called the check functions of test_ci_priv_routing, test_windows_install_update_legs, test_js_autofix_workflow, test_plumbing_runner_routing and test_main_push_concurrency directly on the overlay tree, only for this lane's workflows where the check is per workflow; all passed. The other workflows there were the fork tip's, so run the files again at assembly.
- Not run: no workflow was started on GitHub.
