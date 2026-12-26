"""Read-side contract for the cron definition records."""
import json

import pytest

from cron import runtime_state as rs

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


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({"jobs": [_definition(J), _definition(K)]}))
    return path


def test_empty_records_leave_definitions_and_runtime_untouched(store):
    jobs = json.loads(store.read_text())["jobs"]
    with rs.connect(store.parent) as conn:
        before = conn.total_changes
        assert rs.effective_jobs(jobs, rs.read_records(conn)) == (jobs, False)
        assert conn.total_changes == before
    assert json.loads(store.read_text())["jobs"] == jobs


def test_enable_cannot_restart_completed_interval(store):
    done = _definition(J, enabled=False, state="completed", repeat={"times": 2, "completed": 2})
    with rs.transaction(store.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', ?, '1', 'old')", (J, json.dumps({"enabled": True, "state": "scheduled"})))
        jobs, _ = rs.effective_jobs([done], rs.read_records(conn))
    assert jobs[0]["enabled"] is False
    assert jobs[0]["state"] == "completed"


def test_retirement_filters_reader_not_staged_export(store):
    history = "2026-10-01T12:00:00Z"
    rs.write_rows(store.parent, {J: {"last_run_at": history}})
    with rs.transaction(store.parent) as conn:
        conn.execute("INSERT INTO job_retired(job_id, at) VALUES (?, '1')", (J,))
        conn.execute("INSERT INTO job_retired(job_id, at, cleared_at) VALUES (?, '1', '2')", (K,))
        assert rs.effective_jobs([_definition(J), _definition(K)], rs.read_records(conn)) == ([_definition(K)], True)
    assert rs.fold_staged_copy(store.parent)
    assert json.loads(store.read_text())["jobs"] == [_definition(J, last_run_at=history), _definition(K)]


def test_local_key_must_match_definition(store):
    with rs.transaction(store.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (J, json.dumps(_definition(K))))
        with pytest.raises(ValueError, match="job_local"):
            rs.read_records(conn)


def test_missing_file_is_not_an_empty_store(store):
    store.unlink()
    with rs.transaction(store.parent) as conn:
        with pytest.raises(FileNotFoundError):
            rs.merged_jobs(store)
        with pytest.raises(FileNotFoundError):
            rs.effective_jobs(None, rs.read_records(conn))
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (J, json.dumps(_definition(J))))
        assert rs.effective_jobs(None, rs.read_records(conn)) == ([_definition(J)], True)


def test_override_on_a_changed_definition_wins_and_is_marked_stale(store):
    original = _definition(J)
    with rs.transaction(store.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', ?, '1', 'old')", (J, json.dumps({"enabled": False, "state": "paused"})))
        jobs, changed = rs.effective_jobs([original], rs.read_records(conn))
    assert changed and jobs[0]["enabled"] is False and jobs[0]["override_stale"] == ["pause"]
    assert original == _definition(J)


def test_unreadable_pause_raises(store):
    with rs.transaction(store.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', 'broken', '1', 'old')", (J,))
        with pytest.raises(ValueError):
            rs.read_records(conn)
