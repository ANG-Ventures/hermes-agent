"""With cron overrides ``only``, a job's prompt, name and schedule in a git-tracked jobs.json change by pull request.

``only`` has a record for a pause and for the route, fallback and delivery of a job, and none for these three: an
edit of one would sit in the tracked file, uncommitted, until the next deploy replaces it. So the save refuses it. A
jobs.json git does not track (a profile's own store, any install without a repository) has no pull request to point
to and keeps taking edits, and so does a job made through the tool, whose definition is a record.
"""
import os
from pathlib import Path
from typing import Any, Collection, Optional

from cron import jobs_time
from cron import runtime_state as _rs

TRACKED_FIELDS = ("prompt", "name", "schedule")
_GIT_TIMEOUT_S = 10.0


class TrackedEditRefused(ValueError):
    """A direct edit of a field that changes by pull request; nothing was written."""


def _tracked_as(jobs_file: Path) -> Optional[str]:
    """The path git tracks *jobs_file* under, from the top of its repository. None: it is not tracked."""
    from hermes_cli._subprocess_compat import bounded_probe_run, noninteractive_git_env

    path = jobs_file.resolve()
    try:
        found = bounded_probe_run(
            ["git", "-C", str(path.parent), "ls-files", "--full-name", "--error-unmatch", "--", path.name],
            timeout=_GIT_TIMEOUT_S, env={**noninteractive_git_env(os.environ), "LC_ALL": "C"},
            raise_on_spawn_failure=True)
    except FileNotFoundError:  # no git on this computer
        return None
    if found is not None and found.returncode == 0:
        return found.stdout.strip()
    if found is not None and (found.returncode == 1 or "not a git repository" in found.stderr):
        return None
    why = "git did not answer in time" if found is None else found.stderr.strip()
    raise TrackedEditRefused(f"Cannot tell whether git tracks {path} ({why}), so its prompts, names and schedules "
                             "cannot be edited here. Nothing was changed; try again")


def _cron_slots(expr: Any) -> Any:
    """What decides the slots of a cron expression, the same for ``0 9 * * 1`` and ``0 9 * * mon``."""
    from croniter import croniter

    parsed = croniter(str(expr))
    return parsed.expanded, parsed.nth_weekday_of_month, parsed.nearest_weekday


def _same_time(old: Any, old_zone: Any, new: Any, new_zone: Any) -> bool:
    """Whether two stored schedules run a job at the same times, however each is written."""
    if not (isinstance(old, dict) and isinstance(new, dict)) or old.get("kind") != new.get("kind"):
        return False
    if old.get("kind") == "interval":
        return old.get("minutes") is not None and old["minutes"] == new.get("minutes")
    if old.get("kind") == "once":
        before, after = (jobs_time.oneshot_instant(s.get("run_at"), jobs_time.zone_for_job(zone))
                         for s, zone in ((old, old_zone), (new, new_zone)))
        return before is not None and before == after
    if old.get("kind") != "cron" or not old.get("expr"):
        return False
    try:
        return old["expr"] == new.get("expr") or _cron_slots(old["expr"]) == _cron_slots(new.get("expr"))
    except ValueError:  # a hand-written row croniter does not read
        return False


def keep_tracked_schedule(job: dict[str, Any], updates: dict[str, Any]) -> bool:
    """An editor sends the schedule of *job* along with every save, in its own spelling. When the time is the one the
    job has, put the tracked spelling back in *updates*: what else they change is then no edit of the schedule.
    True when it did. The caller holds the jobs lock."""
    from cron.jobs import _current_cron_store, _peek_jobs_unlocked, parse_schedule

    if "schedule" not in updates or _rs.overrides_mode() != "only":
        return False
    zone = updates.get("timezone", job.get("timezone"))
    if isinstance(updates["schedule"], str):
        updates["schedule"] = parse_schedule(updates["schedule"], timezone=zone)
    if not _same_time(job.get("schedule"), job.get("timezone"), updates["schedule"], zone):
        return False
    if not any(isinstance(j, dict) and j.get("id") == job.get("id") for j in _peek_jobs_unlocked() or []):
        return False  # made through the tool: its definition is a record
    try:
        if _tracked_as(_current_cron_store().jobs_file) is None:
            return False
    except TrackedEditRefused:
        pass  # git cannot say: the spelling on file is right either way
    updates.update(schedule=job["schedule"], schedule_display=job.get("schedule_display"))
    return True


def _edited_fields(before: dict[str, Any], after: dict[str, Any], resumed: bool) -> list[str]:
    fields = [f for f in TRACKED_FIELDS if before.get(f) != after.get(f)]
    # Not an edit: the due scan repairs a schedule that is no object to {}, and a one-shot resumes at a new time.
    schedule = after.get("schedule")
    if "schedule" in fields and (not schedule or (resumed and all(
            isinstance(d.get("schedule"), dict) and d["schedule"].get("kind") == "once" for d in (before, after)))):
        fields.remove("schedule")
    return fields


def refuse_tracked_edits(jobs_file: Path, before: list[Any], after: list[Any], resumed: Collection[str]) -> None:
    """Raise when the save that turns the definitions *before* into *after* edits a tracked field. *resumed*: the
    jobs the same save turns on."""
    old = {str(j["id"]): j for j in before if isinstance(j, dict) and j.get("id")}
    edits = {jid: fields for job in after if isinstance(job, dict) and (jid := str(job.get("id"))) in old
             and (fields := _edited_fields(old[jid], job, jid in resumed))}
    if not edits or (tracked := _tracked_as(jobs_file)) is None:
        return
    what = "; ".join(f"{', '.join(fields)} of cron job '{old[jid].get('name') or jid}' ({jid})"
                     for jid, fields in edits.items())
    raise TrackedEditRefused(
        f"Not changed: {what}. Git tracks this definition, and the next deploy would undo a direct edit. Change it in "
        f"{tracked} on a branch of that repository and open a pull request. Pause, resume, model, fallback and "
        "delivery can still be changed here.")
