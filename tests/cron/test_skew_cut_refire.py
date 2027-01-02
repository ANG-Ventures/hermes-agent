"""A run cut by a deploy's code-skew drain is not the job's failure (t_87765894).

2026-12-30: deploys at 07:29, 07:59, 08:11 and 08:28 cut in-flight script runs. The first cut left
``last_status=error``, so the second read the job as already failing, withheld its re-fire, paged it and
cost two daily jobs their day; a third made "3 failed runs in a row".

Real path: a live script, the runner's own bounded kill (``_skew_kill``) and the real store.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import psutil
import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only runner")


@pytest.fixture
def env(hermes_env, monkeypatch):
    import cron.scheduler as sched
    from cron import lanes, script_runner, shutdown_replay

    monkeypatch.setattr(lanes, "RUNNER_SKEW_KILL_GRACE_S", 2)
    monkeypatch.setattr(script_runner, "_SKEW_CONFIRM_S", 0.5)
    paged, filed = [], []
    monkeypatch.setattr(sched, "_deliver_result", lambda job, content, **kw: paged.append(content))
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda key, text: filed.append(text) or True)
    _hide_older_processes(monkeypatch)
    _next_runner()
    yield SimpleNamespace(home=hermes_env, scripts=hermes_env / "scripts", paged=paged, filed=filed)
    _next_runner()


def _hide_older_processes(monkeypatch):
    """One cut walks the host's process table dozens of times: 20 s with 9,000 processes on a CI host. A process
    older than the test is not its script's, so the walk skips it; the scan and the kill stay the real ones."""
    listed = psutil._psplatform.pids
    older = set(listed()) - {os.getpid()}
    monkeypatch.setattr(psutil._psplatform, "pids", lambda: [pid for pid in listed() if pid not in older])


def _next_runner():
    """A deploy restarts the runner: none of its in-process state survives."""
    import cron.scheduler as sched

    sched.clear_shutdown()
    with sched._script_procs_lock:
        for name in ("_restart_killed_job_ids", "_refire_withheld_job_ids", "_skew_interrupted_job_ids",
                     "_refire_spent_withheld_job_ids"):
            getattr(sched, name).clear()


def _job(env, name="disk-digest", body="sleep 60", schedule="20 7 * * *", **fields):
    from cron.jobs import create_job, get_job, update_job

    (env.scripts / f"{name}.sh").write_text(f"touch {env.home}/{name}.up\n{body}\n", encoding="utf-8")
    job = create_job(prompt=None, schedule=schedule, name=name, script=f"{name}.sh", no_agent=True,
                     deliver="local")
    if fields:
        update_job(job["id"], fields)
    return get_job(job["id"])


def _deploy_cuts(env, *jobs):
    """Run *jobs*, let a deploy's bounded drain cut them all, then start the next runner."""
    import cron.scheduler as sched
    from cron import script_runner

    for job in jobs:
        (env.home / f"{job['name']}.up").unlink(missing_ok=True)
    threads = [threading.Thread(target=sched.run_one_job, args=(job,), daemon=True) for job in jobs]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 30
    while not all((env.home / f"{job['name']}.up").exists() for job in jobs):
        assert time.monotonic() < deadline, "script never started"
        time.sleep(0.05)
    runner = script_runner.ScriptRunner(profile_homes=lambda: [("default", env.home)], exit_fn=lambda _c: None)
    runner._skew_withhold = script_runner._inflight_refire_status()[1]
    runner._skew_kill()
    for t in threads:
        t.join(30)
        assert not t.is_alive()
    _next_runner()


def _due(job):
    from cron.jobs import get_due_jobs

    return next((j for j in get_due_jobs() if j["id"] == job["id"]), None)


def _at(monkeypatch, **delta):
    from cron import jobs as cj

    now = cj._hermes_now() + timedelta(**delta)
    monkeypatch.setattr(cj, "_hermes_now", lambda: now)


def test_a_run_cut_by_four_deploys_is_refired_each_time_and_never_reported(env):
    from cron.jobs import RESTART_REQUEUE_COUNT_KEY, get_job

    job = fire = _job(env, failure_streak=0)
    for _deploy in range(4):
        _deploy_cuts(env, fire)
        row = get_job(job["id"])
        assert row["last_outcome"]["cut_by"] == "code_skew" and row["last_outcome"]["refire"] is True
        assert "will re-run once" in row["last_error"]
        assert int(row.get("failure_streak") or 0) == 0 and int(row.get("error_repeat_streak") or 0) == 0
        assert not row.get("last_failure")
        assert RESTART_REQUEUE_COUNT_KEY not in row, "the cut spent the gateway-restart re-fire"
        fire = _due(job)
        assert fire, "a cut run was not re-fired"
    import cron.scheduler as sched

    (env.scripts / "disk-digest.sh").write_text("true\n", encoding="utf-8")
    assert sched.run_one_job(fire) is True
    assert get_job(job["id"])["last_status"] == "ok"
    assert _due(job) is None
    assert env.paged == [] and env.filed == []


def test_a_cut_keeps_the_streak_of_a_job_that_was_already_failing(env):
    import cron.scheduler as sched
    from cron.jobs import get_job

    job = _job(env, failure_streak=2, last_status="error", last_error="Script exited with code 1")
    _deploy_cuts(env, job)
    assert get_job(job["id"])["failure_streak"] == 2
    fire = _due(job)
    (env.scripts / "disk-digest.sh").write_text("exit 1\n", encoding="utf-8")
    sched.run_one_job(fire)
    assert get_job(job["id"])["failure_streak"] == 3
    assert len(env.paged) == 1 and "3 runs in a row" in env.paged[0], "a real failure reports as it did"


def test_a_job_cut_for_its_whole_time_limit_is_filed_once_and_not_refired(env, monkeypatch):
    """The bound, and what a hung script hits."""
    from cron.jobs import get_job, update_job

    job = _job(env, timeout_s=600)
    _deploy_cuts(env, job)
    outcome = get_job(job["id"])["last_outcome"]
    assert outcome["refire"] is True and outcome["cut_s"] < 60
    update_job(job["id"], {"last_outcome": {**outcome, "cut_s": 600}})  # the attempts before added up to it
    _deploy_cuts(env, _due(job))
    row = get_job(job["id"])
    assert row["last_outcome"]["refire"] is False and "NOT be re-fired" in row["last_error"]
    assert env.filed == []
    assert _due(job) is None and _due(job) is None
    assert len(env.filed) == 1 and job["id"] in env.filed[0] and "whole time limit" in env.filed[0]
    assert env.paged == []


def test_cut_seconds_add_up_until_a_run_ends_on_its_own():
    from cron.skew_cuts import seconds_cut_before

    row = {"v": 1, "kind": "cut_off", "rc": -15, "cut_by": "code_skew", "refire": True, "cut_s": 700}
    assert seconds_cut_before({"last_outcome": row}) == 700
    assert seconds_cut_before({"last_outcome": {**row, "filed": True}}) == 0
    assert seconds_cut_before({"last_outcome": {**row, "refire": False}}) == 0
    assert seconds_cut_before({"last_outcome": {"v": 1, "kind": "ok", "rc": 0, "cut_by": None}}) == 0
    assert seconds_cut_before({}) == 0


def test_one_deploy_whose_runs_were_never_refired_files_one_item_naming_each(env, monkeypatch):
    """The runner stayed down past the re-queue marker's age: both runs are lost, in one item."""
    from cron.jobs import RESTART_REQUEUE_MAX_AGE_SECONDS, _hermes_now

    hour = (_hermes_now().hour + 12) % 24  # the next scheduled run is not reached by the jump below
    a = _job(env, "disk-digest", schedule=f"20 {hour} * * *")
    b = _job(env, "model-id-traffic-daily", schedule=f"23 {hour} * * *")
    _deploy_cuts(env, a, b)
    _at(monkeypatch, seconds=RESTART_REQUEUE_MAX_AGE_SECONDS + 60)
    assert _due(a) is None and _due(b) is None
    assert len(env.filed) == 1, env.filed
    for job in (a, b):
        assert job["id"] in env.filed[0] and job["name"] in env.filed[0]
    assert "2 crons lost a run" in env.filed[0]


def test_a_cut_run_whose_refire_was_never_queued_files_at_its_next_scheduled_time(env, monkeypatch):
    from cron.jobs import RESTART_REQUEUE_KEY, get_job, update_job

    job = _job(env, "every-hour", schedule="every 1h")
    _deploy_cuts(env, job)
    update_job(job["id"], {RESTART_REQUEUE_KEY: None})  # e.g. a gated re-fire that was never recorded
    assert _due(job) is None and env.filed == []
    _at(monkeypatch, minutes=61)
    assert _due(job), "the scheduled run itself still fires"
    assert len(env.filed) == 1 and "every-hour" in env.filed[0]
    assert get_job(job["id"])["last_outcome"]["filed"] is True


def test_a_queued_refire_is_not_reported_lost(env, monkeypatch):
    """Staggered up to the job's next slot, then seen by a scan before it is dispatched."""
    job = _job(env, "every-hour", schedule="every 1h")
    _deploy_cuts(env, job)
    _at(monkeypatch, minutes=61)
    assert _due(job) and _due(job)
    assert env.filed == []


def test_an_outcome_from_before_this_change_is_not_filed(env):
    from cron.jobs import _hermes_now

    _job(env, "old", schedule="every 1h", last_run_at=_hermes_now().isoformat(), last_status="error",
         last_outcome={"v": 1, "kind": "cut_off", "rc": -15, "cut_by": "code_skew", "refire": False})
    from cron.jobs import get_due_jobs

    get_due_jobs()
    assert env.filed == []


def test_a_cut_run_no_scan_will_visit_still_pages_itself(env):
    """A disabled job is not scanned, so its cut run reports at once, as before."""
    job = _job(env, enabled=False, last_status="error")
    _deploy_cuts(env, job)
    assert len(env.paged) == 1 and env.filed == []
