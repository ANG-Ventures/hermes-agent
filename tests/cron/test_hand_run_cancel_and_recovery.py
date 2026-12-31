"""``hermes cron run JOB --wait``: a cancel stops it, and a killed one leaves the job's schedule alone.

Both came with the hand run's own ledger row (hermes-agent#2798): the row made the run cancellable while nothing
in it read the request, and restart recovery read a dead hand run as a scheduled one and spent the job's repeat.
Real store, real ledger, real script processes; the killed CLI is a real process that SIGKILLs itself.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")

REPO = Path(__file__).resolve().parents[2]


def _job(home: Path, body: str, *, schedule: str | None = None, **fields) -> dict:
    from cron.jobs import _hermes_now, create_job

    (home / "scripts" / "probe.sh").write_text(body, encoding="utf-8")
    schedule = schedule or (_hermes_now() + timedelta(hours=2)).isoformat()
    return create_job(prompt=None, schedule=schedule, name="probe", script="probe.sh", no_agent=True,
                      deliver="local", **fields)


def _row(job_id: str) -> dict:
    from cron.executions import latest_execution

    row = latest_execution(job_id)
    assert row is not None
    return row


def _schedule(job_id: str) -> tuple:
    from cron.jobs import get_job

    job = get_job(job_id)
    assert job is not None
    return job["enabled"], job["state"], job["next_run_at"], job["repeat"], job.get("last_run_at")


def _killed_hand_run(job_id: str, patch: str) -> None:
    """``cron run --wait`` in its own process, SIGKILLed where *patch* puts ``die``."""
    code = ("import os, signal, sys\nimport cron.scheduler as s\n"
            "def die(*_a, **_k): os.kill(os.getpid(), signal.SIGKILL)\n"
            f"{patch}\ns.run_job_now(sys.argv[1])\n")
    done = subprocess.run([sys.executable, "-c", code, job_id], cwd=REPO, env=dict(os.environ),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == -signal.SIGKILL, done.stderr


def test_cancel_stops_a_hand_run_script(hermes_env):
    import cron.scheduler as sched
    from cron.cancellation import cancel_requested, cancel_run

    started, finished = hermes_env / "started", hermes_env / "finished"
    job = _job(hermes_env, f"touch '{started}'\nsleep 20\ntouch '{finished}'\n")
    before = _schedule(job["id"])
    results: list[dict] = []
    run = threading.Thread(target=lambda: results.append(sched.run_job_now(job["id"])))
    run.start()
    wait_until(started.exists, timeout=30)

    asked = cancel_run(job["id"], reason="wrong job")
    run.join(60)

    row = _row(job["id"])
    assert asked["cancelled"] and asked["execution_id"] == row["id"]
    assert not finished.exists()
    assert (row["status"], row["error"], row["outcome_kind"]) == ("cancelled", "wrong job", "cancelled")
    assert not results[0]["success"] and results[0]["error"] == "Cancelled: wrong job"
    assert _schedule(job["id"]) == before  # the scheduled run is still owed
    assert not cancel_requested(row["id"])


def test_a_cancel_the_ledger_cannot_book_still_leaves_the_job_alone(hermes_env, monkeypatch):
    import cron.scheduler as sched
    from cron.cancellation import request_cancel

    job = _job(hermes_env, "sleep 20\n")
    before = _schedule(job["id"])
    real_mark = sched.mark_execution_running

    def running_then_cancelled(execution_id):
        real_mark(execution_id)
        request_cancel(execution_id, reason="wrong job")

    def locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sched, "mark_execution_running", running_then_cancelled)
    monkeypatch.setattr(sched, "finish_execution", locked)

    assert sched.run_job_now(job["id"])["error"] == "Cancelled: wrong job"
    assert _schedule(job["id"]) == before


def test_a_hand_run_killed_before_its_script_leaves_the_one_shot_pending(hermes_env):
    from cron.scheduler_provider import InProcessCronScheduler

    ran = hermes_env / "ran"
    job = _job(hermes_env, f"touch '{ran}'\n")
    assert job["repeat"]["times"] == 1
    before = _schedule(job["id"])
    _killed_hand_run(job["id"], "s.mark_execution_running = die")
    assert _row(job["id"])["status"] == "claimed" and not ran.exists()

    assert InProcessCronScheduler().recover_interrupted() == 1

    assert _row(job["id"])["status"] == "unknown"  # the receipt stays
    assert _schedule(job["id"]) == before


def test_a_hand_run_script_that_outlived_its_cli_is_recorded_without_the_schedule(hermes_env):
    from cron.jobs import _job_output_dir
    from cron.scheduler_provider import InProcessCronScheduler, _settle_script_outcomes

    job = _job(hermes_env, "echo survived\n")
    before = _schedule(job["id"])
    _killed_hand_run(job["id"], "s.save_job_output = die")  # the script has exited, nothing is recorded

    InProcessCronScheduler().recover_interrupted()
    _settle_script_outcomes()

    row = _row(job["id"])
    assert (row["status"], row["outcome_kind"], row["exit_code"]) == ("unknown", "ok", 0)
    doc, = _job_output_dir(job["id"]).glob("*.md")
    assert "survived" in doc.read_text(encoding="utf-8")
    assert _schedule(job["id"]) == before


def test_a_dead_hand_run_does_not_hide_the_scheduled_run_lost_before_it(hermes_env):
    from cron import executions
    from cron.jobs import get_job
    from cron.scheduler_provider import InProcessCronScheduler

    job = _job(hermes_env, "echo hi\n", schedule="every 1h")
    lost = executions.create_execution(job["id"], source="builtin")["id"]
    executions.mark_execution_running(lost)
    with executions._transaction() as conn:
        conn.execute("UPDATE executions SET process_id='gone', pid=999999 WHERE id=?", (lost,))
    _killed_hand_run(job["id"], "s.mark_execution_running = die")

    assert InProcessCronScheduler().recover_interrupted() == 2

    assert (get_job(job["id"]) or {}).get("last_status") == "unknown"
