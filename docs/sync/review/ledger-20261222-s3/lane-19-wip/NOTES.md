# Lane 19 (cron-jobs) WIP, card t_2f5d4cfa. Stopped for the ci-box power-off.
Resolved file contents on top of 3307790714c3. NOT the final lane commit. The files need the staged merge with 8868ca718ca; test them there.

## Files done: all 11 lane files are resolved (no markers, compile). Resolved is not proven: see results.
## Files left: none to resolve. Left to do:
- lane-19.md and lane-19.json ledgers; brief per-file checks 2-6.
- Tests with no result below, including test_jobs.py, test_cron_script.py, test_cron_kanban_env_isolation.py, test_cron_no_agent.py,
  test_desktop_cron_ticker_profiles.py, and the importers listed in lanes.json lane 19.
- Unchecked: names gone from cron/jobs.py (TICKER_*_FILE, _normalize_* helpers) and their importers; test_update_job_roundtrips_no_agent_flag missing.

## Reds seen
- tools.process_registry moved to terminal_backends: budget_refusal_text (5 errors), command_position (1). Test import; owner not checked.
- tools.shell_heredoc moved to approval.detection: heredoc_data (1). Same.
- regressions (4, `cron status` text) and test_cleanup_timeout (1, _RunDelivery.for_failure): hermes_cli/cron.py and cron/scheduler.py
  are upstream's side in the scaffold. Probably BLOCKED-BY lane 30, not confirmed.

## For the ledger
- FOLLOWUP lane 13: approval/detection/shell_heredoc.py needs inert_python_heredoc_bodies(command, semicolon_chain=) and
  strip_inert_heredoc_bodies(..., mask_code_consumers=, python_semicolon_chain=). Without them the guard's walk fails and falls back to the
  direct scan. hd_standin.py (reads upstream's file from ../x/hd.up.py) is the stand-in used for t2, t3, t4.
- FOLLOWUP lane 37: tools/terminal_tool_guards.py should pass gateway_pid to scan_gateway_lifecycle_detail.
- Dropped for upstream's cron/script_reader.py: _unreadable_reason, _has_binary_magic, _read_referenced_script_unlocked. Fork refusal text kept.
- New _pipes_into_unknown_program keeps upstream's block of `| ./grep` and `sort --compress-program=sh`.
- Upstream tests changed to fork behaviour, please review: interpreter_mentions (x bit on oversized fixture), reader_process (3 edits).

## Extra edits outside the 11
- cron/extra_fire.py
- cron/script_findings.py
- tests/cron/test_lifecycle_guard_interpreter_mentions.py
- tests/cron/test_lifecycle_guard_reader_process.py

## Results (t1 no stand-in; t2 cut by timeout; t3 unfinished, ran across the last edits; t4 after them)
### t1
    rc=1 tests/cron/test_lifecycle_guard_reader_process.py :: 16 failed, 3 passed in 13.25s
    rc=1 tests/cron/test_lifecycle_guard_budget_refusal_text.py :: 5 errors in 3.80s
    rc=1 tests/cron/test_cleanup_timeout.py :: 1 failed, 6 passed in 22.58s
    DONE
### t2
    rc=0 tests/cron/test_lifecycle_guard_bootstrap_existing_plist.py :: 35 passed in 18.81s
    rc=0 tests/cron/test_lifecycle_guard_budget.py :: 14 passed in 24.03s
    rc=1 tests/cron/test_lifecycle_guard_budget_refusal_text.py :: 5 errors in 3.76s
    rc=1 tests/cron/test_lifecycle_guard_command_position.py :: 1 failed, 98 passed in 50.71s
    rc=0 tests/cron/test_lifecycle_guard_directory_open.py :: 3 passed in 2.94s
    rc=0 tests/cron/test_lifecycle_guard_directory_reference.py :: 4 passed in 3.02s
    rc=1 tests/cron/test_lifecycle_guard_heredoc_data.py :: 1 failed, 27 passed in 15.45s
    rc=1 tests/cron/test_lifecycle_guard_heredoc_walk.py :: 2 failed, 24 passed in 15.61s
    rc=0 tests/cron/test_lifecycle_guard_heredoc_written_script.py :: 29 passed in 20.99s
    rc=1 tests/cron/test_lifecycle_guard_interpreter_mentions.py :: 6 failed, 6 passed in 8.74s
    rc=0 tests/cron/test_lifecycle_guard_live_db.py :: 7 passed in 4.81s
    rc=0 tests/cron/test_lifecycle_guard_nonexecutable_data_file.py :: 7 passed in 5.22s
    rc=0 tests/cron/test_lifecycle_guard_p1_regressions.py :: 38 passed in 29.83s
    rc=0 tests/cron/test_lifecycle_guard_prism_findings.py :: 121 passed in 64.52s (0:01:04)
    rc=0 tests/cron/test_lifecycle_guard_profile_scan.py :: 3 passed in 6.40s
    rc=0 tests/cron/test_lifecycle_guard_python_body_oversized.py :: 12 passed in 8.06s
    rc=0 tests/cron/test_lifecycle_guard_python_heredoc_parity.py :: 67 passed in 38.41s
    rc=1 tests/cron/test_lifecycle_guard_reader_process.py :: 3 failed, 16 passed in 16.10s
    rc=1 tests/cron/test_lifecycle_guard_regressions.py :: 4 failed, 10 passed in 16.45s
### t3
    rc=0 tests/cron/test_lifecycle_guard_bootstrap_existing_plist.py :: 35 passed in 19.48s
    rc=0 tests/cron/test_lifecycle_guard_budget.py :: 14 passed in 23.33s
    rc=1 tests/cron/test_lifecycle_guard_budget_refusal_text.py :: 5 errors in 4.05s
    rc=1 tests/cron/test_lifecycle_guard_command_position.py :: 1 failed, 98 passed in 54.82s
    rc=0 tests/cron/test_lifecycle_guard_directory_open.py :: 3 passed in 2.92s
    rc=0 tests/cron/test_lifecycle_guard_directory_reference.py :: 4 passed in 3.32s
    rc=1 tests/cron/test_lifecycle_guard_heredoc_data.py :: 1 failed, 27 passed in 16.94s
    rc=0 tests/cron/test_lifecycle_guard_heredoc_walk.py :: 26 passed in 15.50s
    rc=0 tests/cron/test_lifecycle_guard_heredoc_written_script.py :: 29 passed in 21.51s
    rc=0 tests/cron/test_lifecycle_guard_interpreter_mentions.py :: 12 passed in 10.96s
    rc=0 tests/cron/test_lifecycle_guard_live_db.py :: 7 passed in 5.04s
    rc=0 tests/cron/test_lifecycle_guard_nonexecutable_data_file.py :: 7 passed in 5.38s
### t4
    rc=0 tests/cron/test_lifecycle_guard_heredoc_walk.py :: 26 passed in 15.91s
    rc=0 tests/cron/test_lifecycle_guard_interpreter_mentions.py :: 12 passed in 10.33s
    rc=0 tests/cron/test_lifecycle_guard_reader_process.py :: 19 passed in 16.95s
    rc=1 tests/cron/test_lifecycle_guard_heredoc_data.py :: 1 failed, 27 passed in 16.38s
    DONE
