# Slice 3, lane 30 (cron-scheduler), card t_fde56f72

Base 3307790714c3, merged with 8868ca718caa. Conflict fingerprint cfc9b604f4d8 matched the brief. 18 files, 57 hunks, all resolved; 3 extra edits; 1 deletion. The commit is not buildable alone.

## Files

| File | Choice | Why | Residual risk |
|---|---|---|---|
| `cron/scheduler.py` | both | upstream's structure and moved gates; fork page shapes, transient suppression, job fallback chain, shutdown gate, lane locks, host-down gate put back. The house page for a `no_agent` script exit now runs before upstream's `source_failure_notice`, which had made it unreachable | largest file; see OPERATOR-DECISION 1 |
| `cron/scheduler_delivery.py` | both | upstream's reached-none and uncertain-send tracking; fork audience gates, #logs digest, house wrapper, sent-lines rows kept | NO-GUARD lines below |
| `cron/scheduler_failure_copy.py` | both | upstream's script and source notices; fork `capped_notice` kept | none known |
| `cron/scheduler_preflight.py` | both | upstream's `strict_managed` read; fork stat-signature route cache around it (row 58) | none known |
| `cron/scheduler_provider.py` | both | upstream's tick loop; fork lane kwargs, outcome reports, replay pass, script outcome settling kept | none known |
| `cron/scheduler_tick.py` | both | upstream's degrade path is applied per lane: `_acquire_tick_lock_or_degrade` became `_acquire_lane_locks_or_degrade` | none known |
| `cron/prompt_scan.py` | both | upstream moved it from `tools/cronjob_prompt_scan.py`; the fork's `cat` word boundary (fork #618) carried over | see behaviour change 1 |
| `tools/cronjob_tools.py` | both | upstream's handler; fork model resolution, vendor check (row 23), admission rules kept | none known |
| `hermes_cli/cron.py`, `hermes_cli/subcommands/cron.py` | both | upstream's CLI; fork `--json`, lanes, runtime export, `--wait`, abandoned-turn record, `--force-model` kept | NO-GUARD line below |
| `tests/cron/test_scheduler.py` | union | fork cases kept; see OPERATOR-DECISION 2 for the dropped rows | none known |
| `tests/cron/test_cron_tick_stale_yield.py` | ours | byte-identical to the base, so absent from the diff. Keeps `test_ticker_takes_over_when_gateway_lock_releases`, which upstream removed and the fork changed | none |
| `tests/tools/test_cronjob_run_background.py` | union | fork `bg_runs` guard; upstream's new delivery case now joins its runner inside its patches | none |
| `tests/cron/test_codex_execution_paths.py`, `test_cronjob_gateway_liveness.py`, `test_monitor_kind.py`, `test_scheduler_provider.py`, `tests/tools/test_cronjob_tools.py` | union | fork-added and fork-changed cases kept; cases upstream removed and the fork never changed are gone | none known |

Extra edits (in no lane's list; no pushed lane branch touches them):
- `cron/scheduler_pregate.py`: new upstream home of the gates. The fork's shutdown-refusal check is carried here.
- `tests/cron/test_preflight_routes_cache.py`: the `read_yaml_layers` spy accepts upstream's `strict_managed` argument.
- `tests/cron/test_cron_failure_notice_copy.py`: skips one combination, a `no_agent` job with "Script exited with code", because the fork renders its house page there. The same text on an agent job is still checked.

Deleted: `tools/cronjob_prompt_scan.py` (moved, above).

## Names
- Compared functions, classes, methods and module-level names of each file with base, fork and upstream: no fork-added, upstream-added or shared name is missing; no duplicates.
- `moved_functions` row `_cronjob_schema_overrides`: dropped on purpose. Upstream 342e8fcb27c removed it to keep the schema identical across profiles. It is the only removed function whose body the fork had changed.
- Names in `fork_names_clean_files_import_from_your_files`: the listed test files were run (table below). An import check of every from-import in the lane's files found only `msvcrt`, which is Windows only.

## Registry features
- Row 23 (cross-vendor refusal): kept in `tools/cronjob_tools.py`; `tests/fork_canaries/test_fork_canary_cron_cross_vendor.py`, 14 passed.
- Row 58 (route cache): kept in `cron/scheduler_preflight.py`; `tests/cron/test_preflight_routes_cache.py`, 5 passed.

## Fork behaviour and its guard
Only the first line was checked by seeing the test fail without the behaviour. The others name the test that covers it and passed.
- House page for a script exit: `test_cron_script_exit_house_page.py` (5 red before the fix) and `test_cron_script_findings_cause.py` (3 red before the fix).
- Job fallback chain: `test_job_fallback_chain.py`, `test_cron_a_lane_default_fallback.py`.
- Stuck page and shared scripts: `test_cron_shared_scripts_and_stuck_page.py`.
- Script outlives a restart: `test_cron_script_outlives_restart.py`.
- Lane handoff: `test_cron_lane_handoff.py`.
- Runtime export: `test_runtime_state_split.py`, `test_store_pair.py`.
- `cat` word boundary: `tests/tools/test_read_secrets_cat_word_boundary.py`.
- One liveness scan per create: `test_cronjob_gateway_liveness.py`.

NO-GUARD: `_bind_cron_delivery_target_hint` (`cron/scheduler_delivery.py`).
NO-GUARD: the #logs digest spool call in delivery.
NO-GUARD: `--force-model` on `cron create` and `cron edit`.

## Behaviour changes from upstream
1. A cron prompt with an authenticated curl to GitHub is now refused (upstream #74667). Use `gh api` or `--script`. Check the fleet's cron prompts at rollout.
2. `[SILENT` alone now counts as silence (upstream 7c2020a87cc).

## FOLLOWUP
FOLLOWUP: `cron/runtime_state.py` (no lane), `RUNTIME_FIELDS`: add `last_run_silent`, `last_delivery_reached_none`, `last_delivery_reached_none_execution_id`. Upstream writes them per run. Without them the store takes them for definition fields, so a run that first writes one rewrites `jobs.json`. Red until then: `test_runtime_state_split.py::test_700_job_store_heartbeats_and_marks_leave_jobs_json_untouched` (green on the base). I tried the three keys in the test tree and that test passed. Not applied here: `tests/cron/test_runtime_fields_home_pin.py` requires the keys to land in hermes-home `scripts/lib/cron_runtime_fields.py` first, then `HOME_PIN` and `HOME_REF` to be updated with this edit.
FOLLOWUP: `gateway/session_cron.py` (lane 34), `RUN_JOB_FLAGS`: keep `_capped` beside `_session_storage_busy`. Right in lane-34-wip.
FOLLOWUP: `cron/scheduler_authority.py` (lane 19): import both `_apply_capped_verdict` and `_fire_secret_scope` from `cron.scheduler`. Right in lane-19-wip.
FOLLOWUP: `cron/scheduler_prompt.py` (merged clean, no lane): take the staged merge's copy, which imports `_scan_cron_skill_assembled` from `cron.prompt_scan`. The base copy imports the deleted module.
FOLLOWUP: `cron/jobs.py` (lane 19): keep `CronLockDegraded`, `LATE_FIRE_KEY`, `RuntimeExportNotWritten`, `RuntimeRetireRefused`, `_oneshot_catchup_seconds`, `drain_missed_oneshot_notices`, `is_declared_findings_exit`, `is_deferred_exit`, `late_fire_note`, `live_fire_claim_owner`, `request_restart_requeue`. All present in lane-19-wip.
FOLLOWUP: `gateway/run_config_loaders.py` (lane 32): keep `provider_routing_agent_kwargs`; `cron/scheduler.py` imports it.
FOLLOWUP: `agent/turn_finalizer.py` (lane 38): keep `emit_abandoned_session_ends`. Present in lane-38-wip.

## OPERATOR-DECISION
OPERATOR-DECISION 1: a `no_agent` script that exits nonzero keeps the fork's house page, which quotes a line of the script's output in chat. Upstream 6b6db4ae759 stopped quoting output because a monitor's `curl -u user:token` leaked that way. Kept because it is the fork's current behaviour; agent jobs and monitors get upstream's notice without output. To take upstream's rule instead, remove the `_script_exit_page` call in `_summarize_cron_failure_for_delivery`.
OPERATOR-DECISION 2: the dingtalk, feishu, wecom, weixin and qqbot rows of the home-channel fallback case in `test_scheduler.py` are dropped under R3-4. I did not check fleet configs for these platforms. Restore the rows if lane 42 keeps an adapter.

## Tests
Tree: the staged merge, with other lanes' files taken from their pushed branches (final where there was one, else wip) and upstream's side for the rest. Host ace-media, one file at a time through the test gate, sandboxed HOME, HERMES_HOME unset.

| Test file | Result |
|---|---|
| `tests/cron/test_scheduler.py` | 262 passed |
| `tests/cron/test_scheduler_provider.py` | 29 passed |
| `tests/cron/test_codex_execution_paths.py` | 3 passed |
| `tests/cron/test_cron_tick_stale_yield.py` | 12 passed |
| `tests/cron/test_cronjob_gateway_liveness.py` | 13 passed |
| `tests/cron/test_monitor_kind.py` | 17 passed |
| `tests/tools/test_cronjob_tools.py` | 127 passed |
| `tests/tools/test_cronjob_run_background.py` | 17 passed |
| `tests/cron/test_preflight_routes_cache.py` | 5 passed |
| `tests/cron/test_cron_failure_notice_copy.py` | 10 passed |
| `tests/cron/test_cron_script_exit_house_page.py` | 10 passed |
| `tests/cron/test_cron_script_findings_cause.py` | 14 passed |
| `tests/cron/test_cron_shared_scripts_and_stuck_page.py` | 10 passed |
| `tests/cron/test_job_fallback_chain.py` | 13 passed |
| `tests/cron/test_cron_a_lane_default_fallback.py` | 11 passed |
| `tests/cron/test_cron_script_outlives_restart.py` | 27 passed |
| `tests/cron/test_cron_lane_handoff.py` | 26 passed |
| `tests/cron/test_store_pair.py` | 50 passed |
| `tests/cron/test_runtime_state_split.py` | 124 passed, 1 failed: the `RUNTIME_FIELDS` FOLLOWUP |
| `tests/cron/test_runtime_fields_home_pin.py` | 3 passed |
| `tests/cron/test_cron_script.py` | 46 passed, 1 skipped |
| `tests/cron/test_cron_failure_deliver.py` | 40 passed |
| `tests/cron/test_delivery_failure_visibility.py` | 5 passed |
| `tests/cron/test_cron_prompt_injection.py` | 8 passed |
| `tests/tools/test_read_secrets_cat_word_boundary.py` | 29 passed |
| `tests/fork_canaries/test_fork_canary_cron_cross_vendor.py` | 14 passed |
| `tests/agent/test_model_slot_swept_seats.py` | 14 passed |
| `tests/hermes_cli/test_mythos_flagship_parity.py` | 45 passed |
| `tests/tools/test_delegate_firepower_guard.py` | 19 passed, 1 failed: `test_delegate_dispatch_and_registry_forward_route` (1 forwarded call, 2 expected). It tests delegation dispatch, not a lane 30 file; cause not traced. The base has 3 other reds in this file (`test_interleaved_turn_cannot_auto_pin_other_agents_flagship`) |

Six files ran before the last two edits (house page order in `cron/scheduler.py`, the join in `test_cronjob_run_background.py`) and were not run again: `test_scheduler_provider.py`, `test_codex_execution_paths.py`, `test_cron_tick_stale_yield.py`, `test_cronjob_gateway_liveness.py`, `test_monitor_kind.py`, `test_preflight_routes_cache.py`. The same holds for the fallback chain, stuck page, script restart and cross-vendor files.

## Checks before push
21 files (18 lane files, 3 extra edits). `markers` counts all four tokens; `compiles` is Python `compile()`; `dup` lists duplicate names in one scope. The indented lines are names absent from, or kept in, the result.

    files 21
    cron/prompt_scan.py markers 0 compiles dup []
       removed by upstream, absent: ['_strip_cron_safe_constructs']
    cron/scheduler.py markers 0 compiles dup []
       removed by upstream, absent: ['CRON_FAILURE_MARKER', '_BoundedCronSessionDB', '_BoundedCronSessionDB.__getattr__', '_BoundedCronSessionDB.__init__', '_cron_failure_marker_error', '_raise_inactivity_timeout']
    cron/scheduler_delivery.py markers 0 compiles dup []
       removed by upstream, absent: ['_IMAGE_EXTS', '_VIDEO_EXTS', '_queue_for_live_reconnect', '_send_media_via_adapter', '_standalone_send']
    cron/scheduler_failure_copy.py markers 0 compiles dup []
    cron/scheduler_preflight.py markers 0 compiles dup []
    cron/scheduler_pregate.py markers 0 compiles dup []
    cron/scheduler_provider.py markers 0 compiles dup []
    cron/scheduler_tick.py markers 0 compiles dup []
       removed by fork, absent: ['_acquire_tick_lock_or_degrade']
    hermes_cli/cron.py markers 0 compiles dup []
    hermes_cli/subcommands/cron.py markers 0 compiles dup []
    tests/cron/test_codex_execution_paths.py markers 0 compiles dup []
    tests/cron/test_cronjob_gateway_liveness.py markers 0 compiles dup []
       removed by upstream, absent: ['TestRuntimeLockFirstLiveness.test_lock_inactive_falls_back_to_pid_scan', 'TestRuntimeLockFirstLiveness.test_no_lock_no_pids_is_false']
    tests/cron/test_monitor_kind.py markers 0 compiles dup []
       removed by upstream, absent: ['test_hash_is_exact_bytes']
    tests/cron/test_scheduler.py markers 0 compiles dup []
       removed by upstream, absent: ['TestParseWakeGate.test_wake_gate_false_skips', 'TestPerJobToolsetMcpMerge.test_resolver_keeps_memory_from_platform_fallback', 'TestRunJobSessionPersistence.test_tick_marks_empty_response_as_error', 'TestSilentDelivery.test_silent_response_suppresses_delivery']
    tests/cron/test_scheduler_provider.py markers 0 compiles dup []
       removed by upstream, absent: ['test_existing_profile_homes_filters_deleted', 'test_inprocess_provider_ticks_and_stops', 'test_multiplex_default_profile_uses_shared_adapters', 'test_multiplex_ticker_ticks_each_profile_once', 'test_resolve_no_cron_section_falls_back_to_builtin', 'test_ticker_calls_tick_at_least_once_then_stops']
    tests/tools/test_cronjob_run_background.py markers 0 compiles dup []
    tests/tools/test_cronjob_tools.py markers 0 compiles dup []
       removed by upstream, absent: ['TestGithubExemptionAbuse', 'TestGithubExemptionAbuse.test_benign_text_mentioning_key_types_allowed', 'TestGithubExemptionAbuse.test_explicit_port_github_url_still_allowed', 'TestGithubExemptionAbuse.test_legit_github_alone_and_with_query_still_allowed', 'TestGithubExemptionAbuse.test_legit_quoted_bare_host_still_allowed', 'TestGithubExemptionAbuse.test_lookalike_hosts_are_not_the_trusted_construct', 'TestGithubExemptionAbuse.test_payload_between_two_github_blocks_is_scanned', 'TestGithubExemptionAbuse.test_private_key_reads_detected', 'TestGithubExemptionAbuse
    tools/cronjob_tools.py markers 0 compiles dup []
       removed by upstream, absent: ['_cronjob_schema_overrides']
    tests/cron/test_cron_failure_notice_copy.py markers 0 compiles dup []
    tests/cron/test_cron_tick_stale_yield.py markers 0 compiles dup []
       removed by upstream, KEPT: ['TestYieldedTickIsAFailedTick.test_ticker_takes_over_when_gateway_lock_releases']
    tests/cron/test_preflight_routes_cache.py markers 0 compiles dup []
