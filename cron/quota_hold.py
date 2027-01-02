"""Hold a job's fires while a provider's usage window is known to be closed (#89376).

A quota-exhausted provider answers with an explicit ``retry after <N>s`` (Codex 429: the
``AuthError`` from ``hermes_cli.auth_codex._codex_quota_exhausted_error``). When the whole
fallback chain is unavailable, re-firing on cadence is guaranteed to fail identically until
the window reopens — every fire is a usage probe plus a delivered failure alert. The failing
run's alert says the job is held; ``mark_job_run`` then parks ``next_run_at`` at the recovery
boundary (or the first legal occurrence after it, when several fall inside the window) and
stamps ``quota_hold_until`` so the stale-error re-arm
(``cron.jobs._job_is_stale_error_recurring``) does not pull the job back early.

Complement to ``cron/unreachable_retry.py``: this one moves ``next_run_at`` out of a known
closed provider window. Any run that reaches the model clears the marker.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from cron import extra_fire
from hermes_time import now as _hermes_now, safe_strftime

logger = logging.getLogger("cron.scheduler")

# Persisted while a hold is active: ISO instant the job was parked at.
STATE_KEY = "quota_hold_until"
SCHEDULE_EXPR_KEY = "quota_hold_cron_expr"
# ``at``: when the provider's window ends. The job can be parked later than that: on the next slot of its schedule, when
# the window swallowed slots. ``slot``: the slot of the run that failed (none: a run by hand). ``passed``: a scan after
# ``at`` found the expression unedited (``note_passed``). Kept over an edit, until a run reaches the model or the next hold.
DEADLINE_KEY = "quota_hold_deadline"
# In the place of the failed run's expression when no row tells it. It is no expression, so it equals none.
UNKNOWN_EXPR = "?"

# The provider's remaining seconds were measured when the probe ran; by the time the run is
# recorded a little wall clock has passed, so land clearly past the boundary.
HOLD_SLACK_SECONDS = 60

_RETRY_AFTER_RE = re.compile(r"retry after (\d+)s", re.IGNORECASE)


def hold_seconds_from_failure(exc: BaseException) -> Optional[float]:
    """Seconds the provider said it will stay closed, or None when *exc* (or anything in its
    cause chain) is not a rate-limited ``AuthError`` carrying a wait hint. Anchored on the
    AuthError itself, never on arbitrary text, so an unrelated "retry after" in an agent's
    output cannot park a job."""
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error

    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, AuthError) and is_rate_limited_auth_error(cur):
            hint = getattr(cur, "retry_after", None)
            if hint is None:
                m = _RETRY_AFTER_RE.search(str(cur))
                hint = float(m.group(1)) if m else None
            return float(hint) if hint is not None and float(hint) > 0 else None
        cur = cur.__cause__ or cur.__context__
    return None


def hold_active(job: dict[str, Any], now: Optional[datetime] = None) -> bool:
    """True while the job is parked inside a provider window (an expired marker is inert)."""
    from cron.jobs import _instant_after, _parse_aware  # late: jobs imports this module's helpers

    from cron.occurrence_store import active_row

    row = active_row(job, state="held", at=job.get(STATE_KEY) or job.get("next_run_at"))
    until = _parse_aware(row.not_before if row and row.hold_reason == "quota" else job.get(STATE_KEY))
    return until is not None and _instant_after(until, now or _hermes_now())


def unpark(job: dict[str, Any]) -> None:
    """The job is no longer parked. When the provider reopens stays on record."""
    job.pop(STATE_KEY, None)
    job.pop(SCHEDULE_EXPR_KEY, None)


def clear_state(job: dict[str, Any]) -> None:
    unpark(job)
    job.pop(DEADLINE_KEY, None)


def deadline_of(job: dict[str, Any]) -> Optional[str]:
    """When the provider's window of the last hold ends."""
    return (job.get(DEADLINE_KEY) or {}).get("at")


def _parked_recovery(job: dict[str, Any], next_run: Optional[str]) -> Optional[tuple[datetime, str]]:
    """The provider's deadline and the expression of the off-lattice cron fire ``plan_hold`` parked at *next_run*.
    None: the job is not parked there, or on a slot of its schedule."""
    from cron.jobs import _parse_aware
    from cron.occurrence_store import active_row

    if (job.get("schedule") or {}).get("kind") != "cron" or not next_run:
        return None
    row = active_row(job, state="held", at=next_run)
    if row and row.hold_reason == "quota":
        until, expr = row.not_before, row.schedule_key if row.cause == "retry" else None
    else:
        until, expr = job.get(STATE_KEY), job.get(SCHEDULE_EXPR_KEY)
        if until != next_run:
            return None
    deadline = _parse_aware(until)
    return (deadline, expr) if deadline and expr else None


def _first_slot_from(job: dict[str, Any], at: datetime) -> Optional[str]:
    """The job's first slot at or after *at*."""
    from cron.jobs import _seconds_after, compute_next_run

    return compute_next_run(job["schedule"], _seconds_after(at, -1e-6).isoformat(), timezone=job.get("timezone"))


def deadline_before_slot(job: dict[str, Any]) -> Optional[datetime]:
    """The provider's deadline, when the hold moved a cron job past it, to a later slot of its schedule. None: no such
    hold, or one from before the deadline was stored."""
    from cron.jobs import _instant_before, _parse_aware

    parked, deadline = job.get(STATE_KEY), _parse_aware(deadline_of(job))
    if (job.get("schedule") or {}).get("kind") != "cron" or not parked or parked != job.get("next_run_at"):
        return None
    slot = _parse_aware(parked)
    return deadline if deadline and slot and _instant_before(deadline, slot) else None


def deadline_to_settle(job: dict[str, Any], now: datetime) -> Optional[datetime]:
    """``deadline_before_slot`` while an edit found at *now* is judged by it: before the deadline, and after it until a
    scan has noted that the job was unedited then. Nothing tells when such an edit was made, so no run is lost to it."""
    from cron.jobs import _instant_after

    deadline = deadline_before_slot(job)
    return deadline if deadline and (_instant_after(deadline, now) or not job[DEADLINE_KEY].get("passed")) else None


def note_passed(job: dict[str, Any], now: datetime, held_expr: Optional[str]) -> Optional[dict[str, Any]]:
    """The fields that say the deadline went by with the expression unedited: an edit from now on is an ordinary one.
    *held_expr*: the expression of the slot the job waits for. None: nothing to say."""
    from cron.jobs import _instant_after

    deadline = deadline_to_settle(job, now)
    if not deadline or _instant_after(deadline, now) or held_expr != job["schedule"].get("expr"):
        return None
    return {DEADLINE_KEY: {**job[DEADLINE_KEY], "passed": True}}


def at_deadline(job: dict[str, Any], failed_expr: str) -> dict[str, Any]:
    """The fields that park an edited job of ``deadline_before_slot`` at the deadline, as a recovery fire is parked:
    the due scan then settles what the new schedule owes."""
    from cron.jobs import NEXT_RUN_EXPR_KEY

    return {"next_run_at": deadline_of(job), STATE_KEY: deadline_of(job), SCHEDULE_EXPR_KEY: failed_expr,
            NEXT_RUN_EXPR_KEY: failed_expr}


def park_edited_slot(job: dict[str, Any], failed_expr: Optional[str]) -> bool:
    """For a job the rows begin to decide for. While the fields decide, ``cron edit`` ends the hold (``unpark``), so the
    job can wait for a slot inside the closed window, or for one after the deadline although the slot that failed is
    owed: park it at the deadline, as the same edit is in on mode. *failed_expr*: the expression of the failed run, if
    a row tells it."""
    from cron.jobs import _instant_after, _instant_before, _parse_aware

    schedule = job.get("schedule") or {}
    slot, deadline = _parse_aware(job.get("next_run_at") or ""), _parse_aware(deadline_of(job) or "")
    if (schedule.get("kind") != "cron" or job.get(STATE_KEY) or job.get("manual_run_at") or job.get("unreachable_retry")
            or not slot or not deadline
            or not (_instant_before(slot, deadline) or failed_expr and _instant_after(deadline, _hermes_now()))):
        return False
    job.update(at_deadline(job, failed_expr or UNKNOWN_EXPR))
    return True


def _failed_at(job: dict[str, Any]) -> Optional[str]:
    """The slot of the run that failed, else when that run ended. The two differ when a run outlasts its next slot."""
    return (job.get(DEADLINE_KEY) or {}).get("slot") or job.get("last_run_at")


def _slot_between(job: dict[str, Any], since: Optional[str], until: datetime) -> bool:
    """The schedule has a slot after *since* and before *until*."""
    from cron.jobs import _instant_before, _parse_aware, compute_next_run

    slot = _parse_aware(compute_next_run(job["schedule"], since, timezone=job.get("timezone")))
    return bool(slot) and _instant_before(slot, until)


def _keeps_failed_slot(job: dict[str, Any], failed_expr: str) -> bool:
    """The slot whose run failed, the last one of *failed_expr* up to ``_failed_at``, is also one of the edited
    schedule. Of an unknown expression only the slot on record tells. Wall clocks without an offset, as in
    ``compute_next_run``."""
    from cron import jobs

    failed = jobs._parse_aware(_failed_at(job) or "")
    if failed is None or not jobs._ensure_croniter() or jobs.croniter is None:
        return False
    wall = jobs._ensure_aware(failed, jobs.jobs_time.zone_for_job(job)).replace(tzinfo=None)
    if failed_expr == UNKNOWN_EXPR:
        return bool((job.get(DEADLINE_KEY) or {}).get("slot")) and jobs._cron_next_run_matches_expr(job["schedule"], wall)
    try:
        slot = jobs.croniter(failed_expr, wall + timedelta(seconds=1)).get_prev(datetime)
    except ValueError:  # croniter's errors; the old expression came from the registry
        return False
    return jobs._cron_next_run_matches_expr(job["schedule"], slot)


def _edit_owes_slot(job: dict[str, Any], until: datetime, failed_expr: str) -> bool:
    """The edited schedule has a slot from the failed one to the deadline, and no other soon after the deadline that
    stands for it (the half period of ``_recovery_worthwhile``)."""
    from cron.jobs import _elapsed_seconds, _parse_aware, _schedule_cadence_seconds

    after, cadence = _parse_aware(_first_slot_from(job, until)), _schedule_cadence_seconds(job["schedule"])
    return bool(after and cadence and _elapsed_seconds(after, until) >= cadence / 2
                and (_slot_between(job, _failed_at(job), until) or _keeps_failed_slot(job, failed_expr)))


def is_recovery_fire(job: dict[str, Any], next_run: str) -> bool:
    """True for the exact off-lattice cron fire parked by ``plan_hold``.

    An expression edited since keeps the fire only if one of its own slots is owed at the deadline
    (``_edit_owes_slot``); any other edited schedule must still re-anchor without firing. So must the failed
    expression, edited away and back, when its window swallowed slots: ``plan_hold`` gave it no recovery fire.
    """
    parked = _parked_recovery(job, next_run)
    if not parked:
        return False
    until, failed_expr = parked
    if failed_expr == job["schedule"].get("expr"):
        return not (job.get("last_run_at") and _slot_between(job, job["last_run_at"], until))
    return _edit_owes_slot(job, until, failed_expr)


def edited_hold(job: dict[str, Any], next_run: str) -> Optional[tuple[datetime, Optional[str]]]:
    """For a recovery fire the edited expression does not keep: the deadline, until when the job stays parked (a
    later edit is judged against it too), and the slot it then goes on with."""
    parked = _parked_recovery(job, next_run)
    return (parked[0], _first_slot_from(job, parked[0])) if parked else None


def _window_end(hold_seconds: float) -> datetime:
    from cron.jobs import _seconds_after

    return _seconds_after(_hermes_now(), float(hold_seconds) + HOLD_SLACK_SECONDS)


def _recovery_worthwhile(
    job: dict[str, Any], natural_next: datetime, window_end: datetime,
) -> bool:
    """One off-lattice recovery fire, and only for a sparse schedule.

    Bounded: a job already carrying ``quota_hold_until`` IS the recovery fire failing again, so
    it waits for the natural schedule instead of re-parking at every hold boundary (the
    probe-per-window cost the hold exists to prevent). Sparse: the natural occurrence must be at
    least half a cadence period past the boundary — the same half-period rule as
    ``cron.jobs._compute_grace_seconds`` — otherwise the recovery fire is a near-duplicate of the
    natural one (hourly job, hold ending at :58, would fire :58 AND :00).
    """
    from cron.jobs import _elapsed_seconds, _schedule_cadence_seconds

    if job.get(STATE_KEY):
        return False
    cadence = _schedule_cadence_seconds(job.get("schedule") or {})
    return bool(cadence) and _elapsed_seconds(natural_next, window_end) >= cadence / 2


def plan_hold(
    job: dict[str, Any], hold_seconds: float, *, recover_consumed_fire: bool = False,
    failed_slot: Optional[str] = None,
) -> bool:
    """Called under the jobs lock AFTER ``_advance_after_run`` computed the schedule's natural
    ``next_run_at`` for a failed run. A scheduled sparse cron may retry its consumed fire at the
    recovery boundary; manual runs keep the natural schedule. Otherwise coalesce fires through
    the closed window. *failed_slot*: the slot of the failed run, for an edit made later. Returns True when parked."""
    from cron.jobs import _instant_before, _parse_aware, compute_next_run

    schedule = job.get("schedule") or {}
    kind = schedule.get("kind")
    if kind not in {"cron", "interval"} or job.get("state") == "paused":
        clear_state(job)
        return False
    window_end = _window_end(hold_seconds)
    natural_next = _parse_aware(job.get("next_run_at"))
    blocked = natural_next is None or _instant_before(natural_next, window_end)
    recover = (kind == "cron" and not blocked and recover_consumed_fire
               and _recovery_worthwhile(job, natural_next, window_end))
    if not blocked and not recover:
        clear_state(job)
        return False
    if kind == "cron" and blocked and not extra_fire.queued(job):
        # Coalesce cron occurrences inside the closed window to the first legal instant after it.
        # A queued run-now is not an occurrence: it waits for the boundary, not the next slot.
        parked = compute_next_run(
            schedule, window_end.isoformat(), timezone=job.get("timezone")
        ) or window_end.isoformat()
    else:
        parked = window_end.isoformat()
    if recover:
        # Only the recovery fire is off-lattice; the coalesced instant is a legal occurrence.
        job[SCHEDULE_EXPR_KEY] = schedule.get("expr")
    else:
        job.pop(SCHEDULE_EXPR_KEY, None)
    extra_fire.reschedule(job, parked)
    job[STATE_KEY] = parked
    job[DEADLINE_KEY] = {"at": window_end.isoformat(), **({"slot": failed_slot} if failed_slot else {})}
    logger.warning(
        "Job '%s': provider usage window closed for %.0fs — holding fires until %s instead of "
        "failing on every cadence tick",
        job.get("name", job.get("id", "?")), float(hold_seconds), parked)
    return True


def hold_notice(job: dict[str, Any], hold_seconds: Optional[float]) -> str:
    """Line appended to the ONE failure alert delivered on entering the hold, else ""."""
    if not hold_seconds or (job.get("schedule") or {}).get("kind") not in {"cron", "interval"}:
        return ""
    window_end = _window_end(hold_seconds)
    hours = float(hold_seconds) / 3600.0
    return (
        f"\nThe provider's usage window is closed for about {hours:.1f}h. This job is held "
        f"through {safe_strftime(window_end, '%Y-%m-%d %H:%M %Z')} and resumes at the first safe "
        "opportunity afterwards; no further alerts are sent while the provider is unavailable."
    )


def preserve_on_edit(old: dict, updated: dict) -> bool:
    """An expression edit may move the slot, not reopen the provider window. A parked recovery fire stays parked, and
    a job the hold moved to a later slot goes back to the deadline: the due scan settles there what the schedule of
    that time owes (``is_recovery_fire``, ``edited_hold``). After the deadline an edit is an ordinary one."""
    from cron.jobs import _instant_after, _instant_before, _parse_aware, _seconds_after, compute_next_run
    from cron.occurrence_store import active_row

    schedule = updated.get("schedule") or {}
    if schedule.get("kind") != "cron" or not updated.get("next_run_at"):
        return False
    row = active_row(old, state="held", at=old.get("next_run_at"))
    until = _parse_aware(row.not_before) if row and row.hold_reason == "quota" else None
    if row is None or not until or not _instant_after(until, _hermes_now()):
        return False
    if row.cause == "retry":
        updated.update({"next_run_at": old["next_run_at"], STATE_KEY: old["next_run_at"],
                        SCHEDULE_EXPR_KEY: row.schedule_key})
        return True
    if deadline := deadline_before_slot(old):
        if not _instant_after(deadline, _hermes_now()):  # made now, so after it
            return False
        updated.update(at_deadline(old, row.schedule_key))
        return True
    slot = _parse_aware(updated["next_run_at"])
    if slot and _instant_before(slot, until):
        base = _seconds_after(until, -1).isoformat()
        updated["next_run_at"] = compute_next_run(schedule, base, timezone=updated.get("timezone")) or row.not_before
    updated.pop(SCHEDULE_EXPR_KEY, None)
    updated[STATE_KEY] = updated["next_run_at"]
    return True
