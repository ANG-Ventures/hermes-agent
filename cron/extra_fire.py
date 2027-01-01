"""Manual runs are EXTRA fires: a run-now (``cronjob run``, ``hermes cron run``, dashboard Run,
gateway-forwarded ``trigger_job``) leaves the job's pending scheduled occurrence and its
``repeat`` budget alone. Without this a test-fire of an ``in 30m`` reminder completed the
one-shot and the real reminder never fired; a recurring ``repeat.times=N`` job lost one of N.

The claim (``claim_job_for_fire``) decides once, under the jobs lock, and stamps the pending
slot on ``fire_claim["extra_slot"]``; every later step (``claim_dispatch``, ``mark_job_run``)
reads that stamp, so a crash between claim and completion leaves ``next_run_at`` on the slot.
"""
from datetime import datetime, timedelta
from typing import Any, Optional

from cron import skew_cuts

RESTORE_KEY = "manual_run_restore_at"  # trigger_job's overwritten next_run_at
_CLAIM_KEY = "extra_slot"


def queued(job: dict[str, Any]) -> bool:
    """A ``trigger_job`` run-now not claimed yet: ``next_run_at`` still holds its "now" stamp and
    the overwritten slot waits in RESTORE_KEY. This pair IS the durable manual intent, so the tick's
    pre-run advance leaves such a job alone (the claim restores the slot and owns the advance)."""
    marker = job.get("manual_run_at")
    return marker is not None and marker == job.get("next_run_at") and RESTORE_KEY in job


def refire(job: dict[str, Any]) -> bool:
    """A restart re-fire the due scan queued with ``records.cron_occurrences`` on: a run-now with no slot under it
    (``cron.jobs._apply_restart_requeue``). A run cut by a deploy leaves its cut on the job, not a count."""
    return queued(job) and job[RESTORE_KEY] is None and (
        bool(job.get("restart_requeue_count")) or skew_cuts.open_cut(job) is not None)


def restore_target(job: dict[str, Any]) -> Optional[str]:
    """The slot a new ``trigger_job`` must save: a repeated trigger before the claim keeps the
    first trigger's saved slot, never that trigger's own "now"."""
    return job.get(RESTORE_KEY) if queued(job) else job.get("next_run_at")


def _future_slot(value: Any, now: datetime) -> Optional[str]:
    from cron.jobs import _parse_aware

    parsed = _parse_aware(value) if isinstance(value, str) else None
    return value if parsed is not None and parsed > now else None


def pending_slot(job: dict[str, Any], now: datetime, manual_fire: bool) -> Optional[str]:
    """The still-future scheduled instant an explicit run-now must leave in place, or None when
    this fire IS the scheduled occurrence (a tick, a provider fire, or a run-now once the slot
    is already due: nothing to preserve, no double fire)."""
    stored = job.get("next_run_at")
    if job.get("manual_run_at") == stored:  # trigger_job replaced next_run_at with "now"
        return _future_slot(job.get(RESTORE_KEY), now)
    return _future_slot(stored, now) if manual_fire else None


def stamp_claim(job: dict[str, Any], slot: str) -> None:
    """Mark the fresh ``fire_claim`` as an extra fire and put ``next_run_at`` back on *slot* in the
    same save, so the scheduled occurrence survives a crash before ``mark_job_run``."""
    job["fire_claim"][_CLAIM_KEY] = slot
    job["next_run_at"] = slot
    job.pop(RESTORE_KEY, None)


# ``next_run_expr`` and ``interval_fire_*`` are written with ``next_run_at`` (cron/jobs.py), so an undone
# claim puts them back with it.
_SLOT_FIELDS = ("next_run_at", "pending_slot", RESTORE_KEY,
                "next_run_expr", "interval_fire_at", "interval_fire_tick")
_SCHEDULE_FIELDS = (*_SLOT_FIELDS, "schedule", "timezone", "enabled", "state", "manual_run_at")


def slot_used(job: dict[str, Any], now: datetime, manual_fire: bool) -> tuple[Optional[str], str]:
    """The one slot a run starting now uses up, and its cause, for the occurrence rows (cron/jobs.py). Read before the
    claim, or the completion of a run without one, changes the fields."""
    from cron.jobs import FIRE_CLAIM_SKEW_SECONDS, _parse_aware

    stored, dispatched = job.get("next_run_at"), job.get("pending_slot")
    if stored is not None and job.get("manual_run_at") == stored:
        return stored, "manual"
    if pending_slot(job, now, manual_fire):
        return now.isoformat(), "manual"
    if isinstance(dispatched, dict):  # the tick has already moved next_run_at past the slot it dispatched
        return dispatched.get("scheduled_at"), "schedule"
    if job.get("manual_run_at"):  # and past a restart re-fire, which has no pending_slot
        return job["manual_run_at"], "manual"
    slot = _parse_aware(stored) if isinstance(stored, str) else None
    if (slot is not None and slot - now >= timedelta(seconds=FIRE_CLAIM_SKEW_SECONDS)
            and job.get("schedule", {}).get("kind") != "once"):  # a one-shot has no other slot to keep
        return now.isoformat(), "manual"  # a provider fire ahead of the slot, as claim_job_for_fire reads it
    return stored, "schedule"


def claim_slot(job: dict[str, Any], now: datetime, manual_fire: bool, *, save_manual_undo: bool) -> Optional[dict[str, Any]]:
    from cron.jobs import _note_occurrence, _record_interval_fire, _stamp_next_run_expr, compute_next_run

    _note_occurrence(job["id"], claimed=slot_used(job, now, manual_fire), ended="missed")
    undo = {key: job[key] for key in _SLOT_FIELDS if key in job} if save_manual_undo else None
    job.pop("pending_slot", None)
    if slot := pending_slot(job, now, manual_fire):
        stamp_claim(job, slot)
    elif job.get("schedule", {}).get("kind") in {"cron", "interval"}:
        nxt = compute_next_run(job["schedule"], now.isoformat(), timezone=job.get("timezone"))
        if nxt:
            if not (refire(job) and job.get("interval_fire_tick")):  # the tick that dispatched it left its stamp
                _record_interval_fire(job, now)
            job["next_run_at"] = nxt
            _stamp_next_run_expr(job)
    return undo


def release_unstarted_manual_claim(claimed_job: dict[str, Any]) -> bool:
    """Release only an unchanged claim. Restore its schedule as a unit, never across an edit or a tick."""
    from cron.jobs import _under_fire_fence, _with_job, save_jobs

    claim = claimed_job.get("fire_claim")
    undo = claimed_job.get("_unstarted_undo")
    if not isinstance(claim, dict) or not claim.get("by") or not isinstance(undo, dict) or claimed_job.get("execution_id"):
        return False

    def apply(jobs, _i, job):
        if job.get("fire_claim") != claim:
            return False
        job["fire_claim"] = None
        if all(job.get(key) == claimed_job.get(key) and (key in job) == (key in claimed_job) for key in _SCHEDULE_FIELDS):
            for key in _SLOT_FIELDS:
                job.pop(key, None)
            job.update(undo)
        save_jobs(jobs)
        return True

    job_id = claimed_job["id"]
    return _under_fire_fence(job_id, lambda: _with_job(job_id, apply, False))


def is_extra(job: dict[str, Any]) -> bool:
    claim = job.get("fire_claim")
    return isinstance(claim, dict) and bool(claim.get(_CLAIM_KEY))


def _died_queued(job: dict[str, Any], claimed: Optional[datetime]) -> bool:
    """The attempt claimed at *claimed* died before its fire claim: its own run-now still covers the slot. A run-now
    queued after it is another run."""
    from cron.jobs import _instant_before, _parse_aware

    asked = _parse_aware(job.get("manual_run_at")) if queued(job) else None
    return asked is not None and claimed is not None and not _instant_before(claimed, asked)


def slot_unused(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """Whether a one-shot's pending slot is not the one *attempt* (an executions row) ran for: a run-now ahead of
    the slot, or a slot the job was moved to since. The attempt names its slot, except a run-now, which used none
    that was still to come when it was claimed. A run-now queued since covers the slot, it does not replace it."""
    from cron.jobs import _instant_before, _parse_aware

    slot = _parse_aware(restore_target(job))
    if slot is None or (job.get("schedule") or {}).get("kind") != "once":
        return False
    if (ran_for := _parse_aware(attempt.get("scheduled_instant"))) is not None:
        return ran_for.timestamp() != slot.timestamp()
    claimed = _parse_aware(attempt.get("claimed_at"))
    return claimed is not None and _instant_before(claimed, slot)


def keep_slot(job: dict[str, Any], attempt: dict[str, Any]) -> None:
    """Leave a one-shot due at the slot *attempt* did not use (``slot_unused``): one dispatch to run on, as the run that
    died may have spent the last one, and none of that run's markers (its one-use prompt). A run-now queued after it
    keeps its own."""
    from cron.jobs import _parse_aware

    if _died_queued(job, _parse_aware(attempt.get("claimed_at"))):
        job["next_run_at"] = job[RESTORE_KEY]
    if not queued(job):
        for key in _MARKERS:
            job.pop(key, None)
    repeat = job.get("repeat")
    if not isinstance(repeat, dict):
        return
    times = repeat.get("times")
    if isinstance(times, int) and times > 0:
        repeat["completed"] = min(int(repeat.get("completed") or 0), times - 1)


def keep_run_now(job: dict[str, Any], attempt: dict[str, Any], error: Optional[str], *,
                 success: bool = False, status: Optional[str] = "unknown") -> bool:
    """*attempt* used up a one-shot's slot, and a run-now asked for since is still within its grace: record that
    run's outcome (by default lost) and leave only the run-now due, with no slot under it to come back. False: nothing written."""
    from cron.jobs import ONESHOT_GRACE_SECONDS, _elapsed_seconds, _parse_aware, _record_run_outcome, _hermes_now

    claimed, now = _parse_aware(attempt.get("claimed_at")), _hermes_now()
    if (not queued(job) or job["schedule"].get("kind") != "once" or claimed is None or _died_queued(job, claimed)
            or _elapsed_seconds(now, _parse_aware(job["manual_run_at"])) > ONESHOT_GRACE_SECONDS):
        return False
    run_now = {**held_markers(job), RESTORE_KEY: None}
    _record_run_outcome(job, success, error, None, status, now.isoformat())
    job.update(run_now)
    keep_slot(job, attempt)
    return True


def record_under_run_now(job_id: str, attempt: dict[str, Any], success: bool, error: Optional[str]) -> bool:
    """``keep_run_now`` on the stored job, for a lost run whose real outcome is known. False: nothing written."""
    from cron.jobs import _under_fire_fence, _with_job, save_jobs

    def apply(jobs, _i, job):
        kept = keep_run_now(job, attempt, error, success=success, status=None)
        if kept:
            save_jobs(jobs)
        return kept

    return _under_fire_fence(job_id, lambda: _with_job(job_id, apply, False))


def slot_used_or_release(job_id: str, attempt: dict[str, Any], lost: str = "") -> bool:
    """True, and nothing written: the lost run took the job's slot. Else the pending slot of a one-shot is not the one
    it was for: like a hand run's, its ledger row stays and the job only loses the dead claims, as a ``last_run_at``
    would say the job ran. Also False without the fire fence, when ``mark_job_run`` writes nothing either, and when
    the lost run is recorded here, as *lost*, because a run-now outlives it (``keep_run_now``)."""
    from cron.jobs import _under_fire_fence, _with_job, save_jobs

    def apply(jobs, _i, job):
        if not slot_unused(job, attempt):
            if not lost or not keep_run_now(job, attempt, lost):
                return True
            save_jobs(jobs)
            return False
        for claim in ("fire_claim", "run_claim"):
            if job.get(claim) is not None:
                job[claim] = None
        keep_slot(job, attempt)
        save_jobs(jobs)
        return False

    return _under_fire_fence(job_id, lambda: _with_job(job_id, apply, True))


def drop_expired(job: dict[str, Any]) -> bool:
    """A queued run-now nobody started within its grace is dropped, and only it: the slot it was ahead of is due again.
    False when *job* (the stored record) has no such slot."""
    if not queued(job) or job[RESTORE_KEY] is None:
        return False
    job["next_run_at"] = job[RESTORE_KEY]
    for key in _MARKERS:
        job.pop(key, None)
    return True


_MARKERS = ("manual_run_at", RESTORE_KEY, "manual_run_prompt")


def held_markers(job: dict[str, Any]) -> dict[str, Any]:
    """The run-now markers of a ``trigger_job`` that landed while this extra fire was in flight: the
    claim popped RESTORE_KEY in its own save, so a ``queued`` job at completion was triggered
    after the claim (``fire_claim.at`` cannot tell: the heartbeat refreshes it). That trigger is
    its own run-now, so the caller puts these back after the outcome clears the markers."""
    return {key: job[key] for key in _MARKERS if key in job} if queued(job) else {}


def reschedule(job: dict[str, Any], at: str) -> None:
    """Move ``next_run_at`` from a failure-path planner (the quota hold). A queued
    run-now's marker moves with it: the run-now is delayed, not turned into a scheduled fire that
    would spend a repeat run and drop the slot saved in RESTORE_KEY."""
    if queued(job):
        job["manual_run_at"] = at
    job["next_run_at"] = at


def settle(job: dict[str, Any], now: str) -> None:
    """After an extra fire: ``repeat.completed`` untouched, the job keeps its pending slot, and a
    run-now queued during the run (``queued``) is left for its own claim. A slot that passed while
    the run was in flight: a one-shot fires at once; a recurring job DROPS it and takes its next
    natural occurrence, as on a scheduled run (the tick's pre-run advance has usually moved it
    already, and keeping it due would make every tick during the run log a lost-claim fire)."""
    from cron.jobs import compute_next_run

    if queued(job) or _future_slot(job.get("next_run_at"), datetime.fromisoformat(now)):
        return
    if job.get("schedule", {}).get("kind") == "once":
        job["next_run_at"] = now
    else:
        job["next_run_at"] = compute_next_run(
            job["schedule"], now, timezone=job.get("timezone")) or job.get("next_run_at")
