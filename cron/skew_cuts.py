"""A script run cut by the runner's code-skew drain (a deploy) is owed a re-run (t_87765894).

The cut is not the job's failure: it adds nothing to a failing streak, does not spend the job's one
gateway-restart re-fire and is not paged. The job's ``last_outcome`` row carries the debt until another
run is recorded over it. ``cut_s`` there is the run time of every attempt cut in a row; once it reaches the
job's own script timeout the job is not re-fired again, so a script that hangs gets no more unreported run
time than one that hangs, is cut once and then times out.

A debt that is not paid is a lost run. The due scan finds it (``note_lost``) and files one item naming every
run lost in that scan.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from cron import run_outcome

logger = logging.getLogger("cron.jobs")


def open_cut(job: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The job's ``last_outcome`` when its last recorded run was cut by the drain and not yet filed as lost.
    A row without ``cut_s`` was written before the debt was kept and carries none."""
    row = run_outcome.job_row(job or {})
    if row is not None and row.get("cut_by") == "code_skew" and "cut_s" in row and not row.get("filed"):
        return row
    return None


def seconds_cut_before(job: Optional[dict[str, Any]]) -> int:
    """Run time of the attempts cut in a row before the one in progress."""
    row = open_cut(job)
    return int(row.get("cut_s") or 0) if row and row.get("refire") else 0


def _lost_reason(job: dict[str, Any], row: dict[str, Any], now: datetime) -> Optional[str]:
    from cron import jobs as J

    if not row.get("refire"):
        return (f"deploys cut it for {int(row.get('cut_s') or 0)} s of run time in a row, its whole time limit, "
                "so it was not re-fired (too slow to finish between deploys, or hung)")
    if job.get(J.RESTART_REQUEUE_KEY) or (
            job.get("manual_run_at") and job["manual_run_at"] == job.get("next_run_at")):
        return None  # its re-fire is queued
    cut_at = J._parse_aware(job.get("last_run_at"))
    if cut_at is None:
        return None
    following = J._parse_aware(J.compute_next_run(
        job.get("schedule") or {}, job["last_run_at"], timezone=job.get("timezone")) or "")
    if (now - cut_at).total_seconds() > J.RESTART_REQUEUE_MAX_AGE_SECONDS or (following and following <= now):
        return "a deploy cut it and it was not re-run in its period"
    return None


def note_lost(job: dict[str, Any], scan: Any) -> None:
    """Queue the lost-run item for *job* (a due-scan copy, after its re-queue marker was applied)."""
    from cron import jobs as J

    row = open_cut(job)
    if (row is None or (job.get("schedule") or {}).get("kind") not in {"cron", "interval"}
            or J._claim_is_live(job.get("fire_claim"), scan.now, J.FIRE_CLAIM_TTL_SECONDS)
            or J._job_running_in_this_process(job["id"])):
        return
    why = _lost_reason(job, row, scan.now)
    if why is None:
        return
    job["last_outcome"] = {**row, "filed": True}
    scan.persist(job["id"], last_outcome=job["last_outcome"])
    if not scan.lost_cuts:  # filed once, after the save that stops the next scan from filing it again
        scan.on_saved.append(lambda: _file(scan.lost_cuts, scan.now))
    scan.lost_cuts.append((str(job["id"]), (
        f"'{job.get('name') or job['id']}' ({job['id']}), cut {job.get('last_run_at')}: {why}. "
        f"Next scheduled run: {job.get('next_run_at')}. Run it now: `hermes cron run {job['id']}`")))


def _file(lost: list[tuple[str, str]], now: datetime) -> None:
    from cron import shutdown_replay

    lines = [line for _id, line in lost]
    text = f"⚠️ cron lost a run: {lines[0]}" if len(lines) == 1 else "\n".join(
        [f"⚠️ {len(lines)} crons lost a run to a deploy", *(f"- {line}" for line in lines)])
    logger.warning("cron.skew_cut.lost %s", text)
    shutdown_replay.page_alerts(shutdown_replay._cutoff_key(f"stale-{lost[0][0]}", now), text)
