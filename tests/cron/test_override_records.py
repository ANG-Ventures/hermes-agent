"""Read-side contract for the cron definition records."""
import json

import pytest

from cron import jobs as cj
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
    assert not rs.fold_staged_copy(store.parent)
    assert rs.db_path(store.parent).exists()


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


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setattr(rs, "overrides_mode", lambda: "only", raising=False)
    path = tmp_path / "cron/jobs.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"jobs": [_definition(J)]}))
    return path


def test_pause_writes_override_and_leaves_definitions_unchanged(live):
    original = live.read_bytes()
    assert cj.pause_job(J, reason="hold")
    assert live.read_bytes() == original
    assert not cj.get_job(J)["enabled"]
    cj.maybe_flush_runtime_mirror(force=True)
    assert json.loads(live.with_name("jobs.runtime.json").read_text())["_overrides"] == "only"
    with rs.connect(live.parent) as conn:
        assert rs.read_records(conn).overrides[J]["pause"]["reason"] == "hold"


def test_pause_replaces_standing_enable(live):
    with rs.transaction(live.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', ?, '1', 'old')", (J, json.dumps({"enabled": True})))
    assert cj.pause_job(J)
    with rs.connect(live.parent) as conn:
        assert not rs.effective_jobs([_definition(J)], rs.read_records(conn))[0][0]["enabled"]


def test_save_unapplies_local_and_stale_override(live):
    cj.save_jobs([_definition(J), _definition(K), _definition("local")])
    cj.pause_job(J)
    live.write_text(json.dumps({"jobs": [_definition(J, state="changed"), _definition(K)]}))
    jobs = cj.load_jobs()
    jobs[1]["prompt"] = "changed"
    cj.save_jobs(jobs)
    assert json.loads(live.read_text())["jobs"] == [_definition(J, state="changed"), _definition(K, prompt="changed")]
    assert jobs[0][rs.STALE_KEY] == ["pause"] and jobs[2]["id"] == "local"
    assert cj.remove_job(K)
    with rs.connect(live.parent) as conn:
        assert conn.execute("SELECT definition_json FROM job_local WHERE job_id=?", (K,)).fetchone()
        assert K in rs.read_records(conn).retired


def test_json_store_neither_reads_nor_writes_records(live, monkeypatch):
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    assert cj._record_mode() == "0"
    assert cj.pause_job(J) and not cj.load_jobs()[0]["enabled"]
    assert not rs.db_path(live.parent).exists()


@pytest.mark.parametrize("published", [False, True])
def test_failed_save_undo(live, monkeypatch, published):
    monkeypatch.setattr(rs, "overrides_mode", lambda: "both" if published else "only")
    save = cj._save_split_unlocked
    def fail(*args, **kwargs):
        if published:
            save(*args, **kwargs)
        with rs.connect(live.parent) as conn:
            assert J in rs.read_records(conn).retired
        raise OSError("failed save")
    monkeypatch.setattr(cj, "_save_split_unlocked", fail)
    with pytest.raises(OSError, match="failed save"):
        cj.remove_job(J)
    assert bool(cj.get_job(J)) != published
    with rs.connect(live.parent) as conn:
        assert bool(conn.execute("SELECT * FROM job_local").fetchall()) == published


def test_kill_after_commit(live):
    import subprocess
    import sys
    child = """
import os, sys
os.environ['HERMES_HOME'] = sys.argv[1]
from cron import jobs as cj
cj._rs.overrides_mode = lambda: 'only'
cj._save_split_unlocked = lambda *a, **kw: os._exit(31)
cj.pause_job(sys.argv[2])
"""
    proc = subprocess.run([sys.executable, "-c", child, str(live.parent.parent), J],
                          stdin=subprocess.DEVNULL, timeout=30)
    assert proc.returncode == 31
    assert not cj.load_jobs()[0]["enabled"]


@pytest.mark.parametrize("raw", [[_definition(J)], {"jobs": {J: _definition(J)}}, {"jobs": "bad"},
                                 {"jobs": [_definition(J), "junk"]}])
def test_repair_and_replace_leave_file_and_records_alone(live, raw):
    cj.save_jobs([_definition(J), _definition(K)])
    cj.pause_job(J)
    live.write_text(json.dumps(raw))
    def stored():
        with rs.connect(live.parent) as conn:
            return live.read_bytes(), [conn.execute(f"SELECT * FROM {t}").fetchall() for t in rs._RECORD_TABLES]
    before = stored()
    with cj._jobs_lock():
        shown = {j["id"]: j["enabled"] for j in cj.load_jobs()}
    assert shown == ({K: True} if raw == {"jobs": "bad"} else {J: False, K: True})
    with pytest.raises(RuntimeError, match="replace"):
        cj.save_jobs([], replace=True)
    cj.maybe_flush_runtime_mirror(force=True)
    assert stored() == before


@pytest.mark.parametrize("definitions_only", ["0", "1"])
@pytest.mark.parametrize("edit", [{"prompt": "changed"}, {"last_run_at": "2026-02-01T00:00:00Z"}])
def test_both_keeps_the_file_definition_of_a_quarantined_job(live, monkeypatch, definitions_only, edit):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    monkeypatch.setattr(rs, "overrides_mode", lambda: "both")
    cj.save_jobs([_definition(J), _definition(K)])
    with rs.transaction(live.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', 'torn', '1', 'old')", (J,))
    cj.update_job(K, edit)
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.transaction(live.parent) as conn:
        conn.execute("DELETE FROM job_override")
    assert cj.get_job(J)["prompt"] == "do it" and edit.items() <= cj.get_job(K).items()


def test_default_layout(live, monkeypatch):
    monkeypatch.delenv("HERMES_CRON_DEFINITIONS_ONLY")
    with pytest.raises(RuntimeError, match="HERMES_CRON_DEFINITIONS_ONLY"):
        cj.pause_job(J)
    assert json.loads(live.read_text())["jobs"][0]["enabled"]


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("same_time", [False, True])
def test_rearm_completed(live, same_time, local):
    from datetime import timedelta
    at = (cj._hermes_now() + timedelta(minutes=5)).isoformat()
    schedule = cj.parse_schedule(at) if same_time else {"kind": "once"}
    job = _definition(J, enabled=False, state="completed", schedule=schedule, repeat={"times": 1, "completed": 1})
    live.write_text(json.dumps({"jobs": [] if local else [job]}))
    if local:
        cj.save_jobs([job])
    assert cj.rearm_oneshot(J, at)["enabled"]
    assert cj.get_job(J)["enabled"] and cj.get_job(J)["state"] == "scheduled"


def test_record_roundtrip(live):
    job = _definition(J)
    del job["enabled"], job["state"]
    live.write_text(json.dumps({"jobs": [job]}))
    cj.update_job(J, {"state": "scheduled"})
    assert cj.get_job(J)["enabled"]
    cj.save_jobs([dict(cj.get_job(J), model="b", fallback=[], deliver="other"), _definition(K)])
    with rs.connect(live.parent) as conn:
        records = rs.read_records(conn)
        assert records.overrides[J].keys() == rs.LIVE_GROUPS.keys() and K in records.local
    assert cj.remove_job(K)
    with rs.connect(live.parent) as conn:
        assert K in rs.read_records(conn).retired


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("wedged", [False, True])
def test_finished_oneshot_keeps_no_definition(live, local, wedged):
    job = _definition(J, schedule={"kind": "once"}, repeat={"times": 1, "completed": 1})
    if not wedged:
        job.update(enabled=False, state="completed", last_run_at="2020-01-01T00:00:00Z")
    live.write_text(json.dumps({"jobs": [] if local else [job]}))
    if local:
        cj.save_jobs([job])
    if wedged:
        assert not cj.claim_dispatch(J)
    else:
        cj.get_due_jobs()
    assert not cj.load_jobs()
    with rs.connect(live.parent) as conn:
        assert not conn.execute("SELECT * FROM job_local").fetchall()
        assert conn.execute("SELECT reason FROM job_retired").fetchall() == ([] if local else [("finished",)])
        assert not rs.read_row(conn, J)
    assert bool(json.loads(live.read_text())["jobs"]) != local


@pytest.mark.parametrize("staged", [True, False])
def test_local_prevents_database_retirement(live, staged):
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (K, json.dumps(_definition(K))))
    if staged:
        assert not rs.fold_staged_copy(live.parent)
    else:
        with pytest.raises(cj.RuntimeRetireRefused):
            cj.export_runtime_to_json(retire=True)
    assert rs.db_path(live.parent).exists()


@pytest.mark.parametrize("edit", [False, True])
def test_bad_local_and_unreadable_pause_isolate_once(live, caplog, edit):
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (K, json.dumps(_definition(J))))
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', 'bad', '1', 'old')", (J,))
    live.write_text(json.dumps({"jobs": [_definition(J, last_run_at="2026-01-01T00:00:00Z"), _definition("healthy")]}))
    for _ in range(2):
        assert [j["id"] for j in cj.load_jobs()] == ["healthy"]
    assert edit or caplog.text.count("job_local") == caplog.text.count("job_override") == 1
    if edit:
        cj.update_job("healthy", {"prompt": "changed"})
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.transaction(live.parent) as conn:
        conn.execute("DELETE FROM job_override")
    assert cj.get_job(J)["last_run_at"] == "2026-01-01T00:00:00Z"
