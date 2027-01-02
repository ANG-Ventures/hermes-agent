"""A recurring job whose run dies in a hard kill after a fire was refused over it, replayed scan by scan on a fake clock
(t_b3cc07b0): the boot leaves a queued run-now and a slot that came due during the lost run."""
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from cron import executions, extra_fire, jobs
from cron.scheduler_provider import _settle_script_outcomes
from tests.cron.test_marker_fields_gone import pages  # noqa: F401
from tests.cron.test_occurrence_shadow import _dispatch, _job, _switch, clock, home  # noqa: F401
from tests.cron.test_oneshot_run_now_replays import (  # noqa: F401
    ASKED, LANES, MODES, _finish, _orphan_script, _reboot, _refused, _start, at)

ENDED = pytest.mark.parametrize("ended", [False, True], ids=["script killed", "script ended"])


def _recurring(home, mode, lane):  # health: allow F811 -- pytest fixtures
    _switch(home, mode)
    fields = {}
    if lane == "script":
        (home / "scripts").mkdir()
        (home / "scripts/a.py").write_text("print(1)", encoding="utf-8")
        fields = {"script": "a.py", "no_agent": True}
    return _job(schedule="*/15 * * * *", **fields)


def _fires(clock, jid, minutes):  # health: allow F811 -- pytest fixtures
    """Scan once a minute and finish every run that starts: ``(HH:MM, its one-use prompt)`` of each."""
    fires = []
    for _ in range(minutes):
        if _dispatch():
            jobs.advance_next_runs([jid])
            run = _start(jid)
            fires.append((f"{clock['now']:%H:%M}", run.get("manual_run_prompt")))
            _finish(jid, run)
        clock["now"] += timedelta(minutes=1)
    return fires


@MODES
@LANES
@pytest.mark.parametrize("scheduled", [False, True], ids=["run-now lost", "slot's run lost"])
def test_a_queued_run_now_outlives_the_lost_run(home, clock, at, monkeypatch, mode, lane, scheduled):  # health: allow F811 -- pytest fixtures
    at("08:44:00" if scheduled else "08:45:10")
    jid = _recurring(home, mode, lane)
    if scheduled:
        at("08:45:00")
        assert _dispatch() == [jid]
        jobs.advance_next_runs([jid])
    _start(jid, manual=not scheduled)
    at("08:46:00")
    jobs.trigger_job(jid, ASKED)
    at("08:46:10")
    _refused(monkeypatch, jid, manual=True)
    at("08:47:00")
    _reboot(monkeypatch)
    assert _fires(clock, jid, 15) == [("08:47", ASKED), ("09:00", None)]


@MODES
@ENDED
def test_a_slot_that_came_due_during_a_lost_script_run_still_runs(home, clock, at, monkeypatch, mode, ended):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _recurring(home, mode, "script")
    at("08:53:00")
    run = _start(jid, manual=True)
    end_script = _orphan_script(jid, run["execution_id"])
    at("08:55:00")
    _refused(monkeypatch, jid, manual=True)
    at("09:00:30")
    with monkeypatch.context() as live:
        live.setattr(jobs, "_claim_owner_is_dead", lambda *_: False)
        jobs.advance_next_runs(_dispatch())
    if ended:
        end_script()
    at("09:02:00")
    _reboot(monkeypatch)
    assert _fires(clock, jid, 14) == [("09:02", None), ("09:15", None)]


@MODES
@LANES
def test_with_nothing_owed_the_lost_run_is_still_recorded(home, clock, at, monkeypatch, mode, lane):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _recurring(home, mode, lane)
    at("08:51:00")
    _start(jid, manual=True)
    at("08:52:00")
    _refused(monkeypatch, jid, manual=True)
    at("08:53:00")
    _reboot(monkeypatch)
    assert jobs.get_job(jid)["last_status"] == "unknown"
    assert _fires(clock, jid, 10) == [("09:00", None)]


@MODES
def test_a_counted_script_gets_its_real_outcome_also_when_the_next_slot_is_due(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _recurring(home, mode, "script")
    at("08:51:00")
    run = _start(jid, manual=True)
    end_script = _orphan_script(jid, run["execution_id"])
    at("08:52:00")
    _refused(monkeypatch, jid, manual=True)
    at("08:53:00")
    _reboot(monkeypatch)
    assert jobs.get_job(jid)["last_status"] == "unknown"
    record = home / "cron/script-runs" / f"{run['execution_id']}.json"  # stamped with the real clock
    record.write_text(json.dumps(json.loads(record.read_text(encoding="utf-8")) | {
        "started_at": clock["now"].timestamp() - 120}), encoding="utf-8")
    at("09:00:00")
    end_script()
    _settle_script_outcomes()
    assert jobs.get_job(jid)["last_status"] == "ok"
    assert _fires(clock, jid, 10) == [("09:00", None)]


@MODES
def test_a_script_that_ends_after_the_owed_fire_started_keeps_its_output(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _recurring(home, mode, "script")
    at("08:53:00")
    lost = _start(jid, manual=True)["execution_id"]
    end_script = _orphan_script(jid, lost)
    at("08:55:00")
    _refused(monkeypatch, jid, manual=True)
    at("09:00:30")
    with monkeypatch.context() as live:
        live.setattr(jobs, "_claim_owner_is_dead", lambda *_: False)
        jobs.advance_next_runs(_dispatch())
    at("09:02:00")
    _reboot(monkeypatch)
    assert _fires(clock, jid, 2) == [("09:02", None)]
    before = jobs.get_job(jid)
    (home / f"cron/script-runs/{lost}.out").write_text("only copy", encoding="utf-8")
    end_script()
    _settle_script_outcomes()
    assert [doc for doc in (home / "cron/output" / jid).glob(f"*{lost}*") if "only copy" in doc.read_text(encoding="utf-8")]
    assert executions.get_execution(lost)["exit_code"] == 0
    assert jobs.get_job(jid) == before  # the newer run's outcome stands


def test_an_overdue_slot_is_owed_in_the_fall_back_hour(home, clock, monkeypatch):  # health: allow F811 -- pytest fixtures
    new_york = ZoneInfo("America/New_York")
    monkeypatch.setattr(jobs, "_hermes_now", lambda: datetime(2026, 11, 1, 1, 5, tzinfo=new_york, fold=1))
    monkeypatch.setattr(executions, "list_executions", lambda **_: [{"id": "refused"}, {"id": "lost"}])
    monkeypatch.setattr(executions, "is_refused", lambda row: row["id"] == "refused")
    job = {"id": "j", "schedule": {"kind": "cron"}}
    assert extra_fire.refused_fire_owed(job | {"next_run_at": "2026-11-01T01:45:00-04:00"}, "lost")  # 20 minutes ago
    assert not extra_fire.refused_fire_owed(job | {"next_run_at": "2026-11-01T01:15:00-05:00"}, "lost")
