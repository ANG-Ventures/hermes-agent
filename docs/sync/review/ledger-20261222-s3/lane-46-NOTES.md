# Lane 46 WIP notes (t_f2ea1fa0), parked by the operator 2026-12-23. NOT the deliverable.

Fingerprint matched (cfc9b604..., git 2.53.0). Delete this file and lane-46-wip/ from the final commit.

## Done
- All 20 lane files resolved: 0 hunks left. All 12 extra-edit workflows edited. These files are the current state.
- Deleted tests/ci/test_windows_install_update_legs.py (fork-only, unowned): upstream's plan job replaces the fork's leg list; test_update_ci_routing.py::test_windows_install_update_runs_every_journey_file covers it.
- lane-46-wip/*.py are the scripts that made the edits (order: resolve, step2, step3, step4, tests); for reference only.

## Choices to put in the ledger
- Runner labels: the fork's hosted labels everywhere; the CI_RUNNER_LABELS variable in deploy-site and deploy-docs-vercel. Variables MACOS_BUILD_RUNNER and MACOS_E2E_RUNNER kept, fallback macos-15.
- Self-triggers removed (dispatch or call only): sandbox-image, deploy-docs-vercel, desktop-deps-warm, sign-pm-inputs, docker-preview (a hand dispatch has no comment, so it does nothing).
- Fork action pins applied in all lane and extra files; docker builder steps use docker/setup-buildx-action, without the Blacksmith cache-key.
- windows-install-update-e2e: upstream's planned matrix, windows-latest, file timeout 3600 s, idle 3900 s, job 74 min.
- Evidence policy (t_fccbe101) carried to install-e2e-macos-bundled and install-e2e-windows-bundled. I have not looked for a test that guards it (else NO-GUARD).
- install-e2e pick-releases: pick_tags.py now lists tags on `origin`, so the fork's fetch step became `git remote set-url origin <upstream>` just before the pick, skipped when exclude-ref is set. The three run workflows fetch refs/tags/v* (was v20*). Not run on GitHub.
- R2 not provisioned: canaries now start in canary-release.yml, so a new `r2` job there skips the tag step. The desktop-bundled-release probe now matches startsWith(inputs.tag, 'canary.').

## Left
1. Triage the reds below. None is classed yet. test_update_ci_routing (71 failed) ran against upstream's ci.yaml and classifier from the scaffold (lanes 47 and 24); I read only its error lines. Re-run it with their files laid over.
2. test_termux_input_archive (unowned) has 1 red in a file that tests the R2 probe; cause not read.
3. Finish the related list: every tests/*.py that names a lane workflow or .github/workflows (106 files). The run was stopped partway.
4. Run scripts/ci_runner_label_lint.py and scripts/lints/public-workflow-allowlist-lint.py; YAML duplicate-key check; function-name comparison against both sides; duplicate test names.
5. FOLLOWUP to check: tests.yml e2e-upgrade (lane 47) may still fetch refs/tags/v20*.
6. Write lane-46.md and lane-46.json, then the final single commit on 3307790714c3 as parity/s3/lane-46.

## Tests run (scaffold tree, one file at a time, test-gate --local, sandboxed HOME)
test_stable_release_commit_threading rc=0 8 passed
test_stable_release_graph rc=0 150 passed
test_windows_update_crash_oracles rc=0 37 passed
test_update_ci_routing rc=1 71 failed, 45 passed
desktop_release_roles rc=5 
comment_fakes rc=5 
test_admission rc=0 150 passed in 0.60s
test_preview_workflow rc=1 5 failed, 254 passed in 3.03s
public_workflow_allowlist rc=5 
test_cache_write_scopes rc=1 2 failed, 10 passed in 0.37s
test_canary_download_publication rc=0 3 passed in 0.28s
test_canary_e2e rc=0 13 passed in 0.36s
test_catalog_dead_repos_workflow rc=0 6 passed in 0.31s
test_channel_build_publication rc=0 12 passed in 13.95s
test_check_ci_budgets rc=0 7 passed in 0.34s
test_ci_concurrency_cancel rc=0 7 passed in 0.29s
test_classify_changes rc=1 1 failed, 188 passed in 2.94s
test_clean_worktree_check rc=0 9 passed in 0.46s
test_codeql_maintenance rc=0 60 passed in 0.48s
test_combined_check_jobs rc=0 2 passed in 0.28s
test_commit_claim_trust_boundary rc=1 8 failed, 44 passed in 1.83s
test_desktop_bundle_smoke rc=0 19 passed in 8.28s
test_desktop_release_commit_admission rc=0 3 passed in 0.63s
test_desktop_release_tag_admission rc=0 8 passed in 0.82s
test_detect_changes_event_scoping rc=2 1 error in 0.10s
test_docker_release_concurrency rc=0 3 passed in 0.28s
test_docs_site_checks_workflow rc=1 1 failed, 3 passed in 0.34s
test_e2e_desktop_core_sharding rc=0 6 passed in 0.98s
test_emit_review_status rc=0 2 passed in 0.24s
test_evaluate_needs rc=1 1 failed, 39 passed in 0.39s
test_install_e2e_bundle_inputs rc=0 10 passed in 0.41s
test_install_e2e_leg_retry rc=0 6 passed in 0.25s
test_install_e2e_macos_arch rc=0 4 passed in 0.46s
test_install_e2e_pick_releases rc=0 2 passed in 0.33s
test_install_e2e_tested_commit rc=0 4 passed in 0.46s
test_install_e2e_trusted_inputs rc=0 3 passed in 0.26s
test_js_tests_vitest_history rc=0 1 passed in 0.25s
test_linux_desktop_builds rc=0 21 passed in 1.08s
test_linux_x64_userland rc=0 6 passed in 0.35s
test_live_comment rc=0 16 passed in 0.29s
test_main_push_concurrency_and_selfhosted_cache rc=2 1 error in 0.11s
test_msix_launch_runners rc=0 4 passed in 0.26s
test_plugin_catalog_ci_confinement rc=0 44 passed in 70.44s (0:01:10)
test_plumbing_runner_routing rc=2 1 error in 0.07s
test_protected_canary_publication rc=0 9 passed in 2.22s
test_repo_guard_checks rc=0 30 passed in 8.19s
test_required_results rc=0 97 passed in 0.66s
test_runner_label_lint rc=2 1 error in 0.08s
test_stable_release_commit_threading rc=0 8 passed in 0.53s
test_stable_release_graph rc=0 150 passed in 1.94s
test_termux_input_archive rc=1 1 failed, 3 passed in 0.34s
test_test_impact rc=0 27 passed in 0.52s
test_timings_report_running_job rc=0 6 passed in 0.24s
test_trusted_gate_ref rc=2 1 error in 0.08s
test_uv_python_install_retried rc=2 1 error in 0.08s
test_windows_update_crash_oracles rc=0 37 passed in 0.39s
test_workflow_job_graph rc=0 2 passed in 0.36s

## Failing ids
ERROR tests/ci/test_detect_changes_event_scoping.py
ERROR tests/ci/test_main_push_concurrency_and_selfhosted_cache.py
ERROR tests/ci/test_plumbing_runner_routing.py
ERROR tests/ci/test_runner_label_lint.py
ERROR tests/ci/test_trusted_gate_ref.py
ERROR tests/ci/test_uv_python_install_retried.py
FAILED tests/ci/docker_preview/test_preview_workflow.py::test_buildx_uses_a_plain_docker_container_builder
FAILED tests/ci/docker_preview/test_preview_workflow.py::test_every_action_is_one_of_the_pinned_commits
FAILED tests/ci/docker_preview/test_preview_workflow.py::test_every_setup_python_is_the_pinned_3_14_with_no_cache_or_token_input
FAILED tests/ci/docker_preview/test_preview_workflow.py::test_only_a_newly_created_comment_starts_the_workflow
FAILED tests/ci/docker_preview/test_preview_workflow.py::test_pr_code_is_built_only_on_the_blacksmith_runner
FAILED tests/ci/test_cache_write_scopes.py::test_image_builds_share_one_layer_disk_per_image_across_events[.github/workflows/docker.yml-steps0-events0]
FAILED tests/ci/test_cache_write_scopes.py::test_image_builds_share_one_layer_disk_per_image_across_events[.github/workflows/sandbox-image.yml-steps1-events1]
FAILED tests/ci/test_classify_changes.py::test_every_core_file_defining_an_sdk_export_runs_the_docs_lane
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[darwin-arm64-false]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[darwin-arm64-true]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[termux-false]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[termux-true]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[win32-arm64-false]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[win32-arm64-true]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[win32-x64-false]
FAILED tests/ci/test_commit_claim_trust_boundary.py::test_claim_staging_runs_the_controller_recorder_on_the_built_artifacts[win32-x64-true]
FAILED tests/ci/test_docs_site_checks_workflow.py::test_real_just_older_justfile_fallback_and_docs_check_includes_docs_typecheck
FAILED tests/ci/test_evaluate_needs.py::test_e2e_desktop_exemption_matches_the_ci_yml_guard
FAILED tests/ci/test_termux_input_archive.py::test_canary_build_skips_green_when_r2_is_not_provisioned
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[desktop_updater-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-desktop_updater-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e_upgrade]
FAILED tests/ci/test_update_ci_routing.py::test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say[python-e2e_upgrade-e2e_desktop_update]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[agent/curator.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[gateway/status.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[hermes_cli/backup.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[hermes_cli/gateway.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[hermes_cli/main.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_only_the_forks_narrow_list_starts_the_upgrade_shards_on_a_pr[hermes_cli/_subprocess_compat.py-False]
FAILED tests/ci/test_update_ci_routing.py::test_pull_requests_and_main_pushes_run_the_e2e_lanes_the_classifier_sets[pull_request]
FAILED tests/ci/test_update_ci_routing.py::test_pull_requests_and_main_pushes_run_the_e2e_lanes_the_classifier_sets[push]
FAILED tests/ci/test_update_ci_routing.py::test_pull_requests_never_run_strict
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[advisory-e2e_desktop_update-.github/workflows/e2e-desktop-update.yml-update-Run the update suite under xvfb]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[advisory-e2e-.github/workflows/tests-os.yml-e2e-windows-Run Windows E2E suite]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[advisory-e2e-.github/workflows/tests.yml-e2e-Run e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[advisory-e2e_upgrade-.github/workflows/tests.yml-e2e-upgrade-Run upgrade e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[advisory-e2e_upgrade-.github/workflows/windows-install-update-e2e.yml-install-update-Run Windows install + update E2E]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[disabled-e2e_desktop_update-.github/workflows/e2e-desktop-update.yml-update-Run the update suite under xvfb]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[disabled-e2e-.github/workflows/tests-os.yml-e2e-windows-Run Windows E2E suite]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[disabled-e2e-.github/workflows/tests.yml-e2e-Run e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[disabled-e2e_upgrade-.github/workflows/tests.yml-e2e-upgrade-Run upgrade e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[disabled-e2e_upgrade-.github/workflows/windows-install-update-e2e.yml-install-update-Run Windows install + update E2E]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[empty-selection-e2e_desktop_update-.github/workflows/e2e-desktop-update.yml-update-Run the update suite under xvfb]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[empty-selection-e2e-.github/workflows/tests-os.yml-e2e-windows-Run Windows E2E suite]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[empty-selection-e2e-.github/workflows/tests.yml-e2e-Run e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[empty-selection-e2e_upgrade-.github/workflows/tests.yml-e2e-upgrade-Run upgrade e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[empty-selection-e2e_upgrade-.github/workflows/windows-install-update-e2e.yml-install-update-Run Windows install + update E2E]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[no-command-e2e_desktop_update-.github/workflows/e2e-desktop-update.yml-update-Run the update suite under xvfb]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[no-command-e2e-.github/workflows/tests-os.yml-e2e-windows-Run Windows E2E suite]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[no-command-e2e-.github/workflows/tests.yml-e2e-Run e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[no-command-e2e_upgrade-.github/workflows/tests.yml-e2e-upgrade-Run upgrade e2e tests]
FAILED tests/ci/test_update_ci_routing.py::test_replay_rejects_ineffective_required_step[no-command-e2e_upgrade-.github/workflows/windows-install-update-e2e.yml-install-update-Run Windows install + update E2E]
FAILED tests/ci/test_update_ci_routing.py::test_strict_acceptance_dispatch_reaches_every_e2e_suite[1]
FAILED tests/ci/test_update_ci_routing.py::test_strict_acceptance_dispatch_reaches_every_e2e_suite[upd-txn]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[apps/desktop/electron/handoff-result.ts-lanes8]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[apps/desktop/electron/update-marker.ts-lanes7]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[hermes_cli/desktop_build_lock.py-lanes3]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[hermes_cli/memory_provider_migration.py-lanes4]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[hermes_cli/source_build.py-lanes5]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[hermes_cli/source_completion.py-lanes6]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[hermes_cli/_subprocess_compat.py-lanes2]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[scripts/build/desktop.mjs-lanes0]
FAILED tests/ci/test_update_ci_routing.py::test_update_owner_change_dispatches_its_suites_end_to_end[scripts/build/web.mjs-lanes1]
FAILED tests/ci/test_update_ci_routing.py::test_update_path_change_reaches_the_suites_that_consume_it[hermes_cli/web_routers/status.py-lanes0]
FAILED tests/ci/test_update_ci_routing.py::test_update_path_change_selects_every_suite_that_exercises_it[apps/desktop/electron/update-marker-gate.ts-lanes0]
FAILED tests/ci/test_update_ci_routing.py::test_update_path_change_selects_every_suite_that_exercises_it[hermes_cli/_launchers.py-lanes3]
