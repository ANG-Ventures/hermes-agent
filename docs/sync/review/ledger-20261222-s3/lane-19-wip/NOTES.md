# Lane 19 (cron-jobs) WIP, card t_2f5d4cfa, run 2 (msa2-3), parked by operator order 2026-12-23
Run 1's notes are in NOTES-run1.md. This file wins where they differ.

## Files done: all 11 lane files resolved, 0 conflict markers, all compile. Files left to resolve: none.
Fingerprint reproduced again (cfc9b604f4d8). Final branch: parity/s3/lane-19, ONE commit on 3307790714c3. Do not include this folder.

## Changed in run 2 (test_jobs.py was re-run after the first edit; test_cron_script.py was not re-run after the second)
- cron/jobs.py `_record_run_outcome`: last_failure.detail uses persisted_error(error), as correct_counted_run_outcome does, so a
  long error keeps its FINDINGS.
- tests/cron/test_cron_script.py: `import os` put back (fork tests use it; 2 NameErrors).
- hd_standin.py is no longer needed: lane 13's wip branch has both shell_heredoc functions with the needed signatures. The lane 13
  FOLLOWUP is met there (read, not yet run with our guard).

## Reviewed by reading against both sides
jobs.py, executions.py, scheduler_script.py, scheduler_authority.py, extra_fire.py, lifecycle_guard.py: no lost change found.
Name comparison (t2f_names.py): no duplicate definitions. Missing names, all removed by upstream:
- jobs.py: TICKER_HEARTBEAT_FILE, TICKER_SUCCESS_FILE (no user found in the staged tree); _normalize_* moved to
  cron/jobs_normalize.py and cron/jobs_tristate.py.
- lifecycle_guard.py: _unreadable_reason, _has_binary_magic, _read_referenced_script_unlocked, _BINARY_* replaced by cron/script_reader.py.
- tests: only cases the fork never changed (upstream's bulk removal), incl. test_update_job_roundtrips_no_agent_flag.
  HangingSessionDB became HangingStore.

## Open point for the ledger
Upstream's last_run_silent, skip_missed_on_resume and skip_missed_resumed_at are not in cron/runtime_state.py RUNTIME_FIELDS, so in
sqlite mode a change in last_run_silent is saved as a definition change to jobs.json. From reading, not measured. Adding a field needs a
hermes-home change first (tests/cron/test_runtime_fields_home_pin.py): FOLLOWUP or OPERATOR-DECISION.

## Tests in run 2 (plain scaffold = upstream's side for other lanes; run-1 stand-in for shell_heredoc)
- test_jobs.py: 104 passed, both before and after the jobs.py edit was made (second run was from the list run)
- test_cron_script.py: 34 failed, 12 passed, 1 skipped. _script_path_admitted / _job_script_kwargs missing from cron.scheduler (lane 30);
  2 were `os`
- test_cron_kanban_env_isolation.py: 4 failed, 9 passed, 1 error. provider_routing_agent_kwargs (lane 04), kanban_pins (conftest,
  lane 02); `{} == {'a': True, 'b': True}` not diagnosed
- test_cron_no_agent.py: 9 failed, 8 passed. Errors read name _script_path_admitted and _RunDelivery.for_failure (lane 30)
- test_desktop_cron_ticker_profiles.py: 6 errors, kanban_db._worker_processes missing (owner not checked)
- test_cleanup_timeout.py: 1 failed, 6 passed, _RunDelivery.for_failure (lane 30)
- test_atomic_paused_creation 2, test_blueprint_catalog 19, test_bot_chat_delivery_no_owner 1: passed

## Left
1. Build the better test tree: t2f_greedy.py (run from <ws>/repo; needs lanes.json, scaffold.sh and the venv) starts from the scaffold
   and overlays other lanes' branches that keep the imports working. It finished in run 2: reverted 34 12 18 28 38.
   kept ['30', '13', '02', '04', '26', '21', '05', '32', '09', '01', '03', '06', '08', '10', '11', '14', '15', '16', '17', '20', '22', '23', '24', '25', '27', '29', '33', '36', '40', '41', '42', '44'] bad {'gateway.run': "ImportError: cannot import name 'BRANCH_INHERITED_PIN_KEY' from 'gateway.session' (/Volumes/fleet-scratch/workspaces/default/t_2f5d4cfa/repo/gateway/s"}
   (bad = modules that still fail to import.) No test has run on that tree.
2. Run list1 there (t2f_run.sh <list> <results>, one file at a time through the gate), then every test_lifecycle_guard_* file.
   Classify the reds.
3. Registry rows 56 and 64: name their tests. FOLLOWUP lane 37: pass gateway_pid to scan_gateway_lifecycle_detail.
4. Write lane-19.md and lane-19.json, then the final commit and push.
Trap: `pkill -f <script>` over this ssh kills your own shell. The scripts hard-code this run's workspace path.
