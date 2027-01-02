"""With cron overrides ``only``, the ``TRACKED_FIELDS`` of a job in a git-tracked jobs.json change by pull request.

``only`` has a record for a pause and for the route, fallback and delivery of a job, and none for these fields: an
edit of one would sit in the tracked file, uncommitted, until the next deploy replaces it. So the save refuses it. A
jobs.json git does not track (a profile's own store, any install without a repository) has no pull request to point
to and keeps taking edits, and so does a job made through the tool, whose definition is a record. The json switch
(``HERMES_CRON_RUNTIME_STATE=json``) changes none of this, but it folds the records into jobs.json: there the jobs of
the file git holds are the tracked ones.
"""
import json
import os
from pathlib import Path
from typing import Any, Callable, Collection, Optional

from cron import jobs_time
from cron import runtime_state as _rs

# ``skills`` stands for the older ``skill`` key too. Of ``repeat`` only the limit counts: ``completed`` is runtime.
TRACKED_FIELDS = (
    "prompt", "name", "schedule", "script", "skills", "workdir", "timezone", "repeat", "no_agent", "timeout_s",
    "failure_deliver", "findings_rc", "enabled_toolsets", "interpreter", "env", "wrap_response")
_GIT_TIMEOUT_S = 10.0


class TrackedEditRefused(ValueError):
    """A direct edit of a field that changes by pull request; nothing was written."""


def _git(path: Path, *args: str) -> Any:
    from hermes_cli._subprocess_compat import bounded_probe_run, noninteractive_git_env

    return bounded_probe_run(
        ["git", "-C", str(path.parent), *args], timeout=_GIT_TIMEOUT_S,
        env={**noninteractive_git_env(os.environ), "LC_ALL": "C"}, raise_on_spawn_failure=True)


def _tracked_as(jobs_file: Path) -> Optional[str]:
    """The path git tracks *jobs_file* under, from the top of its repository. None: it is not tracked."""
    path = jobs_file.resolve()
    try:
        found = _git(path, "ls-files", "--full-name", "--error-unmatch", "--", path.name)
    except FileNotFoundError:  # no git on this computer
        return None
    if found is not None and found.returncode == 0:
        return found.stdout.strip()
    if found is not None and (found.returncode == 1 or "not a git repository" in found.stderr):
        return None
    why = "git did not answer in time" if found is None else found.stderr.strip()
    raise TrackedEditRefused(f"Cannot tell whether git tracks {path} ({why}), so its job definitions cannot be "
                             "edited here. Nothing was changed; try again")


def _ids_in_git(jobs_file: Path) -> set[str]:
    """The jobs of the version of the tracked *jobs_file* that git holds."""
    path = jobs_file.resolve()
    found = _git(path, "show", f":./{path.name}")
    try:
        data = json.loads(found.stdout.removeprefix("\ufeff")) if found is not None and found.returncode == 0 else None
    except ValueError:
        data = None
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        raise TrackedEditRefused(f"Cannot read the jobs git holds for {path}, so its job definitions cannot be edited "
                                 "here. Nothing was changed; try again")
    return {str(j["id"]) for j in jobs if isinstance(j, dict) and j.get("id")}


def _cron_slots(expr: Any) -> Any:
    """What decides the slots of a cron expression, the same for ``0 9 * * 1`` and ``0 9 * * mon``."""
    from croniter import croniter

    parsed = croniter(str(expr))
    return parsed.expanded, parsed.nth_weekday_of_month, parsed.nearest_weekday


def _same_time(old: Any, new: Any, zone: Any) -> bool:
    """Whether two stored schedules run a job in *zone* at the same times, however each is written."""
    if not (isinstance(old, dict) and isinstance(new, dict)) or old.get("kind") != new.get("kind"):
        return False
    if old.get("kind") == "interval":
        return old.get("minutes") is not None and old["minutes"] == new.get("minutes")
    if old.get("kind") == "once":
        before, after = (jobs_time.oneshot_instant(s.get("run_at"), jobs_time.zone_for_job(zone)) for s in (old, new))
        # As timestamps: within one zone, == takes the two 01:30s of a clock change for the same.
        return before is not None and after is not None and before.timestamp() == after.timestamp()
    if old.get("kind") != "cron" or not old.get("expr"):
        return False
    try:
        return old["expr"] == new.get("expr") or _cron_slots(old["expr"]) == _cron_slots(new.get("expr"))
    except ValueError:  # a hand-written row croniter does not read
        return False


def _text(value: Any) -> Any:
    return (value.strip() if isinstance(value, str) else value) or None


def _path(value: Any) -> Any:
    """The same for ``./job.sh`` and ``job.sh``. A symlink is not its target: it can point elsewhere tomorrow."""
    path = _text(value)
    return str(Path(os.path.expanduser(path))) if isinstance(path, str) else path


def _run_limit(value: Any) -> Any:
    from cron.jobs import normalize_repeat_value

    times = value.get("times") if isinstance(value, dict) else value
    try:
        return normalize_repeat_value(times)
    except (TypeError, ValueError):  # a hand-written limit nothing reads
        return times


# How to read a field whose value can be written in more than one way. Not here: ``enabled_toolsets`` (no tools, [], is
# not the same as no restriction) and ``wrap_response`` (off is not the same as unset).
_MEANING: dict[str, Callable[[Any], Any]] = {
    "script": _path, "workdir": _path, "timezone": _text, "repeat": _run_limit, "no_agent": bool,
    "failure_deliver": _text, "interpreter": _text, "env": lambda value: value or None}


def meaning(job: dict[str, Any], field: str) -> Any:
    """What *field* says in *job*, the same for an absent key, null and empty where these do the same."""
    if field == "skills":
        from cron.jobs import _normalize_skill_list

        try:
            return _normalize_skill_list(job.get("skill"), job.get("skills"))
        except TypeError:  # a hand-written value that is no list
            return job.get("skills")
    return _MEANING.get(field, lambda value: value)(job.get(field))


def pull_request_ids() -> set[str]:
    """The jobs whose ``TRACKED_FIELDS`` a save refuses to edit: with ``only``, those in a jobs.json git tracks, or may
    track when it cannot say. The caller holds the jobs lock."""
    from cron.jobs import _current_cron_store, _peek_jobs_unlocked

    if _rs.overrides_mode() != "only":
        return set()
    jobs_file = _current_cron_store().jobs_file
    try:
        if _tracked_as(jobs_file) is None:
            return set()
        if not _rs.enabled():
            return _ids_in_git(jobs_file)
    except (TrackedEditRefused, OSError):
        pass
    return {str(j["id"]) for j in _peek_jobs_unlocked() or [] if isinstance(j, dict) and j.get("id")}


def _unchanged_keys(job: dict[str, Any], updates: dict[str, Any]) -> list[str]:
    """The keys of *updates* that say what *job* says already."""
    sent = {**job, **updates}
    keys = [f for f in TRACKED_FIELDS if f in updates and f not in ("schedule", "skills", "repeat")
            and meaning(job, f) == meaning(sent, f)]
    if {"skill", "skills"}.intersection(updates) and meaning(job, "skills") == meaning(sent, "skills"):
        keys += [k for k in ("skill", "skills") if k in updates]
    repeat = updates.get("repeat")
    stored = job.get("repeat")
    done = stored.get("completed", 0) if isinstance(stored, dict) else 0
    if "repeat" in updates and meaning(job, "repeat") == meaning(sent, "repeat") and (
            not isinstance(repeat, dict) or repeat.get("completed", done) == done):
        keys.append("repeat")
    if "schedule" in updates and _same_time(job.get("schedule"), updates["schedule"], sent.get("timezone")):
        keys += [k for k in ("schedule", "schedule_display") if k in updates]
    return keys


def drop_unchanged_fields(job: dict[str, Any], updates: dict[str, Any]) -> None:
    """An editor sends the whole definition of *job* along with every save, in its own spelling. Take what says the
    same as the job out of *updates*: the tracked spelling stays, and so does the slot the job is waiting for. The
    caller holds the jobs lock."""
    from cron.jobs import _normalize_skill_list, parse_schedule

    if _rs.overrides_mode() != "only":
        return
    if isinstance(updates.get("schedule"), str):
        updates["schedule"] = parse_schedule(updates["schedule"], timezone=updates.get("timezone", job.get("timezone")))
    # Alone, the older key of a job with ``skills`` changes nothing. Say what it asks for, so that the save refuses it.
    asked = {}
    if "skill" in updates and "skills" not in updates:
        named = _normalize_skill_list(updates["skill"])
        if named != meaning(job, "skills")[:1]:
            asked = {"skills": named}
    # A job made through the tool keeps the new spelling: its definition is a record.
    keys = _unchanged_keys(job, {**updates, **asked})
    if (keys or asked) and str(job.get("id")) in pull_request_ids():
        updates.update(asked)
        for key in keys:
            del updates[key]


def _edited_fields(before: dict[str, Any], after: dict[str, Any], resumed: bool) -> list[str]:
    fields = [f for f in TRACKED_FIELDS if meaning(before, f) != meaning(after, f)]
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


def refuse_json_mode_edit(before: dict[str, Any], after: dict[str, Any]) -> None:
    """``refuse_tracked_edits`` for one job under the json switch, where a save keeps no records to compare with."""
    from cron.jobs import _current_cron_store

    if _rs.overrides_mode() != "only" or _rs.enabled():
        return
    jid = str(before.get("id"))
    resumed = {jid} if after.get("enabled", True) and not before.get("enabled", True) else set()
    if _edited_fields(before, after, bool(resumed)) and jid in pull_request_ids():
        refuse_tracked_edits(_current_cron_store().jobs_file, [before], [after], resumed)
