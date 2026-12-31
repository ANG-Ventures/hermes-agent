"""Reader D597a: Prism P0 83a3c8df1a85 on hermes-agent 2675: the FULL startup sequence after a kill between claim and run."""
import inspect
from datetime import timedelta, timezone

import pytest

from cron import executions, jobs, scheduler_provider, shutdown_replay
from tests.cron.test_occurrence_shadow import _claim, _dispatch, _job, _sql, _switch
from tests.cron.test_occurrence_shadow import clock, home  # noqa: F401


def _provider():
    for _, cls in inspect.getmembers(scheduler_provider, inspect.isclass):
        if "recover_interrupted" in cls.__dict__ and "_reconcile_jobs_after_recovery" in cls.__dict__:
            class P(cls):
                name = "d597"

                def start(self, *a, **k):
                    return None
            return P
    raise AssertionError("no provider class")


def _kill_between_claim_and_run(home, clock, monkeypatch, started, offset, mode="on"):
    _switch(home, mode)
    clock["now"] = clock["now"].replace(tzinfo=timezone(timedelta(hours=offset)))
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    slot = jobs.get_job(jid)["next_run_at"]
    attempt = executions.create_execution(jid, source="builtin", scheduled_instant=clock["now"].isoformat())
    from cron import scheduler

    def crash_before_run(*args, **kwargs):
        raise InterruptedError

    monkeypatch.setattr(scheduler, "run_one_job", crash_before_run)
    with pytest.raises(InterruptedError):
        scheduler._process_due_job({"id": jid, "execution_id": attempt["id"]}, None, None, False)
    if started:
        executions.mark_execution_running(attempt["id"])
    monkeypatch.setattr(jobs, "_claim_owner_is_dead", lambda *_: True)
    monkeypatch.setattr(executions, "_owner_is_live", lambda *_: False)
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *_: None)
    # a NEW process boots: recovery skips rows of its own process id
    monkeypatch.setattr(executions, "_PROCESS_ID", "d597-new-boot")
    return jid, attempt, slot


@pytest.mark.parametrize("offset", [0, -8])
@pytest.mark.parametrize("boots", [1, 2])
def test_full_boot_keeps_the_restored_slot(home, clock, monkeypatch, offset, boots):
    jid, attempt, slot = _kill_between_claim_and_run(home, clock, monkeypatch, False, offset)
    clock["now"] += timedelta(seconds=10)
    cls = _provider()
    for _ in range(boots):
        n = cls().recover_interrupted()
    job = jobs.get_job(jid)
    ex = executions.get_execution(attempt["id"])
    print("P0", "offset", offset, "boots", boots, "recovered", n, "exec", ex["status"], "next", job["next_run_at"],
          "last", job.get("last_status"), job.get("last_run_at"),
          _sql(home, "SELECT state, cause, due_at FROM occurrences ORDER BY rowid"))
    due = _dispatch()
    print("P0-DUE", due)
    assert due == [jid], "the restored slot was consumed by startup"
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert not jobs.get_due_jobs()
    nxt = jobs.get_job(jid)["next_run_at"]
    print("P0-AFTER", nxt)
    clock["now"] += timedelta(hours=24)
    assert _dispatch() == [jid], "tomorrow's slot"


def test_full_boot_started_run_is_not_replayed(home, clock, monkeypatch):
    jid, attempt, slot = _kill_between_claim_and_run(home, clock, monkeypatch, True, 0)
    clock["now"] += timedelta(seconds=10)
    cls = _provider()
    cls().recover_interrupted()
    job = jobs.get_job(jid)
    print("STARTED", executions.get_execution(attempt["id"])["status"], job["next_run_at"], job.get("last_status"))
    assert _dispatch() == []


@pytest.mark.parametrize("mode", ["shadow", "off"])
def test_full_boot_other_modes(home, clock, monkeypatch, mode):
    jid, attempt, slot = _kill_between_claim_and_run(home, clock, monkeypatch, False, 0, mode)
    clock["now"] += timedelta(seconds=10)
    _provider()().recover_interrupted()
    job = jobs.get_job(jid)
    d = _dispatch()
    print("MODE", mode, executions.get_execution(attempt["id"])["status"], job["next_run_at"], job.get("last_status"), "due", d)


def test_pages_on_the_lost_slot(home, clock, monkeypatch):
    jid, attempt, slot = _kill_between_claim_and_run(home, clock, monkeypatch, False, 0)
    pages = []
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *a: pages.append(a))
    clock["now"] += timedelta(seconds=10)
    _provider()().recover_interrupted()
    job = jobs.get_job(jid)
    print("PAGES", len(pages), [str(p)[:90] for p in pages], "due", _dispatch(), "last", job.get("last_status"), "next", job["next_run_at"])
