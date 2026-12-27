"""Recurring agent cron jobs this host holds back (the Studio agent pause and the agent start line), and what says so.

A held job keeps its ``next_run_at`` and fires once when the hold ends. The start line can be set to hold for good, so a
hold is never silent: the due scan logs each held job that is due, and ``hermes cron list`` names the hold (t_12c62771).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Collection
from datetime import datetime
from typing import Any, Optional

from cron.lanes import job_lane

logger = logging.getLogger("cron.scheduler")

_RELOG_S = 3600.0
_logged: dict[tuple[str, str], tuple[str, float]] = {}  # (cron dir, job id) -> (due slot, monotonic time of its line)


def is_held(job: dict[str, Any], exempt: Collection[str]) -> bool:
    """Does a hold apply to *job*? Never to a script, a one-shot, or an id or exact name in *exempt*."""
    return (job_lane(job) != "script" and (job.get("schedule") or {}).get("kind") != "once"
            and job.get("id") not in exempt and job.get("name") not in exempt)


def hold_reason(job_id: str) -> Optional[str]:
    """Why this host does not start the stored job *job_id* now, or None."""
    from cron.jobs import get_job
    from hermes_cli import studio_agent_pause

    job = get_job(job_id)
    return studio_agent_pause.start_wait() if job and is_held(job, studio_agent_pause.exempt_cron_jobs()) else None


def drop_held(jobs: list[dict[str, Any]], reason: str, exempt: Collection[str], now: datetime) -> list[dict[str, Any]]:
    """*jobs* without the held ones. A held job that is due gets one WARNING per slot, repeated hourly."""
    from cron.jobs import _current_cron_store, _elapsed_seconds, _parse_aware, is_job_runnable
    from cron.occurrences import spread_offset_seconds

    store = str(_current_cron_store().cron_dir)
    kept = []
    for job in jobs:
        if not is_held(job, exempt):
            kept.append(job)
            continue
        slot = str(job.get("next_run_at"))
        due_at = _parse_aware(slot)
        if due_at is None or not is_job_runnable(job):
            continue
        if _elapsed_seconds(now, due_at) < spread_offset_seconds(job, slot):
            continue
        key, mono = (store, str(job.get("id"))), time.monotonic()
        last = _logged.get(key)
        if last is None or last[0] != slot or mono - last[1] >= _RELOG_S:
            _logged[key] = (slot, mono)
            logger.warning(
                "Cron job '%s' (%s) is due since %s and not fired: %s. It fires once when the hold ends; to run it "
                "anyway, list its id in config studio_agent_pause.exempt_cron_jobs",
                job.get("name"), job.get("id"), slot, reason)
    return kept
