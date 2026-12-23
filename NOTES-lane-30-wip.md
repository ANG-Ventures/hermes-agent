# Lane 30 (t_fde56f72) WIP notes. Delete this file and lane30-wip-tools/ before the final branch.

Final branch: parity/s3/lane-30, ONE commit on 3307790714c3, subject contains t_fde56f72.
Theirs: 8868ca718caa.

## Files done (no conflict markers, compile)
All 18 lane files, plus extra edit cron/scheduler_pregate.py (new upstream module; the fork's
shutdown-refusal and monitor-checkpoint handling was ported into it).

## Test results so far (gpu-box, staged merge tree with stand-ins, see below)
- tests/cron/test_scheduler_provider.py: 29 passed
- tests/cron/test_scheduler.py: 261 passed, 1 failed:
  test_run_job_delivers_max_iteration_fallback_summary, KeyError '_capped'. Cause: gateway/session_cron.py
  (lane 34) must keep fork's '_capped' in RUN_JOB_FLAGS next to upstream's '_session_storage_busy'.
  Not lane 30's file: FOLLOWUP to lane 34.

## Left
1. Run the other lane tests: test_cronjob_run_background, test_codex_execution_paths,
   test_cron_tick_stale_yield, test_cronjob_gateway_liveness, test_monitor_kind, test_cronjob_tools,
   tests/cron/test_preflight_routes_cache.py (registry row 58), row 23 cross-vendor refusal,
   and the rest of the lane entry's test list (test_runtime_state_split, test_store_pair, ...).
2. Per-file checks: function-name census against both sides, moved_functions rows,
   fork_names_clean_files_import_from_your_files, tests/tools/test_read_secrets_cat_word_boundary.py
   importing _CRON_THREAT_PATTERNS from tools.cronjob_tools, _HANDLER_FORWARDED_ARGS holding
   allow_flagship_reason + jitter_seconds + wrap_response.
3. Ledger, then the final single commit and push.

## Followups for other lanes
- lane 34 gateway/session_cron.py: RUN_JOB_FLAGS needs '_capped' (above).
- lane 19 cron/scheduler_authority.py: calls _apply_capped_verdict; import it from cron.scheduler beside
  _fire_secret_scope (taking either side whole drops one of the two names).

## Test decisions to put in the ledger
- test_scheduler.py: dropped the dingtalk/feishu/wecom/weixin/qqbot rows of the home-channel fallback
  parametrize. Upstream removed those in-tree platform plugins; whether the fork keeps them is lane 42's
  call (it owns the qqbot/wecom/weixin adapters). If they are kept, RESTORE the rows.
- '[SILENT' alone now counts as silence (upstream 7c2020a87cc, gateway/response_filters.py).
- Fork session tests repointed to the persistence handle: lineage.tip, sessions.set_title, sessions.end.

## Tree used for the tests
Files of other lanes were still conflicted, so throwaway stand-ins were used; none are in this commit.
lane30-wip-tools/standin.sh does it (histogram merge, one side per conflict): ours for cron/executions.py,
cron/scheduler_script.py, agent/turn_finalizer.py; theirs for cron/scheduler_authority.py; union for
gateway/run_config_loaders.py. cron/jobs.py via r_jobs.py. cron/lifecycle_guard.py = ours whole with
tools.shell_heredoc -> approval.detection.shell_heredoc. scheduler_authority also got the import above.
venv: uv 0.13.5, `sync --locked --extra all --group dev --python 3.14`. t.sh runs one file on 16 cores.
Tool paths assume a workspace laid out as <ws>/repo with the tools in <ws>.

# Update, run 2 (msa2-2), parked by operator order 2026-12-23
No product or test file changed in run 2; the 18 files + cron/scheduler_pregate.py are as in 820fd074a4a6.
Conflict fingerprint reproduced again (cfc9b604f4d8). Setup that worked: overlay the files, `scaffold.sh 30`
(upstream side for other lanes), then the stand-ins above, plus '_capped' added to RUN_JOB_FLAGS in
gateway/session_cron.py and _apply_capped_verdict imported in cron/scheduler_authority.py.
jobs_m.py for r_jobs.py = git merge-file -p --diff3 --diff-algorithm=histogram o.py b.py t.py, where
o/b/t are stages 2/1/3 of cron/jobs.py.
uv: ~/.hermes-worker/tools/uv-0.13.5-linux-x64/uv. t.sh hard-codes the workspace path and cores 12-27.
`git worktree add` is refused by the live-branch guard here: use a second `hermes kanban clone` for the commit.

Tests run (supersedes the list above):
- tests/cron/test_scheduler_provider.py: 29 passed
- tests/cron/test_scheduler.py: 262 passed with the '_capped' stand-in, which confirms the lane 34 followup as the
  cause of the earlier failure. A first attempt ended with rc 241 after 41 tests; cause not found, the rerun passed.
- tests/cron/test_cron_tick_stale_yield.py: 12 passed
- tests/cron/test_codex_execution_paths.py: 2 passed, 1 failed (test_cron_run_job_codex_path_handles_internal_401_refresh):
  ImportError `_splice_surrogates` from agent.message_sanitization. Not a lane 30 file; probably the scaffold's side
  of that file (not checked). Find the owning lane in the lane table and record BLOCKED-BY.

Left:
1. Tests: test_cronjob_gateway_liveness, test_monitor_kind, test_cronjob_tools, test_cronjob_run_background,
   test_preflight_routes_cache (row 58), the fork canary cron_cross_vendor (row 23), and the test files named in the
   lane entry's fork_names list.
2. The per-file checks, and the re-check of the test_cron_tick_stale_yield choice.
3. Ledger .md and .json, then the final single commit on parity/s3/lane-30.
