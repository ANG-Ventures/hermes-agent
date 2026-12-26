"""Read-side contract for the cron definition records."""
import json

import pytest

from cron import jobs as cj, runtime_state as rs

J = "jjjjjjjjjjjj"
K = "kkkkkkkkkkkk"
# hermes-home scripts/lib/cron_runtime_fields.py LIVE_GROUPS / LIVE_REASONS at HOME_LIVE_REF.
HOME_LIVE_REF = "987e3b66a3f2"
HOME_LIVE_GROUPS = (("model", "provider", "base_url"), ("fallback", "allow_cross_provider_fallback"),
                    ("enabled", "state", "paused_at", "paused_reason"), ("deliver",))
HOME_LIVE_REASONS = ("model_repin_reason", "allow_flagship_reason", "disabled_reason")


def _definition(jid, **over):
    return {"id": jid, "name": f"name-{jid[0]}", "prompt": "do it", "skills": [], "skill": None,
            "model": "model-a", "provider": "prov-a", "base_url": None, "script": None, "no_agent": False,
            "schedule": {"kind": "interval", "minutes": 5, "display": "every 5m"},
            "schedule_display": "every 5m", "repeat": {"times": None}, "enabled": True,
            "state": "scheduled", "paused_at": None, "paused_reason": None,
            "created_at": "2026-10-01T00:00:00-07:00", "deliver": "local", "origin": None, **over}


def test_live_groups_match_hermes_home():
    assert tuple(rs.LIVE_GROUPS.values()) == HOME_LIVE_GROUPS
    assert tuple(rs.LIVE_REASONS) == HOME_LIVE_REASONS
    assert "runs_on" not in rs._LIVE_KEYS


@pytest.fixture(params=["sqlite", "json"])
def store(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", request.param)
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    folder = tmp_path / "cron"
    folder.mkdir()
    path = folder / "jobs.json"
    path.write_text(json.dumps({"jobs": [_definition(J), _definition(K)]}))
    return path


def _due(path):
    past = (cj._hermes_now() - cj.timedelta(seconds=5)).isoformat()
    rs.write_rows(path.parent, {jid: {"next_run_at": past} for jid in (J, K)})


def test_empty_records_leave_definitions_and_runtime_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "sqlite")
    path = tmp_path / "cron/jobs.json"
    with rs.connect(path.parent) as conn:
        for table in ("job_override", "job_local", "job_retired"):
            assert not conn.execute(f"SELECT * FROM {table}").fetchall()
        path.write_text(json.dumps({"jobs": [_definition(J)]}))
        before = path.stat().st_mtime_ns, path.read_bytes(), conn.execute("PRAGMA data_version").fetchone()
        assert cj.load_jobs() == [_definition(J)]
        assert before == (path.stat().st_mtime_ns, path.read_bytes(), conn.execute("PRAGMA data_version").fetchone())


def test_a_standing_retirement_applies_under_the_json_kill_switch(store):
    _due(store)
    assert cj._fast_job_view(J)[1]["id"] == J  # warm cache before SQL changes
    with rs.transaction(store.parent) as conn:
        conn.execute("INSERT INTO job_retired(job_id, at) VALUES (?, '1')", (J,))
        conn.execute("INSERT INTO job_retired(job_id, at, cleared_at) VALUES (?, '1', '2')", (K,))
    assert [j["id"] for j in cj.load_jobs()] == [K]
    assert cj._fast_job_view(J) == (True, None)
    assert cj.get_job(J) is None
    assert [j["id"] for j in rs.merged_jobs(store, complete=True)] == [K]
    assert [j["id"] for j in cj.get_due_jobs()] == [K]
    assert cj.get_job(J) is None


def test_live_made_jobs_fire_while_jobs_json_is_missing(store):
    store.unlink()
    _due(store)
    with rs.transaction(store.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (J, json.dumps(_definition(J))))
    assert [j["id"] for j in cj.load_jobs()] == [J]
    assert cj.get_job(J)["id"] == J
    assert [j["id"] for j in rs.merged_jobs(store)] == [J]
    assert not store.exists()
    assert [j["id"] for j in cj.get_due_jobs()] == [J]


def test_override_on_a_changed_definition_wins_and_is_marked_stale(store):
    _due(store)
    before = store.read_bytes()
    with rs.transaction(store.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', ?, '1', 'old')", (J, json.dumps({"enabled": False, "state": "paused"})))
    for job in (cj.load_jobs()[0], cj._fast_job_view(J)[1], rs.merged_jobs(store)[0]):
        assert job["enabled"] is False and job["override_stale"] == ["pause"]
    assert store.read_bytes() == before
    assert [j["id"] for j in cj.get_due_jobs()] == [K]


def test_a_tick_on_unreadable_records_fires_nothing_and_the_store_recovers(store, monkeypatch):
    from cron import scheduler as sched

    monkeypatch.setattr(sched, "_should_yield_tick_to_fresh_gateway", lambda: None)
    ran = []
    monkeypatch.setattr(sched, "_process_due_job", lambda job, *a, **k: ran.append(job["id"]) or True)
    _due(store)
    assert cj._fast_job_view(J)[1]["id"] == J
    with rs.transaction(store.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', '{torn', '1', 'old')", (J,))
    with pytest.raises(RuntimeError, match="cannot be read"):
        sched.tick(verbose=False, sync=True)
    assert ran == []
    with pytest.raises(RuntimeError, match="cannot be read"):
        cj.claim_job_for_fire(J)
    with rs.transaction(store.parent) as conn:
        conn.execute("UPDATE job_override SET value_json=?", (json.dumps({"enabled": False}),))
    assert [j["id"] for j in cj.get_due_jobs()] == [K]
