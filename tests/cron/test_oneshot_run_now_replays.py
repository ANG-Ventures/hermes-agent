"""A one-shot and its run-nows around a lost run, replayed scan by scan on a fake clock (t_308dd63c): a slot that is still
due runs once with the job's own prompt, and a queued run-now goes only with its own grace."""
from datetime import datetime, timedelta

import pytest

from cron import executions, jobs, script_outcome_records, shutdown_replay
from cron.scheduler_provider import InProcessCronScheduler, _settle_script_outcomes
from tests.cron.test_marker_fields_gone import SLOT, _boot, pages  # noqa: F401
from tests.cron.test_occurrence_shadow import _dispatch, _job, _quiet, _switch, clock, home  # noqa: F401

LATER = "2026-12-28T09:04:00+00:00"
ASKED = "Dry run only."
MODES = pytest.mark.parametrize("mode", ["off", "shadow", "on"])
LANES = pytest.mark.parametrize("lane", ["agent", "script"])


@pytest.fixture
def at(home, clock, monkeypatch, pages, caplog):  # health: allow F811 -- pytest fixtures
    """Sets the clock to a time on the day of SLOT (09:00). The occurrence rows agree with the fields all along."""
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])

    def set_time(text):
        clock["now"] = datetime.fromisoformat(f"2026-12-28T{text}+00:00")

    yield set_time
    _quiet(caplog)


def _reminder(home, mode, lane="agent", **fields):  # health: allow F811 -- pytest fixtures
    _switch(home, mode)
    if lane == "script":
        (home / "scripts").mkdir()
        (home / "scripts/a.py").write_text("print(1)", encoding="utf-8")
        fields |= {"script": "a.py", "no_agent": True}
    jid = _job(schedule=SLOT, **fields)
    if "catch_up" in fields:
        assert jobs.get_job(jid)["catch_up"] is fields["catch_up"]
    return jid


def _start(jid, **how):
    run = InProcessCronScheduler().claim_fire(jid, **how)
    assert run and jobs.claim_dispatch(jid)
    executions.mark_execution_running(run["execution_id"])
    return run


def _finish(jid, run):
    assert jobs.mark_job_run(jid, True, expected_fire_owner=run["fire_claim"]["by"])
    executions.finish_execution(run["execution_id"], success=True)


def _refused(monkeypatch, jid, **how):
    with monkeypatch.context() as live:
        live.setattr(jobs, "_claim_owner_is_dead", lambda *_: False)
        assert InProcessCronScheduler().claim_fire(jid, **how) is None


def _reboot(monkeypatch):
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()


def _replay(clock, jid, minutes=30):  # health: allow F811 -- pytest fixtures
    """Scan once a minute and finish every run that starts: ``(HH:MM, its one-use prompt)`` of each."""
    fires = []
    for _ in range(minutes):
        if _dispatch():
            run = _start(jid)
            fires.append((f"{clock['now']:%H:%M}", run.get("manual_run_at") and run.get("manual_run_prompt")))
            _finish(jid, run)
        clock["now"] += timedelta(minutes=1)
    assert jobs.get_job(jid)["state"] == "completed"
    return fires


def _orphan_script(jid, run_id):
    """The script of *run_id* runs on without its owner; returns what ends it."""
    base = script_outcome_records.begin(jid, run_id)
    assert base is not None
    return lambda: base.with_suffix(".rc").write_text("0\n", encoding="utf-8")


@MODES
def test_a_hand_run_that_outlives_its_cli_leaves_a_queued_run_now(home, clock, at, mode):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _reminder(home, mode, "script")
    jobs.trigger_job(jid, ASKED)
    at("08:50:10")
    run_id = executions.create_execution(jid, source=executions.HAND_RUN_SOURCE)["id"]
    _orphan_script(jid, run_id)()
    _settle_script_outcomes()
    at("08:51:00")
    assert _replay(clock, jid) == [("08:51", ASKED), ("09:00", None)]


@MODES
@LANES
def test_a_refused_run_now_does_not_take_the_queued_one_with_it(home, clock, at, monkeypatch, mode, lane):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _reminder(home, mode, lane)
    _start(jid, manual=True)
    at("08:51:00")
    jobs.trigger_job(jid, ASKED)
    at("08:51:10")
    _refused(monkeypatch, jid, manual=True)
    at("08:52:00")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == [("08:52", ASKED), ("09:00", None)]


@MODES
@LANES
def test_a_refused_fire_does_not_take_a_moved_slot(home, clock, at, monkeypatch, mode, lane):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, lane)
    at("09:00:00")
    _start(jid)
    jobs.update_job(jid, {"schedule": LATER})
    at("09:04:01")
    _refused(monkeypatch, jid)
    at("09:05:00")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == [("09:05", None)]


@MODES
@LANES
@pytest.mark.parametrize("boot, fires", [("09:02:00", [("09:02", ASKED)]), ("09:06:00", [])])
def test_a_run_now_queued_over_a_dead_run_does_not_repeat_its_slot(home, clock, at, monkeypatch, mode, lane, boot, fires):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, lane)
    at("09:00:00")
    _start(jid)
    at("09:01:00")
    jobs.trigger_job(jid, ASKED)
    at(boot)
    _reboot(monkeypatch)
    assert _replay(clock, jid) == fires


@MODES
@pytest.mark.parametrize("boot", ["09:02:00", "09:06:00"])
@pytest.mark.parametrize("outcome", ["interrupted", "finished", "unprovable"])
def test_a_run_now_queued_over_a_drained_run(home, clock, at, monkeypatch, mode, boot, outcome):  # health: allow F811 -- pytest fixtures
    """Only a run the stop is known to have cut is owed again. Within its grace the run-now is that run."""
    jid = _reminder(home, mode, catch_up=False)
    at("09:00:00")
    run = _start(jid)
    at("09:01:00")
    jobs.trigger_job(jid, ASKED)
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=run["fire_claim"]["by"], run_id=run["execution_id"])
    if outcome != "unprovable":
        executions.finish_execution(run["execution_id"], success=outcome == "finished", error=(
            shutdown_replay.INTERRUPTED_ERROR if outcome == "interrupted" else None))
    at(boot)
    _reboot(monkeypatch)
    late = boot == "09:06:00"
    assert _replay(clock, jid) == ([] if late and outcome != "interrupted" else [(boot[:5], None if late else ASKED)])


@MODES
@pytest.mark.parametrize("catch_up", [True, False])
def test_an_expired_run_now_does_not_take_a_due_slot(home, clock, at, mode, catch_up):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, catch_up=catch_up)
    at("08:56:00")
    jobs.trigger_job(jid, ASKED)
    at("09:01:45")
    assert _replay(clock, jid) == [("09:01", None)]


@MODES
def test_catch_up_still_starts_a_late_run_now_ahead_of_the_slot(home, clock, at, mode):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, catch_up=True)
    at("08:50:00")
    jobs.trigger_job(jid, ASKED)
    at("08:55:00")
    assert _replay(clock, jid) == [("08:55", ASKED), ("09:00", None)]


@MODES
@pytest.mark.parametrize("catch_up", [None, False])
def test_a_run_now_that_ends_after_the_slot_is_not_a_run_of_it(home, clock, at, mode, catch_up):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    at("08:55:00")
    first = _start(jid, manual=True)
    at("08:56:00")
    jobs.trigger_job(jid, ASKED)
    at("09:05:00")
    _finish(jid, first)
    at("09:06:00")
    assert _replay(clock, jid) == [("09:06", None)]


@MODES
@pytest.mark.parametrize("pruned", [False, True])
def test_a_script_whose_ledger_row_was_pruned_leaves_the_slot(home, clock, at, monkeypatch, mode, pruned):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _reminder(home, mode, "script")
    run = _start(jid, manual=True)
    end_script = _orphan_script(jid, run["execution_id"])
    at("08:51:00")
    _reboot(monkeypatch)
    if pruned:
        monkeypatch.setattr(executions, "MAX_TERMINAL_EXECUTIONS", 3)
        at("08:52:00")
        for _ in range(4):
            executions.finish_execution(executions.create_execution("other", source="builtin")["id"], success=True)
        assert executions.get_execution(run["execution_id"]) is None
    end_script()
    _settle_script_outcomes()
    at("08:59:00")
    assert _replay(clock, jid) == [("09:00", None)]


@MODES
@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("stop", ["killed", "drained", "script killed", "script outlives the boot"])
def test_a_slot_moved_behind_a_lost_run_now_still_runs(home, clock, at, monkeypatch, mode, asked, stop):  # health: allow F811 -- pytest fixtures
    """The edit puts the slot before the run-now's claim, so the two times do not tell that the run-now left it."""
    jid = _reminder(home, mode, "script" if "script" in stop else "agent")
    at("08:50:00")
    run = _start(jid, manual=True)
    end_script = _orphan_script(jid, run["execution_id"]) if stop == "script outlives the boot" else None
    at("08:50:10")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:49:50+00:00"})
    if asked:
        at("08:50:20")
        jobs.trigger_job(jid, ASKED)
    if stop == "drained":
        at("08:50:30")
        assert shutdown_replay.mark_replay_pending(jid, fire_owner=run["fire_claim"]["by"], run_id=run["execution_id"])
        executions.finish_execution(run["execution_id"], success=True)
    at("08:53:00")
    _reboot(monkeypatch)
    if end_script:
        end_script()
        _settle_script_outcomes()
    assert _replay(clock, jid) == [("08:53", None)]


@MODES
@pytest.mark.parametrize("stop", ["killed", "drained", "script killed"])
def test_a_slot_moved_behind_a_lost_run_now_outlives_a_fresh_request(home, clock, at, monkeypatch, mode, stop):  # health: allow F811 -- pytest fixtures
    """The boot finds the second run-now in its grace, and the first scan comes after it."""
    jid = _reminder(home, mode, "script" if "script" in stop else "agent")
    at("08:50:00")
    run = _start(jid, manual=True)
    at("08:50:10")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:49:50+00:00"})
    at("08:50:20")
    jobs.trigger_job(jid, ASKED)
    at("08:50:30")
    if stop == "drained":
        assert shutdown_replay.mark_replay_pending(jid, fire_owner=run["fire_claim"]["by"], run_id=run["execution_id"])
        executions.finish_execution(run["execution_id"], success=True)
    at("08:51:00")
    _reboot(monkeypatch)
    at("08:53:00")
    assert _replay(clock, jid) == [("08:53", None)]
