"""Manual runs are EXTRA fires: a run-now (``cronjob run``, ``hermes cron run``, dashboard Run,
gateway-forwarded ``trigger_job``) leaves the job's pending scheduled occurrence and its
``repeat`` budget alone. Without this a test-fire of an ``in 30m`` reminder completed the
one-shot and the real reminder never fired; a recurring ``repeat.times=N`` job lost one of N.

The claim (``claim_job_for_fire``) decides once, under the jobs lock, and stamps the pending
slot on ``fire_claim["extra_slot"]``; every later step (``claim_dispatch``, ``mark_job_run``)
reads that stamp, so a crash between claim and completion leaves ``next_run_at`` on the slot.
"""
from datetime import datetime, timedelta
from itertools import takewhile
from typing import Any, Optional

from cron import skew_cuts

RESTORE_KEY = "manual_run_restore_at"  # trigger_job's overwritten next_run_at
_CLAIM_KEY = "extra_slot"
# What a one-shot's claim took, for the boot that finds its run lost: the slot it used up (None: an extra fire) and the
# run-now it started. The ledger row of the run is older than the claim, so its times can tell neither.
_USED_KEY, _REQUEST_KEY = "used_slot", "request"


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


def own_time(job: dict[str, Any]) -> Optional[datetime]:
    """The time a one-shot was set for. ``settle`` and a boot move its slot past that, never its schedule."""
    from cron import jobs_time

    run_at = (job.get("schedule") or {}).get("run_at")
    return jobs_time.oneshot_instant(run_at, jobs_time.zone_for_job(job)) if run_at else None


def due_at_once(job: dict[str, Any]) -> bool:
    """The slot of a one-shot, also one under a queued run-now, is not its own time: its owner set a time that had
    passed (``edited_slot``), or ``settle`` or a boot moved it. What held it up since does not make it missed."""
    from cron import jobs_time

    slot, due = restore_target(job), own_time(job)
    at = jobs_time.oneshot_instant(slot, jobs_time.zone_for_job(job)) if slot else None
    return at is not None and due is not None and at.timestamp() != due.timestamp()


def _same_time(new: datetime, old: datetime) -> bool:
    """*new* is *old*, or what an editor that shows no seconds makes of it."""
    return new.timestamp() in (old.timestamp(), old.replace(second=0, microsecond=0).timestamp())


def edited_slot(job: dict[str, Any], updated: dict[str, Any], now: datetime) -> Optional[str]:
    """The ``next_run_at`` of a job whose edit sets a schedule: as computed, but for a one-shot not paused. A time that has passed is due from the edit on, so
    nothing counts it as missed since. An editor that sends the same time along with another change moves nothing: the
    slot can be one that ran, or one ``settle`` moved. Nor does one that cut the time to the minute: *updated* gets the
    seconds back."""
    due, own = own_time(updated) if updated.get("state") != "paused" else None, own_time(job)
    passed = due is not None and due.timestamp() < now.timestamp()
    if due is not None and own is not None and job.get("next_run_at") and (
            due.timestamp() == own.timestamp() or passed and _same_time(due, own)):
        if due.timestamp() != own.timestamp():
            updated["schedule"] = {**updated["schedule"], "run_at": own.isoformat()}
        return job["next_run_at"]
    return now.isoformat() if passed else updated.get("next_run_at")


def _future_slot(value: Any, now: datetime) -> Optional[str]:
    from cron.jobs import _parse_aware

    parsed = _parse_aware(value) if isinstance(value, str) else None
    return value if parsed is not None and parsed > now else None


def slot_came_by(job: dict[str, Any], at: datetime) -> bool:
    """Whether the slot of *job*, also one under a queued run-now, had come by *at*."""
    slot = restore_target(job)
    return slot is not None and _future_slot(slot, at) is None


def takes_slot(job: dict[str, Any], now: datetime) -> bool:
    """The queued run-now, started at *now*, is the run of the slot under it too."""
    return queued(job) and job[RESTORE_KEY] is not None and slot_came_by(job, now)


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
    slot = pending_slot(job, now, manual_fire)
    if (job.get("schedule") or {}).get("kind") == "once":
        job["fire_claim"].update({_USED_KEY: None if slot else restore_target(job),
                                  _REQUEST_KEY: job["manual_run_at"] if queued(job) else None})
    if slot:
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


def held(job: dict[str, Any], attempt: dict[str, Any]) -> dict[str, Any]:
    """*attempt* with the claims its death left on *job*, before they are released. Without them (a later pass), only
    the attempt's ledger row speaks for it."""
    return {**attempt, "claim": job.get("fire_claim"), "dispatched": bool(job.get("run_claim"))}


def _same_instant(one: Any, other: Any) -> bool:
    from cron.jobs import _occ_instant

    return _occ_instant(one) == _occ_instant(other)


def _has_replay(job: dict[str, Any]) -> bool:
    """The queued fire is the replay of a run a clean stop cut (``consume_replay_markers``), or a run-now that stands for
    it too. The cut run may have sent its message, so a replay that dies before the fire claim is not tried again."""
    return bool(job.get("restart_requeue_count")) and job.get("manual_run_at") is not None and (
        job["manual_run_at"] == job.get("next_run_at"))


def _over_replay(job: dict[str, Any]) -> bool:
    """A run-now asked for over a waiting replay with no slot of its own: the slot saved under it is that replay."""
    return _has_replay(job) and queued(job) and job[RESTORE_KEY] is not None and due_at_once(job)


def ends_replay(job: dict[str, Any]) -> bool:
    """A run-now asked for now takes nothing over from a replay of the one-shot: its own loss is its own."""
    return (job.get("schedule") or {}).get("kind") == "once" and bool(job.get("restart_requeue_count")) and not (
        _over_replay(job) or _has_replay(job) and RESTORE_KEY not in job)


def leave_replay(job: dict[str, Any]) -> None:
    """The run-now that is started again (``redispatched``) is the only thing left: a replay under it died with it."""
    if _over_replay(job):
        job[RESTORE_KEY] = None
        job.pop("restart_requeue_count")


def never_started(attempt: dict[str, Any]) -> bool:
    """Whether the gateway of *attempt* (``held``) died between the dispatch and the fire claim, which every run takes
    first. A slot lost there twice is not tried again: the dispatch itself may be what kills the gateway."""
    from cron.shutdown_replay import _unstarted_attempts

    if attempt.get("claim", True) is not None:
        return False
    unstarted = attempt.get("status") in ("claimed", "unknown") and not attempt.get("started_at")
    return (bool(attempt.get("dispatched") or unstarted)
            and not (unstarted and _unstarted_attempts(attempt["job_id"], attempt.get("scheduled_instant")) > 1))


def lost_dispatches(job: dict[str, Any]) -> int:
    """How often the scan started the queued run-now of a one-shot and its gateway died before the fire claim."""
    from cron.executions import _transaction
    from cron.jobs import _instant_before, _parse_aware

    asked = _parse_aware(job.get("manual_run_at"))
    if asked is None or (job.get("schedule") or {}).get("kind") != "once":
        return 0
    with _transaction() as ledger:
        rows = ledger.execute(
            "SELECT claimed_at FROM executions WHERE job_id=? AND scheduled_instant IS NULL AND source='builtin' "
            "AND started_at IS NULL AND status IN ('claimed', 'unknown')", (str(job["id"]),)).fetchall()
    return sum((at := _parse_aware(text)) is not None and not _instant_before(at, asked) for (text,) in rows)


def _redispatch_owed(job: dict[str, Any], now: datetime) -> bool:
    """A queued run-now lost that way is late through the death, not its asker. Once, as for a slot (``never_started``),
    up to the age of a replay, and never a replay alone."""
    from cron.jobs import _elapsed_seconds, _parse_aware
    from cron.shutdown_replay import _max_age_s

    asked = _parse_aware(job.get("manual_run_at"))
    return (asked is not None and (_over_replay(job) or not _has_replay(job))
            and _elapsed_seconds(now, asked) <= _max_age_s() and lost_dispatches(job) == 1)


def redispatched(job: dict[str, Any], attempt: dict[str, Any], now: datetime) -> bool:
    """The queued run-now that *attempt* (``held``) died with before its fire claim is started again. Not when the slot
    it was ahead of has come: that runs without it."""
    return (_died_queued(job, attempt) and never_started(attempt) and not _older_than_slot(job, now)
            and _redispatch_owed(job, now))


def _died_queued(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """*attempt* died before its fire claim: its own run-now still covers the slot. A run-now queued after it is
    another run."""
    from cron.jobs import _instant_before, _parse_aware

    if _REQUEST_KEY in (attempt.get("claim") or {}):
        return False
    claimed = _parse_aware(attempt.get("claimed_at"))
    asked = _parse_aware(job.get("manual_run_at")) if queued(job) else None
    return asked is not None and claimed is not None and not _instant_before(claimed, asked)


def slot_unused(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """Whether a one-shot's pending slot is not the one *attempt* (an executions row) ran for: a run-now ahead of
    the slot, or a slot the job was moved to since. Its claim names the slot it used. Without one (a later pass, a
    claim of an older version) the attempt does, except a run-now, which used none that was still to come then."""
    from cron.jobs import _instant_before, _parse_aware

    slot = _parse_aware(restore_target(job))  # under a queued run-now, the slot it saved
    if slot is None or (job.get("schedule") or {}).get("kind") != "once":
        return False
    claim = attempt.get("claim") or {}
    if _USED_KEY in claim or claim.get(_CLAIM_KEY):
        used, own = _parse_aware(claim.get(_USED_KEY) or ""), own_time(job)
        # Its own time too: a one-shot moved away and back again during the run is on the slot that run used.
        return used is None or used.timestamp() != slot.timestamp() and not (own and _same_time(own, used))
    if never_started(attempt):
        # A replay leaves only a slot still to come, never the one of the run it was for.
        return not _has_replay(job) or queued(job) and not due_at_once(job)
    if not _died_queued(job, attempt) and (ran_for := _parse_aware(attempt.get("scheduled_instant"))) is not None:
        return ran_for.timestamp() != slot.timestamp()
    claimed = _parse_aware(attempt.get("claimed_at"))
    return claimed is not None and _instant_before(claimed, slot)


def left_slot(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """``slot_unused`` by the claims still on *job* (``held``). Where only the claim proves it, or its owner set a past
    time during the run, the slot is due now: the passes after this one see it without the claim, and no stop made it
    late."""
    from cron.jobs import _hermes_now

    if not slot_unused(job, attempt):
        return False
    if attempt.get("claim") and (due_at_once(job) or not slot_unused(job, {**attempt, "claim": {}})):
        settle(job, _hermes_now().isoformat())
    return True


def moved_during_run(job: dict[str, Any]) -> bool:
    """The run that holds the fire claim left the one-shot no slot, and its owner has set another time since."""
    claim = job.get("fire_claim")
    return (isinstance(claim, dict) and _USED_KEY in claim and not claim.get(_CLAIM_KEY)
            and slot_unused(job, {"claim": claim}))


def asked_since(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """A run-now queued after *attempt* was claimed: another run, whatever became of that one. Also one that *attempt*
    only dispatched (``redispatched``)."""
    from cron.jobs import _hermes_now, _parse_aware

    if not queued(job):
        return False
    claim = attempt.get("claim") or {}
    if _REQUEST_KEY in claim:  # a request can come between the attempt's row and its claim, which then took it
        return not _same_instant(claim[_REQUEST_KEY], job["manual_run_at"])
    return _parse_aware(attempt.get("claimed_at")) is not None and (
        not _died_queued(job, attempt) or redispatched(job, attempt, _hermes_now()))


def _older_than_slot(job: dict[str, Any], now: datetime) -> bool:
    """The queued run-now was asked for over its grace ago, ahead of a slot that is due by now. A dispatch hold in
    between made it late, but the slot is due too, and that runs with the job's own prompt. Ahead of the job's own time:
    a boot or the end of a run can have moved the slot past a request that came after it."""
    from cron.jobs import ONESHOT_GRACE_SECONDS, _elapsed_seconds, _instant_before, _parse_aware

    asked, due = _parse_aware(job["manual_run_at"]), own_time(job)
    return (asked is not None and due is not None and _instant_before(asked, due) and slot_came_by(job, now)
            and _elapsed_seconds(now, asked) > ONESHOT_GRACE_SECONDS)


def refused_since(job_id: str, execution_id: str) -> bool:
    """Was a fire of the job refused after the run *execution_id* was claimed?"""
    from cron.executions import is_refused, list_executions

    since = takewhile(lambda row: row["id"] != execution_id, list_executions(job_id=job_id))  # newest first
    return any(is_refused(row) for row in since)


def refused_fire_owed(job: dict[str, Any], execution_id: str) -> bool:
    """A recurring job whose lost run *execution_id* had a fire refused over it, and that still has a queued run-now or
    a slot that came due since. Recording the lost run on the job would drop both (``mark_job_run``); the run that is
    owed records its own outcome."""
    from cron.jobs import _instant_at_or_before, _parse_aware, _hermes_now

    if (job.get("schedule") or {}).get("kind") == "once":
        return False
    due = _parse_aware(job.get("next_run_at"))
    if not (queued(job) or job.get("pending_slot") or due is not None and _instant_at_or_before(due, _hermes_now())):
        return False
    return refused_since(job["id"], execution_id)


def _past_grace(job: dict[str, Any], now: datetime) -> bool:
    """Nobody started the queued run-now in its grace, and no store outage, dispatch hold or dead gateway explains
    that."""
    from cron import store_health
    from cron.dispatch_hold import grace_starts_at
    from cron.jobs import ONESHOT_GRACE_SECONDS, _current_cron_store, _parse_aware

    asked = _parse_aware(job.get("manual_run_at"))
    if asked is None:
        return False
    cron_dir, due_at = _current_cron_store().cron_dir, asked.timestamp()
    return (now.timestamp() - grace_starts_at(cron_dir, due_at, ONESHOT_GRACE_SECONDS) > ONESHOT_GRACE_SECONDS
            and not store_health.outage_covers(cron_dir, due_at, ONESHOT_GRACE_SECONDS)
            and not _redispatch_owed(job, now))


def stop_delayed_request(job: dict[str, Any], stopped: Optional[datetime], now: datetime) -> bool:
    """A clean stop at *stopped* kept the queued run-now from its start ahead of a slot still to come. Not one that was
    past its grace by then and would be in it again when the slot comes: its prompt would go out with the reminder."""
    from cron.jobs import ONESHOT_GRACE_SECONDS, _elapsed_seconds, _parse_aware

    if not queued(job) or not _future_slot(job[RESTORE_KEY], now):
        return False
    asked, slot = _parse_aware(job["manual_run_at"]), _parse_aware(job[RESTORE_KEY])
    return asked is not None and slot is not None and (stopped is None or _elapsed_seconds(stopped, asked) <= ONESHOT_GRACE_SECONDS
            or _elapsed_seconds(slot, now) > ONESHOT_GRACE_SECONDS)


def request_waits(job: dict[str, Any], attempt: dict[str, Any]) -> bool:
    """A one-shot whose slot *attempt* used up still owes a run-now queued since, one the next scan would start."""
    from cron.jobs import _hermes_now
    from cron.missed_runs import job_catches_up

    return ((job.get("schedule") or {}).get("kind") == "once" and asked_since(job, attempt)
            and (job_catches_up(job) or not _past_grace(job, _hermes_now())))


def keep_request(job: dict[str, Any], success: bool, error: Optional[str], status: Optional[str] = None) -> None:
    """Record the outcome of the run that used up the slot, and leave only the queued run-now (``request_waits``)."""
    from cron.jobs import _record_run_outcome, _hermes_now

    request = {**held_markers(job), RESTORE_KEY: None}
    _record_run_outcome(job, success, error, None, status, _hermes_now().isoformat())
    job.update(request)
    free_dispatch(job)


def keep_slot(job: dict[str, Any], attempt: dict[str, Any]) -> None:
    """Leave a one-shot due at the slot *attempt* did not use (``slot_unused``): one dispatch to run on, as the run that
    died may have spent the last one, and none of that run's markers (its one-use prompt). A run-now queued after it
    keeps its own, and so does one that is dispatched again (``redispatched``)."""
    from cron.jobs import _hermes_now

    if _died_queued(job, attempt) and not redispatched(job, attempt, _hermes_now()):
        job["next_run_at"] = job[RESTORE_KEY]
    if not queued(job):
        drop_markers(job)
    free_dispatch(job)


def free_dispatch(job: dict[str, Any]) -> None:
    repeat = job.get("repeat")
    if not isinstance(repeat, dict):
        return
    times = repeat.get("times")
    if isinstance(times, int) and times > 0:
        repeat["completed"] = min(int(repeat.get("completed") or 0), times - 1)


def slot_used_or_release(job_id: str, attempt: dict[str, Any], success: bool = False, error: Optional[str] = None,
                         status: Optional[str] = None) -> bool:
    """True, and nothing written: the lost run took the job's slot and nothing else waits. Else the pending slot of a
    one-shot is not the one it was for: like a hand run's, its ledger row stays and the job only loses the dead claims,
    as a ``last_run_at`` would say the job ran. Or a run-now was queued since: the outcome given here is recorded and the
    run-now stays. Also False without the fire fence, when ``mark_job_run`` writes nothing either."""
    from cron.jobs import _hermes_now, _under_fire_fence, _with_job, save_jobs

    def apply(jobs, _i, job):
        lost = held(job, attempt)
        if left_slot(job, lost):
            keep_slot(job, lost)
        elif redispatched(job, lost, _hermes_now()):
            leave_replay(job)  # only the run-now is left, and it waits as it did
        elif request_waits(job, lost):
            keep_request(job, success, error, status)
        else:
            return True
        for claim in ("fire_claim", "run_claim"):
            if job.get(claim) is not None:
                job[claim] = None
        save_jobs(jobs)
        return False

    return _under_fire_fence(job_id, lambda: _with_job(job_id, apply, True))


def drop_expired(job: dict[str, Any], now: datetime) -> bool:
    """A one-shot's queued run-now nobody started within its grace is dropped, and only it: the slot it was ahead of
    counts again, and with none (``keep_request``) nothing is left to run. ``catch_up`` starts it late, but not in
    place of a slot that is due by now."""
    from cron.missed_runs import job_catches_up

    if (not queued(job) or (job.get("schedule") or {}).get("kind") != "once"
            or job.get("fire_claim") or job.get("run_claim")
            or not (_past_grace(job, now) or _older_than_slot(job, now))
            or job_catches_up(job) and (job[RESTORE_KEY] is None or _future_slot(job[RESTORE_KEY], now))):
        return False
    job["next_run_at"] = job[RESTORE_KEY]
    drop_markers(job)
    return True


def queue_replay(job: dict[str, Any], attempt: dict[str, Any], slot: Optional[str], now: str) -> None:
    """Start the run a stop cut once more, ahead of *slot* if one is still to come. The slot under the run-now of the
    cut run is gone with it: that run was for both."""
    if asked_since(job, attempt):  # past its grace; its prompt is not the cut run's
        drop_markers(job)
    job.pop(RESTORE_KEY, None)
    if slot:
        job[RESTORE_KEY] = slot
    job["next_run_at"] = job["manual_run_at"] = now


_MARKERS = ("manual_run_at", RESTORE_KEY, "manual_run_prompt")


def drop_markers(job: dict[str, Any]) -> None:
    for key in _MARKERS:
        job.pop(key, None)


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
    already, and keeping it due would make every tick during the run log a lost-claim fire). A one-shot's
    slot under a queued run-now moves too, or this run's ``last_run_at`` would read as a run of it. With
    ``catch_up: false`` it stays where it is, as the run does not excuse a late start, unless it was ``due_at_once``."""
    from cron.jobs import compute_next_run

    once = job.get("schedule", {}).get("kind") == "once"
    if _future_slot(restore_target(job), datetime.fromisoformat(now)):
        return
    if once and job.get("catch_up") is False and not due_at_once(job):
        return
    if queued(job):
        if once and job[RESTORE_KEY] is not None:
            job[RESTORE_KEY] = now
    elif once:
        job["next_run_at"] = now
    else:
        job["next_run_at"] = compute_next_run(
            job["schedule"], now, timezone=job.get("timezone")) or job.get("next_run_at")
