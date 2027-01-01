"""With cron overrides ``only``, a job's prompt, name and schedule in a git-tracked jobs.json change by pull request.

``only`` has a record for a pause and for the route, fallback and delivery of a job, and none for these three: an
edit of one would sit in the tracked file, uncommitted, until the next deploy replaces it. So the save refuses it. A
jobs.json git does not track (a profile's own store, any install without a repository) has no pull request to point
to and keeps taking edits, and so does a job made through the tool, whose definition is a record.
"""
import os
from pathlib import Path
from typing import Any, Collection, Optional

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
