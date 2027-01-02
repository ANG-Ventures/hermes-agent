"""A one-shot and its run-nows around a lost run, replayed scan by scan on a fake clock (t_308dd63c): a slot that is still
due runs once with the job's own prompt, and a queued run-now goes only with its own grace."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from cron import dispatch_hold, executions, jobs, script_outcome_records, shutdown_replay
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


def _start(jid, between=None, **how):
    """*between*: what happens after the run's ledger row is written and before its claim."""
    with pytest.MonkeyPatch.context() as gap:
        if between:
            row = executions.create_execution

            def then(*args, **kwargs):
                made = row(*args, **kwargs)
                between()
                return made

            gap.setattr(executions, "create_execution", then)
        run = InProcessCronScheduler().claim_fire(jid, **how)
    assert run and jobs.claim_dispatch(jid)
    executions.mark_execution_running(run["execution_id"])
    return run


def _finish(jid, run):
    assert jobs.mark_job_run(jid, True, expected_fire_owner=run["fire_claim"]["by"])
    executions.finish_execution(run["execution_id"], success=True)


def _drain(jid, run, outcome="interrupted"):
    """A clean stop cuts *run*; *outcome* is what its ledger row says at the next boot."""
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=run["fire_claim"]["by"], run_id=run["execution_id"])
    if outcome != "unprovable":
        executions.finish_execution(run["execution_id"], success=outcome == "finished", error=(
            shutdown_replay.INTERRUPTED_ERROR if outcome == "interrupted" else None))


def _refused(monkeypatch, jid, **how):
    with monkeypatch.context() as live:
        live.setattr(jobs, "_claim_owner_is_dead", lambda *_: False)
        assert InProcessCronScheduler().claim_fire(jid, **how) is None


def _reboot(monkeypatch):
    _boot(monkeypatch, f"the boot at {jobs._hermes_now()}")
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
    """The reminder says how late it is, or with ``catch_up: false`` it is skipped with its notice."""
    jobs.drain_missed_oneshot_notices()
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    at("08:55:00")
    first = _start(jid, manual=True)
    at("08:56:00")
    jobs.trigger_job(jid, ASKED)
    at("09:05:00")
    _finish(jid, first)
    at("09:06:00")
    due = jobs.get_due_jobs()
    assert [job[jobs.LATE_FIRE_KEY] for job in due] == ([360] if catch_up is None else [])
    assert len(jobs.drain_missed_oneshot_notices()) == (catch_up is False)
    if due:
        run = _start(jid)
        assert not run.get("manual_run_prompt")
        _finish(jid, run)
        assert _replay(clock, jid) == []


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


@MODES
@pytest.mark.parametrize("stop", ["drained", "killed"])
@pytest.mark.parametrize("catch_up", [None, False])
@pytest.mark.parametrize("boot, late", [("08:51:00", False), ("08:53:00", True), ("13:50:00", True)])
def test_a_reminder_moved_to_a_past_time_runs_however_late_the_boot(home, clock, at, monkeypatch, mode, stop, catch_up, boot, late):  # health: allow F811 -- pytest fixtures
    """Prism a05a0c2ff994: the owner moved it behind the run-now, so it was due at once, also without catch_up."""
    at("08:50:00")
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    run = _start(jid, manual=True)
    at("08:50:10")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:49:50+00:00"})
    at("08:50:30")
    if stop == "drained":
        _drain(jid, run)
    at(boot)
    _reboot(monkeypatch)
    [due] = jobs.get_due_jobs()
    since = clock["now"] - datetime.fromisoformat("2026-12-28T08:49:50+00:00")
    assert due.get(jobs.LATE_FIRE_KEY) == (since.total_seconds() if late else None)
    _finish(jid, _start(jid))
    assert _replay(clock, jid) == []


@MODES
@pytest.mark.parametrize("catch_up", [None, False])
def test_a_slot_that_came_due_during_a_drained_run_now_is_late_or_missed(home, clock, at, monkeypatch, mode, catch_up):  # health: allow F811 -- pytest fixtures
    """Five hours after the stop it says so in the run, or with ``catch_up: false`` in the notice of a skipped one."""
    jobs.drain_missed_oneshot_notices()
    at("08:59:50")
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    run = _start(jid, manual=True)
    at("09:00:30")
    _drain(jid, run)
    at("14:00:30")
    _reboot(monkeypatch)
    due = jobs.get_due_jobs()
    assert [job[jobs.LATE_FIRE_KEY] for job in due] == ([5 * 3600 + 30] if catch_up is None else [])
    assert len(jobs.drain_missed_oneshot_notices()) == (catch_up is False)


@MODES
@pytest.mark.parametrize("stop", ["killed", "finished", "unprovable"])
def test_a_reminder_that_ran_is_not_reported_as_never_run(home, clock, at, monkeypatch, mode, stop):  # health: allow F811 -- pytest fixtures
    """Prism 5fc475c3d498: the boot finds the run-now in its grace and the first scan comes after it."""
    jobs.drain_missed_oneshot_notices()
    jid = _reminder(home, mode)
    at("09:00:00")
    run = _start(jid)
    at("09:01:00")
    jobs.trigger_job(jid, ASKED)
    if stop != "killed":
        at("09:01:10")
        _drain(jid, run, stop)
    at("09:02:55")
    _reboot(monkeypatch)
    at("09:03:05")
    assert _replay(clock, jid) == []
    assert jobs.get_job(jid)["last_run_at"]  # else the retention sweep never removes the record
    assert jobs.drain_missed_oneshot_notices() == []


@MODES
@LANES
def test_a_slot_moved_behind_the_run_that_took_it_with_a_run_now_still_runs(home, clock, at, monkeypatch, mode, lane):  # health: allow F811 -- pytest fixtures
    """Prism bf11c99289b9: one run for the run-now and the due slot, then the owner moves the reminder, then the kill."""
    jid = _reminder(home, mode, lane)
    at("08:59:50")
    jobs.trigger_job(jid, ASKED)
    at("09:00:10")
    run = _start(jid)
    end_script = _orphan_script(jid, run["execution_id"]) if lane == "script" else None
    at("09:00:25")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:59:55+00:00"})
    at("09:00:40")
    _reboot(monkeypatch)
    if end_script:
        end_script()
        _settle_script_outcomes()
    assert _replay(clock, jid) == [("09:00", None)]


@MODES
def test_a_slot_that_comes_between_the_dispatch_and_the_claim_runs_once(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    """The run's ledger row is older than the slot its claim took with the run-now."""
    jid = _reminder(home, mode)
    at("08:59:50")
    jobs.trigger_job(jid, ASKED)
    at("08:59:59")
    _start(jid, between=lambda: at("09:00:01"))
    at("09:01:00")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == []


@MODES
@pytest.mark.parametrize("stop", ["killed", "finished", "script killed", "script outlives the gateway"])
def test_a_run_now_asked_between_the_dispatch_and_the_claim_runs_once(home, clock, at, monkeypatch, mode, stop):  # health: allow F811 -- pytest fixtures
    """Prism 0e49d9de6d3a: the claim took the request, whose stamp is newer than the run's ledger row."""
    jid = _reminder(home, mode, "script" if "script" in stop else "agent")
    at("09:00:00")

    def asked():
        at("09:00:01")
        jobs.trigger_job(jid, ASKED)
        at("09:00:02")

    run = _start(jid, between=asked)
    assert run["manual_run_prompt"] == ASKED
    at("09:00:30")
    if stop == "finished":
        _drain(jid, run, stop)
    if stop == "script outlives the gateway":
        _orphan_script(jid, run["execution_id"])()
        _boot(monkeypatch, "the next boot")
        _settle_script_outcomes()
    at("09:01:00")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == []


@MODES
@LANES
@pytest.mark.parametrize("row", [True, False])
def test_a_reminder_dispatched_but_never_claimed_still_runs(home, clock, at, monkeypatch, pages, mode, lane, row):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, lane)
    at("09:00:00")
    assert _dispatch() == [jid]
    if row:
        executions.create_execution(jid, source="builtin", scheduled_instant=SLOT)
    at("09:01:00")
    _reboot(monkeypatch)
    assert not (row and pages)  # it runs by itself: nothing for the owner to do
    assert _replay(clock, jid) == [("09:01", None)]


@MODES
@pytest.mark.parametrize("lane, replay_pass", [("agent", True), ("script", True), ("script", False)])
def test_a_reminder_whose_dispatch_died_twice_is_not_tried_again(home, clock, at, monkeypatch, pages, mode, lane, replay_pass):  # health: allow F811 -- pytest fixtures
    """The owner is told once, in both lanes. The script runner boots without the replay pass."""
    jid = _reminder(home, mode, lane)
    for minute in ("09:00", "09:01"):
        at(f"{minute}:00")
        assert _dispatch() == [jid]
        executions.create_execution(jid, source="builtin", scheduled_instant=SLOT)
        at(f"{minute}:30")
        assert pages == []
        _boot(monkeypatch, f"the boot at {minute}")
        InProcessCronScheduler().recover_interrupted(replay_pass=replay_pass)
    assert len(pages) == 1
    InProcessCronScheduler().recover_interrupted(replay_pass=replay_pass)
    assert _replay(clock, jid) == [] and len(pages) == 1
    assert jobs.get_job(jid)["last_status"] == "unknown"


@MODES
@LANES
@pytest.mark.parametrize("refused", [1, 250])
def test_refused_fires_do_not_hide_the_lost_run_of_the_slot(home, clock, at, monkeypatch, mode, lane, refused):  # health: allow F811 -- pytest fixtures
    """Prism 24e24521aebb and 9fac50127511: the fresh run-now still runs, and the slot's own run is not repeated."""
    jid = _reminder(home, mode, lane)
    at("09:00:00")
    _start(jid)
    at("09:00:10")
    jobs.trigger_job(jid, ASKED)
    at("09:00:20")
    _refused(monkeypatch, jid, manual=True)
    for _ in range(refused - 1):
        row = executions.create_execution(jid, source="builtin")
        executions.finish_execution(row["id"], success=False, error=executions.CLAIM_NOT_ACQUIRED)
    at("09:01:00")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == [("09:01", ASKED)]


@MODES
def test_a_run_now_a_dispatch_hold_kept_back_does_not_take_the_slot(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    """Prism ec811e6ea48f: the hold excuses the late run-now, but not its one-use prompt on the reminder."""
    monkeypatch.setattr(dispatch_hold, "_hold_since", {})
    jid = _reminder(home, mode)
    at("08:54:00")
    run = _start(jid, manual=True)
    at("08:55:00")
    jobs.trigger_job(jid, ASKED)
    for held in ("08:56:00", "08:57:00", "08:58:00", "08:59:00", "08:59:45"):
        at(held)
        dispatch_hold.note_held(clock["now"].timestamp())
    at("08:59:55")
    _drain(jid, run)
    at("09:00:05")
    _reboot(monkeypatch)
    assert _replay(clock, jid) == [("09:00", None)]


@MODES
def test_a_run_now_asked_in_the_hold_after_the_slot_keeps_its_prompt(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    monkeypatch.setattr(dispatch_hold, "_hold_since", {})
    jid = _reminder(home, mode)
    for held in ("08:59:00", "09:00:00", "09:01:00", "09:02:00", "09:03:00"):
        at(held)
        dispatch_hold.note_held(clock["now"].timestamp())
        if held == "09:01:00":
            jobs.trigger_job(jid, ASKED)
    at("09:04:00")
    [due] = jobs.get_due_jobs()
    assert due[jobs.LATE_FIRE_KEY] == 240
    run = _start(jid)
    assert run["manual_run_prompt"] == ASKED
    _finish(jid, run)
    assert _replay(clock, jid) == []


@MODES
@pytest.mark.parametrize("first, stop", [("slot", "drained"), ("run-now", "drained"), ("run-now", "finished")])
def test_a_run_now_asked_after_the_slot_keeps_its_prompt_when_the_slot_moves(home, clock, at, monkeypatch, mode, first, stop):  # health: allow F811 -- pytest fixtures
    """Prism 5ec20cf6ad9d: the boot, or the end of the run-now that held it up, puts the slot behind the request."""
    monkeypatch.setattr(dispatch_hold, "_hold_since", {})
    jid = _reminder(home, mode)
    at("09:00:00" if first == "slot" else "08:59:50")
    run = _start(jid, manual=first == "run-now")
    at("09:01:00")
    jobs.trigger_job(jid, ASKED)
    for held in ("09:01:00", "09:02:00", "09:03:00"):
        at(held)
        dispatch_hold.note_held(clock["now"].timestamp())
    at("09:03:10")
    if stop == "drained":
        _drain(jid, run)
        at("09:04:00")
        _reboot(monkeypatch)
    else:
        _finish(jid, run)
        at("09:04:00")
    assert _replay(clock, jid) == [("09:04", ASKED)]


@MODES
def test_a_fresh_run_now_over_a_cut_run_is_not_reported_as_a_replay(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    """Prism 2d2c7aed1eda: one run is right, as it carries the reminder's own prompt and the run-now's."""
    jid = _reminder(home, mode)
    at("09:00:00")
    run = _start(jid)
    at("09:00:20")
    jobs.trigger_job(jid, ASKED)
    at("09:00:40")
    _drain(jid, run)
    at("09:01:00")
    _boot(monkeypatch, "the next boot")
    report = shutdown_replay.consume_replay_markers()
    assert (report["replayed"], report["merged"]) == ([], [jid])
    assert _replay(clock, jid) == [("09:01", ASKED)]


@MODES
def test_a_late_reminder_says_so_after_a_finished_run_now(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    """A run-now that ended after the reminder's new time is not a run of it (worse than before #3123)."""
    at("08:49:00")
    jid = _reminder(home, mode)
    first = _start(jid, manual=True)
    at("08:49:55")
    _finish(jid, first)
    at("08:50:00")
    second = _start(jid, manual=True)
    at("08:50:10")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:49:50+00:00"})
    at("08:50:30")
    _drain(jid, second)
    at("13:50:00")
    _reboot(monkeypatch)
    [due] = jobs.get_due_jobs()
    assert due[jobs.LATE_FIRE_KEY] == 5 * 3600 + 10


@MODES
@pytest.mark.parametrize("catch_up", [None, False])
@pytest.mark.parametrize("to, ends, fires", [
    ("09:06:10", "09:05:55", [("09:06", None)]),
    ("09:05:20", "09:05:55", [("09:05", None)]),  # a past time: due at once
    ("09:05:20", "09:15:00", [("09:15", None)]),
])
def test_a_reminder_moved_during_its_own_run_runs_again_at_the_new_time(home, clock, at, mode, catch_up, to, ends, fires):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    at("09:00:20")
    run = _start(jid)
    at("09:05:50")
    jobs.update_job(jid, {"schedule": f"2026-12-28T{to}+00:00"})
    at(ends)
    _finish(jid, run)
    at(f"{fires[0][0]}:55")
    assert _replay(clock, jid) == fires


@MODES
def test_a_reminder_moved_during_a_run_now_that_had_no_slot_left_runs(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    """The slot's own run died, and the owner moves the reminder while the run-now asked for since is going."""
    jid = _reminder(home, mode)
    at("09:00:00")
    _start(jid)
    at("09:00:40")
    jobs.trigger_job(jid, ASKED)
    at("09:01:00")
    _reboot(monkeypatch)
    run = _start(jid)
    assert run["manual_run_prompt"] == ASKED
    at("09:03:00")
    jobs.update_job(jid, {"schedule": LATER})
    at("09:03:30")
    _finish(jid, run)
    assert _replay(clock, jid) == [("09:04", None)]


@MODES
@pytest.mark.parametrize("case", ["same time", "away and back", "moved by a run-now", "no slot left"])
def test_an_edit_that_leaves_the_time_as_it_is_does_not_repeat_the_run(home, clock, at, monkeypatch, mode, case):  # health: allow F811 -- pytest fixtures
    """An editor sends the schedule along with every save."""
    jid = _reminder(home, mode)
    if case == "moved by a run-now":
        at("08:59:50")
        first = _start(jid, manual=True)
        at("09:00:30")
        _finish(jid, first)
    at("09:00:40")
    run = _start(jid)
    if case == "no slot left":
        jobs.trigger_job(jid, ASKED)
        at("09:00:50")
        _reboot(monkeypatch)
        run = _start(jid)
    at("09:01:00")
    if case == "away and back":
        jobs.update_job(jid, {"schedule": LATER})
    jobs.update_job(jid, {"schedule": SLOT, "name": "another name"})
    at("09:01:30")
    _finish(jid, run)
    assert _replay(clock, jid) == []


@MODES
@pytest.mark.parametrize("first", ["run-now", "slot"])
@pytest.mark.parametrize("boot", ["08:14:00", "13:00:00"])
def test_a_reminder_set_to_a_past_time_during_a_drained_run_runs_without_catch_up(home, clock, at, monkeypatch, mode, first, boot):  # health: allow F811 -- pytest fixtures
    """Prism 60cc6805f93c: the new time is past, but later than the start of the run."""
    at("08:00:00")
    jid = _reminder(home, mode, catch_up=False)
    if first == "slot":
        jobs.update_job(jid, {"schedule": "2026-12-28T08:00:00+00:00"})
    run = _start(jid, manual=first == "run-now")
    at("08:10:00")
    jobs.update_job(jid, {"schedule": "2026-12-28T08:08:30+00:00"})
    at("08:11:00")
    _drain(jid, run)
    at(boot)
    _reboot(monkeypatch)
    assert _replay(clock, jid) == [(boot[:5], None)]


@MODES
@LANES
@pytest.mark.parametrize("again", [False, True])  # a second stop, before anything was started
def test_a_run_now_lost_before_its_fire_claim_keeps_its_prompt(home, clock, at, monkeypatch, pages, mode, lane, again):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, lane)
    at("09:00:10")
    jobs.trigger_job(jid, ASKED)
    at("09:01:40")
    assert _dispatch() == [jid]
    executions.create_execution(jid, source="builtin")
    _reboot(monkeypatch)
    at("09:05:00")
    if again:
        _reboot(monkeypatch)
    assert pages == []
    [due] = jobs.get_due_jobs()
    assert due[jobs.LATE_FIRE_KEY] == 300  # one run for the run-now and the reminder, which is late
    run = _start(jid)
    assert run["manual_run_prompt"] == ASKED
    _finish(jid, run)
    assert _replay(clock, jid) == []


@MODES
@LANES
def test_a_run_now_whose_dispatch_died_twice_is_dropped(home, clock, at, monkeypatch, pages, mode, lane):  # health: allow F811 -- pytest fixtures
    at("08:50:00")
    jid = _reminder(home, mode, lane)
    jobs.trigger_job(jid, ASKED)
    for minute in ("08:51:00", "08:52:00"):
        at(minute)
        assert _dispatch() == [jid]
        executions.create_execution(jid, source="builtin")
        _reboot(monkeypatch)
    assert len(pages) == (lane == "agent")
    assert _replay(clock, jid) == [("09:00", None)]


@MODES
def test_a_lost_run_now_with_no_slot_left_keeps_the_outcome_of_the_reminder(home, clock, at, monkeypatch, pages, mode):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode)
    at("09:00:00")
    run = _start(jid)
    jobs.trigger_job(jid, ASKED)
    at("09:00:30")
    _drain(jid, run, "finished")
    _reboot(monkeypatch)
    at("09:01:00")
    assert _dispatch() == [jid]
    executions.create_execution(jid, source="builtin")
    _reboot(monkeypatch)
    assert jobs.get_job(jid)["last_status"] == "ok"
    assert pages == []
    assert _replay(clock, jid) == [("09:01", ASKED)]


@MODES
@pytest.mark.parametrize("boot, scan", [("08:59:58", "09:00:05"), ("08:59:58", "09:01:30"), ("09:00:02", "09:00:05")])
def test_an_old_run_now_is_not_made_new_by_a_boot_just_before_the_slot(home, clock, at, monkeypatch, mode, boot, scan):  # health: allow F811 -- pytest fixtures
    """Prism 3d1a04b01e11: else its one-use prompt goes out with the reminder."""
    monkeypatch.setattr(dispatch_hold, "_hold_since", {})
    at("08:50:00")
    jid = _reminder(home, mode)
    at("08:54:00")
    run = _start(jid, manual=True)
    at("08:55:00")
    jobs.trigger_job(jid, ASKED)
    for held in ("08:55:30", "08:56:30", "08:57:30", "08:58:30", "08:59:30", "08:59:45"):
        at(held)
        dispatch_hold.note_held(clock["now"].timestamp())
    at("08:59:55")
    _drain(jid, run)
    at(boot)
    _reboot(monkeypatch)
    at(scan)
    assert _replay(clock, jid) == [(scan[:5], None)]


@MODES
def test_the_last_of_several_run_nows_asked_over_a_replay_runs(home, clock, at, monkeypatch, mode):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode, catch_up=False)
    at("09:00:25")
    run = _start(jid)
    at("09:02:40")
    _drain(jid, run)
    at("09:06:00")
    _reboot(monkeypatch)
    for asked, prompt in (("09:06:10", "one"), ("09:07:20", "two"), ("09:07:30", "three")):
        at(asked)
        jobs.trigger_job(jid, prompt)
    at("09:09:00")
    assert _replay(clock, jid) == [("09:09", "three")]


@MODES
@LANES
@pytest.mark.parametrize("boot, late", [("08:10:40", None), ("08:20:00", 600), ("14:00:00", 21000)])
def test_a_run_now_started_again_says_how_late_it_is(home, clock, at, monkeypatch, pages, mode, lane, boot, late):  # health: allow F811 -- pytest fixtures
    at("08:00:00")
    jid = _reminder(home, mode, lane)
    jobs.update_job(jid, {"schedule": "2026-12-28T23:00:00+00:00"})
    at("08:10:00")
    jobs.trigger_job(jid, ASKED)
    at("08:10:20")
    assert _dispatch() == [jid]
    executions.create_execution(jid, source="builtin")
    at(boot)
    _reboot(monkeypatch)
    [due] = jobs.get_due_jobs()
    assert due.get(jobs.LATE_FIRE_KEY) == late
    assert _start(jid)["manual_run_prompt"] == ASKED
    assert pages == []


@MODES
@LANES
@pytest.mark.parametrize("slot, scan, rerun", [
    ("09:00:00", "09:04:50", "cron resume {} --run-now"),  # the reminder came due first
    ("23:00:00", "15:00:00", "cron run {}"),  # over the age of a replay
])
def test_a_run_now_that_gets_no_second_start_is_reported(home, clock, at, monkeypatch, pages, mode, lane, slot, scan, rerun):  # health: allow F811 -- pytest fixtures
    """Its boot paged nobody, as it was to be started again."""
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *page: pages.append(page))
    at("08:55:00")
    jid = _reminder(home, mode, lane)
    jobs.update_job(jid, {"schedule": f"2026-12-28T{slot}+00:00"})
    at("08:58:35")
    jobs.trigger_job(jid, ASKED)
    at("08:59:15")
    assert _dispatch() == [jid]
    executions.create_execution(jid, source="builtin")
    _reboot(monkeypatch)
    assert pages == []
    at(scan)
    due = jobs.get_due_jobs()
    assert [job.get("manual_run_prompt") for job in due] == ([None] if slot < scan else [])
    jobs.get_due_jobs()
    [(key, text)] = pages
    assert key.startswith(f"dropped-{jid}-") and text.endswith(rerun.format(jid))


@MODES
@pytest.mark.parametrize("asked", [False, True])
def test_the_replay_of_a_reminder_says_how_late_it_is(home, clock, at, monkeypatch, mode, asked):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode)
    at("08:59:50")
    if asked:  # one run for the run-now and the reminder
        jobs.trigger_job(jid, ASKED)
    at("09:00:10")
    run = _start(jid)
    at("09:00:30")
    _drain(jid, run)
    at("14:00:00")
    _reboot(monkeypatch)
    [due] = jobs.get_due_jobs()
    assert due[jobs.LATE_FIRE_KEY] == 5 * 3600
    assert _start(jid).get("manual_run_prompt") == (ASKED if asked else None)


@MODES
def test_a_lost_run_now_over_a_finished_reminder_is_reported(home, clock, at, monkeypatch, pages, mode):  # health: allow F811 -- pytest fixtures
    """Nothing is left to run then, so the command makes a new occurrence."""
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *page: pages.append(page))
    jid = _reminder(home, mode)
    at("09:00:00")
    run = _start(jid)
    jobs.trigger_job(jid, ASKED)
    at("09:00:30")
    _drain(jid, run, "finished")
    _reboot(monkeypatch)
    assert _dispatch() == [jid]
    executions.create_execution(jid, source="builtin")
    _reboot(monkeypatch)
    at("15:01:00")
    assert jobs.get_due_jobs() == [] and jobs.get_job(jid)["last_status"] == "ok"
    [(_, text)] = pages
    assert text.endswith(f"cron resume {jid} --run-now")


@MODES
def test_a_run_now_that_only_expired_is_not_reported(home, clock, at, pages, mode):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode)
    at("08:56:00")
    jobs.trigger_job(jid, ASKED)
    at("09:01:45")
    assert _replay(clock, jid) == [("09:01", None)] and pages == []


@MODES
@pytest.mark.parametrize("first", ["run-now ahead", "run-now over the slot", "slot", "slot, then a run-now"])
@pytest.mark.parametrize("delivered", [False, True])
def test_a_run_a_stop_cut_is_not_sent_again_when_its_replay_dies(home, clock, at, monkeypatch, pages, mode, first, delivered):  # health: allow F811 -- pytest fixtures
    """It may have sent its message before the stop. Known to have delivered it, it gets no replay at all. A run-now
    asked for since is another run, and that is kept."""
    asked_since = first == "slot, then a run-now"
    jid = _reminder(home, mode)
    at("08:50:00" if first == "run-now ahead" else "08:59:50")
    if first.startswith("run-now"):
        jobs.trigger_job(jid, ASKED)
    at("08:50:10" if first == "run-now ahead" else "09:00:10")
    run = _start(jid)
    if asked_since and not delivered:
        jobs.trigger_job(jid, ASKED)
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=run["fire_claim"]["by"], run_id=run["execution_id"])
    executions.finish_execution(run["execution_id"], success=False, error=(
        shutdown_replay.INTERRUPTED_AFTER_DELIVERY_ERROR if delivered else shutdown_replay.INTERRUPTED_ERROR))
    clock["now"] += timedelta(seconds=20)
    _reboot(monkeypatch)
    assert _dispatch() == ([] if delivered else [jid])
    if not delivered:
        executions.create_execution(jid, source="builtin")
        clock["now"] += timedelta(seconds=20)
        _reboot(monkeypatch)
        assert len(pages) == (not asked_since)
    fires = {"run-now ahead": [("09:00", None)], "slot, then a run-now": [] if delivered else [("09:00", ASKED)]}
    assert _replay(clock, jid) == fires.get(first, [])


@MODES
@pytest.mark.parametrize("ahead", [False, True])
@pytest.mark.parametrize("again", [False, True])
def test_a_run_now_asked_over_a_replay_that_dies_is_kept(home, clock, at, monkeypatch, pages, mode, ahead, again):  # health: allow F811 -- pytest fixtures
    """Ruling t_3bc8b220: its asker is still owed it. The replay under it is not sent again, whatever becomes of it."""
    jid = _reminder(home, mode)
    at("08:50:00" if ahead else "09:00:00")
    run = _start(jid, manual=ahead)
    clock["now"] += timedelta(seconds=30)
    _drain(jid, run)
    clock["now"] += timedelta(seconds=30)
    _reboot(monkeypatch)
    clock["now"] += timedelta(seconds=10)
    jobs.trigger_job(jid, ASKED)
    for _ in range(1 + again):
        clock["now"] += timedelta(seconds=20)
        assert _dispatch() == [jid]
        executions.create_execution(jid, source="builtin")
        _reboot(monkeypatch)
    assert len(pages) == again
    at("08:52:00" if ahead else "09:02:00")
    kept = [] if again else [("08:52" if ahead else "09:02", ASKED)]
    assert _replay(clock, jid) == kept + ([("09:00", None)] if ahead else [])


@MODES
@pytest.mark.parametrize("case", ["replay held", "replay after a second restart", "reminder held"])
def test_a_late_run_that_something_excuses_says_so(home, clock, at, monkeypatch, mode, case):  # health: allow F811 -- pytest fixtures
    monkeypatch.setattr(dispatch_hold, "_hold_since", {})
    catch_up = {"replay after a second restart": True, "reminder held": False}.get(case)
    jid = _reminder(home, mode, **({} if catch_up is None else {"catch_up": catch_up}))
    if case != "reminder held":
        at("09:00:30")
        run = _start(jid)
        at("09:02:50")
        _drain(jid, run)
        at("09:03:00")
        _reboot(monkeypatch)
    if case == "replay after a second restart":
        at("09:06:25")
        _reboot(monkeypatch)
    else:
        for minute in range(0 if case == "reminder held" else 3, 7):
            at(f"09:0{minute}:00")
            dispatch_hold.note_held(clock["now"].timestamp())
    at("09:06:30")
    [due] = jobs.get_due_jobs()
    assert due[jobs.LATE_FIRE_KEY] == 390  # since the reminder's own time


@MODES
def test_a_reminder_moved_to_the_second_of_two_equal_wall_times_runs_again(home, clock, at, mode):  # health: allow F811 -- pytest fixtures
    """Prism 7b37c9456795: 01:30 comes twice when the clocks go back. The profile is in the same zone."""
    first, second = (datetime(2027, 11, 7, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=fold) for fold in (0, 1))
    jid = _reminder(home, mode, timezone="America/New_York")
    jobs.update_job(jid, {"schedule": first.isoformat()})
    clock["now"] = first + timedelta(seconds=10)
    run = _start(jid)
    jobs.update_job(jid, {"schedule": second.isoformat()})
    _finish(jid, run)
    assert datetime.fromisoformat(jobs.get_job(jid)["next_run_at"]).timestamp() == second.timestamp()


@MODES
@LANES
@pytest.mark.parametrize("away", [False, True])
@pytest.mark.parametrize("end", ["finished", "killed", "drained"])
def test_a_time_cut_to_the_minute_during_the_run_does_not_repeat_it(home, clock, at, monkeypatch, mode, lane, away, end):  # health: allow F811 -- pytest fixtures
    """An editor without seconds sends 09:00 for 09:00:37 along with another change."""
    jid = _reminder(home, mode, lane)
    jobs.update_job(jid, {"schedule": "2026-12-28T09:00:37+00:00"})
    at("09:00:40")
    run = _start(jid)
    at("09:01:00")
    if away:
        jobs.update_job(jid, {"schedule": LATER})
    jobs.update_job(jid, {"schedule": "2026-12-28T09:00+00:00", "name": "another name"})
    at("09:01:05")
    if end == "finished":
        _finish(jid, run)
    elif end == "drained" and lane == "agent":
        _drain(jid, run, "finished")
    if end != "finished":
        finish_script = _orphan_script(jid, run["execution_id"]) if lane == "script" else None
        _reboot(monkeypatch)
        if finish_script:
            finish_script()
            _settle_script_outcomes()
    assert _replay(clock, jid) == []


@MODES
def test_a_time_cut_to_the_minute_before_the_run_is_kept(home, clock, at, mode):  # health: allow F811 -- pytest fixtures
    jid = _reminder(home, mode)
    jobs.update_job(jid, {"schedule": "2026-12-28T09:00:37+00:00"})
    at("08:59:00")
    jobs.update_job(jid, {"schedule": SLOT})
    assert jobs.get_job(jid)["next_run_at"] == SLOT
