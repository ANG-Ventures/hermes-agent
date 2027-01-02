"""A one-shot keeps a slot the run that died with its gateway was not for: a run-now ahead of the slot, or a slot the
job was moved to since (t_8374aa4a)."""
from datetime import datetime, timedelta

import pytest

from cron import executions, jobs, shutdown_replay
from cron.scheduler_provider import InProcessCronScheduler
from tests.cron.test_marker_fields_gone import SLOT, _boot, pages  # noqa: F401
from tests.cron.test_occurrence_shadow import _dispatch, _job, _switch, clock, home  # noqa: F401

MOVED_TO = "2026-12-28T11:00:00+00:00"


def _lost_run(home, clock, monkeypatch, *, mode, lane, case, started):  # health: allow F811 -- pytest fixtures
    """A one-shot due at SLOT whose *case* run died with its gateway. Returns the job id."""
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])
    _switch(home, mode)
    script = {}
    if lane == "script":
        (home / "scripts").mkdir()
        (home / "scripts/a.py").write_text("print(1)", encoding="utf-8")
        script = {"script": "a.py", "no_agent": True}
    jid = _job(schedule=SLOT, **script)
    if case in {"queued run-now", "unclaimed run-now"}:
        jobs.trigger_job(jid, "Dry run only.")
    elif case == "own slot":
        clock["now"] += timedelta(hours=1)
    if case != "run-now":
        assert _dispatch() == [jid]
    if case == "unclaimed run-now":  # the gateway died between the dispatch and the fire claim
        executions.create_execution(jid, source="builtin")
        clock["now"] += timedelta(minutes=5)
        return jid
    claimed = InProcessCronScheduler().claim_fire(jid, manual=case == "run-now")
    assert claimed
    if started:
        assert jobs.claim_dispatch(jid)
        executions.mark_execution_running(claimed["execution_id"])
    clock["now"] += timedelta(minutes=5)
    return jid


def _runs_once_at(clock, jid, slot, *, late):  # health: allow F811 -- pytest fixtures
    job = jobs.get_job(jid)
    assert not job.get("manual_run_at") and not job.get("manual_run_prompt")  # the lost run's, not the reminder's
    assert (job["state"], job["next_run_at"]) == ("scheduled", slot)
    assert not job.get("fire_claim") and not job.get("run_claim")
    if not late:
        assert _dispatch() == []
        clock["now"] = datetime.fromisoformat(slot)
    assert _dispatch() == [jid]
    claimed = InProcessCronScheduler().claim_fire(jid)
    assert claimed and jobs.claim_dispatch(jid)
    assert jobs.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
    executions.finish_execution(claimed["execution_id"], success=True)
    clock["now"] += timedelta(minutes=5)
    assert _dispatch() == []
    assert jobs.get_job(jid)["state"] == "completed"


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("late", [False, True])  # the boot comes after the slot
@pytest.mark.parametrize("case", ["run-now", "queued run-now"])
def test_a_run_now_lost_before_the_slot_leaves_it_due(home, clock, monkeypatch, pages, mode, lane, started, late, case):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case=case, started=started)
    if late:
        clock["now"] = datetime.fromisoformat(SLOT) + timedelta(minutes=5)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert len(pages) == (lane == "agent")
    _runs_once_at(clock, jid, SLOT, late=late)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("late", [False, True])
def test_a_one_shot_moved_after_its_run_died_runs_at_the_new_time(home, clock, monkeypatch, pages, mode, lane, started, late):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case="own slot", started=started)
    jobs.update_job(jid, {"schedule": MOVED_TO})
    if late:
        clock["now"] = datetime.fromisoformat(MOVED_TO) + timedelta(minutes=5)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert len(pages) == (lane == "agent")
    _runs_once_at(clock, jid, MOVED_TO, late=late)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
def test_a_run_now_lost_before_its_fire_claim_runs_and_leaves_the_slot(home, clock, monkeypatch, pages, mode, lane):  # health: allow F811 -- pytest fixtures
    """Its gateway died, so it is late through no fault of its asker: the boot starts it once more, and pages nobody."""
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case="unclaimed run-now", started=False)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert pages == [] and _dispatch() == [jid]
    again = InProcessCronScheduler().claim_fire(jid)
    assert again and again["manual_run_prompt"] == "Dry run only."
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=again["fire_claim"]["by"])
    executions.finish_execution(again["execution_id"], success=True)
    _runs_once_at(clock, jid, SLOT, late=False)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_run_now_queued_after_the_lost_one_keeps_its_prompt(home, clock, monkeypatch, pages, mode):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="queued run-now", started=True)
    jobs.trigger_job(jid, "The second one.")
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert _dispatch() == [jid]
    second = InProcessCronScheduler().claim_fire(jid)
    assert second and second["manual_run_prompt"] == "The second one."
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=second["fire_claim"]["by"])
    executions.finish_execution(second["execution_id"], success=True)
    _runs_once_at(clock, jid, SLOT, late=False)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
def test_a_one_shot_lost_on_its_own_slot_is_still_retired(home, clock, monkeypatch, pages, mode, lane):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case="own slot", started=True)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    job = jobs.get_job(jid)
    assert (job["state"], job["last_status"]) == ("completed", "unknown")
    assert _dispatch() == []


@pytest.mark.parametrize("case, command", [("run-now", "hermes cron run {}"), ("own slot", "hermes cron resume {} --run-now")])
def test_the_page_names_a_re_run_that_leaves_a_pending_slot(home, clock, monkeypatch, pages, case, command):  # health: allow F811 -- pytest fixtures
    texts = []
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda key, text: texts.append(text))
    jid = _lost_run(home, clock, monkeypatch, mode="off", lane="agent", case=case, started=True)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    assert len(texts) == 1 and texts[0].endswith("re-run it: " + command.format(jid))


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("case", ["run-now", "queued run-now", "moved"])
@pytest.mark.parametrize("outcome", ["interrupted", "finished", "unprovable"])
def test_a_drained_stop_leaves_the_slot_too(home, clock, monkeypatch, pages, mode, case, outcome):  # health: allow F811 -- pytest fixtures
    """The stop marked the run for a replay at the next boot. A run-now replays ahead of the slot; a moved one-shot
    waits for its new time."""
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", started=True,
                    case="own slot" if case == "moved" else case)
    run_id = executions.latest_execution(jid)["id"]
    assert shutdown_replay.mark_replay_pending(
        jid, fire_owner=jobs.get_job(jid)["fire_claim"]["by"], run_id=run_id)
    if outcome != "unprovable":
        executions.finish_execution(run_id, success=outcome == "finished", error=(
            shutdown_replay.INTERRUPTED_ERROR if outcome == "interrupted" else None))
    if case == "moved":
        jobs.update_job(jid, {"schedule": MOVED_TO})
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    assert len(pages) == (outcome == "unprovable" and case != "moved")
    if case != "moved" and outcome == "interrupted":
        clock["now"] += timedelta(minutes=1)
        assert _dispatch() == [jid]
        replay = InProcessCronScheduler().claim_fire(jid)
        assert replay and jobs.claim_dispatch(jid)
        assert jobs.mark_job_run(jid, True, expected_fire_owner=replay["fire_claim"]["by"])
        executions.finish_execution(replay["execution_id"], success=True)
    _runs_once_at(clock, jid, MOVED_TO if case == "moved" else SLOT, late=False)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_drained_run_now_is_not_replayed_over_a_slot_that_came_during_the_stop(home, clock, monkeypatch, pages, mode):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="queued run-now", started=True)
    run_id = executions.latest_execution(jid)["id"]
    clock["now"] = datetime.fromisoformat(SLOT) - timedelta(minutes=1)
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=jobs.get_job(jid)["fire_claim"]["by"], run_id=run_id)
    executions.finish_execution(run_id, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    clock["now"] += timedelta(minutes=2)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    _runs_once_at(clock, jid, SLOT, late=True)


def _finish_extra(jid):
    """One run-now that completes normally, ahead of the slot."""
    claimed = InProcessCronScheduler().claim_fire(jid, manual=True)
    assert claimed and jobs.claim_dispatch(jid)
    assert jobs.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
    executions.finish_execution(claimed["execution_id"], success=True)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lost", [False, True])  # also a second run-now that died
def test_a_finished_run_now_does_not_stop_the_late_catch_up(home, clock, monkeypatch, pages, mode, lost):  # health: allow F811 -- pytest fixtures
    monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])
    _switch(home, mode)
    jid = _job(schedule=SLOT)
    _finish_extra(jid)
    clock["now"] += timedelta(minutes=5)
    if lost:
        assert InProcessCronScheduler().claim_fire(jid, manual=True)
    clock["now"] = datetime.fromisoformat(SLOT) + timedelta(minutes=5)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == lost
    _runs_once_at(clock, jid, SLOT, late=True)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("stop", ["none", "killed", "drained"])  # what became of a run-now before the queued one
@pytest.mark.parametrize("down", [1, 10])  # minutes: inside and past the grace; a drained stop fires it either way
def test_a_queued_run_now_never_takes_the_slot_with_it(home, clock, monkeypatch, pages, mode, stop, down):  # health: allow F811 -- pytest fixtures
    if stop == "none":
        monkeypatch.setattr(executions, "_hermes_now", lambda: clock["now"])
        _switch(home, mode)
        jid = _job(schedule=SLOT)
    else:
        jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="queued run-now", started=True)
    jobs.trigger_job(jid, "The second one.")
    if stop == "drained":
        run_id = executions.latest_execution(jid)["id"]
        assert shutdown_replay.mark_replay_pending(
            jid, fire_owner=jobs.get_job(jid)["fire_claim"]["by"], run_id=run_id)
        executions.finish_execution(run_id, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    clock["now"] += timedelta(minutes=down)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    if down == 1 or stop == "drained":
        assert _dispatch() == [jid]
        second = InProcessCronScheduler().claim_fire(jid)
        assert second and second["manual_run_prompt"] == "The second one."
        assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=second["fire_claim"]["by"])
        executions.finish_execution(second["execution_id"], success=True)
    else:
        assert _dispatch() == []
    _runs_once_at(clock, jid, SLOT, late=False)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
def test_a_run_now_asked_during_the_slots_own_run_does_not_give_the_slot_back(home, clock, monkeypatch, pages, mode, lane):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case="own slot", started=True)
    jobs.trigger_job(jid, "Try again.")
    clock["now"] += timedelta(minutes=5)  # past the run-now's grace
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    job = jobs.get_job(jid)
    assert (job["state"], job["last_status"]) == ("completed", "unknown")
    assert _dispatch() == []


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("refused", ["dashboard", "hand"])  # the newest ledger row, which never held the dead claim
def test_the_boot_judges_the_attempt_that_held_the_dead_claim(home, clock, monkeypatch, pages, mode, refused):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="run-now", started=True)
    clock["now"] -= timedelta(minutes=4)  # the claim's lease still holds
    jobs.trigger_job(jid, "The second one.")
    clock["now"] += timedelta(seconds=10)
    if refused == "dashboard":
        with monkeypatch.context() as live:
            live.setattr(jobs, "_claim_owner_is_dead", lambda *_: False)
            assert InProcessCronScheduler().claim_fire(jid, manual=True) is None
    else:
        executions.create_execution(jid, source=executions.HAND_RUN_SOURCE)
    clock["now"] += timedelta(seconds=40)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    assert _dispatch() == [jid]
    second = InProcessCronScheduler().claim_fire(jid)
    assert second and second["manual_run_prompt"] == "The second one."
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=second["fire_claim"]["by"])
    executions.finish_execution(second["execution_id"], success=True)
    _runs_once_at(clock, jid, SLOT, late=False)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("lane", ["agent", "script"])
def test_a_fresh_run_now_outlives_the_slots_own_lost_run(home, clock, monkeypatch, pages, mode, lane):  # health: allow F811 -- pytest fixtures
    """It runs once, with its own prompt, and the spent slot does not come back."""
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane=lane, case="own slot", started=True)
    jobs.trigger_job(jid, "Try again.")
    clock["now"] += timedelta(seconds=20)
    _boot(monkeypatch, "the next boot")
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert jobs.get_job(jid)["last_status"] == "unknown"
    assert _dispatch() == [jid]
    again = InProcessCronScheduler().claim_fire(jid)
    assert again and again["manual_run_prompt"] == "Try again."
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=again["fire_claim"]["by"])
    executions.finish_execution(again["execution_id"], success=True)
    clock["now"] += timedelta(minutes=5)
    assert _dispatch() == []
    assert jobs.get_job(jid)["state"] == "completed"


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("outcome", ["finished", "delivered", "unprovable"])
def test_a_fresh_run_now_outlives_the_slots_own_drained_run(home, clock, monkeypatch, pages, mode, outcome):  # health: allow F811 -- pytest fixtures
    """The stop marked the slot's run, which is recorded, not replayed: the run-now behind it still runs once."""
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="own slot", started=True)
    jobs.trigger_job(jid, "Follow up.")
    run_id = executions.latest_execution(jid)["id"]
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=jobs.get_job(jid)["fire_claim"]["by"], run_id=run_id)
    if outcome != "unprovable":
        executions.finish_execution(run_id, success=outcome == "finished", error=(
            shutdown_replay.INTERRUPTED_AFTER_DELIVERY_ERROR if outcome == "delivered" else None))
    clock["now"] += timedelta(seconds=30)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    assert jobs.get_job(jid)["last_status"] == ("ok" if outcome == "finished" else "error")
    assert len(pages) == (outcome == "unprovable")
    assert _dispatch() == [jid]
    again = InProcessCronScheduler().claim_fire(jid)
    assert again and again["manual_run_prompt"] == "Follow up."
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=again["fire_claim"]["by"])
    executions.finish_execution(again["execution_id"], success=True)
    clock["now"] += timedelta(minutes=5)
    assert _dispatch() == []
    assert jobs.get_job(jid)["state"] == "completed"


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_an_old_queued_run_now_does_not_take_a_slot_that_came_during_the_stop(home, clock, monkeypatch, pages, mode):  # health: allow F811 -- pytest fixtures
    jid = _lost_run(home, clock, monkeypatch, mode=mode, lane="agent", case="run-now", started=True)
    clock["now"] = datetime.fromisoformat(SLOT) - timedelta(minutes=7)
    jobs.trigger_job(jid, "The second one.")
    run_id = executions.latest_execution(jid)["id"]
    clock["now"] += timedelta(minutes=1)
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=jobs.get_job(jid)["fire_claim"]["by"], run_id=run_id)
    executions.finish_execution(run_id, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    clock["now"] = datetime.fromisoformat(SLOT) + timedelta(minutes=1)
    _boot(monkeypatch, "the next boot")
    InProcessCronScheduler().recover_interrupted()
    assert _dispatch() == [jid]  # the run-now is past its grace: dropped, and only it
    claimed = InProcessCronScheduler().claim_fire(jid)
    assert claimed and not claimed.get("manual_run_at") and not claimed.get("manual_run_prompt")
    assert jobs.claim_dispatch(jid) and jobs.mark_job_run(jid, True, expected_fire_owner=claimed["fire_claim"]["by"])
    assert jobs.get_job(jid)["state"] == "completed"
