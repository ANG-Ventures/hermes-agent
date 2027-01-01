"""``hermes cron run JOB --wait``: a cancel stops it, and a killed one leaves the job's schedule alone.

Both came with the hand run's own ledger row (hermes-agent#2798): the row made the run cancellable while nothing
in it read the request, and restart recovery read a dead hand run as a scheduled one and spent the job's repeat.
Real store, real ledger, real script processes; the killed CLI is a real process that SIGKILLs itself.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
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


def test_a_cancel_the_ledger_cannot_book_is_booked_by_recovery(hermes_env, monkeypatch):
    import cron.scheduler as sched
    from cron.cancellation import cancel_requested, request_cancel
    from cron.jobs import _job_output_dir
    from cron.scheduler_provider import InProcessCronScheduler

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

    run = _row(job["id"])["id"]
    _owner_gone(run)
    InProcessCronScheduler().recover_interrupted()

    row = _row(job["id"])
    assert (row["status"], row["error"]) == ("cancelled", "wrong job")
    assert _schedule(job["id"]) == before
    assert not cancel_requested(run)
    assert not list(_job_output_dir(job["id"]).glob("*.md"))


def test_a_cancel_request_alone_does_not_book_a_dead_hand_run_cancelled(hermes_env):
    """The CLI died before it acted on the request: whether the script stopped is not known."""
    from cron.cancellation import request_cancel
    from cron.scheduler_provider import InProcessCronScheduler

    job = _job(hermes_env, "echo hi\n")
    _killed_hand_run(job["id"], "s.mark_execution_running = die")
    request_cancel(_row(job["id"])["id"], reason="wrong job")

    InProcessCronScheduler().recover_interrupted()

    assert _row(job["id"])["status"] == "unknown"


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


def test_a_newer_attempt_does_not_drop_the_output_of_an_orphaned_hand_run(hermes_env):
    from cron import executions
    from cron.jobs import _job_output_dir, mark_job_run
    from cron.scheduler_provider import InProcessCronScheduler, _settle_script_outcomes

    job = _job(hermes_env, "echo survived\n", schedule="every 1h")
    _killed_hand_run(job["id"], "s.save_job_output = die")
    newer = executions.create_execution(job["id"], source="builtin")["id"]  # the slot the hand run left owed
    mark_job_run(job["id"], True, None)
    assert executions.finish_execution(newer, success=True)
    before = _schedule(job["id"])

    InProcessCronScheduler().recover_interrupted()
    _settle_script_outcomes()

    doc, = _job_output_dir(job["id"]).glob("*.md")
    assert "survived" in doc.read_text(encoding="utf-8")
    assert _schedule(job["id"]) == before


def _prune(run: str) -> None:
    """What retention does to an ``unknown`` row once enough other runs finished after it."""
    from cron import executions

    with executions._transaction() as conn:
        conn.execute("DELETE FROM executions WHERE id=?", (run,))


def test_an_orphaned_hand_run_whose_row_was_pruned_leaves_the_one_shot_pending(hermes_env):
    from cron.jobs import _job_output_dir
    from cron.scheduler_provider import InProcessCronScheduler, _settle_script_outcomes

    job = _job(hermes_env, "echo survived\n")
    before = _schedule(job["id"])
    _killed_hand_run(job["id"], "s.save_job_output = die")
    _prune(_row(job["id"])["id"])

    InProcessCronScheduler().recover_interrupted()
    _settle_script_outcomes()

    doc, = _job_output_dir(job["id"]).glob("*.md")
    assert "survived" in doc.read_text(encoding="utf-8")
    assert _schedule(job["id"]) == before


def _agent_hand_run(monkeypatch, *, status: str) -> tuple[dict, str, Path]:
    """A pending one-shot agent job, the row and admission journal of a hand run of it whose CLI is gone,
    and a gateway that answers for that run with *status*."""
    from cron import executions, scheduler_authority
    from cron.jobs import _hermes_now, create_job
    from hermes_cli import gateway_client

    job = create_job(prompt="report", schedule=(_hermes_now() + timedelta(hours=2)).isoformat(), deliver="local")
    run = executions.create_execution(job["id"], source=executions.HAND_RUN_SOURCE)["id"]
    executions.mark_execution_running(run)
    journal = scheduler_authority.journal_path(job["id"], run)
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"params": {"job_id": job["id"], "request_id": run, "extra_prompt": None},
                                   "receipt": None}), encoding="utf-8")

    class Peer:
        async def rpc(self, _method, **_params):
            return {"status": status, "job": job, "result": [True, "the document", "answer", None]}

    @asynccontextmanager
    async def connected():
        yield Peer()

    monkeypatch.setattr(gateway_client, "connect_gateway", connected)
    return job, run, journal


def _owner_gone(run: str) -> None:
    from cron import executions

    with executions._transaction() as conn:
        conn.execute("UPDATE executions SET process_id='gone', pid=999999 WHERE id=?", (run,))


@pytest.mark.parametrize("status, row_status, docs", [("terminal", "completed", 1), ("unknown", "running", 0)])
def test_the_receipt_of_a_dead_agent_hand_run_leaves_the_one_shot_pending(
        hermes_env, monkeypatch, status, row_status, docs):
    from cron.jobs import _job_output_dir
    from cron.scheduler_authority import reconcile_pending

    job, run, journal = _agent_hand_run(monkeypatch, status=status)
    before = _schedule(job["id"])
    _owner_gone(run)

    reconcile_pending()

    assert _schedule(job["id"]) == before
    assert _row(job["id"])["status"] == row_status
    assert len(list(_job_output_dir(job["id"]).glob("*.md"))) == docs
    assert journal.exists() is (status == "unknown")


@pytest.mark.parametrize("status", ["terminal", "unknown"])
def test_an_agent_hand_run_whose_row_was_pruned_leaves_the_one_shot_pending(hermes_env, monkeypatch, status):
    from cron import scheduler_authority
    from hermes_cli import gateway_client

    job, run, journal = _agent_hand_run(monkeypatch, status=status)
    before = _schedule(job["id"])
    journal.unlink()  # written by the real admission below

    class LostPeer:
        async def rpc(self, method, **_params):
            if method == "cron.submit":
                return {"session_id": "s", "admission_id": "a"}
            raise ConnectionError("gateway gone")

    @asynccontextmanager
    async def lost():
        yield LostPeer()

    with monkeypatch.context() as mp:
        mp.setattr(gateway_client, "connect_gateway", lost)
        with pytest.raises(scheduler_authority.CronExecutionUnknown):
            scheduler_authority.run_canonical_job(dict(job), execution_id=run)
    assert journal.exists()
    _prune(run)

    scheduler_authority.reconcile_pending()

    assert _schedule(job["id"]) == before
    assert journal.exists() is (status == "unknown")


def test_the_receipt_of_a_cancel_the_ledger_could_not_book_is_booked_cancelled(hermes_env, monkeypatch):
    import cron.scheduler as sched
    from cron.cancellation import HandRunCancelled, cancel_requested, request_cancel, run_hand_job
    from cron.jobs import _job_output_dir
    from cron.scheduler_authority import reconcile_pending

    job, run, journal = _agent_hand_run(monkeypatch, status="terminal")
    before = _schedule(job["id"])

    def locked(*_a, **_kw):
        raise sqlite3.OperationalError("database is locked")

    def cancelled_midway(_job, *, cancel_event):
        request_cancel(run, reason="wrong job")
        return False, "", "", "stopped"

    with monkeypatch.context() as mp:
        mp.setattr(sched, "finish_execution", locked)
        with pytest.raises(HandRunCancelled):
            run_hand_job(cancelled_midway, job, run)
    _owner_gone(run)

    reconcile_pending()

    row = _row(job["id"])
    assert (row["status"], row["error"]) == ("cancelled", "wrong job")
    assert _schedule(job["id"]) == before
    assert not list(_job_output_dir(job["id"]).glob("*.md"))  # a cancelled run's result is not published
    assert not journal.exists() and not cancel_requested(run)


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
