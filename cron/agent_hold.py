"""Recurring agent cron jobs this host holds back (the Studio agent pause, and the agent start line when
config ``studio_agent_pause.hold_cron_jobs`` is on), and what says so.

A held job keeps its ``next_run_at``; when the hold ends, the missed-run rule (cron/missed_runs.py) runs that slot once or
skips it. The start line can be set to hold for good, so a hold is never silent: the due scan logs each held job that is
due, and ``hermes cron list`` names the hold (t_12c62771).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any, Optional

from cron.lanes import job_lane

logger = logging.getLogger("cron.scheduler")

_RELOG_S = 3600.0
# (cron dir, job id, "due" or "error") -> (due slot, "" for an error; monotonic time of its line)
_logged: dict[tuple[str, str, str], tuple[str, float]] = {}


def _log_now(key: tuple[str, str, str], slot: str) -> bool:
    """Is the line *key* owed now? Once per *slot*, then again every ``_RELOG_S``; a True books it."""
    last, mono = _logged.get(key), time.monotonic()
    if last is not None and last[0] == slot and mono - last[1] < _RELOG_S:
        return False
    _logged[key] = (slot, mono)
    return True


def is_held(job: dict[str, Any], exempt: Collection[str]) -> bool:
    """Does a hold apply to *job*? Never to a script, a one-shot, or an id or exact name in *exempt*."""
    return (job_lane(job) != "script" and (job.get("schedule") or {}).get("kind") != "once"
            and job.get("id") not in exempt and job.get("name") not in exempt)


def hold_reason(job_id: str) -> Optional[str]:
    """Why this host does not start the stored job *job_id* now, or None. A row that ``runs_on`` gives to another
    computer is not this host's to hold."""
    from cron.jobs import get_job
    from cron.runs_on import rows_for_this_host
    from hermes_cli import studio_agent_pause

    job = get_job(job_id)
    if not job or not is_held(job, studio_agent_pause.exempt_cron_jobs()) or not rows_for_this_host([job]):
        return None
    return studio_agent_pause.cron_wait()


def _on_release(job: dict[str, Any], due_at: datetime, now: datetime) -> str:
    """What the scan after the hold does with the held slot *due_at*, by the rule that scan uses."""
    from cron.missed_runs import job_catches_up, late_window_seconds, skipped_on_to

    if job.get("manual_run_at") == job.get("next_run_at") or job_catches_up(job):
        return "It fires once when the hold ends"
    grace = late_window_seconds(job)
    if next_slot := skipped_on_to(job, due_at, now, grace):
        return f"This slot is skipped when the hold ends; the next run is {next_slot} at the earliest"
    return (f"It fires once if the hold ends by {(due_at + timedelta(seconds=grace)).isoformat()}; "
            "after that this slot is skipped")


def _warn_if_due(job: dict[str, Any], reason: str, now: datetime, store: str) -> None:
    from cron.jobs import _instant_after, _parse_aware, is_job_runnable
    from cron.occurrences import spread_holds

    slot = str(job.get("next_run_at"))
    due_at = _parse_aware(slot)
    if due_at is None or not is_job_runnable(job) or _instant_after(due_at, now) or spread_holds(job, due_at, now):
        return
    if not _log_now((store, str(job.get("id")), "due"), slot):
        return
    logger.warning(
        "Cron job '%s' (%s) is due since %s and not fired: %s. %s; to run it anyway, list its id in config "
        "studio_agent_pause.exempt_cron_jobs",
        job.get("name"), job.get("id"), slot, reason, _on_release(job, due_at, now))


def drop_held(jobs: list[dict[str, Any]], reason: str, exempt: Collection[str], now: datetime) -> list[dict[str, Any]]:
    """*jobs* without the held ones. A held job that is due gets one WARNING per slot, repeated hourly."""
    from cron.jobs import _current_cron_store

    store = str(_current_cron_store().cron_dir)
    kept = []
    for job in jobs:
        if not is_held(job, exempt):
            kept.append(job)
            continue
        try:
            _warn_if_due(job, reason, now, store)
        except Exception:  # one malformed record must not abort the scan of the others
            if _log_now((store, str(job.get("id")), "error"), ""):
                logger.exception("Cron job %r is held; could not say whether it is due", job.get("name") or job.get("id"))
    return kept
