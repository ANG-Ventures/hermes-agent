"""Occurrence cutover and portability contracts (A1:C4)."""
from datetime import datetime, timedelta

import pytest

from cron import jobs, occurrence_store, runtime_state


@pytest.fixture
def store(tmp_path, monkeypatch):
    directory = tmp_path / "cron"
    directory.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    now = datetime.fromisoformat("2026-12-28T08:00:00+00:00")
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now)
    config = tmp_path / "config.yaml"
    config.write_text("records: {cron_occurrences: 'shadow'}\n")
    jid = jobs.create_job("x", "every 1h", name="cutover")["id"]
    with runtime_state.transaction(directory) as conn:
        assert len(occurrence_store.open_for(conn, jid)) == 1
    return directory, jid, now


@pytest.mark.parametrize("staged", [False, True], ids=["retire", "profile-export"])
def test_refuse_export_with_open_slot(store, staged):
    directory, jid, _ = store
    definitions = directory / "jobs.json"
    before = definitions.read_bytes()
    if staged:
        assert not runtime_state.fold_staged_copy(directory)
    else:
        with pytest.raises(jobs.RuntimeRetireRefused, match="occurrence"):
            jobs.export_runtime_to_json(retire=True)
    assert definitions.read_bytes() == before
    assert runtime_state.db_path(directory).exists()
    with runtime_state.transaction(directory) as conn:
        assert len(occurrence_store.open_for(conn, jid)) == 1


def test_shadow_gap_repaired_before_first_on_scan(store, monkeypatch):
    directory, jid, now = store
    assert jobs.get_due_jobs() == []  # warm the process's shadow bring-up cache
    with runtime_state.transaction(directory) as conn:
        conn.execute("DELETE FROM occurrences WHERE job_id=?", (jid,))
    (directory.parent / "config.yaml").write_text("records: {cron_occurrences: 'on'}\n")
    assert jobs.get_due_jobs() == []
    with runtime_state.transaction(directory) as conn:
        assert [r.due_at for r in occurrence_store.open_for(conn, jid)] == [(now + timedelta(hours=1)).isoformat()]
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert [j["id"] for j in jobs.get_due_jobs()] == [jid]
    jobs.advance_next_runs([jid])
    owner = jobs.claim_job_for_fire(jid, return_job=True)["fire_claim"]["by"]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=owner)
    assert jobs.get_due_jobs() == []
