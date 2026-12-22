# Lane 02 (cron): parity slice 1, card t_e67c6862

Conflict set reproduced with git 2.53.0; fingerprint `04ea59d0d611627a7ed71570d51f58837ef8efb4e7327e1d0cfd4b2b8a61e182` matched. 7 files, 26 hunks, all resolved. The commit does not build alone.

## Files

- `cron/incidents.py` (1 hunk): fork signature kept, upstream's duration masking added to raw output only. A FINDINGS block is still signed whole and unmasked (ruling t_7597d9ad-signature). Risk: an open or acked incident whose raw error contains a duration gets a new signature once after deploy, so it can alert once more.
- `tests/cron/test_jobs_shrink_merge.py` (1): union, 4 fork tests and 1 upstream test.
- `hermes_cli/cron.py` (2): `cron list` keeps `--json` and the enabled-only default; the table goes through upstream's store probe. `--json` skips the probe line so stdout stays JSON. `_probe_then_list_jobs` also catches `sqlite3.Error`, because runtime rows are in SQLite here. `_estop_engaged` and upstream's three store helpers are both kept.
- `cron/scheduler_tick.py` (3): per-lane locks kept. Upstream's `_acquire_tick_lock_or_degrade` became `_acquire_lane_locks_or_degrade(_sched, lane)`. MCP orphan sweeps on the new early returns stay limited to the agent lane. An unwritable store reports `LOCK_BUSY` (see FOLLOWUP).
- `cron/executions.py` (3): union. Script-receipt columns plus `progress_at`; rewind-proof and orphan-session helpers plus `touch_execution_progress` and `settle_unstarted_execution`.
- `cron/scheduler.py` (7): fork helpers, shutdown-skip and interrupted-run handling kept; `_record_fire_ownership_lost` takes the job dict at all 3 call sites; the crash path passes `ladder_rung` and still sets `marked`. The fork's inline idle check now goes through its own `AwakeIdleMeter`, otherwise it would kill a run after host sleep, which upstream just fixed.
- `cron/jobs.py` (9): fork SQLite runtime split, restart re-queue, journal and lanes kept; upstream's store-health handling put into them. Details below.

### Edits in `cron/jobs.py` and why (please read these; neither side has them)

1. `_runtime_txn` turns SQLITE_FULL and SQLITE_READONLY into `OSError`. Upstream's handlers catch `OSError` only, so in the fork's default sqlite mode a full disk would still have failed the whole tick. SQLITE_CANTOPEN is not translated, because fd exhaustion raises it too.
2. A committed row write ends an outage only if an advance or claim had failed (`last_probe` set). Steps of a two-phase save pass `lands=False`. Without this the state flips every minute on a disk where SQLite can still commit but jobs.json cannot be written.
3. An unchanged save is a real jobs.json write while the store is degraded. `store_health.recheck_idle` relies on that save to confirm recovery.
4. The MISSED one-shot diagnostic and its loud notice moved to `on_saved`. The scan no longer raises when its save fails, so the notice would have gone out on every tick of an outage.
5. The `outage` mark on a run claim is set only for a real store outage (`_DueJob.outage`). Upstream infers it from "past grace", which here is also true for the 6 h restart catch-up.
6. With separate lanes, a scan ends the recovery window only when the other lane has no outage one-shot waiting (`_outage_oneshot_waits_in_other_lane`).
7. `correct_counted_run_outcome` also corrects the `last_failure` stamp written by the call it corrects.

Residual risk: SQLite errors while READING rows (read-only mount, missing sidecar) are not translated and still fail the tick, as before the merge. The coalesced mirror flush still logs one warning per attempt on a full disk, as before.

## Registry features

- Row 56 (claim heartbeats and `fire_claim_fence` off `_jobs_lock`): kept, function bodies identical to the fork. `cron/jobs.py`: `fire_claim_fence` 574, `_fast_job_view` 2947, `_refresh_claim_row` 5674, `_refresh_claim_unlocked` 5694, `heartbeat_run_claim` 5720, `heartbeat_fire_claim` 5913. The row write goes through `_runtime_txn` (2226), which takes no jobs lock.
- Row 64 (single-flight mirror flush): kept, bodies identical to the fork. `cron/jobs.py`: `maybe_flush_runtime_mirror` 2362, gate 2394 to 2403, `_flush_runtime_mirror_locked` 2406.

## Names that are gone

- From the fork side, all moved by upstream, fork bodies equal to the merge-base: `_claim_owner_is_dead` to `cron/scheduler_ownership.py` (still importable from `cron.jobs`), `get_catch_up_occurrence_count` and `record_catch_up_occurrence` to `cron/occurrences.py`, `_close_late_session_db_result` to `cron/scheduler_detached_worker.py`, `_inactivity_watchdog_loop` to `cron/scheduler_liveness.py` (still importable from `cron.scheduler`), `_log_tick_yield_once` to `cron/scheduler_tick.py`. No caller of an old location is left.
- From the upstream side: `_acquire_tick_lock_or_degrade`, replaced by the per-lane version above.
- New: `_acquire_lane_locks_or_degrade`, `_unwritable_store_error`, `_outage_oneshot_waits_in_other_lane`.

No fork test was deleted.

## Checks

- Conflict markers, all four tokens: 0 in all 7 files. `py_compile`: all 7 OK. `git diff --check`: clean. No data files in this lane.
- Function names against both sides: only the names above differ. Duplicate function or test names: none.
- Top-level bodies compared with base, ours and theirs: nothing fell back to the base version, and no function took one side where both had changed it.
- Counts of kept names: `add_column_if_missing` for `progress_at` 1 and for each script column 1; `_record_fire_ownership_lost(job,` 3 calls and 1 def; `mkstemp_beside` 1 import and 1 use in jobs.py; `import tempfile`, `import sys`, `import sqlite3`, `import errno` once each in jobs.py; `end_recovery_window` 1; the `from cron.jobs import` list in scheduler.py holds every upstream name once.

### Tests

- `tests/cron/test_jobs_shrink_merge.py`: not run. `tests/conftest.py` imports `hermes_cli/version_info.py`, which still has markers in the staged tree. No other test file was run.
- Instead, a throwaway script (not committed) ran against a scratch copy of the staged tree in which the unresolved files of OTHER lanes were filled with the fork's version. It is not the assembled tree, so repeat the cron tests after assembly. 26 of 26 checks passed in sqlite mode and 26 of 26 in json mode. They cover: a real SQLITE_FULL during tick, recovery firing each job once, late notice sent once, idle recheck, both lanes after an 8 h outage, lock EROFS against EMFILE, catch-up against outage claims, `last_failure`, `cron list` with and without `--json`, symlinked store, idle limit, incident signatures. `croniter` is missing in that venv, so cron-expression schedules were not exercised (interval and one-shot were).

## Follow-ups

FOLLOWUP: cron/runtime_state.py needs: add "last_failure" to RUNTIME_FIELDS (and its writer comment). Upstream's sticky last-failure stamp (#118354) is written on every failed run; outside that set it is treated as a definition, so each failure rewrites jobs.json and shows up as a definition change. hermes-home scripts/lib/cron_runtime_fields.py keeps the same list.

FOLLOWUP: cron/lanes.py needs: add a TickOutcome member for an unwritable store (e.g. STORE_UNWRITABLE) and report it in cron/scheduler_tick.py. Until then such a tick reports LOCK_BUSY: correct for the success marker (not progress), but `hermes cron status` can say the script lane was LOCK-SKIPPED.

FOLLOWUP: cron/store_health.py needs: probe_store checks only .tick.lock; it must also check .tick-script.lock (fork lanes), or `cron status`/doctor call a store writable while every tick that takes the script lock is refused.

FOLLOWUP: tests/cron/test_due_scan_save_failure.py needs: new upstream file, not run here. Expected to need: HERMES_CRON_RUNTIME_STATE=json in the cron_store fixture (it makes the store fail only through _stage_jobs_payload, which a row-only save never calls in sqlite mode); `_get_lock_paths` stubs that accept the lane argument (lines 328, 336); cron.oneshot_catchup_s=0 for the `stale` and `late` cases in test_skipped_oneshot_survives_recovery_by_any_save (the fork fires a one-shot up to 6 h late instead of retiring it).

## Operator decisions

None.
