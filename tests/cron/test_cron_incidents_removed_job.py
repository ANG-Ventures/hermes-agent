"""A removed job leaves no open incident: nothing could ever end it (200 of 665 open ones belonged to such jobs)."""
from argparse import Namespace

import pytest

from cron import executions, incidents, jobs
from hermes_cli.cron import cron_incidents


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    cron_dir = tmp_path / "cron"
    monkeypatch.setattr(jobs, "CRON_DIR", cron_dir)
    monkeypatch.setattr(jobs, "JOBS_FILE", cron_dir / "jobs.json")
    monkeypatch.setattr(jobs, "OUTPUT_DIR", cron_dir / "output")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", cron_dir / "executions.db")


def _failing_job(name: str) -> tuple[str, str]:
    job_id = jobs.create_job(prompt="x", schedule="every 1h", name=name)["id"]
    return job_id, incidents.upsert_incident(job_id, "provider 503")[0]


def test_removing_a_job_resolves_its_open_incidents_without_an_ack():
    job_id, alerted = _failing_job("gone")
    incidents.set_incident_state(alerted, "alerted")
    acked, _ = incidents.upsert_incident(job_id, "known flaky")
    incidents.ack_incident(acked)
    before_ack = incidents.get_incident(acked)
    _, other = _failing_job("stays")

    assert jobs.remove_job(job_id)

    row = incidents.get_incident(alerted)
    assert (row["state"], row["acked_at"], row["error"]) == ("resolved", None, "provider 503")
    assert row["closed_at"] and row["alerted_at"]
    assert incidents.get_incident(acked) == before_ack
    assert incidents.get_incident(other)["state"] == "detected"
    assert incidents.upsert_incident(job_id, "provider 503") == (alerted, True)   # the same id used again alerts again


def test_a_removal_in_another_store_resolves_only_that_stores_incident(tmp_path, monkeypatch):
    """One process serves several homes, and two of them can hold the same job id."""
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", None)      # the real path lookup, one ledger per home
    home_a, home_b, job_id = tmp_path / "a", tmp_path / "b", "sameidaaaaaa"
    for home in (home_a, home_b):
        monkeypatch.setenv("HERMES_HOME", str(home))
        with jobs.use_cron_store(home):
            jobs.save_jobs([{"id": job_id, "name": "nightly", "enabled": True,
                             "schedule": {"kind": "interval", "minutes": 60}}])
        incident, _ = incidents.upsert_incident(job_id, "provider 503")

    monkeypatch.setenv("HERMES_HOME", str(home_a))
    with jobs.use_cron_store(home_b):
        assert jobs.remove_job(job_id)

    assert incidents.get_incident(incident)["state"] == "detected"      # A still has its job
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    assert incidents.get_incident(incident)["state"] == "resolved"


def test_a_one_shot_dropped_at_its_dispatch_limit_resolves_its_incidents_too():
    job_id = "wedgedaaaaaa"
    jobs.save_jobs([{"id": job_id, "name": "one-shot", "enabled": True, "repeat": {"times": 1, "completed": 1},
                     "schedule": {"kind": "once", "run_at": "2026-01-01T00:00:00+00:00"}}])
    incident, _ = incidents.upsert_incident(job_id, "provider 503")
    assert jobs.claim_dispatch(job_id) is False      # its claim died before a run: the record is dropped
    assert jobs.get_job(job_id) is None
    assert incidents.get_incident(incident)["state"] == "resolved"


def test_a_notice_delivered_after_the_removal_does_not_open_the_incident_again():
    from cron import scheduler
    job_id, incident = _failing_job("gone")
    assert jobs.remove_job(job_id)
    scheduler._mark_incident_alerted(incident)      # what the queue drain does once the send succeeded
    row = incidents.get_incident(incident)
    assert row["state"] == "resolved" and row["alerted_at"]


def _close_removed(apply: bool) -> int:
    return cron_incidents(Namespace(incident_action="close-removed", state=None, incident_id=None, apply=apply))


def test_close_removed_counts_first_and_writes_only_with_apply(capsys):
    _, kept = _failing_job("exists")
    orphans = [incidents.upsert_incident("goneaaaaaaaa", error)[0] for error in ("one", "two")]
    acked, _ = incidents.upsert_incident("goneaaaaaaaa", "acked")
    incidents.ack_incident(acked)

    assert _close_removed(apply=False) == 0
    assert "2 of 3 open incidents belong to 1 jobs that no longer exist." in capsys.readouterr().out
    assert incidents.count_incidents("resolved") == 0

    assert _close_removed(apply=True) == 0
    assert "2 incident(s) marked resolved" in capsys.readouterr().out
    assert {incidents.get_incident(i)["state"] for i in orphans} == {"resolved"}
    assert incidents.get_incident(kept)["state"] == "detected" and incidents.get_incident(acked)["state"] == "closed"


@pytest.mark.parametrize("listed", [[], [{"name": "nightly"}], [{"id": "otheraaaaaaa"}, {"name": "nightly"}]])
def test_close_removed_refuses_a_store_that_cannot_name_its_jobs(monkeypatch, listed):
    monkeypatch.setattr(jobs, "load_jobs", lambda: listed)
    incident, _ = incidents.upsert_incident("someaaaaaaaa", "one")
    assert _close_removed(apply=True) == 1
    assert incidents.get_incident(incident)["state"] == "detected"
