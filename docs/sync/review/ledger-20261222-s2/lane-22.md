# Lane 22 (cron) ledger, slice 2

Card t_db5e506c. 22 files, 79 hunks (52 after lint normalising). Conflict fingerprint matched. Not buildable alone.

All 22 files were merged from copies normalised with ruff 0.15.22 (ruling R4).

## Files

- `cron/lifecycle_guard.py`: clean after normalising. Fork scanner kept, upstream's one comment and slots order taken.
- `cron/scheduler_delivery.py`: clean after normalising. Fork audience/record gates and interrupt lane kept beside upstream's room delivery. Upstream's removal of the Bot Chat CLI turn and _HOME_TARGET_ENV_VARS accepted (the fork had not changed them).
- `cron/scheduler_script.py`: fork's killable-script block kept; its cancel text now uses upstream's cancel_reason, so an operator cancel is not reported as a lost claim.
- `plugins/cron_providers/__init__.py`: clean after normalising. Fork _LOAD_LOCK kept.
- `tests/cron/test_cron_incidents.py`: upstream's enqueue stub taken: agent notices go through the queue.
- `tests/cron/test_monitor_kind.py`: fork's shared hermes_env fixture kept, extended with upstream's cron_owner.
- `tests/cron/test_run_one_job.py`: upstream's enqueue stub taken, same reason.
- `tests/cron/test_scheduler.py`: fork tests kept. 33 bare run_job(job) calls would have been NameErrors in text that merged clean; they now use upstream's _run_owned_job. Title and streak-nudge duplicates dropped, they live in test_scheduler_session_title_nudge.py. The home-channel test reads _resolve_home_env_var. test_corrupt_config_yaml_does_not_crash_with_job_model is gone: upstream now refuses to run on a corrupt config.
- `tests/cron/test_script_claim_heartbeat.py`: clean after normalising. Fork's fixed-clock test kept.
- `tests/cron/test_sessiondb_init_hang.py`: upstream's rewrite taken. The fork's only change was one assert in the late-close test; test_run_job_does_not_hang_when_sessiondb_init_wedges now asserts that close.
- `tests/hermes_cli/test_cron_parser_builder.py`: both sides' tests kept.
- `cron/executions.py`: upstream's cancelled/missed states added to the fork's indexed prune. The partial indexes get new names (_v2) because CREATE IF NOT EXISTS would keep the old three-status predicate. The table rebuild now re-creates the old indexes: the probe showed a process still on the old code failing every finish_execution with 'no such index' without that. live_inflight_execution and live_executions return _public_record like the other readers.
- `plugins/cron_providers/chronos/__init__.py`: clean after normalising. Fork past-fire guard and missed-recurring advance kept. An unused dedup_key local is the fork's own, left alone.
- `tests/cron/test_preflight_config.py`: upstream's enqueue stubs taken, same reason.
- `tests/tools/test_cronjob_tools.py`: both sides' tests kept.
- `cron/scheduler_tick.py`: union of the fork's lanes/reports and upstream's headless. Upstream's housekeeping runs only on ticks holding .tick.lock, the fork's rule.
- `tests/cron/test_cleanup_timeout.py`: fork's one-witness-per-fire form kept on upstream's owner seam.
- `cron/scheduler_provider.py`: union. Upstream's dispatch-hold notes are also set on the fork's delegated script-lane branch.
- `hermes_cli/cron.py`: union: cancel, timezone, grace, catch-up, headless tick; fork --lane, --wait, --force-model kept.
- `cron/scheduler.py`: 4 hunks plus semantic repairs in text that merged clean: queued notices keep the fork's failure header and findings lane; the late-fire note is sent as per-fire prompt because the owner rebuilds the job from the store; a run the shutdown sweep flagged is booked interrupted, not paused as unknown; run_job_now creates a ledger row so receipt recovery does not deliver twice; _process_one_job handles CronExecutionUnknown.
- `tools/cronjob_tools.py`: union of arguments and forwarded fields. The catch_up description names the fork's 6 h one-shot window.
- `cron/jobs.py`: 16 hunks. Moved helpers taken from jobs_invariants, jobs_model_pin and missed_runs (fork copies were unchanged from base). Fork one-shot gate _retire_expired_oneshot kept here with upstream's rules added (drain hold, catch_up, missed row); upstream's retire_expired_oneshot is no longer called. Job timezone passed to every compute_next_run, including the fork-only watermark and restart re-queue calls. cancelled and deferred both leave the failure streak alone.

## Extra edits, read whole

- `cron/scheduler_bookkeeping.py`: finish_interrupted_run takes the fork's `delivered` flag (a delivered one-shot is not replayed after a restart); the outcome lane uses for_failure, so a declared findings exit is not classed as a failure. These are the fork changes to _finish_interrupted_run and _finish_completed_run.
- `cron/jobs_oneshot_diagnostics.py`: write_missed carries the fork's loud notice from _write_missed_oneshot_diagnostic and queues it for delivery. It now runs after the retirement is saved.

## Registry features

- row 23, cross-vendor refusal: `tools/cronjob_tools.py` 998-1041, called at 1197 (create) and 1536 (update). Probe: create with gpt-5.6-sol on claude-apr is refused with Rule #20b.
- row 56, claim heartbeats off _jobs_lock: `cron/jobs.py` 579, 5616, 5636, 5662, 5862, bodies identical to the fork's. Probe: heartbeat_fire_claim returned in 0.03 s while another thread held _jobs_lock.
- row 64, single-flight mirror flush: `cron/jobs.py` 2378-2422, bodies identical to the fork's. Not probed.

## Checks

- Conflict markers, all four tokens, 24 files: 0.
- compileall on the 24 files: ok. lane-22.json parses.
- Function names against both sides: nothing that only one side added is missing. Names both sides started with that are gone: the moved or upstream-deleted ones named above, plus _CancelEventLike, _CombinedCancelEvent, _classify_delivery_outcome and _job_doc_header (moved by upstream, unchanged in the fork).
- Duplicate function, class or test names within a file: 0.
- Imports from repo modules in the 24 files: all resolve, except emit_abandoned_session_ends, provider_routing_agent_kwargs and resolve_model_pair_for_storage. Those three are fork functions in other lanes' conflicted files and must survive there.
- compute_next_run in cron/jobs.py: every call passes the job's timezone.
- Test files: NOT RUN, all 10. tests/conftest.py is conflicted (another lane), so none meets the card's condition for running one.
- Instead I ran one probe script on a scratch tree: this lane's files, the cleanly merged files, and upstream's side for other lanes' conflicts. All 14 source modules imported. Passed: ledger widening with an old-code process on the same file, timezone, cancelled and deferred bookkeeping, one-shot late fire, retirement and notices, row 23, row 56, tick housekeeping by lane. The scheduler.py repairs listed above were not exercised, only imported.

## Follow-ups

FOLLOWUP: gateway/session_cron.py needs '_capped' added to RUN_JOB_FLAGS (line 158, today only '_model_unreachable' and '_quota_hold_seconds'). Agent jobs now run in the gateway owner on a copy of the job, so the fork's turn-cap verdict set in run_job never reaches run_one_job and a capped run is booked ok. MUST land with this lane; tests/cron/test_scheduler.py::test_run_job_delivers_max_iteration_fallback_summary fails until it does.

FOLLOWUP: cron/scheduler_authority.py reconcile_pending needs the same capped handling as _run_one_job_body: after _apply_agent_failure_marker, pop '_capped', set success False with the 'capped: ...' error and pass capped=True to _RunDelivery. Otherwise a capped run recovered from its receipt is booked ok.

FOLLOWUP: tests/cron/test_execution_ledger.py line 198 needs idx_executions_prunable_finish_v2 and idx_executions_terminal_finish_v2 added to the set of indexes it drops, or its DROP COLUMN rewind_proof fails on the new partial index.

FOLLOWUP: tests/cron/test_cron_lanes.py::test_script_lane_skips_bot_chat_drain_and_dead_owner_reap needs to patch cron.scheduler_authority.reconcile_pending and cron.bot_chat_legacy.drain_legacy_pending instead of the deleted cron.bot_chat_delivery. The rule it pins (script lane runs neither, agent and all run both) is kept in cron/scheduler_tick.py.

FOLLOWUP: tests/cron/test_registry_rewind.py line 94 needs datetime.timezone.utc (or datetime.UTC) of its own: it reads jobs.timezone, and cron/jobs.py no longer imports that name after upstream's lint pass.

FOLLOWUP: tests/cron/test_cron_capped_run.py needs its stubs moved from cron.scheduler._deliver_result to cron.delivery_queue.enqueue (execution_id, job, content, for_failure=): agent jobs queue their notice now.

FOLLOWUP: Other fork test files outside every lane still call run_job(job) for an agent job without an owner, or stub _deliver_result for one. Candidates by static search, not run: tests/cron/ test_codex_execution_paths, test_cron_fallback_alert, test_cron_fallback_alert_e2e, test_cron_job_env, test_cron_kanban_env_isolation, test_cron_never_runs_on_fable, test_cron_script, test_cron_script_kwargs_isolated, test_cron_workdir, test_init_fallback_job_chain, test_manual_run_standdown_keeps_claim, test_oneshot_restart_catchup, test_oneshot_shutdown_replay, test_parallel_pool, test_run_job_now, test_runtime_state_split, test_shutdown_interrupt. Each needs the cron_owner fixture or a delivery_queue.enqueue stub.

## Operator decisions

OPERATOR-DECISION: `hermes cron tick` with no ready gateway. Fork today: it runs agent jobs itself. Upstream, taken here: it holds them, records why, and they fire at the first tick once the gateway is ready. This affects any boot catch-up that calls `cron tick --lane agent` before the gateway is up. Agent jobs now run inside the gateway, so the old behaviour would start a stray gateway.

OPERATOR-DECISION: one-shot missed by more than 2 minutes. Upstream skips it unless the job sets catch_up. Kept here: the fork's `cron.oneshot_catchup_s` (6 h) late fire, with catch_up false on a job opting out (R6).
