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
def test_finished_oneshot_keeps_no_definition(live, monkeypatch, local, wedged):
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
    monkeypatch.setattr(rs, "overrides_mode", lambda: "both")
    assert not cj.load_jobs() and not _file(live) and not _table(live, "job_local")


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


def _mode(monkeypatch, value):
    """A restart of the scheduler in that mode."""
    monkeypatch.setattr(rs, "overrides_mode", lambda: value)
    cj._defs_cache.clear()


def _write(path, *jobs):
    path.write_text(json.dumps({"jobs": jobs}))


def _file(path):
    return {j["id"]: j for j in json.loads(path.read_text())["jobs"]}


def _retire(path, *entries):
    path.with_name("retired.json").write_text(json.dumps(
        [{"id": jid, "name": "n", "retired_at": at, "by": "ace", "reason": "done", "card": "t_x"}
         for jid, at in entries]))


def _table(path, table):
    with rs.connect(path.parent) as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def _due(path):
    """What the scheduler would fire, with every slot in the past."""
    past = (cj._hermes_now() - cj.timedelta(seconds=5)).isoformat()
    for job in cj.load_jobs():
        rs.write_rows(path.parent, {job["id"]: {"next_run_at": past}})
    return {j["id"] for j in cj.get_due_jobs()}


@pytest.mark.parametrize("definitions_only", ["0", "1"])
def test_both_back_to_0_leaves_every_change_in_jobs_json(live, monkeypatch, definitions_only):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, "both")
    _write(live, _definition(J), _definition(K))
    cj.mark_job_run(J, True)
    ran = cj.get_job(J)["last_run_at"]
    cj.pause_job(J, reason="r")
    cj.save_jobs([dict(j, model="b") if j["id"] == K else j for j in cj.load_jobs()])
    _write(live, _definition(J), _definition(K))  # an old file lands on top (a git level)
    _mode(monkeypatch, "0")
    assert not cj.get_job(J)["enabled"] and cj.get_job(J)["last_run_at"] == ran
    assert _file(live)[J]["paused_reason"] == "r" and _file(live)[K]["model"] == "b"
    assert not _table(live, "job_override")
    cj.resume_job(J)  # the plain store again
    assert _file(live)[J]["enabled"] and cj.get_job(J)["enabled"]


@pytest.mark.parametrize("then", ["both", "0"])
@pytest.mark.parametrize("missing", [False, True])
def test_leaving_only_writes_the_records_into_the_file(live, monkeypatch, then, missing):
    """Missing file: 054addd497d7, 4916e64de0c9."""
    cj.pause_job(J, reason="r")
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    assert _file(live) == {J: _definition(J)}
    if missing:
        live.unlink()
    _mode(monkeypatch, then)
    assert _due(live) == {K}
    assert _file(live).keys() == ({K} if missing else {J, K})
    assert missing or _file(live)[J]["paused_reason"] == "r"
    assert len(_table(live, "job_local")) == (then == "both")
    assert len(_table(live, "job_override")) == (then == "both" or missing)
    before = live.read_bytes()
    cj.load_jobs()
    assert live.read_bytes() == before
    if missing:  # the override waited for its definition
        _write(live, _definition(J), _definition(K))
        assert not cj.get_job(J)["enabled"] and not _file(live)[J]["enabled"]


def test_retired_job_stays_out_when_older_files_come_back(live, monkeypatch):
    old = json.dumps({"jobs": [_definition(J), _definition(K)]})
    _write(live, _definition(K))
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert _due(live) == {K}
    _retire(live)
    for value in ("only", "both", "0"):
        _mode(monkeypatch, value)
        live.write_text(old)
        assert _due(live) == {K} and cj.get_job(J) is None and not cj.claim_job_for_fire(J)
        assert (J in _file(live)) == (value == "only")
    assert len(_table(live, "job_retired")) == 1


@pytest.mark.parametrize("value", ["both", "only"])
def test_cleared_retirement_survives_a_rollback_and_a_later_one_counts(live, monkeypatch, value):
    _mode(monkeypatch, value)
    _write(live, _definition(J), _definition(K))
    rs.write_rows(live.parent, {J: {"last_run_at": "x"}})
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert _due(live) == {K} and J not in rs.read_all(live.parent)
    journal = live.with_name("lifecycle.jsonl")
    last = json.loads(journal.read_text().splitlines()[-1])
    assert (last["event"], last["actor"], last["reason"]) == ("removed", "ace", "retired.json: done t_x")
    with pytest.raises(ValueError):
        cj.clear_retired_job(J, by="ace", why=" ")
    assert cj.clear_retired_job(J, by="ace", why="needed") == ["2026-12-25T10:00:00+00:00"]
    last = json.loads(journal.read_text().splitlines()[-1])
    assert (last["event"], last["actor"], last["reason"]) == ("created", "ace", "retirement cleared: needed")
    assert _table(live, "job_retired")[0][-2:] == ("ace", "needed")
    assert _due(live) == {J, K}  # the file that still lists J
    _retire(live, (J, "2026-12-25T11:00:00+01:00"))
    assert _due(live) == {J, K}  # the same instant, spelled differently
    _retire(live)
    assert _due(live) == {J, K} and cj.clear_retired_job(J, by="ace", why="again") == []
    _retire(live, (J, "2026-12-26T10:00:00Z"))
    assert _due(live) == {K} and len(_table(live, "job_retired")) == 2


@pytest.mark.parametrize("value", ["both", "only", "0"])
@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("loaded", [False, True])
def test_clear_with_an_older_file_brings_the_last_definition_back(live, monkeypatch, value, again, loaded):
    """3d8c6261fd36, 9496b35a483f and, with a load in between, 34606e35f40a."""
    old = live.read_bytes()
    cj.update_job(J, {"prompt": "v2"})
    cj.pause_job(J, reason="r")
    cj.remove_job(J)
    _mode(monkeypatch, value)
    live.write_bytes(old)
    if again:
        _retire(live, (J, "2036-12-25T10:00:00Z"))
    assert not loaded or cj.load_jobs() == []
    assert len(cj.clear_retired_job(J, by="ace", why="w")) == 1 + (again and value != "0")
    assert (cj.get_job(J)["prompt"], cj.get_job(J)["enabled"]) == ("v2", False)
    assert _file(live)[J]["prompt"] == "v2"


@pytest.mark.parametrize("text", ["{not json", '{"id": "x"}', '["junk", GOOD]', '[{"id": "x"}, GOOD]', *(
    json.dumps([{"id": K, "retired_at": "2026-12-25T10:00:00Z", key: bad}])[:-1] + ", GOOD]"
    for key in ("id", "name", "by", "reason", "card", "retired_at") for bad in (["ops"], {"a": 1}))])
def test_unusable_file_or_entry_is_skipped(live, caplog, text):
    """64f5ec5e6616: a list or an object in a text field."""
    _write(live, _definition(J), _definition(K))
    live.with_name("retired.json").write_text(
        text.replace("GOOD", json.dumps({"id": J, "retired_at": "2026-12-25T10:00:00Z"})))
    assert _due(live) == ({K} if text[0] == "[" else {J, K})
    assert "retired.json" in caplog.text


def test_mode_0_takes_no_new_retirement(live, monkeypatch):
    _mode(monkeypatch, "0")
    before = live.read_bytes()
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert cj.load_jobs() and cj.get_job(J) and live.read_bytes() == before
    assert not _table(live, "job_retired")


def test_degraded_lock_hides_the_job_and_writes_nothing(live, monkeypatch):
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    before = live.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(cj, "_acquire_flock", lambda fd, timeout: False)
        assert cj.load_jobs() == [] and not _table(live, "job_retired")
        with pytest.raises(cj.CronLockDegraded):
            cj.clear_retired_job(J, by="ace", why="w")
    assert live.read_bytes() == before
    assert cj.load_jobs() == [] and _table(live, "job_retired")


@pytest.mark.parametrize("step", ["_write_shown_file", "fold"])
def test_interrupted_fold_loses_nothing(live, monkeypatch, step):
    cj.pause_job(J, reason="r")
    cj.save_jobs([*cj.load_jobs(), _definition(K), _definition("gone")])
    cj.remove_job("gone")
    _mode(monkeypatch, "0")
    with monkeypatch.context() as m:
        def full(*a, **k):
            raise OSError(28, "No space left on device")
        m.setattr(*((cj, step) if step != "fold" else (rs, "fold_records")), full)
        assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True}
        with pytest.raises(RuntimeError, match="not folded"):
            cj.resume_job(J)
    assert cj.resume_job(J) and _due(live) == {J, K}
    assert not _table(live, "job_override") and [r[0] for r in _table(live, "job_local")] == ["gone"]
    assert cj.clear_retired_job("gone", by="ace", why="w") and _due(live) == {J, K, "gone"}


def test_fold_spares_an_unreadable_record(live, monkeypatch):
    _write(live, _definition(J), _definition(K))
    cj.pause_job(K, reason="r")
    with rs.transaction(live.parent) as conn:
        conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', 'torn', '1', 'old')", (J,))
    _mode(monkeypatch, "0")
    assert _due(live) == set() and _file(live)[J] == _definition(J) and not _file(live)[K]["enabled"]
    assert [r[0] for r in _table(live, "job_override")] == [J]
    before = live.stat()
    cj.load_jobs()
    assert live.stat() == before, "nothing left to fold: no rewrite"


@pytest.mark.parametrize("inline", [False, True])
def test_clear_restores_no_old_runtime(live, inline):
    """b65226c52022: neither from jobs.json nor from the mirror."""
    cj.mark_job_run(J, True)
    cj.maybe_flush_runtime_mirror(force=True)
    if inline:
        _write(live, _definition(J, last_run_at="2026-12-01T00:00:00Z"))
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert cj.clear_retired_job(J, by="ace", why="w")
    assert cj.get_job(J)["prompt"] == "do it" and not cj.get_job(J).get("last_run_at")


def test_mode_0_refuses_a_save_its_records_would_undo(live, monkeypatch):
    """4daa8607a572, and the same for a retired job."""
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    cj.pause_job(J)
    cj.remove_job(K)
    _write(live)
    _mode(monkeypatch, "0")
    for jid in (J, K):
        with pytest.raises(RuntimeError, match="refusing to save"):
            cj.save_jobs([_definition(jid)])
    assert not _file(live)


def test_fold_journals_a_local_definition_the_file_overrides(live, monkeypatch):
    """d90e08f8763a: the file wins, as it did in `both`; the losing text stays in edits.jsonl."""
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    _mode(monkeypatch, "both")
    cj.load_jobs()
    old = live.read_bytes()
    cj.update_job(K, {"prompt": "v2"})
    live.write_bytes(old)
    edits = live.with_name("edits.jsonl")
    edits.unlink()
    assert cj.get_job(K)["prompt"] == "do it"
    _mode(monkeypatch, "0")
    assert cj.get_job(K)["prompt"] == "do it" and not _table(live, "job_local")
    fields = [json.loads(line)["fields"] for line in edits.read_text().splitlines()]
    assert fields == [{"prompt": {"from": "v2", "to": "do it"}}]


def test_retirement_is_recorded_while_jobs_json_is_missing(live):
    """e31655c610a8"""
    old = live.read_bytes()
    live.unlink()
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert cj.load_jobs() == [] and len(_table(live, "job_retired")) == 1
    _retire(live)
    live.write_bytes(old)
    assert cj.get_job(J) is None


def test_clear_after_a_pr_took_the_definition_out(live):
    """186bff7fc533, and 93eb61e8aa43: an entry listed twice is one removal."""
    cj.mark_job_run(J, True)
    cj.maybe_flush_runtime_mirror(force=True)
    _write(live)
    _retire(live, *[(J, "2026-12-25T10:00:00Z")] * 2)
    assert cj.load_jobs() == []
    assert live.with_name("lifecycle.jsonl").read_text().count('"removed"') == 1
    assert cj.clear_retired_job(J, by="ace", why="w")
    assert rs.strip_runtime(cj.get_job(J)) == _definition(J)


def test_clear_refuses_a_kept_definition_of_another_job(live):
    """b724a2c3eb0b"""
    _write(live, _definition(J), _definition(K))
    before = live.read_bytes()
    cj.remove_job(J)
    with rs.transaction(live.parent) as conn:
        conn.execute("UPDATE job_local SET definition_json=?", (json.dumps(_definition(K)),))
    with pytest.raises(ValueError, match="does not match"):
        cj.clear_retired_job(J, by="ace", why="w")
    assert live.read_bytes() == before and cj.get_job(J) is None
