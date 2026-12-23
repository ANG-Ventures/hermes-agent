# Slice 3, lane 19 (cron-jobs), card t_2f5d4cfa

Base 3307790714c3, merged with 8868ca718caa. Conflict fingerprint cfc9b604f4d8 matched the brief. 11 files, 51 hunks, all resolved. 4 extra edits. The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `cron/lifecycle_guard.py` | both | Upstream's isolated script reader (`cron/script_reader.py`), soft references for non-shell code, written-heredoc walk and own-PID kill check are the structure. Inside it: the fork's ssh-remote, sibling-gateway, plist and quoted-data exemptions, the shell lexer, python-body masking, refusal texts and the "which token" detail. New `_pipes_into_unknown_program` keeps upstream's block of `\| ./grep` and `sort --compress-program=sh` beside the fork's exemptions. The remote-read cap also refuses for a path named by a non-shell script that runs (fork rule, see OPERATOR-DECISION 2). | The walk needs lane 13's `shell_heredoc.py`. Without it the walk fails on import and falls back to the direct text scan. |
| `cron/jobs.py` | both | Upstream: normalizers moved to `jobs_normalize.py` / `jobs_tristate.py`, extra-fire claims, paused drafts, `skip_missed_on_resume`, scrubbed error text. Fork: sqlite runtime store, lock-free heartbeats, single-flight mirror, fire fence timeout, lanes, one-shot catch-up, restart requeue, write guard, model pinning. | OPERATOR-DECISION 1 and the `last_run_silent` follow-up. |
| `cron/scheduler_script.py` | both | Upstream's host-feature refusal, upload-scaled media timeout, project root helper and long-path guard; the fork's receipts, run token and drain kill kept. `build_subprocess_env` now comes from `terminal_backends.local`. | none known |
| `cron/executions.py` | both | Upstream's ledger busy timeout and error scrubbing on the fork's shared connections and script receipts. | none known |
| `cron/scheduler_authority.py` | both | Upstream's pregate, booked result and off-loop journal write; the fork's `reconcile_pending` rules kept. | none known |
| `tests/cron/test_jobs.py` | union | Cases the fork never changed go with upstream's bulk removal. Two small cases added (below). | none |
| `tests/cron/test_cleanup_timeout.py` | both | `HangingSessionDB` is now `HangingStore`, a stand-in for the new storage interface. | needs lanes 06 and 08 together |
| `tests/cron/test_cron_script.py` | union | `import os` kept, fork cases use it. | none |
| `tests/cron/test_cron_kanban_env_isolation.py` | union | Fork-changed cases kept; `test_thread_isolation` (fork never changed it) went with upstream. | needs lanes 06 and 08 together |
| `tests/cron/test_cron_no_agent.py` | union | `test_update_job_roundtrips_no_agent_flag` (fork never changed it) went with upstream. | one red, also red on the base |
| `tests/hermes_cli/test_desktop_cron_ticker_profiles.py` | both | Fork-changed fail-open case kept; upstream's single-profile case taken. | none |

Extra edits (in no lane's list; `cron/extra_fire.py` and `cron/script_findings.py` merge clean but break the behaviour without them):
- `cron/extra_fire.py`: `claim_slot` stamps the fork's `next_run_expr` and `interval_fire_*` with `next_run_at`, and an undone manual claim restores them.
- `cron/script_findings.py`: `persisted_error` keeps a script's FINDINGS inside upstream's 2000-character bound; `failure_key` compares the stored form, so a repeated error still counts as the same error.
- `tests/cron/test_lifecycle_guard_interpreter_mentions.py`: upstream's oversized fixture gets the x bit. The fork ignores an oversized file the shell cannot run.
- `tests/cron/test_lifecycle_guard_reader_process.py`: three cases follow the fork: its refusal text; a python body that only reads a path is not a mention; the path-budget case uses a `cat` body.

## Names gone
- `lifecycle_guard.py`: `_unreadable_reason`, `_has_binary_magic`, `_read_referenced_script_unlocked`, `_BINARY_*`: replaced by `cron/script_reader.py` (upstream 9d0852bd7f8, 33ff6065629). The fork's refusal wording moved to `_reader_refusal`. Upstream's `_SHELL_OPTIONS_WITH_VALUES`, `_SHELL_COMMAND_FLAGS`, `_resolved_or_nothing` stay removed, as on the fork.
- `jobs.py`: `_normalize_*` moved to `cron/jobs_normalize.py` and `cron/jobs_tristate.py`. `TICKER_HEARTBEAT_FILE` and `TICKER_SUCCESS_FILE` removed by upstream; no user in the staged tree.
- Tests: only cases the fork never changed, plus the `HangingSessionDB` rename.

## Registry features
- Row 56 (claim heartbeats and ownership check run off `_jobs_lock`): kept, `tests/cron/test_claim_heartbeat_lock_free.py`, 6 passed.
- Row 64 (mirror flush is single-flight, double-checked under the lock): kept, `tests/cron/test_mirror_flush_single_flight.py`, 3 passed.

## Fork behaviour carried, and its test
"Proved" means the test was seen red without the behaviour. The others are the tests that cover it; no removal was tried.
- Remote-read cap refuses for a python script that runs: `test_terminal_guard_local_script_read.py::test_remote_backend_keeps_the_roundtrip_cap`. Proved.
- FINDINGS survive the stored-error bound: `test_jobs.py::test_long_error_keeps_its_findings_when_stored` (new). Proved.
- Undone manual claim restores the interval stamps: `test_jobs.py::test_undone_manual_claim_restores_the_interval_stamps` (new). Proved.
- Sibling and self gateway targeting: `test_lifecycle_guard_self_aware_targets.py`, `test_guard_judges_target.py`.
- Plist bootstrap: `test_lifecycle_guard_bootstrap_existing_plist.py`. Shell noexec: `test_lifecycle_guard_shell_noexec.py`.
- Quoted data and heredoc masking: `test_lifecycle_guard_heredoc_data.py`, `test_lifecycle_guard_python_heredoc_parity.py`, `test_lifecycle_guard_prism_findings.py`.
- Refusal texts: `test_lifecycle_guard_budget_refusal_text.py`. Unrunnable data files: `test_lifecycle_guard_nonexecutable_data_file.py`.
- Sqlite runtime store: `test_runtime_state_split.py` (one red, below).
- One-shot catch-up: `test_oneshot_restart_catchup.py`. Interval anchor: `test_interval_rearm_anchor.py`. Changed cron expression: `test_cron_expr_change_reanchor.py`.
- Restart requeue: `test_cron_restart_requeue.py`. Script receipts: `test_kanban_comment_receipt.py`.
- NO-GUARD: `_pipes_into_unknown_program` has no test that was shown to fail without it.

## OPERATOR-DECISION
1. Old error stamps on idle jobs. Upstream scrubs the stamps of every job on each run, because its run rewrites the whole file. In the fork's sqlite mode a run writes only its own row, so a raw credential stored before the upgrade in `last_failure` or `last_fire_error` of an idle job stays there until that job runs. Decided: keep the fork's one-row write, which row 56 and the runtime split exist for. New errors are scrubbed in both modes. One case is red for this: `test_cron_jobs_error_redaction.py::test_run_scrubs_preupgrade_stamps_on_other_job` (sqlite 14 passed, 1 failed; the same file in json mode 15 passed). Proposed: one scrub of the whole store at rollout, and that case pinned to json mode. OPEN RISK until the scrub is done.
2. Remote-read cap for non-shell scripts. Upstream treats a path named in a python or node script as nothing to scan once a budget is spent. The fork refuses. Decided: the fork's refusal for the remote-read cap, which has a fork test. The path, size and text budgets follow upstream for such paths, which is looser than the fork was.

## FOLLOWUP
- FOLLOWUP lane 13: `tests/cron/test_lifecycle_guard_heredoc_data.py`, `test_mutation_without_masking_the_prose_case_would_block`: the `strip_inert_heredoc_bodies` lambda becomes `lambda text, **_kwargs: text`. With it: 28 passed.
- FOLLOWUP lanes 06 and 08: both edit `persistence/sqlite/_backend.py`; merge the two (a three-way merge is clean). Lane 08's copy alone gives "unknown capability attribute 'delegation_mirror'".
- FOLLOWUP lane 30: `cron/scheduler.py`, `_summarize_cron_failure_for_delivery`: directly above `if (notice := source_failure_notice(job_name, job_id, text)) is not None:` add `if job.get("no_agent") and (shaped := _script_exit_page(job_name, text)): return shaped`. In lane-30-wip (8e5cc011f3) upstream's notice returns first, so the fork's `<name> · rc=N` page further down is never reached. Tried in my test tree: test_cron_script_findings_cause 14 passed, test_cron_restart_requeue 15 passed, test_cron_declared_findings_exit 5 passed, test_scheduler 262 passed.
- FOLLOWUP hermes-home, before `cron/runtime_state.py`: add `last_run_silent` to `scripts/lib/cron_runtime_fields.py`. Then add it to `RUNTIME_FIELDS` here and update `HOME_PIN` and `HOME_REF` in `tests/cron/test_runtime_fields_home_pin.py`. Until then a run that flips the value rewrites `jobs.json`. Measured: with the field added, `test_runtime_state_split.py` gives 125 passed; without it 124 passed, 1 failed.

## Tests
Run on msa2-1, one file at a time, sandboxed HOME, HERMES_HOME unset, on the staged merge with the other lanes' pushed branches laid over it (as pushed about 02:15 PST) and upstream's side for files still conflicted.
"Final" was run after the last edit of `lifecycle_guard.py`; "earlier" before it, on otherwise the same lane files.

| Test file | When | Passed | Failed | Class of the red |
|---|---|---|---|---|
| test_jobs.py | final | 106 | 0 | |
| test_cron_script.py | earlier | 46 (1 skipped) | 0 | |
| test_cleanup_timeout.py | earlier | 7 | 0 | with lanes 06 and 08 merged; 1 red without |
| test_cron_kanban_env_isolation.py | earlier | 14 | 0 | with lanes 06 and 08 merged; 4 red without |
| test_cron_no_agent.py | earlier | 16 | 1 | red on the base too: `test_agent_provider_timeout_delivery_keeps_fallback_guidance` |
| test_desktop_cron_ticker_profiles.py | earlier | 6 | 0 | |
| test_claim_heartbeat_lock_free.py | earlier | 6 | 0 | |
| test_mirror_flush_single_flight.py | earlier | 3 | 0 | |
| test_runtime_state_split.py | final | 124 | 1 | FOLLOWUP hermes-home |
| test_runtime_fields_home_pin.py | earlier | 3 | 0 | |
| test_cron_jobs_error_redaction.py | final | 14 | 1 | OPERATOR-DECISION 1 |
| test_cron_script_findings_cause.py | earlier | 11 | 3 | FOLLOWUP lane 30; green with it |
| test_cron_restart_requeue.py | earlier | 14 | 1 | FOLLOWUP lane 30; green with it |
| test_cron_declared_findings_exit.py | earlier | 4 | 1 | FOLLOWUP lane 30; green with it |
| test_terminal_guard_local_script_read.py | final | 17 | 0 | |
| test_guard_judges_target.py | final | 52 | 0 | |
| test_gateway_self_pid_kill_guard.py | final | 163 | 0 | |
| test_terminal_guard_spillover_json_read.py | earlier | 18 | 0 | |
| test_approval_lifecycle_guard_parity.py | earlier | 2 | 0 | |
| test_lifecycle_guard_: interpreter_mentions 12, reader_process 19, budget 14, prism_findings 121, p1_regressions 38, heredoc_walk 26, regressions 14, budget_refusal_text 5, command_position 99 | final | all | 0 | |
| test_lifecycle_guard_: bootstrap_existing_plist 35, directory_open 3, directory_reference 4, heredoc_written_script 29, live_db 7, nonexecutable_data_file 7, profile_scan 3, python_body_oversized 12, python_heredoc_parity 67, self_aware_targets 74, shell_noexec 32 | earlier | all | 0 | |
| test_lifecycle_guard_heredoc_data.py | earlier | 28 | 0 | with the lane 13 follow-up; 1 red without |
| last_failure_stamp 6, manual_run_extra_fire 9, interval_rearm_anchor 14, cron_expr_change_reanchor 18, transfer_paused_resume 7, ledger_write_contention 2, kanban_comment_receipt 22, canonical_cron 3, canonical_receipt_bookkeeping 9, claim_job_for_fire 18, oneshot_restart_catchup 11, cron_jitter 26, wrap_response_override 12, atomic_paused_creation 2 | earlier | all | 0 | |

Not run: every other test file that imports these modules.

## Checks
- 15 files; with any of the four conflict marker tokens: 0; all compile on Python 3.14.4. No data files.
- Name comparison against both sides (all 15 files): files with a duplicated function, class or test name: 0; one-sided changes lost: 0; names gone are listed above.
