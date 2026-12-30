"""Occurrence cutover and portability contracts (A1:C4)."""
import json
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


def switch(directory, mode):
    (directory.parent / "config.yaml").write_text(f"records: {{cron_occurrences: '{mode}'}}\n")


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_restart_keeps_authoritative_slot(store, monkeypatch, mode):
    directory, jid, now = store
    switch(directory, "on")
    assert not jobs.get_due_jobs()
    at = (now + timedelta(minutes=30)).isoformat()
    with runtime_state.transaction(directory) as conn:
        conn.execute("UPDATE occurrences SET due_at=? WHERE job_id=?", (at, jid))
    jobs._occ_brought_up.clear()
    switch(directory, mode)
    monkeypatch.setattr(jobs, "_hermes_now", lambda: datetime.fromisoformat(at))
    assert [j["id"] for j in jobs.get_due_jobs()] == [jid]
    assert jobs.get_job(jid)["next_run_at"] == at


def test_rewind_a_day_blocks_scan_and_direct_claim(store, monkeypatch):
    directory, jid, now = store
    switch(directory, "on")
    with runtime_state.transaction(directory) as conn:
        row = occurrence_store.plan(conn, jid, (now + timedelta(days=1, hours=1)).isoformat(),
                                    "schedule", schedule_key="every 60m")
        assert occurrence_store.move(conn, row.id, expect="due", to="done")
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert not jobs.claim_job_for_fire(jid)
    assert not jobs.get_due_jobs()
    assert jobs.get_job(jid)["next_run_at"] == (now + timedelta(days=1, hours=2)).isoformat()


def test_claim_lost_rolls_back_job(store, monkeypatch):
    directory, jid, now = store
    switch(directory, "on")
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert jobs.get_due_jobs()
    jobs.advance_next_runs([jid])
    monkeypatch.setattr(occurrence_store, "claim", lambda *a, **kw: False)
    assert not jobs.claim_job_for_fire(jid)
    assert not jobs.get_job(jid).get("fire_claim")
    assert jobs.get_job(jid)["pending_slot"]


def test_unavailable_neither_dispatches_nor_retires_once(store, monkeypatch):
    directory, _, now = store
    once = jobs.create_job("x", (now + timedelta(hours=1)).isoformat(), name="once")["id"]
    switch(directory, "on")
    assert not jobs.get_due_jobs()
    def fail(*args):
        raise occurrence_store.LedgerUnavailable("offline")
    monkeypatch.setattr(occurrence_store, "open_for", fail)
    for hours in (1, 48):
        monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=hours))
        assert once not in [j["id"] for j in jobs.get_due_jobs()]
        assert not jobs.claim_job_for_fire(once)
        assert jobs.get_job(once)["enabled"]


@pytest.mark.parametrize("state", ["cancelled", "claimed", "held"])
def test_non_dispatchable_row_beats_due_copy(store, monkeypatch, state):
    directory, jid, now = store
    switch(directory, "on")
    jobs.get_due_jobs()
    with runtime_state.transaction(directory) as conn:
        row, = occurrence_store.open_for(conn, jid)
        later = (now + timedelta(hours=2)).isoformat()
        if state == "claimed":
            assert occurrence_store.claim(conn, row.id, owner="other:10:x", lease_until=later)
        elif state == "held":
            occurrence_store.set_hold(conn, row.id, "dispatch", later)
        else:
            assert occurrence_store.move(conn, row.id, expect="due", to=state)
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert not jobs.get_due_jobs()
    assert not jobs.claim_job_for_fire(jid)
    with runtime_state.transaction(directory) as conn:
        assert conn.execute("SELECT state FROM occurrences WHERE id=?", (row.id,)).fetchone() == (state,)


def test_foreign_slot_untouched(store, monkeypatch):
    from cron import runs_on
    directory, jid, now = store
    path = directory / "jobs.json"
    data = json.loads(path.read_text())
    data["jobs"][0]["runs_on"] = "remote"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(runs_on, "this_host", lambda hosts: "local")
    with runtime_state.transaction(directory) as conn:
        conn.execute("UPDATE occurrences SET due_at=?", (now.isoformat(),))
        before = occurrence_store.open_for(conn, jid)
    switch(directory, "on")
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert not jobs.get_due_jobs()
    assert not jobs.claim_job_for_fire(jid)
    with runtime_state.transaction(directory) as conn:
        assert occurrence_store.open_for(conn, jid) == before


def test_pending_gap_after_advance_is_claimed_once(store, monkeypatch):
    directory, jid, now = store
    monkeypatch.setattr(jobs, "_hermes_now", lambda: now + timedelta(hours=1))
    assert jobs.get_due_jobs()
    jobs.advance_next_runs([jid])
    with runtime_state.transaction(directory) as conn:
        conn.execute("DELETE FROM occurrences WHERE job_id=?", (jid,))
    switch(directory, "on")
    assert [j["id"] for j in jobs.get_due_jobs()] == [jid]
    jobs.advance_next_runs([jid])
    claim = jobs.claim_job_for_fire(jid, return_job=True)
    with runtime_state.transaction(directory) as conn:
        claimed, future = occurrence_store.open_for(conn, jid)
        assert claimed.owner == claim["fire_claim"]["by"]
        assert claimed.due_at == (now + timedelta(hours=1)).isoformat()
        assert future.due_at == (now + timedelta(hours=2)).isoformat()
    assert jobs.mark_job_run(jid, True, expected_fire_owner=claimed.owner)
    assert not jobs.get_due_jobs()


def test_cutover_rolls_back_every_job_on_error(store, monkeypatch):
    directory, jid, _ = store
    other = jobs.create_job("x", "every 2h", name="sibling")["id"]
    with runtime_state.transaction(directory) as conn:
        conn.execute("DELETE FROM occurrences")
    switch(directory, "on")
    plan = occurrence_store.plan
    def fail_second(conn, job_id, *args, **kwargs):
        if job_id == other:
            raise occurrence_store.LedgerUnavailable("injected cutover failure")
        return plan(conn, job_id, *args, **kwargs)
    with monkeypatch.context() as gap:
        gap.setattr(occurrence_store, "plan", fail_second)
        assert not jobs.get_due_jobs()
    with runtime_state.transaction(directory) as conn:
        assert not occurrence_store.open_for(conn, jid)
    assert not jobs.get_due_jobs()
    with runtime_state.transaction(directory) as conn:
        assert all(occurrence_store.open_for(conn, k) for k in (jid, other))
