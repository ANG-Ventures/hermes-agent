# Lane 46 (ci-release), parity slice 3, card t_f2ea1fa0

Base 3307790714c3, upstream 8868ca718caa. The staged merge gave the brief's fingerprint cfc9b604...b7cdb (git 2.53.0).
All 20 lane files are resolved, 12 lane-table workflows edited, 3 unowned test files edited, 1 fork test deleted. No workflow here has run on GitHub.

Rules applied to every workflow: no Blacksmith or paid larger-runner label (R5), the fork's action pins, and no self-trigger (t_868e850a). `useblacksmith/checkout` stays, pinned to its sha (R5).

## Resolved files

| File | Choice | What and why | Residual risk |
|---|---|---|---|
| .github/workflows/docker.yml | both | Upstream's graph (mode, build, publish and the staged release path; its `detect` job is gone, as upstream removed it). Fork put back: dispatch and call only, draft guard, merge_group cancel, hosted x64 and arm64 runners, stock docker build actions, 2 day retention for image tars. | Hosted builds have no shared layer disk, so they are slower than upstream's. |
| .github/workflows/desktop-bundled-release.yml | both | Upstream's split graph: publishing, the Store, the Linux builds and the win32 bundle moved to the desktop-release-*.yml files. Fork put back: the R2 probe and its two skips, hosted runners, the MACOS_BUILD_RUNNER variable. The probe now matches the new canary tag form (`canary.` prefix). | Not run on GitHub. |
| .github/workflows/stable-release.yml | theirs + fork pins | The fork's only deltas were action pins and runner labels. | Not run on GitHub. |
| .github/workflows/sandbox-image.yml | both | Upstream's jobs; fork's dispatch-only trigger, draft guard, hosted runners, stock docker actions. | Same layer-disk cost as docker.yml. |
| .github/workflows/windows-install-update-e2e.yml | both | Upstream's planned matrix (one job per journey) replaces the fork's hand-written leg list. Fork put back: windows-latest, 74 min job wall, 3600 s file limit, 3900 s idle limit, never cancel on main, 7 day retention. The `plan` job takes the plumbing runner variable, because ci.yaml reaches it. | The 3600 s limit is twice the slowest leg measured on the fork's old layout; the crash-cell journeys were not timed on this runner. |
| .github/workflows/install-e2e.yml | both | Upstream's jobs. Fork put back: dispatch-only, draft guards, no bundle job on a pull request, hosted runners, 2 day retention. The fork's tag fetch step became `git remote set-url origin <upstream>` before the pick, because pick_tags.py now lists tags on `origin`; it is skipped when exclude-ref is set. | The set-url step has not run on GitHub and no test covers it. |
| .github/workflows/install-e2e-macos-run.yml | both | Upstream moved the bundled leg to install-e2e-macos-bundled.yml; the fork's evidence policy went with it. Kept here: upstream tag fetch (now v*), evidence trim, 7 day retention. | none known |
| .github/workflows/install-e2e-windows-run.yml | both | Same as the macOS file. | none known |
| .github/workflows/bootstrap-installer-build.yml | theirs + fork deltas | Hosted runners, fork pins, 7 day retention. | none known |
| .github/workflows/desktop-bundle-smoke.yml | both | Upstream folded macos, windows and validate into one job; the fork's hosted runners went into its runner expression, 3 day retention kept. | none known |
| .github/workflows/stable-release-publication.yml | both | Upstream's text; the fork's workflow_run trigger stays removed. | Publication reruns are by hand on the fork, as before. |
| .github/workflows/canary-release.yml | both | Upstream now starts the canary as a Stable Release run, so the fork's green skip without an R2 bucket had to move here: new job `r2`, and the tag step is skipped on its output. Schedule stays removed. | See OPERATOR-DECISION 1. |
| .github/workflows/deploy-site.yml | both | Upstream's apps/docs build (R3-9). Fork put back: dispatch-only, CI_RUNNER_LABELS, 360 min ceilings. | none known |
| .github/workflows/install-e2e-red.yml | theirs + trigger | The workflow_run trigger stays removed. | none known |
| .github/workflows/pm-bundle.yml | theirs + fork deltas | Dispatch and call only, draft guard, hosted runners, pins. | none known |
| .github/workflows/windows-bundle-sdk.yml | theirs + fork deltas | Dispatch-only, draft guard, hosted x64 and arm64 runners. | none known |
| tests/ci/test_update_ci_routing.py | both | Upstream's replay harness with the fork's routing: E2E lanes run on path-gated PRs and on main, the narrow upgrade list (slice 1 ruling 9), no e2e-desktop-perf in ci.yaml. The win-arm64 test became test_os_unit_lanes_are_path_gated_on_prs_and_always_run_on_push_and_release, because the fork has no os-tests-win-arm64 job. | none known |
| tests/ci/test_stable_release_commit_threading.py | both | Upstream's list plus the five fork reference rows for tests.yml (lane 47 asked for the ci-executed-sha row; it is there). | none known |
| tests/ci/test_stable_release_graph.py | both | Upstream's tests; the fork's dispatch-only branch for publication kept. test_an_advisory_ci_job_can_never_fail_a_release dropped: ci.yaml on the fork does not call desktop-perf, so the aggregation test is now strict with no exemption. | none known |
| tests/ci/test_windows_update_crash_oracles.py | theirs | test_orphan_marker_guard_fires_once_the_fix_lands went with upstream's removal. | none known |

## Extra edits

From the lane table:

- .github/workflows/canary-e2e.yml: runner labels.
- .github/workflows/deploy-docs-vercel.yml: push trigger removed; CI_RUNNER_LABELS.
- .github/workflows/desktop-deps-warm.yml: schedule and push removed; hosted runners.
- .github/workflows/desktop-perf.yml: hosted runner; header comment says it is started by hand only.
- .github/workflows/desktop-release-linux.yml: hosted runners and pins.
- .github/workflows/desktop-release-publish.yml: hosted runners and pins.
- .github/workflows/desktop-release-win32-bundle.yml: hosted runner and pins.
- .github/workflows/docker-preview.yml: comment trigger removed, dispatch-only; ubuntu-24.04 for every job; stock buildx.
- .github/workflows/install-e2e-macos-bundled.yml: evidence trim and 7 day retention, moved from install-e2e-macos-run.yml; macos-15 (MACOS_E2E_RUNNER still overrides).
- .github/workflows/install-e2e-run.yml: upstream tag fetch now v*; evidence trim, retention and pins.
- .github/workflows/install-e2e-windows-bundled.yml: evidence trim and 7 day retention, moved from install-e2e-windows-run.yml.
- .github/workflows/sign-pm-inputs.yml: push trigger removed.

Owned by no lane, taken from the staged merge because this lane's workflow edits change what they test:

- tests/ci/test_termux_input_archive.py: the canary dispatch uses the new tag form; new test test_canary_release_tags_nothing_when_r2_is_not_provisioned.
- tests/ci/test_cache_write_scopes.py: the shared layer disk test became test_image_builds_use_the_stock_buildx_action.
- tests/ci/docker_preview/test_preview_workflow.py: fork pins, ubuntu-24.04 for every job, dispatch-only trigger.

## Deleted

- tests/ci/test_windows_install_update_legs.py (fork-only, unowned): it checked the hand-written leg list that upstream's planned matrix replaces. test_update_ci_routing.py::test_windows_install_update_runs_every_journey_file now proves every journey file runs.

## Registry features

None listed for this lane.

## Fork behaviour carried, and its test

- No self-triggers: scripts/lints/public-workflow-allowlist-lint.py; for docker-preview also test_only_a_hand_dispatch_starts_the_workflow.
- Runner labels: scripts/ci_runner_label_lint.py; for the `plan` job test_ci_graph_has_no_literal_hosted_linux_runner (red before this lane's fix, green after).
- Green skip without R2: test_canary_build_skips_green_when_r2_is_not_provisioned and test_canary_release_tags_nothing_when_r2_is_not_provisioned.
- Stock buildx: test_image_builds_use_the_stock_buildx_action.
- Routing of E2E, upgrade and OS lanes: test_update_ci_routing.py.

I did not revert each behaviour to watch its test fail; only the `plan` job and e2e-desktop-perf reds were seen before their fixes.

NO-GUARD: evidence trim and the retention days in the install-e2e files.
NO-GUARD: the CI_RUN_ON_DRAFTS draft guard on these workflows.
NO-GUARD: reading release tags from upstream in install-e2e.yml and the three run workflows.
NO-GUARD: the 74 min, 3600 s and 3900 s limits and the never-cancel group on main in windows-install-update-e2e.yml.
NO-GUARD: the 360 min ceilings in deploy-site.yml.

## Follow-ups

FOLLOWUP: .github/workflows/tests.yml (lane 47), job e2e-upgrade, step "Fetch upstream release tags": replace '+refs/tags/v20*:refs/tags/v20*' with '+refs/tags/v*:refs/tags/v*'. Upstream's release tags are now vX.Y.Z, so v20* stops at the last dated tag. Still v20* in lane 47's final branch 3a6ebb5f1f22 (line 952).
FOLLOWUP: .github/workflows/README.md (lane 47), job tree (line 43), lane table (line 254), checks table (line 287), workflow table (line 870): optional: these four lines still say ci.yaml calls desktop-perf.yml. The fork note at the top of the file already corrects it.

## Operator decisions

OPERATOR-DECISION 1: canary-release.yml has a new fork job `r2`. With no R2 value in release-signing, no canary tag is cut and the run ends green. This keeps the fork's current green skip; without it every canary would fail at the archive step.
OPERATOR-DECISION 2: docker-preview.yml does nothing on the fork while it is dispatch-only, because a hand dispatch carries no comment and its first job refuses it. Kept for structure; deleting it is the other choice.

## Tests

Tree: the staged merge, every other lane's files filled by the brief's scaffold, then the final branches of lane 24 (a1cd08183f66) and lane 47 (3a6ebb5f1f22) laid over, then this lane's files. Host msa2-4, one file at a time through the test gate (--local), sandboxed HOME, HERMES_HOME unset, Python 3.14.

| Test file | Result |
|---|---|
| test_cache_write_scopes | 12 passed |
| test_canary_download_publication | 3 passed |
| test_canary_e2e | 13 passed |
| test_channel_build_publication | 12 passed |
| test_check_ci_budgets | 7 passed |
| test_ci_concurrency_cancel | 7 passed |
| test_classify_changes | 469 passed |
| test_clean_worktree_check | 9 passed |
| test_combined_check_jobs | 2 passed |
| test_commit_claim_trust_boundary | 52 passed |
| test_desktop_bundle_smoke | 19 passed |
| test_desktop_release_commit_admission | 3 passed |
| test_desktop_release_tag_admission | 8 passed |
| test_detect_changes_event_scoping | 197 passed |
| test_docker_release_concurrency | 3 passed |
| test_docs_site_checks_workflow | 1 failed, 3 passed |
| test_e2e_desktop_core_sharding | 6 passed |
| test_evaluate_needs | 32 passed |
| test_install_e2e_bundle_inputs | 10 passed |
| test_install_e2e_leg_retry | 6 passed |
| test_install_e2e_macos_arch | 4 passed |
| test_install_e2e_pick_releases | 2 passed |
| test_install_e2e_tested_commit | 4 passed |
| test_install_e2e_trusted_inputs | 3 passed |
| test_linux_desktop_builds | 21 passed |
| test_linux_x64_userland | 6 passed |
| test_main_push_concurrency_and_selfhosted_cache | 32 passed |
| test_msix_launch_runners | 4 passed |
| test_plumbing_runner_routing | 29 passed |
| test_preview_workflow | 259 passed |
| test_protected_canary_publication | 9 passed |
| test_required_results | 97 passed |
| test_runner_label_lint | 9 passed |
| test_stable_release_commit_threading | 8 passed |
| test_stable_release_graph | 149 passed |
| test_termux_input_archive | 5 passed |
| test_trusted_gate_ref | 10 passed |
| test_update_ci_routing | 116 passed |
| test_update_transitive_routing | 8 passed |
| test_uv_python_install_retried | 2 passed |
| test_windows_update_crash_oracles | 37 passed |
| test_workflow_job_graph | 2 passed |

Red left: test_docs_site_checks_workflow, 1 failed. The host's just 1.45.0 does not know the justfile's `default-list` setting. Host tool, not the merge.
Reds seen on the way and cleared by the host's PATH, not by an edit: test_commit_claim_trust_boundary needs `python`; test_channel_build_publication, test_install_e2e_macos_arch and test_protected_canary_publication need `node`.
PyYAML was installed by hand in this test environment, because the scaffold has upstream's pyproject.toml. Lane 02's branch keeps the fork's test pin; uv.lock is regenerated at assembly.
Not run here: the tests outside tests/ci that name these workflows. An earlier run on another host had more green files on an older scaffold; those are not counted.

Lints on the same tree: ci_runner_label_lint 77 workflows, 0 findings; public-workflow-allowlist-lint 0 findings.

## Checks

Conflict markers (all four tokens), YAML parse (duplicate keys refused), Python compile, duplicate names, and names against both sides. For workflows a name is a trigger, a job or a step. BAD 0 means no marker and no duplicate. Every name under `fork-only gone` was in the merge base and removed upstream, except the fork's tag fetch step in install-e2e.yml (replaced) and the two trim steps (moved to the bundled files).

```
.github/workflows/docker.yml: markers 0, dup [], names 62
   fork-only gone: ['detect/Decide whether to build', 'detect/Detect affected areas', 'detect/useblacksmith/checkout', 'job:detect', 'merge/Set up Docker Buildx (retry)', 'release-publish-manifest/Set up Docker Buildx (retry)']
   upstream-only gone: ['on:pull_request', 'on:push']
   common gone: []  new: []
.github/workflows/desktop-bundled-release.yml: markers 0, dup [], names 245
   fork-only gone: ['build-linux-arm64/Disabled', 'build-linux-x64/Disabled', 'builds-pending/Render the placeholder', 'builds-pending/useblacksmith/checkout', 'builds-table/Preserve release success gate', 'builds-table/Render', 'builds-table/useblacksmith/checkout', 'commit-builds-summary/Publish the post-build commit receipt', 'commit-builds-summary/Return to the trusted receipt controller', 'job:build-linux-arm64', 'job:build-linux-x64', 'job:builds-pending', 'job:builds-table', 'job:publish-canary', 'job:publish-darwin-updater', 'job:publish-win32-updater', 'job:stable-publish', 'job:stable-store', 'publish-canary/./.github/actions/setup-pm', 'publish-canary/Publish the admitted canary and advance its protected head', 'publish-canary/Set up the native identity reader', 'publish-canary/useblacksmith/checkout', 'publish-darwin-updater/./.github/actions/setup-pm', 'publish-darwin-updater/Assert the arm64 feed is present', 'publish-darwin-updater/Finalize the macOS updater feeds', 'publish-darwin-updater/Retrieve macOS feed inputs from R2', 'publish-darwin-updater/useblacksmith/checkout', 'publish-win32-updater/./.github/actions/setup-pm', 'publish-win32-updater/Publish identical tested bytes without rebuilding', 'publish-win32-updater/Retrieve the tested universal bundle', 'publish-win32-updater/useblacksmith/checkout', 'stable-publish/./.github/actions/setup-pm', 'stable-publish/python -m scripts.bundles.rele', 'stable-publish/useblacksmith/checkout', 'stable-store/./.github/actions/setup-pm', 'stable-store/Name the Store package for a manual upload', 'stable-store/Retrieve the exact Store candidate', 'stable-store/Submit without rebuilding', 'stable-store/microsoft/microsoft-store-apppublisher', 'stable-store/useblacksmith/checkout', 'termux-deb/Assemble the .deb', 'termux-deb/Build CPython into the payload', 'termux-deb/Build node into the payload', 'termux-deb/Build the wheelhouse', 'termux-deb/Derive the channel from the tag', 'termux-deb/Ensure the derived builder image (toolchain pre-baked)', 'termux-deb/Preserve and retrieve pinned inputs', 'termux-deb/Read the termux-docker digest pin', 'termux-deb/Restore the CPython + node + uv payload builds', 'termux-deb/Restore the wheelhouse', 'termux-deb/Retrieve the previous published Termux package from R2', 'termux-deb/Save the payload builds', 'termux-deb/Save the wheelhouse', 'termux-deb/Set up the locked build toolchain', 'termux-deb/Stage the APT repo and publish to R2', 'termux-deb/Stage the commit-build deb to R2', 'termux-deb/Stage the remaining CLI runtime tools', 'termux-deb/Stage the runtime libs into the payload', 'termux-deb/Stage uv into the payload', 'termux-deb/Write the APT signing key', 'termux-deb/useblacksmith/checkout']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/stable-release.yml: markers 0, dup [], names 105
   fork-only gone: ['acceptance/python -m scripts.releases.sta', 'complete/actions/checkout', 'complete/python -m scripts.releases.sta', 'publication/python -m scripts.releases.sta']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/sandbox-image.yml: markers 0, dup [], names 18
   fork-only gone: []
   upstream-only gone: ['on:pull_request', 'on:schedule', 'on:workflow_run']
   common gone: []  new: []
.github/workflows/windows-install-update-e2e.yml: markers 0, dup [], names 15
   fork-only gone: []
   upstream-only gone: ['on:push']
   common gone: []  new: []
.github/workflows/install-e2e.yml: markers 0, dup [], names 39
   fork-only gone: ['bundle-inputs/actions/checkout', 'generate-matrix/actions/checkout', 'leg-player/actions/checkout', 'pick-releases/Fetch upstream release tags', 'pick-releases/actions/checkout', 'report/actions/checkout']
   upstream-only gone: []
   common gone: []  new: ['pick-releases/Read release tags from upstream']
tests/ci/test_update_ci_routing.py: markers 0, dup [], names 56
   fork-only gone: ['test_sibling_allowance_expires_once_its_consumer_is_in_the_tree', 'test_sibling_pr_allowance_admits_only_named_pending_consumers']
   upstream-only gone: ['test_build_scripts_the_update_runs_start_the_upgrade_suite', 'test_gateway_status_routing_names_the_stamp_not_its_prefix_siblings', 'test_pr_desktop_core_deflake_runs_only_for_pr_touched_core_specs_and_never_on_push_or_release', 'test_pull_requests_and_main_pushes_never_run_e2e', 'test_windows_arm64_is_path_gated_on_prs_and_fails_open_on_push_and_release']
   common gone: []  new: ['test_desktop_core_deflake_runs_only_for_pr_touched_core_specs_and_never_on_push_or_release', 'test_os_unit_lanes_are_path_gated_on_prs_and_always_run_on_push_and_release', 'test_os_unit_lanes_are_path_gated_on_prs_and_always_run_on_push_and_release.os_tests']
.github/workflows/install-e2e-macos-run.yml: markers 0, dup [], names 19
   fork-only gone: ['bundled-e2e/Build artifact name', 'bundled-e2e/Install OLD signed bundle (${{ inputs.install-ref }})', 'bundled-e2e/Install locked chat driver dependencies', 'bundled-e2e/Reject an unsupported bundle architecture', 'bundled-e2e/Remux recording for browser playback', 'bundled-e2e/Set up driver tools only', 'bundled-e2e/Start screen recording', 'bundled-e2e/Stop screen recording', 'bundled-e2e/Trim evidence on success (keep the recording only for a failed leg)', 'bundled-e2e/Update to NEW via About -> Update now (${{ inputs.bundle-arch }})', 'bundled-e2e/Upload logs', 'bundled-e2e/actions/checkout', 'gui-e2e/Install ${{ inputs.install-ref }} via Hermes-Setup.dmg', 'gui-e2e/Stage serve repo (main -> ${{ inputs.install-ref }})', 'gui-e2e/Update ${{ inputs.install-ref }} -> ${{ inputs.update-ref }} (${{ inputs.update-method }})', 'job:bundled-e2e', 'job:e2e']
   upstream-only gone: []
   common gone: []  new: []
tests/ci/test_stable_release_commit_threading.py: markers 0, dup [], names 12
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/bootstrap-installer-build.yml: markers 0, dup [], names 22
   fork-only gone: ['macos-arm64/actions/setup-node', 'windows-x64/actions/setup-node']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/desktop-bundle-smoke.yml: markers 0, dup [], names 17
   fork-only gone: ['job:macos', 'job:validate', 'job:windows', 'macos/Fetch one exact downloadable artifact', 'macos/Install and chat on Windows', 'macos/Install and chat on macOS', 'macos/Install locked chat driver dependencies', 'macos/Isolate smoke paths', 'macos/Record smoke step outcomes', 'macos/Set up driver tools only', 'macos/Start screen recording', 'macos/Stop screen recording', 'macos/Upload smoke diagnostics', 'macos/useblacksmith/checkout', 'validate/Reject empty or unsupported native smoke jobs', 'windows/Fetch one exact downloadable artifact', 'windows/Install and chat on Windows', 'windows/Install and chat on macOS', 'windows/Install locked chat driver dependencies', 'windows/Isolate smoke paths', 'windows/Record smoke step outcomes', 'windows/Set up driver tools only', 'windows/Start screen recording', 'windows/Stop screen recording', 'windows/Upload smoke diagnostics', 'windows/useblacksmith/checkout']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/install-e2e-windows-run.yml: markers 0, dup [], names 18
   fork-only gone: ['bundled-e2e/Install locked chat driver dependencies', 'bundled-e2e/Install, update and observe native relaunch', 'bundled-e2e/Set up driver tools only', 'bundled-e2e/Start recording', 'bundled-e2e/Stop recording', 'bundled-e2e/Trim evidence on success (keep the recording only for a failed leg)', 'bundled-e2e/Upload native acceptance evidence', 'bundled-e2e/Verify native helpers', 'bundled-e2e/actions/checkout', 'e2e/Install ${{ inputs.install-ref }} (${{ inputs.install-method }})', 'e2e/Stage serve repo (main -> ${{ inputs.install-ref }})', 'e2e/Update ${{ inputs.install-ref }} -> ${{ inputs.update-ref }} (${{ inputs.update-method }})', 'e2e/Verify install stamps describe the updated checkout', 'job:bundled-e2e']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/stable-release-publication.yml: markers 0, dup [], names 9
   fork-only gone: ['reconcile/actions/checkout']
   upstream-only gone: ['on:workflow_run']
   common gone: []  new: []
tests/ci/test_stable_release_graph.py: markers 0, dup [], names 41
   fork-only gone: ['test_all_applicable_ci_jobs_are_aggregated_and_desktop_e2e_stays_deferred']
   upstream-only gone: ['test_an_advisory_ci_job_can_never_fail_a_release']
   common gone: []  new: []
tests/ci/test_windows_update_crash_oracles.py: markers 0, dup [], names 37
   fork-only gone: ['test_orphan_marker_guard_fires_once_the_fix_lands']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/canary-release.yml: markers 0, dup [], names 11
   fork-only gone: []
   upstream-only gone: ['on:schedule']
   common gone: []  new: ['job:r2', 'r2/r2']
.github/workflows/deploy-site.yml: markers 0, dup [], names 34
   fork-only gone: ['deploy-docs/Build Docusaurus', 'deploy-docs/Extract plugin catalog for the Plugins page', 'deploy-docs/Extract skill metadata for dashboard', 'deploy-docs/Regenerate per-skill docs pages + catalogs', 'deploy-docs/Reuse plugin GitHub stars (no API calls)']
   upstream-only gone: ['on:push', 'on:release']
   common gone: []  new: []
.github/workflows/install-e2e-red.yml: markers 0, dup [], names 4
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/pm-bundle.yml: markers 0, dup [], names 11
   fork-only gone: []
   upstream-only gone: ['on:pull_request']
   common gone: []  new: []
.github/workflows/windows-bundle-sdk.yml: markers 0, dup [], names 6
   fork-only gone: []
   upstream-only gone: ['on:pull_request']
   common gone: []  new: []
.github/workflows/canary-e2e.yml: markers 0, dup [], names 7
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/deploy-docs-vercel.yml: markers 0, dup [], names 8
   fork-only gone: []
   upstream-only gone: ['on:push']
   common gone: []  new: []
.github/workflows/desktop-deps-warm.yml: markers 0, dup [], names 9
   fork-only gone: []
   upstream-only gone: ['on:push', 'on:schedule']
   common gone: []  new: []
.github/workflows/desktop-perf.yml: markers 0, dup [], names 14
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/desktop-release-linux.yml: markers 0, dup [], names 34
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/desktop-release-publish.yml: markers 0, dup [], names 18
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/desktop-release-win32-bundle.yml: markers 0, dup [], names 16
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/docker-preview.yml: markers 0, dup [], names 49
   fork-only gone: []
   upstream-only gone: ['on:issue_comment']
   common gone: []  new: ['on:workflow_dispatch']
.github/workflows/install-e2e-macos-bundled.yml: markers 0, dup [], names 16
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: ['bundled-e2e/Trim evidence on success (keep the recording only for a failed leg)']
.github/workflows/install-e2e-run.yml: markers 0, dup [], names 16
   fork-only gone: ['e2e/actions/checkout']
   upstream-only gone: []
   common gone: []  new: []
.github/workflows/install-e2e-windows-bundled.yml: markers 0, dup [], names 13
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: ['bundled-e2e/Trim evidence on success (keep the recording only for a failed leg)']
.github/workflows/sign-pm-inputs.yml: markers 0, dup [], names 18
   fork-only gone: []
   upstream-only gone: ['on:push']
   common gone: []  new: []
tests/ci/test_termux_input_archive.py: markers 0, dup [], names 8
   fork-only gone: []
   upstream-only gone: []
   common gone: []  new: ['test_canary_release_tags_nothing_when_r2_is_not_provisioned']
tests/ci/test_cache_write_scopes.py: markers 0, dup [], names 10
   fork-only gone: []
   upstream-only gone: ['test_image_builds_share_one_layer_disk_per_image_across_events']
   common gone: []  new: ['test_image_builds_use_the_stock_buildx_action']
tests/ci/docker_preview/test_preview_workflow.py: markers 0, dup [], names 72
   fork-only gone: []
   upstream-only gone: ['test_only_a_newly_created_comment_starts_the_workflow', 'test_pr_code_is_built_only_on_the_blacksmith_runner']
   common gone: []  new: ['test_every_job_runs_on_a_throwaway_hosted_runner', 'test_only_a_hand_dispatch_starts_the_workflow']
BAD 0
```
