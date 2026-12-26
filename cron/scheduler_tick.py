"""In-process tick admission and dispatch; job execution stays in scheduler.py."""

import concurrent.futures
import contextlib
import contextvars
import logging
import time
from typing import Any

from cron import store_health
from cron.constants import is_recurring

logger = logging.getLogger("cron.scheduler")

# Log the yield at most once per episode (reset when the skew changes) to avoid per-interval spam.
_YIELD_LOG_INTERVAL_SECONDS = 3600.0
_last_yield_log: dict[str, object] = {}


def _log_tick_yield_once(reason: str) -> None:
    """Log the yield at error level once per episode (skew signature)."""
    global _last_yield_log
    now = time.monotonic()
    last_reason = _last_yield_log.get("reason")
    last_at = _last_yield_log.get("at", 0.0)
    if last_reason != reason or (now - float(last_at)) >= _YIELD_LOG_INTERVAL_SECONDS:
        logger.error(
            "Cron tick yielded: this process is running stale code (%s) and a "
            "fresher gateway owns the runtime lock — jobs will fire from that "
            "process. Restart this one to reclaim its ticks.",
            reason)
    _last_yield_log = {"reason": reason, "at": now}


def tick(verbose=True, adapters=None, loop=None, sync=True, *, can_dispatch=None,
         headless: bool = False, lane="all", report=None, scan_report=None, named_rows_only=False):
    """``lane`` (cron/lanes.py): ``"all"`` (default, both lanes), ``"agent"`` or ``"script"``.
    ``report``: optional callable that receives exactly one ``cron.lanes.TickOutcome`` per call
    that returns. ``scan_report``: optional callable that receives the lane this tick holds the
    locks for, once the locks are taken (``"agent"`` for an ``"all"`` tick whose
    ``.tick-script.lock`` was busy). The int return is unchanged. ``headless``: see
    ``_tick_admitted``. ``named_rows_only``: for a second scheduler beside today's one; it runs only
    the rows whose ``runs_on`` names this computer (cron/runs_on.py)."""
    from hermes_cli.backend_retirement import retirement
    from cron.lanes import LANES, TickOutcome, record_lock_wait
    from hermes_cli.profiles_run_elsewhere import run_elsewhere_for_home
    from hermes_constants import get_hermes_home

    if lane not in LANES:
        raise ValueError(f"unknown cron lane {lane!r}")

    def _report(outcome):
        if report is not None:
            with contextlib.suppress(Exception):
                report(outcome)

    # A plugin runs this profile's backend elsewhere, and that backend ticks this store: leave the
    # lock, the due scan and every job (``no_agent`` scripts build no agent) to it. Checked here
    # because every in-process ticker ends in this call, whatever gate its caller applied.
    if run_elsewhere_for_home(get_hermes_home()) is not None:
        _report(TickOutcome.DISPATCH_PAUSED)
        return 0

    started = time.monotonic()
    try:
        # Hold admission through the entire scan/advance/submit handoff. A predicate alone races
        # prepare after the check but before a due job enters the running-job ledger.
        with retirement.work() as admitted:
            if not admitted:
                _report(TickOutcome.REFUSED_RETIREMENT)
                return 0
            return _tick_admitted(
                verbose, adapters, loop, sync, can_dispatch=can_dispatch, headless=headless,
                lane=lane, report=_report, scan_report=scan_report, named_rows_only=named_rows_only)
    finally:
        record_lock_wait(f"tick:{lane}", time.monotonic() - started)


def _acquire_lane_locks(_sched, lane: str) -> dict:
    """Take the requested lane tick locks (non-blocking). Returns ``{lane: fd}`` for the locks
    acquired; a raise releases what was already taken. ``"all"`` takes ``.tick.lock`` first and
    gets nothing when it is busy: a ``.tick.lock`` holder (data-wipe quiesce, pre-S1 code) excludes
    the whole home, as before lanes. Only a busy ``.tick-script.lock`` narrows ``"all"`` to agent."""
    held: dict = {}
    try:
        for name in (("agent", "script") if lane == "all" else (lane,)):
            lock_dir, lock_file = _sched._get_lock_paths(name)
            _sched._ensure_cron_dir(lock_dir)
            lock_fd = _sched._acquire_tick_lock(lock_file)
            if lock_fd is not None:
                held[name] = lock_fd
            elif lane == "all" and name == "agent":
                break
    except BaseException:
        for lock_fd in held.values():
            _sched._release_tick_lock(lock_fd)
        raise
    return held


def _submit_missed_oneshot_notices(_sched, adapters, loop, lane: str):
    """Drain ``lane``'s queued MISSED one-shot notices and deliver them on the profile's parallel
    pool, under the tick's context (profile scope). Returns the future, or None when nothing was
    queued or the submit failed (logged; the notice text is already in cron/output)."""
    from cron.jobs import drain_missed_oneshot_notices

    notices = drain_missed_oneshot_notices(lane)
    if not notices:
        return None
    ctx = contextvars.copy_context()
    try:
        pool = _sched._get_parallel_pool(_sched._resolve_max_parallel_workers())
        return pool.submit(ctx.run, _sched._deliver_missed_oneshot_notices,
                           adapters=adapters, loop=loop, notices=notices)
    except Exception as exc:
        _sched.logger.error("MISSED one-shot notices for %s not dispatched: %s",
                            [(n.get("job") or {}).get("id", "?") for n in notices], exc)
        return None


def _acquire_lane_locks_or_degrade(_sched, lane: str) -> "dict | None":
    """``_acquire_lane_locks``, or ``None`` when the store cannot be written (read-only/full/denied:
    a lock file cannot even be created): the store is then marked degraded and, except on a script
    tick, the MCP orphan sweep still runs."""
    try:
        return _acquire_lane_locks(_sched, lane)
    except OSError as exc:
        if exc.errno not in store_health.UNWRITABLE_ERRNOS:
            raise  # EMFILE/ENFILE etc. stay a FAILED tick (#87644)
        lock_dir, _lock_file = _sched._get_lock_paths("script" if lane == "script" else "agent")
        store_health.note_unwritable(exc, "tick lock unavailable", "lock", cron_dir=lock_dir)
        if lane != "script":
            _sched._sweep_mcp_orphans()
        return None


def _advance_or_drop_recurring(_sched, due_jobs: list) -> list:
    """Persist the recurring jobs' advance before any runs; when the store refuses it, drop them
    (no durable advance -> a crash mid-run would re-fire them, so skipping is the at-most-once
    side). One-shots still go through their own fire claim."""
    try:
        _sched.advance_next_runs([job["id"] for job in due_jobs])
        return due_jobs
    except OSError as exc:
        skipped = [j for j in due_jobs if is_recurring(j)]
        store_health.note_unwritable(exc, f"skipped {len(skipped)} recurring job(s)", "advance", skipped)
        return [j for j in due_jobs if not is_recurring(j)]


def _pre_dispatch_housekeeping(_sched, headless: bool) -> None:
    """Admission reconcile, legacy upgrade drain and dead-owner reap, run under the tick lock
    before due jobs are read."""
    from cron.scheduler_authority import reconcile_pending
    if headless:
        reconcile_pending(allow_connect=False)
    else:
        reconcile_pending()
    # Upgrade drain for the retired CLI lane's records: never let it stop due jobs below.
    try:
        from cron.bot_chat_legacy import drain_legacy_pending
        drain_legacy_pending()
    except Exception as _legacy_exc:
        _sched.logger.warning("Legacy Bot Chat pending drain failed: %s", _legacy_exc, exc_info=True)
    _sched._maybe_reap_dead_owners()


def _due_scan_kwargs(scan_lane: str, named_rows_only: bool) -> dict[str, Any]:
    """The due scan's lane and row filter: only what differs from its defaults."""
    scan: dict[str, Any] = {} if scan_lane == "all" else {"lane": scan_lane}
    if named_rows_only:
        scan["named_rows_only"] = True
    return scan


def _tick_admitted(
    verbose: bool = True, adapters=None, loop=None, sync: bool = True, *, can_dispatch=None,
    headless: bool = False, lane: str = "all", report=lambda _outcome: None, scan_report=None,
    named_rows_only: bool = False):
    """Check and run all due jobs. File-locked so only one tick runs at a time (gateway ticker vs
    standalone daemon / manual tick). ``can_dispatch``: optional gate; false leaves due jobs for the
    next allowed tick. ``headless``: the tick runs outside any gateway (system crontab, ``hermes
    cron tick``) and must refuse agent jobs rather than spawn one. Returns the number of jobs
    executed (0 if another tick holds the lock)."""
    from cron import scheduler as _sched
    from cron.lanes import TickOutcome

    # Stale-code yield gate — BEFORE the lock race. A process whose checkout was updated under it
    # serves mixed sys.modules (jobs die on ImportErrors); if a fresher gateway holds the runtime
    # lock, ITS ticker dispatches. With no fresh holder (desktop-standalone) the tick proceeds.
    _skew = _sched._should_yield_tick_to_fresh_gateway()
    if _skew is not None:
        _log_tick_yield_once(f"boot={_skew[0]} disk={_skew[1]}")
        raise _sched.CronTickYielded(_skew[0], _skew[1])

    # One lock per lane (.tick.lock / .tick-script.lock); "all" ticks the lanes it acquired.
    held = _acquire_lane_locks_or_degrade(_sched, lane)
    if not held:
        report(TickOutcome.STORE_UNWRITABLE if held is None else TickOutcome.LOCK_BUSY)
        return 0
    scan_lane = lane if lane != "all" or len(held) == 2 else next(iter(held))
    if scan_report is not None:
        with contextlib.suppress(Exception):
            scan_report(scan_lane)
    # Worktree GC and MCP orphan sweeps belong to the agent lane.
    agent_chores = scan_lane != "script"

    _dispatch_release = None
    try:
        # `hermes pause` ESTOP: skip dispatch, never touch in-flight runs; check_paused logs once.
        with contextlib.suppress(ImportError):
            from agent.estop import check_paused as _estop_check_paused
            if _estop_check_paused("cron", _sched.logger):
                report(TickOutcome.ESTOP)
                return 0

        if can_dispatch is not None and not can_dispatch():
            _sched.logger.debug("Cron dispatch paused while gateway drains existing work")
            report(TickOutcome.DISPATCH_PAUSED)
            return 0
        # A dying process must not scan for due jobs (fork #1307, t_1f4598ad). Anything it
        # dispatches is refused ("Skipped: cron scheduler is shutting down"), which records
        # last_status=error, advances next_run_at a whole period and consumes a restart_requeue
        # marker the next boot needed. Leave due jobs and markers for the next process's ticker.
        if _sched.is_shutting_down():
            _sched.logger.debug("Cron tick skipped: scheduler is shutting down")
            report(TickOutcome.SHUTTING_DOWN)
            return 0
        # Shared-checkout admission hold (gateway/checkout_admission.py): a gate exposing
        # ``admit()`` returns a release callable that must span the whole dispatch window, so a
        # hold engaged mid-tick still sees every job this tick registers (get_running_job_ids)
        # or refuses it.
        _dispatch_admit = getattr(can_dispatch, "admit", None)
        if callable(_dispatch_admit):
            _dispatch_release = _dispatch_admit()
            if _dispatch_release is None:
                _sched.logger.debug("Cron dispatch refused by shared-checkout admission hold")
                report(TickOutcome.ADMISSION_HOLD)
                return 0

        # Admission reconcile, legacy drain and dead-owner reap are serialized by .tick.lock; they
        # run only on ticks that hold it (agent, all), never on the script lane.
        if "agent" in held:
            _pre_dispatch_housekeeping(_sched, headless)
        # Periodic worktree GC (6h, threaded) — the only sweep gateway-only boxes get.
        if agent_chores:
            try:
                _sched._maybe_run_worktree_maintenance()
            except Exception as _wt_exc:
                _sched.logger.debug("Worktree maintenance dispatch failed: %s", _wt_exc)

        from hermes_cli import studio_agent_pause
        _scan = _due_scan_kwargs(scan_lane, named_rows_only)
        if scan_lane != "script" and studio_agent_pause.start_wait() is not None:
            _scan.update(hold_recurring_agents=True, hold_exempt=studio_agent_pause.exempt_cron_jobs())
        due_jobs = _sched.get_due_jobs(**_scan)
        report(TickOutcome.ADMITTED)
        # LOUD missed one-shot notices (fork #1087): a one-shot past its grace window is reported
        # to its delivery target instead of silently expiring.
        # Only the scanned lane's notices: a script tick must not send an agent job's notice.
        # Drained here (at-most-once, as before) but delivered on the pool: one send can wait out a
        # 429 for ~30 s, and the tick (and its lock) must not (spec §5.5, t_d6c50b48).
        notice_fut = _submit_missed_oneshot_notices(_sched, adapters, loop, scan_lane)
        if sync and notice_fut is not None:
            concurrent.futures.wait([notice_fut])
        _sched._sweep_stale_inflight_for_tick(due_jobs)
        if headless:
            from cron.scheduler_gateway_gate import refuse_agent_jobs_without_gateway
            due_jobs = refuse_agent_jobs_without_gateway(due_jobs)

        if not due_jobs:
            # Idle tick: skip config load + pool setup, but still reap crashed jobs' MCP orphans.
            if verbose:
                # Idle tick: skip config load + pool partitioning entirely (#33612 — the gateway ticker
                # calls tick(verbose=False) every 60s, so idle ticks previously fell through to
                # load_config()). Still run the post-tick MCP orphan sweep: main intentionally sweeps on
                # idle ticks so orphaned stdio children from crashed jobs are reaped even when nothing is
                # due.
                _sched.logger.info("%s - No jobs due", _sched._hermes_now().strftime('%H:%M:%S'))
            store_health.recheck_idle()
            if agent_chores:
                _sched._sweep_mcp_orphans()
            return 0

        if store_health.dispatch_blocked(due_jobs):
            # Known-unwritable store, re-probed at most once a minute: every advance/claim would
            # fail, so skip them (the skip is recorded) and keep the tick's housekeeping alive.
            if agent_chores:
                _sched._sweep_mcp_orphans()
            return 0

        if verbose:
            _sched.logger.info("%s - %s job(s) due", _sched._hermes_now().strftime('%H:%M:%S'), len(due_jobs))

        # Advance next_run_at for recurring jobs FIRST, under the lock, before any execution
        # (at-most-once). Re-advancing running jobs keeps the grace window alive; mark_job_run
        # overwrites it on completion. Composes with the claim-time advance in claim_job_for_fire.
        due_jobs = _advance_or_drop_recurring(_sched, due_jobs)
        # Recording mode (t_f906ef9e): a job on its list skips this slot. After the advance, so nothing is caught up later.
        _held = studio_agent_pause.held_cron_jobs()
        if _held:
            due_jobs = [j for j in due_jobs if not (is_recurring(j) and j["id"] in _held)]
        if not due_jobs:
            if agent_chores:
                _sched._sweep_mcp_orphans()
            return 0

        _max_workers = _sched._resolve_max_parallel_workers()
        if verbose:
            _sched.logger.info(
                "Running %d job(s) in parallel (max_workers=%s)",
                len(due_jobs),
                _max_workers if _max_workers else "unbounded")

        def _process_job(job: dict) -> bool:
            return _sched._process_due_job(job, adapters, loop, verbose)

        # Persistent pool, non-blocking dispatch. Already-running jobs are skipped; mark_job_run
        # re-arms next_run_at on completion, so no catch-up queue is needed.
        _results: list = []
        _all_futures: list = []
        pool = _sched._get_parallel_pool(_max_workers)
        for job in due_jobs:
            fut = _sched._submit_with_guard(job, pool, _process_job)
            if fut is None:
                continue
            _all_futures.append(fut)
            if not sync:
                _results.append(True)  # optimistically counted

        if sync:
            for f in concurrent.futures.as_completed(_all_futures):
                try:
                    _results.append(f.result())
                except Exception as exc:
                    _sched.logger.error("Cron job future failed: %s", exc)
                    _results.append(False)
            if agent_chores:
                _sched._sweep_mcp_orphans()
            return sum(_results)

        if agent_chores:
            _sched._sweep_mcp_orphans_when_all_done(_all_futures)
        return sum(_results)
    finally:
        if _dispatch_release is not None:
            try:
                _dispatch_release()
            except Exception:
                _sched.logger.debug("cron dispatch admission release failed", exc_info=True)
        for lock_fd in held.values():
            _sched._release_tick_lock(lock_fd)
