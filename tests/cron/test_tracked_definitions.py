"""With overrides ``only``, the definition of a job in a git-tracked jobs.json changes by pull request; everything the
scheduler and an operator change live still does (t_6a4359ba, t_5ff37716)."""
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from cron import tracked_definitions
from cron.extra_fire import RESTORE_KEY
from tests.cron.test_override_records import _definition
from tools.cronjob_tools import cronjob

FILE, LOCAL, ONCE = "ffffffffffff", "llllllllllll", "oooooooooooo"
EDITS = {
    "prompt": "do something else", "name": "renamed", "schedule": "every 10m", "script": "other.sh", "skills": ["b"],
    "skill": "b", "workdir": "/", "timezone": "Asia/Tokyo", "repeat": 7, "no_agent": True, "timeout_s": 60,
    "failure_deliver": "origin", "findings_rc": 3, "enabled_toolsets": [], "interpreter": "/usr/bin/python3",
    "env": {"A": "1"}, "wrap_response": False}
NOT_IN_THE_TOOL = {"timeout_s", "findings_rc", "env"}


def _edit(field):
    return {field: EDITS[field], **({"skills": None} if field == "skill" else {})}


def _git(home, *args):
    subprocess.run(["git", "-C", str(home), *args], check=True, capture_output=True)


def _mode(monkeypatch, mode):
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)


@pytest.fixture
def untracked(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    _mode(monkeypatch, "only")
    path = tmp_path / "cron/jobs.json"
    path.parent.mkdir()
    once = _definition(ONCE, schedule={"kind": "once", "run_at": "2026-10-01T00:00:00+00:00"}, repeat={"times": 1},
                       enabled=False, state="completed")
    path.write_text(json.dumps({"jobs": [_definition(FILE, script="job.sh"), once]}))
    with rs.transaction(path.parent) as conn:
        rs.keep_definitions(conn, {LOCAL: _definition(LOCAL, script="job.sh")}, "test")
        rs.upsert_rows(conn, {LOCAL: {}})
    return path


@pytest.fixture
def tracked(untracked):
    home = untracked.parent.parent
    _git(home, "init", "-q")
    _git(home, "add", "cron/jobs.json")
    return untracked


@pytest.mark.parametrize("field", EDITS)
def test_a_direct_edit_is_refused_and_names_the_way(tracked, field):
    before = tracked.read_bytes()
    job = cj.get_job(FILE)
    with pytest.raises(tracked_definitions.TrackedEditRefused) as refused:
        cj.update_job(FILE, _edit(field))
    message = str(refused.value)
    assert field in message and FILE in message and "cron/jobs.json" in message and "pull request" in message
    assert tracked.read_bytes() == before and cj.get_job(FILE) == job


@pytest.mark.parametrize("field", sorted(set(EDITS) - NOT_IN_THE_TOOL))
def test_the_cron_tool_reports_the_refusal(tracked, field):
    for name in ("job.sh", "other.sh"):
        (tracked.parent.parent / "scripts").mkdir(exist_ok=True)
        (tracked.parent.parent / "scripts" / name).write_text("echo\n")
    answer = json.loads(cronjob("update", job_id=FILE, **{field: EDITS[field]}))
    assert not answer["success"] and "pull request" in answer["error"]


def test_a_refused_edit_takes_the_pause_in_the_same_save_with_it(tracked):
    with pytest.raises(tracked_definitions.TrackedEditRefused):
        cj.update_job(FILE, {"prompt": "x", "enabled": False, "state": "paused"})
    assert cj.get_job(FILE)["enabled"] is True


def test_pause_resume_and_what_else_has_a_record_stay_live(tracked, monkeypatch):
    before = tracked.read_bytes()
    assert cj.pause_job(FILE, reason="hold")
    assert (cj.get_job(FILE)["enabled"], cj.get_job(FILE)["paused_reason"]) == (False, "hold")
    assert cj.resume_job(FILE)
    assert cj.get_job(FILE)["enabled"] is True
    assert cj.update_job(FILE, {"deliver": "origin"})["deliver"] == "origin"
    with monkeypatch.context() as patch:
        patch.setattr(cj, "_require_known_job_route", lambda *_, **__: None)
        chain = [{"model": "model-c", "provider": "prov-c"}]
        cj.update_job(FILE, {"model": "model-b", "provider": "prov-b", "fallback": chain})
    job = cj.get_job(FILE)
    assert (job["model"], job["provider"], job["fallback"]) == ("model-b", "prov-b", chain)
    assert tracked.read_bytes() == before


def test_runtime_fields_stay_live(tracked):
    before = tracked.read_bytes()
    assert cj.mark_job_run(FILE, False, "boom")
    assert tracked.read_bytes() == before
    assert cj.trigger_job(FILE)
    job = cj.get_job(FILE)
    assert job["last_run_at"] and job["last_status"] == "error" and job["manual_run_at"]
    assert tracked.read_bytes() == before


SLOT = "2099-01-01T09:00:00+00:00"


@pytest.fixture
def waiting(tracked):
    """A job with a run budget that waits for SLOT, and the committed bytes of its file."""
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, repeat={"times": 3})]}))
    cj.update_job(FILE, {"next_run_at": SLOT})
    return tracked, tracked.read_bytes()


def _claim_and_finish():
    claimed = cj.claim_job_for_fire(FILE, return_job=True)
    after_claim = cj.get_job(FILE)
    assert after_claim["next_run_at"] == SLOT and RESTORE_KEY not in after_claim
    assert cj.claim_dispatch(FILE)
    assert cj.mark_job_run(FILE, True, expected_fire_owner=claimed["fire_claim"]["by"])
    done = cj.get_job(FILE)
    assert (done["next_run_at"], done["repeat"]["times"], done["repeat"].get("completed") or 0) == (SLOT, 3, 0)


@pytest.mark.parametrize("triggers", [1, 2])
def test_a_run_now_keeps_the_slot_it_replaced_out_of_the_file(waiting, triggers):
    path, before = waiting
    for _ in range(triggers):
        assert cj.trigger_job(FILE)
        assert cj.get_job(FILE)[RESTORE_KEY] == SLOT
        assert path.read_bytes() == before
    cj.maybe_flush_runtime_mirror(force=True)
    mirror = json.loads((path.parent / rs.RUNTIME_MIRROR_NAME).read_text())
    assert next(j for j in mirror["jobs"] if j["id"] == FILE)[RESTORE_KEY] == SLOT
    _claim_and_finish()
    assert path.read_bytes() == before


def test_a_run_now_survives_a_deploy_that_replaces_the_file(waiting):
    path, committed = waiting
    assert cj.trigger_job(FILE)
    fresh = path.with_name("deployed.json")
    fresh.write_bytes(committed)
    fresh.replace(path)
    _claim_and_finish()
    assert path.read_bytes() == committed


def test_a_restart_refire_with_no_slot_under_it_stays_out_of_the_file(tracked, monkeypatch):
    (tracked.parent.parent / "config.yaml").write_text("records: {cron_occurrences: 'on'}\n")
    monkeypatch.setattr(cj, "_occ_brought_up", set())
    now = {"now": datetime(2026, 12, 28, 8, tzinfo=timezone.utc)}
    monkeypatch.setattr(cj, "_hermes_now", lambda: now["now"])
    _store(tracked, DAILY)
    cj.update_job(FILE, {"next_run_at": "2026-12-28T23:30:00+00:00"})
    before = tracked.read_bytes()
    now["now"] = datetime(2026, 12, 28, 23, 30, tzinfo=timezone.utc)
    assert FILE in [job["id"] for job in cj.get_due_jobs()]
    cj.advance_next_runs([FILE])
    owner = cj.claim_job_for_fire(FILE, return_job=True)["fire_claim"]["by"]
    assert cj.mark_job_run(FILE, False, expected_fire_owner=owner)
    assert cj.request_restart_requeue(FILE, "restart")
    assert FILE in [job["id"] for job in cj.get_due_jobs()]
    job = cj.get_job(FILE)
    assert RESTORE_KEY in job and job[RESTORE_KEY] is None  # present: extra_fire.queued() reads the key, not its value
    assert tracked.read_bytes() == before


def test_a_replaced_slot_left_in_the_file_moves_to_the_runtime_row(tracked):
    """A job with no runtime row yet. Beside an existing row the file's runtime keys count as cleared, as for every key."""
    asked = datetime.now(timezone.utc).isoformat()
    definition = _definition(FILE, repeat={"times": 3})
    tracked.write_text(json.dumps({"jobs": [
        {**definition, "next_run_at": asked, "manual_run_at": asked, RESTORE_KEY: SLOT}]}))
    assert cj.get_job(FILE)[RESTORE_KEY] == SLOT
    cj.maybe_flush_runtime_mirror(force=True)
    assert json.loads(tracked.read_text())["jobs"] == [definition]
    assert rs.read_all(tracked.parent)[FILE][RESTORE_KEY] == SLOT
    _claim_and_finish()


NO_SKILL_KEYS = pytest.mark.parametrize("absent", [("skill", "skills"), ("skill",)], ids=["both", "skill"])


def _without(path, *absent):
    row = {key: value for key, value in _definition(FILE).items() if key not in absent}
    path.write_text(json.dumps({"jobs": [row]}))


def _stored(path):
    return json.loads(path.read_text())["jobs"][0]


@NO_SKILL_KEYS
def test_an_update_that_names_no_skill_leaves_a_row_without_skill_keys_alone(tracked, absent):
    _without(tracked, *absent)
    before = tracked.read_bytes()
    state = {"last_output_hash": "abc"}
    for update, key, value in [
            (lambda: cj.pause_job(FILE, reason="hold"), "enabled", False),
            (lambda: cj.resume_job(FILE), "enabled", True),
            (lambda: cj.update_job(FILE, {"monitor_state": state}), "monitor_state", state),
            (lambda: cj.update_job(FILE, {"deliver": "origin"}), "deliver", "origin")]:
        returned = update()
        assert (returned["skills"], returned["skill"]) == ([], None)
        assert cj.get_job(FILE)[key] == value
        assert tracked.read_bytes() == before, key


@NO_SKILL_KEYS
def test_a_run_now_adds_no_skill_key(tracked, absent):
    _without(tracked, *absent)
    assert cj.trigger_job(FILE)["manual_run_at"]
    assert not set(absent) & set(_stored(tracked))


@NO_SKILL_KEYS
@pytest.mark.parametrize("mode", [None, "both"])
def test_a_pause_adds_no_skill_key_in_the_other_modes(tracked, monkeypatch, mode, absent):
    monkeypatch.delenv("HERMES_CRON_OVERRIDES") if mode is None else _mode(monkeypatch, mode)
    _without(tracked, *absent)
    assert cj.pause_job(FILE, reason="hold")["enabled"] is False
    assert cj.get_job(FILE)["enabled"] is False
    assert not set(absent) & set(_stored(tracked))


def test_an_update_that_names_a_skill_still_aligns_both_keys(untracked):
    _without(untracked, "skill", "skills")
    for updates, skills in [({"skills": ["a", "b"]}, ["a", "b"]), ({"skills": []}, []),
                            ({"skill": "c", "skills": None}, ["c"])]:
        assert cj.update_job(FILE, updates)["skills"] == skills
        assert (_stored(untracked)["skills"], _stored(untracked)["skill"]) == (skills, skills[0] if skills else None)


@pytest.mark.parametrize("mode", ["both", "only"])  # unset: one transaction, which rolls back
def test_an_update_of_a_row_with_a_malformed_skills_value_saves_nothing(untracked, monkeypatch, mode):
    _mode(monkeypatch, mode)
    untracked.write_text(json.dumps({"jobs": [_definition(FILE, skills=42)]}))
    merged, stored = cj.load_jobs(), untracked.read_bytes()  # the first load may reformat a hand-written file
    for updates in ({"deliver": "origin"}, {"name": "renamed"}):
        with pytest.raises(TypeError):
            cj.update_job(FILE, updates)
        assert untracked.read_bytes() == stored and cj.load_jobs() == merged


def test_a_claim_of_a_row_with_a_malformed_skills_value_is_not_left_behind(untracked):
    untracked.write_text(json.dumps({"jobs": [_definition(FILE, skills=42)]}))
    with pytest.raises(TypeError):
        cj.claim_job_for_fire(FILE, manual=True, return_job=True)
    assert not cj.load_jobs()[0].get("fire_claim")


@pytest.mark.live_system_guard_bypass  # a tmp_path stub; its path plus the op reads as `hermes update`
@NO_SKILL_KEYS
def test_the_write_guard_reads_both_skill_keys_of_a_row_stored_without_them(untracked, absent):
    _without(untracked, *absent)
    seen = untracked.parent / "seen.json"
    guard = untracked.parent.parent / "scripts/cron-write-guard"
    guard.parent.mkdir(exist_ok=True)
    guard.write_text(f"#!/bin/sh\ncat > '{seen}'\n")
    guard.chmod(0o755)
    assert cj.trigger_job(FILE)
    row = json.loads(seen.read_text())
    assert (row["skills"], row["skill"]) == ([], None)
    assert not set(absent) & set(_stored(untracked))


def test_a_row_without_any_payload_key_is_still_refused_as_empty(untracked):
    _without(untracked, "skill", "skills", "prompt", "script")
    with pytest.raises(ValueError, match="nothing to run"):
        cj.update_job(FILE, {"no_agent": False})


def test_a_finished_one_shot_still_resumes_at_a_new_time(tracked):
    assert cj.rearm_oneshot(ONCE, "2099-01-01T00:00:00+00:00")["enabled"] is True
    assert cj.get_job(ONCE)["schedule"]["run_at"].startswith("2099")
    with pytest.raises(tracked_definitions.TrackedEditRefused):  # on now: a new time is an edit
        cj.update_job(ONCE, {"schedule": "2099-02-01T00:00:00+00:00"})


def test_the_due_scan_still_repairs_a_schedule_that_is_no_object(tracked):
    tracked.write_text(json.dumps({"jobs": [_definition(FILE), _definition("bbbbbbbbbbbb", schedule="broken")]}))
    cj.get_due_jobs()
    assert json.loads(tracked.read_text())["jobs"][1]["schedule"] == {}


@pytest.mark.parametrize("field", EDITS)
def test_a_job_made_through_the_tool_is_edited_live(tracked, field):
    before = tracked.read_bytes()
    was = cj.get_job(LOCAL)
    assert cj.update_job(LOCAL, _edit(field))
    job = cj.get_job(LOCAL)
    assert job[field] != was.get(field)
    if field not in ("schedule", "repeat"):
        assert job[field] == EDITS[field]
    assert tracked.read_bytes() == before


@pytest.mark.parametrize("repository", [False, True])
def test_a_store_git_does_not_track_takes_every_edit(untracked, repository):
    if repository:
        _git(untracked.parent.parent, "init", "-q")
    for field in EDITS:
        assert cj.update_job(FILE, _edit(field))
    job = _stored(untracked)
    assert {f: job[f] for f in EDITS if f not in ("schedule", "repeat")} == {
        f: v for f, v in EDITS.items() if f not in ("schedule", "repeat")}
    assert (job["schedule"]["minutes"], job["repeat"]["times"]) == (10, 7)


@pytest.mark.parametrize("field", EDITS)
@pytest.mark.parametrize("mode", [None, "0", "both"])
def test_the_other_modes_edit_as_before(tracked, monkeypatch, mode, field):
    monkeypatch.delenv("HERMES_CRON_OVERRIDES") if mode is None else _mode(monkeypatch, mode)
    before = _stored(tracked)
    assert cj.update_job(FILE, _edit(field))
    assert _stored(tracked)[field] != before.get(field)


# What a form sends for a field nobody touched, and how a tracked row may spell the same.
UNSET = {"skills": [], "skill": None, "workdir": None, "timezone": "", "repeat": None, "no_agent": False, "env": {},
         "failure_deliver": "", "interpreter": "", "enabled_toolsets": None, "wrap_response": None}


@pytest.mark.parametrize("row", [dict.fromkeys(UNSET), {}], ids=["null", "absent"])
def test_a_form_that_sends_every_unset_field_along_keeps_its_live_change(tracked, row):
    bare = {k: v for k, v in _definition(FILE).items() if k not in UNSET}
    tracked.write_text(json.dumps({"jobs": [{**bare, **row}]}))
    due = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
    cj.update_job(FILE, {"next_run_at": due})
    before = tracked.read_bytes()
    saved = cj.update_job(FILE, {**UNSET, "deliver": "origin"})
    assert (saved["deliver"], saved["next_run_at"]) == ("origin", due)  # an unchanged timezone moves no slot
    assert tracked.read_bytes() == before


@pytest.mark.parametrize("stored, sent, same", [
    ({"skills": None, "skill": "a"}, {"skills": ["a"]}, True), ({"skills": ["a", "b"]}, {"skills": ["b", "a"]}, False),
    ({"repeat": {"times": 3}}, {"repeat": {"times": 3, "completed": 0}}, True), ({"repeat": {"times": 3}}, {"repeat": "3"}, True),
    ({"repeat": {"times": 3}}, {"repeat": None}, False), ({"repeat": None}, {"repeat": 1}, False),
    ({"workdir": "~"}, {"workdir": "~/"}, True), ({"enabled_toolsets": []}, {"enabled_toolsets": None}, False),
    ({"wrap_response": None}, {"wrap_response": False}, False),
    # The older key alone, which the API server takes too.
    ({"skills": ["a"], "skill": "a"}, {"skill": "b"}, False), ({"skills": ["a"], "skill": "a"}, {"skill": None}, False),
    ({"skills": ["a", "b"], "skill": "a"}, {"skill": "a"}, True), ({"skills": None, "skill": "a"}, {"skill": "b"}, False),
    ({"skills": [], "skill": None}, {"skill": None}, True),
    ({"script": "./job.sh"}, {"script": "job.sh"}, True), ({"repeat": 3}, {"deliver": "origin"}, True)])
def test_an_edit_is_judged_by_what_it_means(tracked, stored, sent, same):
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, **stored)]}))
    before = tracked.read_bytes()
    if same:
        assert cj.update_job(FILE, sent)
    else:
        with pytest.raises(tracked_definitions.TrackedEditRefused):
            cj.update_job(FILE, sent)
    assert tracked.read_bytes() == before


def test_a_link_is_not_its_target(tracked, tmp_path):
    (tmp_path / "v1").mkdir()
    (tmp_path / "current").symlink_to(tmp_path / "v1")
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, workdir=str(tmp_path / "current"))]}))
    assert cj.update_job(FILE, {"workdir": str(tmp_path / "current"), "deliver": "origin"})["deliver"] == "origin"
    with pytest.raises(tracked_definitions.TrackedEditRefused):
        cj.update_job(FILE, {"workdir": str(tmp_path / "v1")})


@pytest.fixture
def dashboard_save(tracked, monkeypatch):
    """Saves *updates* of FILE the way the dashboard route does; ``scripts/alias.sh`` is a link to ``job.sh``."""
    from hermes_cli import profiles, web_models
    from hermes_cli.web_routers import cron as web_cron

    home = tracked.parent.parent
    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: home / "profiles")
    (home / "scripts").mkdir()
    (home / "scripts/job.sh").write_text("echo\n")
    (home / "scripts/alias.sh").symlink_to("job.sh")
    return lambda **updates: web_cron._update_cron_job_sync(FILE, web_models.CronJobUpdate(updates=updates), "default")


@pytest.mark.parametrize("script", ["./job.sh", "alias.sh", "{home}/scripts/job.sh"])
def test_a_dashboard_save_with_an_untouched_script_keeps_its_live_change(tracked, dashboard_save, script):
    script = script.format(home=tracked.parent.parent)
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, script=script)]}))
    before = tracked.read_bytes()
    assert dashboard_save(script=script, deliver="origin")["deliver"] == "origin" and tracked.read_bytes() == before


@pytest.mark.parametrize("stored, sent", [("alias.sh", "job.sh"), ("job.sh", "alias.sh"), ("./job.sh", "alias.sh")])
def test_a_dashboard_save_between_a_link_and_its_target_is_refused(tracked, dashboard_save, stored, sent):
    from fastapi import HTTPException

    tracked.write_text(json.dumps({"jobs": [_definition(FILE, script=stored)]}))
    with pytest.raises(HTTPException, match="Not changed: script"):
        dashboard_save(script=sent, deliver="origin")
    assert cj.get_job(FILE)["deliver"] != "origin"


def test_a_dashboard_save_in_the_other_modes_stores_the_file_behind_a_link(tracked, dashboard_save, monkeypatch):
    _mode(monkeypatch, "both")
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, script="alias.sh")]}))
    assert dashboard_save(script="alias.sh", deliver="origin")["script"] == "job.sh"


def test_a_run_count_is_runtime(tracked):
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, repeat={"times": 3})]}))
    before = tracked.read_bytes()
    assert cj.update_job(FILE, {"repeat": {"times": 3, "completed": 2}})
    assert cj.get_job(FILE)["repeat"] == {"times": 3, "completed": 2} and tracked.read_bytes() == before


def test_a_finished_one_shot_without_a_run_limit_resumes(tracked):
    once = {"kind": "once", "run_at": "2026-10-01T00:00:00+00:00"}
    tracked.write_text(json.dumps({"jobs": [
        _definition(ONCE, schedule=once, repeat=None, enabled=False, state="completed")]}))
    assert cj.rearm_oneshot(ONCE, "2099-01-01T00:00:00+00:00")["enabled"] is True


def _skills(*job_ids):
    return [cj.get_job(jid)["skills"] for jid in job_ids]


def _both_use(tracked, skill):
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, skills=[skill], skill=skill)]}))
    cj.update_job(LOCAL, {"skills": [skill]})


def test_a_skill_rename_changes_the_local_jobs_and_names_the_tracked_ones(tracked, caplog):
    _both_use(tracked, "old")
    before = tracked.read_bytes()
    report = cj.rewrite_skill_refs(consolidated={"old": "new"})
    assert _skills(FILE, LOCAL) == [["old"], ["new"]] and tracked.read_bytes() == before
    assert [e["job_id"] for e in report["rewrites"]] == [LOCAL] and report["jobs_updated"] == 1
    assert [(e["job_id"], e["after"]) for e in report["needs_pull_request"]] == [(FILE, ["new"])]
    assert any(r.levelname == "WARNING" and FILE in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("mode", ["0", "both"])
def test_a_skill_rename_in_the_other_modes_changes_the_file(tracked, monkeypatch, mode):
    _mode(monkeypatch, mode)
    tracked.write_text(json.dumps({"jobs": [_definition(FILE, skills=["old"], skill="old")]}))
    report = cj.rewrite_skill_refs(consolidated={"old": "new"})
    assert _stored(tracked)["skills"] == ["new"] and not report.get("needs_pull_request")


def test_the_json_switch_does_not_open_a_tracked_job(tracked, monkeypatch):
    """The switch folds the job made through the tool into the tracked file; git does not hold it, so it stays live."""
    _both_use(tracked, "old")
    jobs = [_definition(FILE, skills=["old"], skill="old", script="job.sh"), _definition(ONCE, enabled=False, state="completed",
            schedule={"kind": "once", "run_at": "2026-10-01T00:00:00+00:00"}, repeat=None)]
    tracked.write_text(json.dumps({"jobs": jobs}))
    monkeypatch.setenv(rs.ENV_MODE, "json")  # with overrides still set to only
    assert {j["id"] for j in cj.load_jobs()} >= {FILE, LOCAL} and LOCAL in tracked.read_text()
    report = cj.rewrite_skill_refs(consolidated={"old": "new"})
    assert [e["job_id"] for e in report["needs_pull_request"]] == [FILE] and _skills(FILE, LOCAL) == [["old"], ["new"]]
    for field in EDITS:
        job = cj.get_job(FILE)
        with pytest.raises(tracked_definitions.TrackedEditRefused, match=field):
            cj.update_job(FILE, _edit(field))
        assert cj.get_job(FILE) == job
        assert cj.update_job(LOCAL, _edit(field))
    assert cj.pause_job(FILE)["enabled"] is False and cj.resume_job(FILE)["enabled"] is True
    assert cj.update_job(FILE, {"deliver": "origin"})["deliver"] == "origin"
    assert cj.rearm_oneshot(ONCE, "2099-01-01T00:00:00+00:00")["enabled"] is True


def test_an_import_under_the_json_switch_does_not_edit_a_tracked_job(tracked, monkeypatch):
    from cron.job_definition import import_job_definitions

    monkeypatch.setenv(rs.ENV_MODE, "json")
    with pytest.raises(tracked_definitions.TrackedEditRefused):
        import_job_definitions({FILE: {**cj.get_job(FILE), "prompt": "shipped"}}, paused_reason="imported")
    assert cj.get_job(FILE)["prompt"] != "shipped"


def test_the_curator_says_which_jobs_need_a_pull_request(tracked, monkeypatch):
    from agent import curator

    _both_use(tracked, "old")
    monkeypatch.setattr(curator, "_reports_root", lambda: tracked.parent.parent)
    call = {"name": "skill_manage", "arguments": json.dumps(
        {"action": "write_file", "name": "new", "file_path": "references/old.md", "file_content": "from old"})}
    run_dir = curator._write_run_report(
        started_at=datetime.now(timezone.utc), elapsed_seconds=1.0, auto_counts={}, auto_summary="",
        before_report=[{"name": "old", "state": "active"}], before_names={"old"},
        after_report=[{"name": "new", "state": "active"}], llm_meta={"final": "", "tool_calls": [call]})
    section = (run_dir / "REPORT.md").read_text().split("### Cron jobs that need a pull request (1)")[1]
    assert "`name-f`: `old` → `new`" in section
    assert "1 cron job(s)" in curator._cron_follow_up(run_dir) and "name-f" in curator._cron_follow_up(run_dir)


def test_a_rollback_restores_the_local_jobs_and_names_the_tracked_ones(tracked, tmp_path):
    from agent import curator_backup

    _both_use(tracked, "old")
    (tmp_path / "skills/old").mkdir(parents=True)
    snapshot = curator_backup.snapshot_skills(reason="test")
    _both_use(tracked, "new")
    report = curator_backup._restore_cron_skill_links(snapshot)
    assert report["error"] is None and _skills(FILE, LOCAL) == [["new"], ["old"]]
    assert [e["job_id"] for e in report["needs_pull_request"]] == [FILE]
    assert "1 job(s) need a pull request" in curator_backup._cron_summary(report)


def test_an_edit_is_refused_when_git_cannot_answer(tracked, monkeypatch):
    monkeypatch.setattr("hermes_cli._subprocess_compat.bounded_probe_run", lambda *_, **__: None)
    with pytest.raises(tracked_definitions.TrackedEditRefused, match="Cannot tell"):
        cj.update_job(FILE, {"name": "renamed"})
    assert cj.pause_job(FILE)


DAILY = {"kind": "cron", "expr": "30 23 * * *", "display": "30 23 * * *"}
WEEKLY = {"kind": "cron", "expr": "0 9 * * 1", "display": "Mondays"}
AT = {"kind": "once", "run_at": "2099-01-01T09:00:00+00:00", "display": "once at 2099-01-01 09:00"}
SAME_TIME = [
    (DAILY, "30 23 * * *"), (DAILY, "30  23 * * *"), (DAILY, "every day at 11:30pm"),
    (WEEKLY, "0 9 * * mon"), (WEEKLY, "every monday 9am"),
    ({"kind": "interval", "minutes": 120, "display": "every 2h"}, "every 120m"), (AT, "2099-01-01T01:00:00-08:00")]
OTHER_TIME = [(DAILY, "31 23 * * *"), (WEEKLY, "0 9 * * 2"), ({**WEEKLY, "expr": "0 9 15W * *"}, "0 9 15 * *"),
              (AT, "2099-01-01T09:00:00-08:00"), (AT, "every 2h"),
              ({**AT, "run_at": "2099-11-01T01:30:00-04:00"}, "2099-11-01T01:30:00-05:00")]


def _store(tracked, schedule, **over):
    row = _definition(FILE, schedule=schedule, schedule_display=schedule["display"], **over)
    tracked.write_text(json.dumps({"jobs": [row]}))
    return row


@pytest.mark.parametrize("schedule, sent", SAME_TIME)
@pytest.mark.parametrize("has_display", [True, False])
def test_a_save_that_sends_the_same_time_along_keeps_its_live_change(tracked, schedule, sent, has_display):
    row = _store(tracked, schedule)
    if not has_display:
        del row["schedule_display"]
        tracked.write_text(json.dumps({"jobs": [row]}))
    before = tracked.read_bytes()
    saved = cj.update_job(FILE, {"name": row["name"], "prompt": row["prompt"], "schedule": sent, "deliver": "origin"})
    assert saved["deliver"] == cj.get_job(FILE)["deliver"] == "origin" and saved["next_run_at"]
    assert tracked.read_bytes() == before
    edits = (tracked.parent / "edits.jsonl").read_text()
    assert '"deliver"' in edits and '"schedule' not in edits


@pytest.mark.parametrize("schedule, sent", [SAME_TIME[0], SAME_TIME[5]])
@pytest.mark.parametrize("due_in_min", [-1, 10])
def test_a_save_that_sends_the_same_time_along_keeps_the_waiting_slot(tracked, schedule, sent, due_in_min):
    _store(tracked, schedule)
    due = (datetime.now(timezone.utc) + timedelta(minutes=due_in_min)).isoformat()
    cj.update_job(FILE, {"next_run_at": due})
    cj.update_job(FILE, {"pending_slot": due})
    saved = cj.update_job(FILE, {"schedule": sent, "deliver": "origin"})
    assert (saved["deliver"], saved["next_run_at"], saved["pending_slot"]) == ("origin", due, due)


def test_the_cron_tool_takes_an_unchanged_schedule_with_a_new_delivery(tracked):
    _store(tracked, DAILY)
    before = tracked.read_bytes()
    assert json.loads(cronjob("update", job_id=FILE, schedule="30 23 * * *", deliver="origin"))["success"]
    assert cj.get_job(FILE)["deliver"] == "origin" and tracked.read_bytes() == before


@pytest.mark.parametrize("schedule, sent", OTHER_TIME)
def test_a_save_that_sends_another_time_along_is_refused_whole(tracked, schedule, sent):
    _store(tracked, schedule)
    before = tracked.read_bytes()
    with pytest.raises(tracked_definitions.TrackedEditRefused, match="Not changed: schedule"):
        cj.update_job(FILE, {"schedule": sent, "deliver": "origin"})
    assert cj.get_job(FILE)["deliver"] == "local" and tracked.read_bytes() == before


def test_the_same_time_is_no_edit_when_git_cannot_answer(tracked, monkeypatch):
    _store(tracked, DAILY)
    monkeypatch.setattr("hermes_cli._subprocess_compat.bounded_probe_run", lambda *_, **__: None)
    assert cj.update_job(FILE, {"schedule": "30 23 * * *", "deliver": "origin"})["deliver"] == "origin"


def test_an_untracked_store_still_takes_another_spelling(untracked):
    _store(untracked, DAILY)
    assert cj.update_job(FILE, {"schedule": "every day at 11:30pm"})["schedule_display"] == "every day at 11:30pm"


def test_a_job_made_through_the_tool_still_takes_another_spelling(tracked):
    assert cj.update_job(LOCAL, {"schedule": "30 23 * * *"})
    assert cj.update_job(LOCAL, {"schedule": "every day at 11:30pm"})["schedule_display"] == "every day at 11:30pm"
