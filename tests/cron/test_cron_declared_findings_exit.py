"""A no_agent run that ends on its row's declared ``findings_rc`` (hermes-home
scripts/lib/cron_signal_exits.py / cron_exit_contract.py: "found something AND said so") is not a failed
run: the failure streak resets and the notice leaves through ``deliver``, not ``failure_deliver``, with no
"failed N runs in a row" nudge and no failure incident. t_ad5e6f81: persistence-drift-watch (findings_rc 4,
deliver local, failure_deliver #alerts) paged "rc=4 ... has failed 89 runs in a row" beside its own page.
rc 1 (any Python traceback), 2 (blind) and every undeclared code stay failures."""

import pytest

import cron.scheduler as scheduler
from cron.jobs import create_job, get_job, is_declared_findings_exit, mark_job_run, update_job
from cron.scheduler import _compose_run_delivery

JOB = {"name": "persistence-drift-watch", "id": "5d2f7c1e8a43", "no_agent": True, "findings_rc": 4,
       "deliver": "local", "failure_deliver": "discord:1480528231286181948", "failure_streak": 88,
       "schedule": {"kind": "cron", "expr": "41 * * * *"}}
FOUND = "Script exited with code 4\n\nstdout:\npersistence-drift-watch: 2 new finding(s), paged"
CRASH = "Script exited with code 4\n\nstderr:\nTraceback (most recent call last):\n  ...\nValueError: x"
BROKEN = "Script exited with code 2\n\nstderr:\npersistence-drift-watch: page NOT delivered"


@pytest.fixture()
def tmp_cron_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    return tmp_path


def _ledger(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "_upsert_incident_for_failure",
                        lambda job, err, **kw: (calls.append(err), (False, "inc1"))[1])
    return calls


def test_rule_reads_the_row_and_keeps_crashes_and_rc1_as_failures():
    assert is_declared_findings_exit(JOB, FOUND)
    assert is_declared_findings_exit(dict(JOB, findings_rc=[1, 4]), FOUND)
    assert not is_declared_findings_exit(JOB, CRASH)
    assert not is_declared_findings_exit(JOB, BROKEN)
    assert not is_declared_findings_exit(dict(JOB, findings_rc=[1, 2]), BROKEN.replace("2", "1", 1))
    assert not is_declared_findings_exit(dict(JOB, findings_rc=None), FOUND)
    assert not is_declared_findings_exit(dict(JOB, no_agent=False), FOUND)
    assert not is_declared_findings_exit(JOB, "Script exited with code 40")
    assert not is_declared_findings_exit(JOB, None)


def test_findings_exit_has_no_streak_nudge_and_opens_no_incident(monkeypatch):
    calls = _ledger(monkeypatch)
    text, blocked, silent, acked, inc = _compose_run_delivery(
        dict(JOB), success=False, error=FOUND, final_response="", output_file=None)
    assert text.startswith("⚠️ **persistence-drift-watch** · rc=4"), text
    assert "in a row" not in text and inc is None and calls == []


def test_undeclared_exit_still_pages_with_the_nudge(monkeypatch):
    calls = _ledger(monkeypatch)
    text, *_ = _compose_run_delivery(
        dict(JOB), success=False, error=BROKEN, final_response="", output_file=None)
    assert "failed 89 runs in a row" in text, text
    assert calls == [BROKEN]


def test_findings_exit_leaves_through_deliver_not_failure_deliver():
    d = scheduler._RunDelivery(job=dict(JOB), success=False, error=FOUND)
    assert d.for_failure is False
    assert scheduler._RunDelivery(job=dict(JOB), success=False, error=BROKEN).for_failure is True
    assert scheduler._RunDelivery(job=dict(JOB), success=True, error=None).for_failure is False


def test_findings_exit_resets_the_failure_streak(tmp_cron_dir):
    job = create_job(prompt="x", schedule="every 1h")
    update_job(job["id"], {"no_agent": True, "script": "persistence-drift-watch.py", "findings_rc": 4})
    mark_job_run(job["id"], success=False, error=BROKEN)
    mark_job_run(job["id"], success=False, error=BROKEN)
    assert get_job(job["id"])["failure_streak"] == 2
    mark_job_run(job["id"], success=False, error=FOUND)
    got = get_job(job["id"])
    assert got["failure_streak"] == 0
    assert got["last_status"] == "error" and got["last_error"] == FOUND  # crons.ace still badges `findings`
    mark_job_run(job["id"], success=False, error=CRASH)
    assert get_job(job["id"])["failure_streak"] == 1


@pytest.mark.parametrize("fire", ["run_one_job", "_process_one_job"])
@pytest.mark.parametrize(("rc", "status", "doc_status"), [
    (4, "completed", "**Status:** findings (exit 4)"),
    (3, "failed", "**Status:** script failed"),
])
def test_the_run_records_name_a_findings_exit(tmp_cron_dir, monkeypatch, fire, rc, status, doc_status):
    """t_6dd0fb05: the notice and the streak knew a findings exit, but the executions ledger and the
    run's output doc still said "failed" (unifi-client-check, 2026-12-23 23:49)."""
    from cron import executions

    monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_cron_dir / "cron" / "executions.db")
    monkeypatch.setattr(scheduler, "_run_job_script_with_claim_heartbeat",
                        lambda *a, **kw: (False, f"Script exited with code {rc}\nstderr:\n1 finding"))
    monkeypatch.setattr(scheduler, "_deliver_result", lambda *a, **kw: None)
    job = create_job(prompt="x", schedule="every 1h", deliver="local")
    update_job(job["id"], {"no_agent": True, "script": "unifi-client-check.py", "findings_rc": 4})
    execution_id = executions.create_execution(job["id"], source="direct")["id"]
    getattr(scheduler, fire)(dict(get_job(job["id"]), execution_id=execution_id))

    row = executions.get_execution(execution_id)
    assert row["status"] == status
    assert f"Script exited with code {rc}" in row["error"]
    assert row["error"].startswith("findings: ") is (rc == 4)
    doc, = (tmp_cron_dir / "cron" / "output" / job["id"]).glob("*.md")
    assert doc_status in doc.read_text(encoding="utf-8")
