"""Operator-visible traces left in a job's output dir when the due scan or the dispatch-limit
guard removes a one-shot that never completed (``cron/jobs.py`` late-imports these)."""
import logging
from typing import Any, Optional

logger = logging.getLogger("cron.jobs")


def _write(job: dict[str, Any], text: str, what: str) -> bool:
    """Best-effort operator-visible trace in the job's output dir; never breaks the caller."""
    from cron.jobs import save_job_output

    try:
        save_job_output(job.get("id", ""), text)
        return True
    except Exception:
        logger.debug("Failed to write %s diagnostic for job %r", what, job.get("id"), exc_info=True)
        return False


def write_wedged(job: dict[str, Any]) -> None:
    """Trace for a wedged one-shot removal: dispatch was claimed but mark_job_run never ran
    (interrupted mid-run); removing it silently would leave no output, error, or record.

    A finite one-shot whose dispatch was claimed (``repeat.completed`` >= ``repeat.times``) but which never
    reached ``mark_job_run`` (``last_run_at`` is null) was interrupted mid-run — scheduler restart, gateway
    kill, or a non-Exception escape (#73973). The recovery guards remove such jobs so they stop appearing
    due, but a silent removal leaves the user with no output, no error, and no job record. Write a small
    diagnostic file into the job's output directory so the removal is observable and debuggable.
    """
    from cron.jobs import _hermes_now

    if job.get("last_run_at") is not None:
        return  # a prior run was recorded — normal completion race, not a wedge
    repeat = job.get("repeat") or {}
    claim = job.get("run_claim") or {}
    written = _write(
        job,
        "# Cron job removed without producing output\n\n"
        f"- job id: {job.get('id')}\n"
        f"- name: {job.get('name')}\n"
        f"- dispatch claimed: {repeat.get('completed', '?')}/{repeat.get('times', '?')}\n"
        f"- run claimed at: {claim.get('at', 'unknown')} by {claim.get('by', 'unknown')}\n"
        f"- removed at: {_hermes_now().isoformat()}\n\n"
        "This one-shot job's dispatch was claimed, but the run never "
        "completed (`last_run_at` was never written) — the scheduler "
        "process was most likely killed or restarted mid-execution. The "
        "job has been removed to stop it re-firing; recreate it to run "
        "again.\n",
        "wedged-oneshot")
    if written:
        logger.warning(
            "Job '%s': removed without a completed run — diagnostic written to "
            "its output directory",
            job.get("name", job.get("id", "?")))


def write_missed(
    job: dict[str, Any], next_run: str, *, window_seconds: Optional[float] = None,
) -> None:
    """Trace for a never-ran one-shot retired outside its catch-up window (else it would just vanish).

    Fork (t_9bfdd7e3 / #1087): the same text is queued for LOUD delivery to the job's own deliver
    target; the scheduler tick drains it. ``window_seconds``: the window that was applied (default
    ``ONESHOT_GRACE_SECONDS``). Best-effort: a failure never blocks the removal itself."""
    from cron import jobs

    if window_seconds is None:
        window_seconds = jobs.ONESHOT_GRACE_SECONDS
    try:
        now = jobs._hermes_now()
        due = jobs._parse_aware(next_run)
        late_txt = f"{int((now - due).total_seconds() // 60)} min" if due is not None else "unknown"
        text = (
            "# ⚠️ MISSED — scheduled job did NOT run (removed before firing, "
            "run time outside grace window)\n\n"
            f"- job id: {job.get('id')}\n"
            f"- name: {job.get('name')}\n"
            f"- scheduled run time: {next_run}\n"
            f"- past due by: {late_txt}\n"
            f"- catch-up window: {int(window_seconds)}s (cron.oneshot_catchup_s)\n"
            f"- removed at: {now.isoformat()}\n\n"
            "This one-shot NEVER RAN. Its run time is further in the past than "
            "the restart catch-up window (scheduler down past the window, host "
            "asleep, or jobs.json edited), so it was removed without running. "
            "Whatever it was armed to do has NOT happened — recreate it (or "
            "use the Run button) if it is still needed.\n"
        )
        # Queued before the file write: an unwritable output dir must not also lose the notice.
        with jobs._missed_oneshot_notices_lock:
            jobs._missed_oneshot_notices.append({"job": dict(job), "text": text})
        _write(job, text, "missed-oneshot")
        logger.error(
            "Job '%s' (%s): one-shot MISSED — due %s, %s past due, beyond the "
            "%ds catch-up window; removed WITHOUT running",
            job.get("name", job.get("id", "?")), job.get("id"), next_run, late_txt,
            int(window_seconds))
    except Exception:
        logger.debug("Failed to write missed-oneshot diagnostic for job %r", job.get("id"), exc_info=True)
