# Lane 47 (t_33bd578b) work in progress, parked 2026-12-23 by operator order

Not a finished lane. The final branch is still `parity/s3/lane-47`, one commit on 3307790714c3.
Files here were taken from the staged merge of 3307790714c3 and 8868ca718caa (fingerprint cfc9b604f4d8 matched).

## Files done (first resolution of all 30; no pytest has run on any of it)

- Resolved: ci.yaml, tests.yml, tests-os.yml, js-tests.yml, js-autofix.yml, lint.yml, catalog-tests.yml, docs-search-monitor.yml,
  docs-site-checks.yml, e2e-desktop-core.yml, e2e-desktop-update.yml, remote-backends.yml, rust-tests.yml, CODEOWNERS, workflows/README.md.
- Deleted: blob-size-check, case-collision-check, ci-review-comment, contributor-check, docker-lint, e2e-desktop, history-check,
  icons-freshness-check, infographic-check, lazy-deps-guard, lockfile-diff, profile-artifact-check, prompt-surface-diff,
  supply-chain-audit, uv-lockfile-check. Upstream folded the checks into repo-guards.yml. ci-review-comment was deleted by the fork,
  and e2e-desktop was already off here (`if: false`).
- Extra edits from the lane entry: repo-guards.yml, ci-local.yaml (copied again from ci.yaml), public-workflow-allowlist.txt (three deleted
  files removed), codeql, codeql-canaries, catalog-core-imports, catalog-dead-repos, language-packs-pin, plugin-catalog-review-relay,
  plugin-catalog-trusted-tier (hosted label, start by hand only), nix.yml (hosted label). actionlint.yaml is the merged file, not edited.
- Extra edits outside the lane entry (own.py shows no owner; list them in lane-47.json): scripts/ci/evaluate_needs.py,
  scripts/ci/scan_supply_chain.py, docs/ci/runner-venues.md, tests/ci/{test_evaluate_needs,test_repo_guard_checks,test_ci_priv_routing,
  test_plumbing_runner_routing}.py, tests/test_ci_lightweight_runner_placement.py, tests/scripts/test_public_workflow_allowlist_lint.py.

## Choices made

- repo-guards: hadolint is its own job (needs docker). A critical supply-chain finding is an output that the review-label gate blocks on,
  as on the fork. `--startup-files` keeps the fork's .pth and install-hook check. Blob size and prompt surface run on a manual CI run only (R5).
  The CodeQL trusted-functions check reports only.
- lint: ruff uses the fork's pyproject rules. Code-health ratchet, ty diff, detached spawns and config readers report only.
  The other fork-only guards are kept.
- tests.yml: `e2e` stays one job (the overflow ledger budgets one). Upstream's one retry of a failed e2e file was taken.
- js-tests: three shards with desktop on, one with it off. Two macOS test slices are kept; the Windows arm64 lane is left out.
- PR gate stays evaluate_needs.py; upstream's `--allow-superseded` is not used.

## Left

1. Run tests one file at a time (the broad run over tests/ci was refused by the G5 guard, "leave broad suites to CI"): tests/ci/
   test_combined_check_jobs, test_plumbing_runner_routing, test_ci_priv_routing, test_trusted_gate_ref, test_clean_worktree_check,
   test_main_push_concurrency_and_selfhosted_cache, test_ci_concurrency_cancel, test_evaluate_needs, test_repo_guard_checks,
   test_live_comment, test_required_results, test_check_ci_budgets, test_stable_release_commit_threading, test_js_tests_vitest_history;
   tests/test_ci_overflow_workflow_contract, tests/test_ci_lightweight_runner_placement, tests/scripts/test_public_workflow_allowlist_lint.
   Then scripts/ci_runner_label_lint.py and scripts/lints/public-workflow-allowlist-lint.py.
2. FOLLOWUP for lane 24: .github/scripts/run-workspace-checks.mjs must accept both the fork's repeatable `--skip pkg::script` and upstream's
   `--shard`. js-tests.yml passes both; upstream's parser rejects `--skip`. Also check required_results.py against the new job names.
3. Guards that fail on a scaffold tree (other lanes on upstream's side, so counts will move) and that lint.yml or repo-guards.yml runs as
   blocking: footguns 24, install-root, backend-imports, shims, os-marker-fakes 1, tool-discovery, packaged-imports,
   agents-md (gateway chain 30992 > 30600), no-tmp 200, bash shebangs 9. Fix, follow up, or make report only.
4. Compare names against both sides, write lane-47.md and lane-47.json, make the one final commit on parity/s3/lane-47.

## Checks run

- All workflow files without conflict markers parsed as YAML, before the last edit to lint.yml and repo-guards.yml.
- The guard scripts named above, by hand, on the scaffold trees. No pytest result exists.
