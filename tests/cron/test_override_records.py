"""Read-side contract for the cron definition records."""
import contextlib
import errno
import json
import os
import shutil

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from tests.cron._kill_rig import _kill_at_every_step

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
    assert json.loads(store.read_text())["jobs"] == [_definition(K)]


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


@pytest.fixture(autouse=True)
def _env_file_carries_the_settings(monkeypatch):
    """These tests set the switches with ``setenv``; test_restore_leftovers.py has the ``.env`` rule."""
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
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
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "both" if published else "only")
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
os.environ['HERMES_CRON_OVERRIDES'] = 'only'
cj._save_split_unlocked = lambda *a, **kw: os._exit(31)
cj.pause_job(sys.argv[2])
"""
    (live.parent.parent / ".env").write_text("HERMES_CRON_OVERRIDES=only\nHERMES_CRON_DEFINITIONS_ONLY=1\n")
    proc = subprocess.run([sys.executable, "-c", child, str(live.parent.parent), J],
                          stdin=subprocess.DEVNULL, timeout=30)
    assert proc.returncode == 31
    assert not cj.load_jobs()[0]["enabled"]


def _records(live):
    with rs.connect(live.parent) as conn:
        return [conn.execute(f"SELECT * FROM {t}").fetchall() for t in rs._RECORD_TABLES]


def _snapshot(live):
    """The files and every table."""
    with rs.connect(live.parent) as conn:
        rows = conn.execute("SELECT job_id, fields FROM job_runtime").fetchall()
    return {f.name: f.read_bytes() for f in live.parent.glob("*.json")}, rows, _records(live)


def _tear_pause(live, jid=J):
    with rs.transaction(live.parent) as conn:
        conn.execute('INSERT OR REPLACE INTO job_override(job_id, "group", value_json, at, base_digest) '
                     "VALUES (?, 'pause', 'torn', '1', 'old')", (jid,))


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
@pytest.mark.parametrize("torn", [False, True])
@pytest.mark.parametrize("wrap", [lambda jobs: jobs, lambda jobs: {"jobs": {j["id"]: j for j in jobs}}])
def test_repair_keeps_every_file_job_and_no_record_changes(live, monkeypatch, mode, definitions_only, torn, wrap):
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    cj.save_jobs([_definition(J), _definition(K)])
    cj.pause_job(J)
    if torn:
        _tear_pause(live)
    live.write_text(json.dumps(wrap([_definition(J, last_run_at="2026-01-01T00:00:00Z"), _definition("other")])))
    before = _records(live)
    shown = {j["id"]: j["enabled"] for j in cj.load_jobs()}
    assert shown == {"other": True, K: True, **({} if torn else {J: False})}
    assert _records(live) == before
    assert {J, "other"} <= {j["id"] for j in json.loads(live.read_text())["jobs"]}
    cj.update_job("other", {"prompt": "changed"})  # the repaired file takes saves again
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.transaction(live.parent) as conn:
        conn.execute("DELETE FROM job_override WHERE value_json='torn'")
    assert {j["id"] for j in cj.load_jobs()} == {J, K, "other"}


@pytest.mark.parametrize("raw,named", [({"jobs": "bad"}, J), ({"jobs": None}, J),
                                       ({"jobs": {J: _definition(J), "torn-entry": "junk"}}, "torn-entry")])
def test_repair_that_would_lose_a_job_stops_and_names_it(live, raw, named):
    cj.update_job(J, {"last_run_at": "2026-01-01T00:00:00Z"})
    cj.save_jobs([_definition(J), _definition(K)])
    live.write_text(json.dumps(raw))
    before = live.read_bytes(), _records(live)
    with pytest.raises(RuntimeError, match=named):
        cj.load_jobs()
    assert (live.read_bytes(), _records(live)) == before


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "0")])
@pytest.mark.parametrize("raw", ["[]", "{}", '{"jobs": {}}', '{"jobs": []}', None, "[{}]", '["junk"]'])
@pytest.mark.parametrize("ran", [False, True])
def test_empty_file_is_no_empty_store_while_a_job_is_known(live, monkeypatch, mode, definitions_only, raw, ran):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    if ran:
        cj.update_job(J, {"last_run_at": "2026-01-01T00:00:00Z"})
        cj.maybe_flush_runtime_mirror(force=True)
    else:  # a job that never ran has no row: only the mirror names it
        cj._runtime_mirror_file().write_bytes(live.read_bytes())
    good = live.read_bytes()
    live.write_text(raw) if raw else live.unlink()
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=J):
        cj.load_jobs()
    with pytest.raises(RuntimeError, match=J):
        cj.update_job(J, {"prompt": "x"})
    assert _snapshot(live) == before
    live.write_bytes(good)
    assert cj.get_job(J)["prompt"] == "do it"


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "0")])
@pytest.mark.parametrize("raw", ["[]", "{}", '{"jobs": {}}', '{"jobs": []}', None])
def test_new_store_starts_empty(live, monkeypatch, mode, definitions_only, raw):
    """No id in the database, none in jobs.runtime.json."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    live.write_text(raw) if raw else live.unlink()
    assert cj.load_jobs() == []
    job = cj.create_job(prompt="hi", schedule="every 5m")
    cj.maybe_flush_runtime_mirror(force=True)
    assert [j["id"] for j in cj.load_jobs()] == [job["id"]]
    assert cj.remove_job(job["id"]) and cj.load_jobs() == []


@pytest.mark.parametrize("mode", ["only", "both"])
def test_last_oneshot_finishing_leaves_an_empty_store(live, monkeypatch, mode):
    """It keeps no definition, and the runtime mirror still lists it until the next flush."""
    _mode(monkeypatch, mode)
    _write(live)
    cj.save_jobs([_definition(J, schedule={"kind": "once"}, enabled=False, state="completed",
                              repeat={"times": 1, "completed": 1}, last_run_at="2020-01-01T00:00:00Z")])
    cj.maybe_flush_runtime_mirror(force=True)
    trailing = cj._runtime_mirror_file().read_bytes()
    assert J.encode() in trailing
    cj.get_due_jobs()
    cj._runtime_mirror_file().write_bytes(trailing)
    assert cj.load_jobs() == []
    with rs.transaction(live.parent) as conn:
        rs.mark_due(conn)
    cj.maybe_flush_runtime_mirror(force=True)
    assert J not in cj._runtime_mirror_file().read_text() and cj.load_jobs() == []


@pytest.mark.parametrize("blank", [{}, {"id": K}])
def test_blank_map_entry_never_becomes_a_job(live, blank):
    live.write_text(json.dumps({"jobs": {J: _definition(J), K: blank}}))
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=K):
        cj.load_jobs()
    assert _snapshot(live) == before


def test_blank_list_entry_never_becomes_a_job(live):
    _write(live, _definition(J), {})
    before = live.read_bytes()
    assert cj.load_jobs() == [_definition(J)] and live.read_bytes() == before


@pytest.mark.parametrize("mode", ["only", "both"])
@pytest.mark.parametrize("wrap", [lambda jobs: jobs, lambda jobs: {"jobs": jobs},
                                  lambda jobs: {"jobs": dict(zip("xyz", jobs))}])
def test_duplicate_ids_keep_the_first_entry(live, monkeypatch, caplog, mode, wrap):
    _mode(monkeypatch, mode)
    live.write_text(json.dumps(wrap([_definition(J), _definition(K), _definition(J, prompt="second")])))
    for _ in range(2):
        assert cj.load_jobs() == [_definition(J), _definition(K)]
    assert json.loads(live.read_text())["jobs"] == [_definition(J), _definition(K)]
    assert sum("more than once; kept the first" in m and J in m for m in caplog.messages) == 1


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
@pytest.mark.parametrize("raw", [*(shape for second in (_definition(J), {}, "junk", {"prompt": "no id"})
                                   for shape in ([_definition(J), second], {"jobs": [_definition(J), second]})),
                                 {"jobs": {"x": _definition(J), "y": _definition(J)}},
                                 {"jobs": {J: _definition(J), K: {}}}])
def test_entry_that_names_no_other_job_hides_no_lost_one(live, monkeypatch, mode, definitions_only, raw):
    """The mirror knows J and K; the file is damaged to J and an entry that is not K."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    _write(live, _definition(J), _definition(K))
    cj._runtime_mirror_file().write_bytes(live.read_bytes())
    good = live.read_bytes()
    live.write_text(json.dumps(raw))
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=rf"no longer defines job\(s\) {K};"):
        cj.load_jobs()
    with pytest.raises(RuntimeError, match=rf"job\(s\) {K} exist and are neither"):
        cj.save_jobs([_definition(J)], replace=True)
    assert _snapshot(live) == before
    cj.save_jobs([_definition(J)], replace=True, removed_ids=[K])
    assert [j["id"] for j in cj.load_jobs()] == [J]
    assert cj.clear_retired_job(K, by="ace", why="w")
    if definitions_only == "1":
        assert cj.get_job(K) == _definition(K)
    live.write_bytes(good)
    assert [j["id"] for j in cj.load_jobs()] == [J, K]


@pytest.mark.parametrize("wrap", [lambda jobs: jobs, lambda jobs: {"jobs": {j["id"]: j for j in jobs}}])
@pytest.mark.parametrize("definitions_only", ["1", "0"])
def test_repair_of_a_file_without_a_known_job_stops(live, monkeypatch, definitions_only, wrap):
    """14136affd0a5: the merged layout unlinks the mirror with the repair, and K's last definition with it."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, "both")
    _write(live, _definition(J), _definition(K))
    cj._runtime_mirror_file().write_bytes(live.read_bytes())
    live.write_text(json.dumps(wrap([_definition(J)])))
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=rf"no longer defines job\(s\) {K};"):
        cj.load_jobs()
    with pytest.raises(RuntimeError, match=rf"job\(s\) {K} exist and are neither"):
        cj.save_jobs([_definition(J)], replace=True)
    assert _snapshot(live) == before
    _write(live, _definition(J))  # nor does a whole file that lists fewer jobs, until K's removal is on record
    with pytest.raises(RuntimeError, match=rf"no longer defines job\(s\) {K};"):
        cj.load_jobs()
    _retire(live, (K, "2026-12-25T10:00:00Z"))
    assert [j["id"] for j in cj.load_jobs()] == [J]


def _bytes(live):
    """Every file of the store, without opening the database. Not the lock, which a save takes first. A load creates
    none of the files left out here: test_refused_load.py."""
    files = {f.name: f.read_bytes() for f in live.parent.iterdir() if f.is_file()}
    return {name: data for name, data in files.items()
            if name != ".jobs.lock"}


def _seed_database(live, kind):
    """A database that knows K, last closed by another process. ``old``: from before the records existed."""
    import sqlite3
    with sqlite3.connect(rs.db_path(live.parent)) as conn:
        if kind == "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        if kind != "old":
            conn.executescript(rs._SCHEMA)
        else:
            conn.executescript("CREATE TABLE job_runtime(job_id TEXT PRIMARY KEY, fields TEXT NOT NULL,"
                               " fire_claim_owner TEXT, run_claim_owner TEXT, updated_at REAL NOT NULL);"
                               "CREATE TABLE pending_runtime(gen TEXT, job_id TEXT, fields TEXT, PRIMARY KEY(gen, job_id));")
        if kind == "pending":  # a save jobs.json names, killed before its rows were applied
            conn.execute("INSERT INTO pending_runtime(gen, job_id, fields, staged_at) VALUES ('g', ?, '{}', 1)", (K,))
        else:
            conn.execute("INSERT INTO job_runtime VALUES (?, '{}', NULL, NULL, 1)", (K,))
    conn.close()


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "0")])
@pytest.mark.parametrize("database", [None, "current", "wal", "old", "pending", "garbage"])
@pytest.mark.parametrize("raw", [[_definition(J)], [_definition(J), _definition(J)], [_definition(J), {}], [], None, "{"])
def test_refusal_names_every_lost_job_and_touches_no_file(live, monkeypatch, mode, definitions_only, database, raw):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    if raw == "{":
        live.write_text(raw)
    elif raw is None:
        live.unlink()
    else:
        live.write_text(json.dumps({"jobs": raw, "runtime_gen": "g"}))
    named = {"mirror-only"}
    cj._runtime_mirror_file().write_text(json.dumps({"jobs": [_definition(J), _definition("mirror-only")]}))
    if database == "garbage":
        rs.db_path(live.parent).write_bytes(b"not a database" * 30)
    elif database:
        _seed_database(live, database)
        if database != "pending" or isinstance(raw, list):  # else nothing says that save was committed
            named.add(K)
    before = _bytes(live)
    for call in (cj.load_jobs, lambda: cj.save_jobs([_definition(J)]), lambda: cj.remove_job(J),
                 lambda: cj.save_jobs([_definition(J)], replace=True)):
        with pytest.raises(RuntimeError) as refused:
            call()
        assert all(jid in str(refused.value) for jid in named)
        assert _bytes(live) == before


@pytest.mark.parametrize("mirror", ["{", {"jobs": {K: _definition(K)}}, [_definition(K)]])
def test_whole_file_beside_a_mirror_that_is_no_job_list(live, mirror):
    """A job it still names is not dropped; one that says nothing does not stop the scheduler."""
    cj._runtime_mirror_file().write_text(mirror if mirror == "{" else json.dumps(mirror))
    if mirror == "{":
        assert [j["id"] for j in cj.load_jobs()] == [J]
        return
    with pytest.raises(RuntimeError, match=K):
        cj.load_jobs()


@pytest.mark.parametrize("name", [[], {"a": 1}, 5, None])
@pytest.mark.parametrize("mode", ["0", "only", "both"])
def test_remove_job_whose_name_is_no_text(live, monkeypatch, mode, name):
    _mode(monkeypatch, mode)
    _write(live, _definition(J, name=name), _definition(K))
    assert cj.remove_job(J)
    assert [j["id"] for j in cj.load_jobs()] == [K]
    if mode != "0":
        assert cj.clear_retired_job(J, by="ace", why="w") and cj.get_job(J)["prompt"] == "do it"


@pytest.mark.parametrize("mode", ["0", "only", "both"])
def test_replace_that_omits_a_job(live, monkeypatch, mode):
    """Records on: refused by name. Off: the omission is the removal, as it always was."""
    _mode(monkeypatch, mode)
    _write(live, _definition(J), _definition(K))
    if mode == "0":
        cj.save_jobs([_definition(J)], replace=True)
        assert [j["id"] for j in cj.load_jobs()] == [J]
        return
    with pytest.raises(RuntimeError, match=rf"job\(s\) {K} exist and are neither"):
        cj.save_jobs([_definition(J)], replace=True)
    assert [j["id"] for j in cj.load_jobs()] == [J, K]


def test_clear_refuses_a_job_nothing_defines(live):
    """Cleared, it would be a known job without a definition, and every load would refuse."""
    _retire(live, (K, "2026-12-25T10:00:00Z"))
    assert [j["id"] for j in cj.load_jobs()] == [J]
    with pytest.raises(RuntimeError, match=f"no definition of job {K} is left"):
        cj.clear_retired_job(K, by="ace", why="w")
    _write(live, _definition(J), _definition(K))
    assert cj.clear_retired_job(K, by="ace", why="w") and cj.get_job(K)


def test_kill_after_a_oneshot_finished_does_not_stop_the_next_load(live, monkeypatch):
    """Its record is committed; its row, the mirror entry and the journal line are not settled yet."""
    cj.save_jobs([_definition(J), _definition(K, schedule={"kind": "once"}, enabled=False, state="completed",
                                              repeat={"times": 1, "completed": 1}, last_run_at="2020-01-01T00:00:00Z")])
    cj.maybe_flush_runtime_mirror(force=True)

    def die(*args, **kwargs):
        raise KeyboardInterrupt
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(cj, "_save_split_unlocked", die)
        m.setattr(rs, "restore_records", lambda *a: None)
        cj.get_due_jobs()
    assert K in rs.read_all(live.parent)
    assert [j["id"] for j in cj.load_jobs()] == [J]


@pytest.mark.parametrize("raw", ["{", "[]"])
@pytest.mark.parametrize("mirror", ["{", {"jobs": {K: _definition(K)}}, {"jobs": "bad"}])
def test_unreadable_mirror_is_not_an_empty_one(live, raw, mirror):
    """4887c76c6c9a"""
    live.write_text(raw)
    cj._runtime_mirror_file().write_text(mirror if isinstance(mirror, str) else json.dumps(mirror))
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match="[Rr]epair (it|one of them) first"):
        cj.save_jobs([_definition(J)], replace=True)
    with pytest.raises(RuntimeError):
        cj.load_jobs()
    assert _snapshot(live) == before


def test_unreadable_local_definition_does_not_stand_for_the_file(live):
    """79ce054f6f12"""
    cj._runtime_mirror_file().write_bytes(live.read_bytes())
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, 'torn', '1')", (J,))
    good = live.read_bytes()
    live.write_text("[]")
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=J):
        cj.load_jobs()
    assert _snapshot(live) == before
    live.write_bytes(good)
    assert [j["id"] for j in cj.load_jobs()] == [J]


def test_replace_refuses_an_id_supplied_twice(live):
    """bd1fb2ac8a8a: the file keeps the first entry, the runtime rows the last."""
    before = _snapshot(live)
    with pytest.raises(RuntimeError, match=f"{J} are supplied more than once"):
        cj.save_jobs([_definition(J), _definition(J, prompt="second")], replace=True)
    assert _snapshot(live) == before


@pytest.mark.parametrize("name", [[], {"a": 1}, 5, None])
def test_replace_can_remove_a_job_whose_name_is_no_text(live, name):
    """75fb9b50bef8: the retirement is written after the rename, so it must not be able to fail."""
    _write(live, _definition(J, name=name), _definition(K))
    cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
    assert [j["id"] for j in cj.load_jobs()] == [K]
    assert cj.clear_retired_job(J, by="ace", why="w") and cj.get_job(J)["prompt"] == "do it"


def test_replace_refuses_before_the_rename_what_the_database_cannot_hold(live):
    _write(live, _definition(J, prompt="\ud800"), _definition(K))
    before = _snapshot(live)
    with pytest.raises(ValueError):
        cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
    assert _snapshot(live) == before


def test_fold_refuses_a_replacement_whose_records_are_not_applied(live, monkeypatch):
    """de1f0d715a69"""
    with monkeypatch.context() as m:
        def die(*args, **kwargs):
            raise KeyboardInterrupt
        m.setattr(rs, "apply_pending", die)
        with pytest.raises(KeyboardInterrupt):
            cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
    assert list(_file(live)) == [K] and not _table(live, "job_retired")
    before = live.read_bytes()
    assert not rs.fold_staged_copy(live.parent)
    assert live.read_bytes() == before and rs.db_path(live.parent).exists()
    assert [j["id"] for j in cj.load_jobs()] == [K] and _table(live, "job_retired")


def test_replace_names_a_lost_job_beside_a_blank_map_entry(live):
    """Accounting for the blank entry does not account for the job the file no longer lists at all."""
    _write(live, _definition(J), _definition(K))
    cj._runtime_mirror_file().write_bytes(live.read_bytes())
    live.write_text(json.dumps({"jobs": {J: _definition(J), "x": {}}}))
    with pytest.raises(RuntimeError, match=K):
        cj.save_jobs([_definition(J)], replace=True, removed_ids=["x"])


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
def test_list_with_junk_gives_a_removed_job_no_runtime_back(live, monkeypatch, mode, definitions_only):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    ran = {"last_run_at": "2026-01-01T00:00:00Z"}
    _write(live, _definition(J, **ran), _definition(K, **ran))
    cj.load_jobs()
    cj.remove_job(J)
    _write(live, _definition(J, **ran), _definition(K, **ran), "junk")
    assert [j["id"] for j in cj.load_jobs()] == [K]
    cj.maybe_flush_runtime_mirror(force=True)
    assert rs.read_all(live.parent) == {K: ran}


def test_list_entry_that_is_no_object_stays_in_the_file(live):
    live.write_text(json.dumps([_definition(J), "junk"]))
    before = live.read_bytes()
    assert [j["id"] for j in cj.load_jobs()] == [J]
    assert live.read_bytes() == before


@pytest.mark.parametrize("raw", ["{", '{"jobs": "bad"}'])
@pytest.mark.parametrize("local", [False, True])
def test_replace_keeps_a_supplied_job_whose_override_is_unreadable(live, caplog, raw, local):
    """af3275a8022b"""
    if local:
        cj.save_jobs([_definition(J), _definition(K)])
    jid = K if local else J
    _tear_pause(live, jid)
    cj.maybe_flush_runtime_mirror(force=True)
    live.write_text(raw)
    cj.save_jobs([_definition(jid, prompt="supplied")], replace=True, removed_ids=[J] if local else [])
    assert [(j["id"], j["prompt"]) for j in cj.load_jobs()] == [(jid, "supplied")]
    assert any("ignored" in r.message and jid in r.getMessage() for r in caplog.records)


def test_replace_shows_every_job_as_supplied(live):
    cj.save_jobs([_definition(J), _definition(K), _definition("gone")])
    cj.pause_job(J)
    cj.remove_job(K)
    live.write_text("{")
    supplied = [_definition(J), _definition(K, prompt="back")]
    cj.save_jobs(supplied, replace=True, removed_ids=["gone"])
    assert cj.load_jobs() == supplied


@pytest.mark.parametrize("raw", [None, "{", "[]", '{"jobs": "bad"}', '["junk"]'])
@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
def test_replace_accounts_for_every_job(live, monkeypatch, mode, definitions_only, hidden, raw):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    cj.save_jobs([_definition(J, last_run_at="2026-01-01T00:00:00Z"), _definition(K)])
    older = json.dumps({"jobs": [_definition(J, prompt="older"), _definition(K)]})
    if hidden:
        _tear_pause(live)
    cj.maybe_flush_runtime_mirror(force=True)
    if raw:
        live.write_text(raw)
    before = _snapshot(live)
    if definitions_only == "0" and raw in ("{", '{"jobs": "bad"}'):  # no mirror: a job that never ran is unknown
        with pytest.raises(RuntimeError, match="Repair it first"):
            cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
        assert _snapshot(live) == before
        return
    with pytest.raises(RuntimeError, match=f"{J}.*neither"):
        cj.save_jobs([_definition(K)], replace=True)
    with pytest.raises(RuntimeError, match=f"{J}.*both"):
        cj.save_jobs([_definition(J), _definition(K)], replace=True, removed_ids=[J])
    assert _snapshot(live) == before
    cj.save_jobs([_definition(K)], replace=True, removed_ids=[J, "unknown"])
    live.write_text(older)
    assert [j["id"] for j in cj.load_jobs()] == [K]
    assert [r[0] for r in _table(live, "job_retired")] == [J] and J not in rs.read_all(live.parent)
    assert cj.clear_retired_job(J, by="ace", why="w")
    if hidden:  # still never run through a pause nobody can read
        assert cj.get_job(J) is None
        with rs.transaction(live.parent) as conn:
            conn.execute("DELETE FROM job_override")
    # Without the file and the mirror no definition was left to keep: the older file's is the only one.
    assert cj.get_job(J)["prompt"] == ("older" if raw and definitions_only == "0" else "do it")


@pytest.mark.parametrize("raw", ["{", '{"jobs": null}'])
def test_replace_refuses_when_nothing_says_which_jobs_there_were(live, raw):
    live.write_text(raw)
    with pytest.raises(RuntimeError, match="Repair it first"):
        cj.save_jobs([_definition(K)], replace=True)
    assert live.read_text() == raw
    live.unlink()
    cj.save_jobs([_definition(K)], replace=True)
    assert cj.load_jobs() == [_definition(K)]


@pytest.mark.parametrize("mode,refusal", [("0", "degraded lock"), ("only", "degraded lock"),
                                          ("only", "unaccounted"), ("both", "unaccounted")])
def test_refused_replace_spends_no_draft_key(live, monkeypatch, mode, refusal):
    """ec82f558b82d"""
    from cron import job_definition
    _mode(monkeypatch, mode)
    fields = {"schedule": "every 5m", "prompt": "hello", "name": "draft", "paused": True}
    draft = job_definition.create_paused_draft("key", **fields)["id"]
    with monkeypatch.context() as m, pytest.raises(RuntimeError):
        if refusal == "degraded lock":
            m.setattr(cj, "_acquire_flock", lambda fd, timeout: False)
        cj.save_jobs([_definition(K)], replace=True, removed_ids=[draft])
    assert not list(live.parent.glob(".retired-draft-*"))
    cj.save_jobs([_definition(K)], replace=True, removed_ids=[draft, J])
    with pytest.raises(job_definition.PausedDraftConflict):
        job_definition.create_paused_draft("key", **fields)


def test_replace_brings_back_a_removed_job_whose_override_is_unreadable(live, caplog):
    cj.pause_job(J)
    cj.remove_job(J)
    _tear_pause(live)
    live.write_text("{")
    cj.save_jobs([_definition(J)], replace=True)
    assert cj.load_jobs() == [_definition(J)]
    assert any("ignored" in r.message and J in r.getMessage() for r in caplog.records)


def test_replace_drops_only_the_override_that_conflicts(live):
    cj.save_jobs([_definition(J, model="model-b")])
    cj.pause_job(J)
    live.write_text("{")
    supplied = [_definition(J, model="model-b")]
    cj.save_jobs(supplied, replace=True)
    assert cj.load_jobs() == supplied
    with rs.connect(live.parent) as conn:
        assert list(rs.read_records(conn).overrides[J]) == ["route"]


@pytest.mark.parametrize("raw", ["{", '{"jobs": []}'])
def test_replace_refuses_when_a_local_definition_is_unreadable(live, raw):
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, 'torn', '1')", (K,))
    cj.maybe_flush_runtime_mirror(force=True)
    live.write_text(raw)
    before = _records(live)
    with pytest.raises(RuntimeError, match=K):
        cj.save_jobs([_definition(J)], replace=True)
    assert (live.read_text(), _records(live)) == (raw, before)
    cj.save_jobs([_definition(J), _definition(K)], replace=True)
    assert cj.load_jobs() == [_definition(J), _definition(K)]


def test_stray_unreadable_override_does_not_block_a_replace(live):
    _tear_pause(live, "stray")
    cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
    assert cj.load_jobs() == [_definition(K)]


@pytest.mark.parametrize("mode", ["only", "both"])
def test_repair_adopts_the_runtime_of_a_hidden_job(live, monkeypatch, mode):
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    _tear_pause(live)
    ran = {"last_run_at": "2026-01-01T00:00:00Z"}
    live.write_text(json.dumps({"jobs": {J: _definition(J, **ran)}}))
    assert cj.load_jobs() == []
    with rs.connect(live.parent) as conn:
        assert rs.read_row(conn, J) == ran


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
def test_repair_keeps_the_runtime_of_a_hidden_job_only_the_mirror_has(live, monkeypatch, mode, definitions_only):
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    ran = {"last_run_at": "2026-01-01T00:00:00Z"}
    _tear_pause(live)
    live.write_text(json.dumps({"jobs": {J: _definition(J)}}))
    cj._runtime_mirror_file().write_text(json.dumps({"jobs": [_definition(J, **ran)]}))
    cj.load_jobs()
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.connect(live.parent) as conn:
        assert rs.read_row(conn, J) == ran


def test_replace_keeps_the_file_definition_over_an_unreadable_local_one(live):
    """582011c9ae48: an unreadable local definition does not hide the job jobs.json defines."""
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, 'torn', '1')", (J,))
    assert [j["id"] for j in cj.load_jobs()] == [J]
    cj.save_jobs([], replace=True, removed_ids=[J])
    assert cj.load_jobs() == [] and cj.clear_retired_job(J, by="ace", why="w")
    assert cj.load_jobs() == [_definition(J)]


def test_kill_before_the_rename_keeps_runtime_when_no_record_changes(live, tmp_path, monkeypatch):
    """b27069fd460c: the publish marker precedes the rename, so it must not commit the pruned rows."""
    ran = {"last_run_at": "2026-01-01T00:00:00Z"}

    def seed(home):
        (home / "cron").mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        (home / "cron/jobs.json").write_text(json.dumps({"jobs": [_definition(J)]}))
        cj.update_job(J, ran)

    def observe(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        shown = cj.load_jobs()
        assert [j["last_run_at"] for j in shown] in ([], [ran["last_run_at"]])
        return "old" if shown else "new"

    seen = _kill_at_every_step(tmp_path, "only", "1", "prune", [], [J], seed, observe)
    assert seen == sorted(seen, reverse=True) and seen.count("old") >= 2 and seen[-1] == "new"


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
@pytest.mark.parametrize("op", ["replace", "repair"])
def test_kill_at_every_step_leaves_the_old_or_the_new_jobs(live, tmp_path, monkeypatch, mode, definitions_only, op):
    """a514ce450c34: a local job the replacement omits outlives every kill before jobs.json is replaced."""
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    supplied = [_definition(J, prompt="new"), _definition("fresh")]
    corrupt = json.dumps({"jobs": {J: _definition(J)}}) if op == "repair" else (
        "{" if definitions_only == "1" else "[]")

    def seed(home):
        (home / "cron").mkdir(parents=True)
        (home / "cron/jobs.json").write_text(json.dumps({"jobs": [_definition(J)]}))
        monkeypatch.setenv("HERMES_HOME", str(home))
        with rs.transaction(home / "cron") as conn:
            for jid in (K, "omitted"):
                conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                             (jid, json.dumps(_definition(jid))))
        cj.pause_job(J)
        cj.maybe_flush_runtime_mirror(force=True)
        (home / "cron/jobs.json").write_text(corrupt)

    def observe(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        path = home / "cron/jobs.json"
        if op == "replace" and path.read_text() == corrupt:  # not replaced: with its file fixed, the old store is all there
            path.write_text(json.dumps({"jobs": [_definition(J)]}))
            assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True, "omitted": True}
            return "old"
        shown = {j["id"]: (j["prompt"], j["enabled"]) for j in cj.load_jobs()}
        assert shown == ({J: ("new", True), "fresh": ("do it", True)} if op == "replace" else
                         {J: ("do it", False), K: ("do it", True), "omitted": ("do it", True)})
        if op == "replace":
            assert {r[0] for r in _table(path, "job_retired")} == {K, "omitted"}
            assert cj.clear_retired_job(K, by="ace", why="w") and cj.get_job(K)["prompt"] == "do it"
        return "new"

    seen = _kill_at_every_step(tmp_path, mode, definitions_only, op, supplied, [K, "omitted"], seed, observe)
    assert seen[-1] == "new" and len(seen) > 1
    if op == "replace":  # both sides of the rename were hit, in order
        assert seen == sorted(seen, reverse=True) and seen.count("old") >= 2 and seen.count("new") >= 2


@pytest.mark.parametrize("raw,ids", [
    ([_definition(J)], [J]), ({"jobs": {J: _definition(J), "torn-entry": "junk"}}, [J]),
    ({"jobs": "bad"}, []), ({"jobs": [_definition(J), "junk"]}, [J])])
def test_switch_off_repairs_the_file_as_before(live, monkeypatch, raw, ids):
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "0")
    live.write_text(json.dumps(raw))
    expected = [_definition(i) for i in ids]
    assert cj.load_jobs() == expected
    assert live.read_text() == json.dumps({"jobs": expected}, indent=2)
    cj.save_jobs([_definition(K)], replace=True)
    assert live.read_text() == json.dumps({"jobs": [_definition(K)]}, indent=2)
    assert _records(live) == [[], [], []]


@pytest.mark.parametrize("definitions_only", ["0", "1"])
@pytest.mark.parametrize("edit", [{"prompt": "changed"}, {"last_run_at": "2026-02-01T00:00:00Z"}])
def test_both_keeps_the_file_definition_of_a_quarantined_job(live, monkeypatch, definitions_only, edit):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "both")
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
        assert conn.execute("SELECT reason FROM job_retired").fetchall() == [("finished",)]
        assert not rs.read_row(conn, J)
    assert bool(json.loads(live.read_text())["jobs"]) != local
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "both")
    assert not cj.load_jobs() and not _file(live)
    assert len(_table(live, "job_local")) == (not local), "kept only when it leaves jobs.json: the last copy here"


@pytest.mark.parametrize("staged", [True, False])
def test_local_prevents_database_retirement(live, staged):
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')",
                     (K, json.dumps(_definition(K))))
    if staged:
        assert rs.fold_staged_copy(live.parent) and set(_file(live)) == {J, K}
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
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", value)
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
    with rs.transaction(path.parent) as conn:
        conn.execute("DELETE FROM mirror_state WHERE k GLOB 'occ:*'")  # the fields decide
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
    if missing and then == "both":  # a mode with records on never takes a lost file for an empty store
        with pytest.raises(RuntimeError, match=J):
            cj.load_jobs()
        _write(live, _definition(J))
        missing = False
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
    _retire(live, (J, "2026-12-24T10:00:00Z"))
    assert _due(live) == {J, K}  # an older one nobody had seen: it was decided before the clear
    _retire(live, (J, "2036-12-26T10:00:00Z"))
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
    after = live.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns), "nothing left to fold: no rewrite"


def test_fold_keeps_a_local_definition_nobody_can_read(live, monkeypatch):
    """fc94cd4ebee2: the readable override of the same job is folded without it."""
    cj.pause_job(J, reason="r")
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, '{bad', '1')", (J,))
    _mode(monkeypatch, "0")
    assert _due(live) == set() and not _file(live)[J]["enabled"] and not _table(live, "job_override")
    assert [r[0] for r in _table(live, "job_local")] == [J]
    assert cj.resume_job(J) and _due(live) == {J}
    assert cj.remove_job(J) and _due(live) == set() and cj.get_job(J) is None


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


@pytest.mark.parametrize("cleared", [False, True])
def test_retirement_keeps_the_file_definition_over_an_older_local_one(live, cleared):
    """186bff7fc533 at 4fbf3c56044f: job_local is left by an earlier clear, or by a job created here."""
    if cleared:
        _retire(live, (K, "2026-12-25T10:00:00Z"))
        _write(live, _definition(J), _definition(K))
        assert cj.clear_retired_job(K, by="ace", why="w")
    else:
        cj.save_jobs([_definition(J), _definition(K)])
    assert len(_table(live, "job_local")) == 1
    _write(live, _definition(J), _definition(K, prompt="newer"))
    cj.maybe_flush_runtime_mirror(force=True)
    _write(live, _definition(J))
    _retire(live, (K, "2036-12-26T10:00:00Z"))
    assert cj.get_job(K) is None and cj.clear_retired_job(K, by="ace", why="w")
    assert cj.get_job(K)["prompt"] == "newer"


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


@pytest.mark.parametrize("mode,definitions_only", [("only", "1"), ("both", "1"), ("both", "0")])
@pytest.mark.parametrize("inline", [False, True])
def test_repair_records_a_new_retirement_and_revives_no_runtime(live, monkeypatch, mode, definitions_only, inline):
    """The repair writes the hidden jobs back too: a retired one stays without a runtime row."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    ran = {"last_run_at": "2026-01-01T00:00:00Z"}
    cj._runtime_mirror_file().write_text(json.dumps({"jobs": [_definition(J, **ran), _definition(K, **ran)]}))
    live.write_text(json.dumps({"jobs": {J: _definition(J, **(ran if inline else {})), K: _definition(K)}}))
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert [j["id"] for j in cj.load_jobs()] == [K]
    assert set(_file(live)) == ({K} if mode == "both" else {J, K}) and len(_table(live, "job_retired")) == 1
    assert rs.read_all(live.parent) == {K: ran}
    cj.clear_retired_job(J, by="ace", why="w")
    assert {j["id"]: j.get("last_run_at") for j in cj.load_jobs()} == {J: None, K: ran["last_run_at"]}


def test_refused_repair_records_no_retirement(live):
    live.write_text(json.dumps({"jobs": {J: _definition(J), "torn-entry": "junk"}}))
    before = live.read_bytes()
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    with pytest.raises(RuntimeError, match="torn-entry"):
        cj.load_jobs()
    assert live.read_bytes() == before and not _table(live, "job_retired")


@pytest.mark.parametrize("value", ["both", "only"])
@pytest.mark.parametrize("raw", [None, "{"])
def test_replace_takes_new_retirements_in_first(live, monkeypatch, value, raw):
    """As if a load had run before it: a supplied job shows, an omitted one keeps its last definition."""
    _mode(monkeypatch, value)
    _write(live, _definition(J), _definition(K, prompt="last"))
    cj.mark_job_run(K, True)
    cj.maybe_flush_runtime_mirror(force=True)
    _retire(live, *[(jid, "2026-12-25T10:00:00Z") for jid in (J, K)])
    if raw:
        live.write_text(raw)
    cj.save_jobs([_definition(J, prompt="supplied")], replace=True)
    assert [(j["id"], j["prompt"]) for j in cj.load_jobs()] == [(J, "supplied")]
    assert cj.clear_retired_job(K, by="ace", why="w")
    assert cj.get_job(K)["prompt"] == "last"


LAYOUTS = [("only", "1"), ("both", "1"), ("both", "0")]


@pytest.mark.parametrize("mode,definitions_only", LAYOUTS)
def test_clear_with_nothing_to_restore_raises_and_the_retirement_stands(live, monkeypatch, mode, definitions_only):
    """a4c80b9bad50: the clear succeeded, and an older jobs.json then brought the old runtime back."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    older = json.dumps({"jobs": [_definition(J, last_run_at="2026-12-01T00:00:00Z", repeat={"times": 5, "completed": 4})]})
    cj._runtime_mirror_file().unlink(missing_ok=True)
    _write(live)
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert cj.load_jobs() == []
    before = _records(live), live.read_bytes()
    with pytest.raises(RuntimeError, match=f"no definition of job {J} is left here, it is only in git"):
        cj.clear_retired_job(J, by="ace", why="w")
    assert (_records(live), live.read_bytes()) == before
    live.write_text(older)
    assert cj.load_jobs() == [] and J not in rs.read_all(live.parent)
    live.write_text(older)
    assert cj.clear_retired_job(J, by="ace", why="w")
    assert cj.get_job(J)["repeat"] == {"times": 5} and not cj.get_job(J).get("last_run_at")


@pytest.mark.parametrize("mode,definitions_only", LAYOUTS)
@pytest.mark.parametrize("in_file", [True, False])
def test_retired_job_with_a_lone_surrogate_stops_no_load(live, monkeypatch, mode, definitions_only, in_file):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    bad = _definition(J, prompt="\ud800")
    if in_file:
        _write(live, bad, _definition(K))
    else:
        cj._runtime_mirror_file().write_text(json.dumps({"jobs": [bad, _definition(K)]}))
        _write(live, _definition(K))
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    assert _due(live) == {K} and len(_table(live, "job_retired")) == 1
    if definitions_only == "1" or in_file:
        assert cj.clear_retired_job(J, by="ace", why="w") and cj.get_job(J)["prompt"] == "\ud800"
        assert _due(live) == {J, K}


def test_job_with_a_lone_surrogate_does_not_stop_the_fold(live, monkeypatch):
    _write(live, _definition(J, prompt="\ud800"), _definition(K))
    cj.pause_job(K)
    _mode(monkeypatch, "0")
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: True, K: False}
    assert _file(live)[J]["prompt"] == "\ud800" and not _table(live, "job_override") and _due(live) == {J}
    before = live.read_bytes()
    with pytest.raises(UnicodeEncodeError):  # nothing left over: such a save fails as it always did in this mode
        cj.resume_job(K)
    assert live.read_bytes() == before


@pytest.mark.parametrize("mode,definitions_only", LAYOUTS)
@pytest.mark.parametrize("then", ["0", "1"])
@pytest.mark.parametrize("how", ["api", "pr"])
def test_back_to_0_a_retired_job_still_listed_stays_out(live, monkeypatch, mode, definitions_only, then, how):
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, mode)
    _write(live, _definition(J, last_run_at="2026-12-01T00:00:00Z"), _definition(K))
    listing = live.read_bytes()
    if how == "api":
        cj.remove_job(J)
    else:
        _retire(live, (J, "2026-12-25T10:00:00Z"))
        cj.load_jobs()
    live.write_bytes(listing)
    _mode(monkeypatch, "0")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", then)
    for _ in range(2):
        assert _due(live) == {K} and cj.get_job(J) is None and not cj.claim_job_for_fire(J)
        assert set(_file(live)) == {K} and J not in rs.read_all(live.parent)
        live.write_bytes(listing)
    assert cj._cached_definition(K)[1] == _definition(K)  # every other job keeps the single-job path
    assert cj.clear_retired_job(J, by="ace", why="w") and _due(live) == {J, K}


@pytest.mark.parametrize("mode", ["only", "both"])
@pytest.mark.parametrize("how", ["retire", "replace"])
@pytest.mark.parametrize("listed", [False, True])
def test_local_edit_the_mirror_missed_is_the_last_definition(live, monkeypatch, mode, how, listed):
    """186bff7fc533: a kill between the save and the flush leaves the mirror one edit behind."""
    _mode(monkeypatch, mode)
    cj.save_jobs([_definition(J), _definition(K)])
    if listed:  # a PR changed it since: the local copy is older than the file
        _write(live, _definition(J), _definition(K, name="by PR"))
    cj.maybe_flush_runtime_mirror(force=True)
    with monkeypatch.context() as m:
        m.setattr(cj, "_mirror_after_section", lambda: None)
        cj.update_job(K, {"prompt": "newer"})
    assert "newer" not in cj._runtime_mirror_file().read_text()
    if how == "retire":
        _write(live, _definition(J))
        _retire(live, (K, "2026-12-25T10:00:00Z"))
        assert _due(live) == {J}
    else:
        live.write_text("{")
        cj.save_jobs([_definition(J)], replace=True, removed_ids=[K])
    assert cj.clear_retired_job(K, by="ace", why="w")
    assert (cj.get_job(K)["prompt"], cj.get_job(K)["name"]) == ("newer", "by PR" if listed else "name-k")


def test_kill_at_the_journal_line_leaves_the_step_to_be_done_again(live, monkeypatch):
    from cron import lifecycle_journal

    def die(*args, **kwargs):
        raise KeyboardInterrupt
    _retire(live, (J, "2026-12-25T10:00:00Z"))
    for step in (cj.load_jobs, lambda: cj.clear_retired_job(J, by="ace", why="w")):
        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(lifecycle_journal, "_append", die)
            step()
        assert step() is not None
    lines = [json.loads(line)["event"] for line in live.with_name("lifecycle.jsonl").read_text().splitlines()]
    assert lines == ["removed", "created"] and cj.get_job(J)


@pytest.mark.parametrize("mode,definitions_only", [("0", "0"), ("0", "1"), ("both", "0"), ("both", "1")])
def test_finished_job_put_back_in_the_file_can_be_cleared(live, monkeypatch, mode, definitions_only):
    """f5f07fde187d: what the refusal tells people to do works, also after a load took the job out again."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    with rs.transaction(live.parent) as conn:
        conn.execute("INSERT INTO job_retired(job_id, name, actor, at, reason) VALUES (?, 'k', 'x', '1', 'finished')", (K,))
    _mode(monkeypatch, mode)
    with pytest.raises(RuntimeError, match="only in git"):
        cj.clear_retired_job(K, by="ace", why="w")
    for prompt in ("old", "put back"):  # 3ea3fa630b44: the last one counts, not the first
        _write(live, _definition(J), _definition(K, prompt=prompt))
        assert _due(live) == {J} and K not in _file(live)
    assert cj.clear_retired_job(K, by="ace", why="w") == ["1"]
    assert _due(live) == {J, K} and cj.get_job(K)["prompt"] == "put back"


def test_file_replaced_during_the_fold_is_not_overwritten(live, monkeypatch):
    """307dd01bc6c4: the next load folds into the new file."""
    _write(live, _definition(J), _definition(K, prompt="old"))
    cj.pause_job(J, reason="r")
    _mode(monkeypatch, "0")
    real = cj._show_records

    def replaced(*args):
        monkeypatch.setattr(cj, "_show_records", real)
        _write(live, _definition(J), _definition(K, prompt="newer"))
        return real(*args)
    monkeypatch.setattr(cj, "_show_records", replaced)
    cj.load_jobs()
    assert _file(live)[K]["prompt"] == "newer"
    assert _due(live) == {K} and not _file(live)[J]["enabled"] and _file(live)[K]["prompt"] == "newer"


def _replace_after(monkeypatch, step, path, *jobs):
    """Another program (a git checkout) puts *jobs* in place of jobs.json right after the next *step*."""
    real = getattr(cj, step)

    def stepped(*args, **kwargs):
        monkeypatch.setattr(cj, step, real)
        out = real(*args, **kwargs)
        new = path.with_name("checkout.tmp")
        _write(new, *jobs)
        new.replace(path)
        return out
    monkeypatch.setattr(cj, step, stepped)


@pytest.mark.parametrize("definitions_only", ["0", "1"])
@pytest.mark.parametrize("then", ["both", "0"])
def test_file_replaced_while_the_fold_stages_is_not_overwritten(live, monkeypatch, then, definitions_only):
    """9b19071855a2"""
    _write(live, _definition(J), _definition(K, prompt="old"))
    cj.pause_job(J, reason="r")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, then)
    _replace_after(monkeypatch, "_stage_jobs_payload", live, _definition(J), _definition(K, prompt="newer"))
    loaded = {j["id"]: j for j in cj.load_jobs()}
    assert not loaded[J]["enabled"] and loaded[K]["prompt"] == "newer" and not list(live.parent.glob(".jobs_*"))
    assert _due(live) == {K} and not _file(live)[J]["enabled"] and _file(live)[K]["prompt"] == "newer"


@pytest.mark.parametrize("definitions_only", ["0", "1"])
def test_file_replaced_after_the_fold_published_keeps_the_records(live, monkeypatch, definitions_only):
    """1d5a48e3b1a8: the pause and the local job stay until a file shows them."""
    cj.pause_job(J, reason="r")
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, "0")
    _replace_after(monkeypatch, "_publish_jobs_json", live, _definition(J))
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True}
    assert _due(live) == {K} and not _file(live)[J]["enabled"] and K in _file(live)
    assert not _table(live, "job_override") and not _table(live, "job_local")


@pytest.mark.parametrize("step", ["_stage_jobs_payload", "_publish_jobs_json"])
def test_file_replaced_during_the_fold_of_a_mirror_flush_drops_the_omitted_job(live, monkeypatch, step):
    """58d436b0cac4: the flush writes what its load returned, so that must be the new file's jobs."""
    _write(live, _definition(J), _definition(K))
    cj.pause_job(J, reason="r")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "0")
    _mode(monkeypatch, "0")
    rs.write_rows(live.parent, {J: {"last_status": "ok"}})
    _replace_after(monkeypatch, step, live, _definition(J))
    cj.maybe_flush_runtime_mirror(force=True)
    assert _file(live).keys() == {J} and not _file(live)[J]["enabled"] and _due(live) == set()


@pytest.mark.parametrize("step", ["_show_records", "_stage_jobs_payload"])
def test_file_replaced_during_the_repair_of_a_mirror_flush_drops_the_omitted_job(live, monkeypatch, step):
    """b7225c81d0c8: the same for a load whose repair met the new file, before or while it staged."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "0")
    _mode(monkeypatch, "both")
    rs.write_rows(live.parent, {J: {"last_status": "ok"}})
    live.write_text(json.dumps([_definition(J), _definition(K)]))
    _replace_after(monkeypatch, step, live, _definition(J, prompt="newer"))
    cj.maybe_flush_runtime_mirror(force=True)
    assert _file(live).keys() == {J} and _file(live)[J]["prompt"] == "newer" and _due(live) == {J}


def test_file_replaced_during_a_clear_or_a_repair_is_not_overwritten(live, monkeypatch):
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    cj.remove_job(K)
    _write(live, _definition(J), _definition(K, prompt="older"))
    newer = [_definition(J, prompt="newer"), _definition(K, prompt="older")]
    _replace_after(monkeypatch, "_stage_jobs_payload", live, *newer)
    with pytest.raises(RuntimeError, match="replaced during the clear"):
        cj.clear_retired_job(K, by="ace", why="w")
    assert _file(live)[J]["prompt"] == "newer" and _due(live) == {J}
    assert cj.clear_retired_job(K, by="ace", why="w") and cj.get_job(K)["prompt"] == "do it"
    live.write_text(json.dumps([_definition(J), _definition(K)]))
    _replace_after(monkeypatch, "_stage_jobs_payload", live, *newer)
    cj.load_jobs()
    assert _file(live)[J]["prompt"] == "newer"


def _refuse_renames_onto(monkeypatch, path, code):
    """Every rename onto *path* fails with *code*, so a write publishes by copy; returns the refused sources."""
    real, refused = os.replace, []

    def replace(src, dst, *args, **kwargs):
        if os.path.realpath(dst) == os.path.realpath(path):
            refused.append(src)
            raise OSError(code, os.strerror(code))
        return real(src, dst, *args, **kwargs)
    monkeypatch.setattr(os, "replace", replace)
    return refused


@pytest.mark.parametrize("definitions_only", ["0", "1"])
@pytest.mark.parametrize("code", [errno.EBUSY, errno.EXDEV])
def test_records_fold_when_jobs_json_is_published_by_copy(live, monkeypatch, code, definitions_only):
    """7109b0eba010: a copy keeps jobs.json's inode, which read as another file; the fold never ended."""
    cj.pause_job(J, reason="r")
    assert _table(live, "job_override")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    _mode(monkeypatch, "0")
    refused = _refuse_renames_onto(monkeypatch, live, code)
    assert not cj.get_job(J)["enabled"] and len(refused) == 1
    assert not _table(live, "job_override") and not _file(live)[J]["enabled"]
    cj.resume_job(J)
    assert cj.get_job(J)["enabled"] and _file(live)[J]["enabled"]
    with rs.connect(live.parent) as conn:  # the same identity certifies the mirror
        assert cj._known_mirror_stamp(conn) == cj._mirror_stamp(live)


def test_file_replaced_during_a_copy_publish_keeps_the_records(live, monkeypatch):
    """1d5a48e3b1a8 for a copy: the file that took the path is not taken for the one the fold wrote."""
    cj.pause_job(J, reason="r")
    _mode(monkeypatch, "0")
    refused = _refuse_renames_onto(monkeypatch, live, errno.EBUSY)
    real, held = shutil.copyfile, []

    def copied(src, dst):
        real(src, dst)
        if not held:
            held.append(_table(live, "job_override"))
            _write(live.with_name("checkout.tmp"), _definition(J, prompt="newer"))
            os.rename(live.with_name("checkout.tmp"), live)
    monkeypatch.setattr(shutil, "copyfile", copied)
    fold = rs.fold_records
    folded = []
    monkeypatch.setattr(rs, "fold_records", lambda *a: (folded.append(_file(live)[J]["enabled"]), fold(*a)))
    job = cj.get_job(J)
    assert held[0] and len(refused) == 2 and folded == [False], "folded only once the file showed the pause"
    assert not job["enabled"] and job["prompt"] == _file(live)[J]["prompt"] == "newer"


def _replace_during_two_folds(live, monkeypatch):
    """jobs.json is replaced while the load stages its fold, and again while the reread stages its own;
    only the second new file omits K."""
    _write(live, _definition(J), _definition(K))
    cj.pause_job(J, reason="r")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "0")
    _mode(monkeypatch, "0")
    rs.write_rows(live.parent, {J: {"last_status": "ok"}})
    real, files = cj._stage_jobs_payload, [[_definition(J), _definition(K)], [_definition(J, prompt="second")]]

    def stage(*args, **kwargs):
        out = real(*args, **kwargs)
        if files:
            _write(live.with_name("checkout.tmp"), *files.pop(0))
            live.with_name("checkout.tmp").replace(live)
        return out
    monkeypatch.setattr(cj, "_stage_jobs_payload", stage)
    return files


def test_file_replaced_twice_within_one_load_keeps_the_pause(live, monkeypatch):
    """521e95f39205: this load answers from the first new file; the second one stays and gets the pause."""
    files = _replace_during_two_folds(live, monkeypatch)
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True} and not files
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False}
    assert _file(live).keys() == {J} and not _file(live)[J]["enabled"] and _file(live)[J]["prompt"] == "second"


@pytest.mark.xfail(strict=True, reason="521e95f39205: a load starts over once only, so the flush saves the first new file")
def test_file_replaced_twice_within_one_mirror_flush_drops_the_omitted_job(live, monkeypatch):
    _replace_during_two_folds(live, monkeypatch)
    cj.maybe_flush_runtime_mirror(force=True)
    assert _file(live).keys() == {J}


def test_losing_local_text_with_a_lone_surrogate_is_journalled(live, monkeypatch):
    """fa770bc3d811: without a failed write, no text is lost."""
    cj.save_jobs([*cj.load_jobs(), _definition(K, prompt="local \ud800 é")])
    _write(live, _definition(J), _definition(K, prompt="file"))
    _mode(monkeypatch, "0")
    assert cj.get_job(K)["prompt"] == "file" and not _table(live, "job_local")
    lines = [json.loads(line) for line in live.with_name("edits.jsonl").read_text().splitlines()]
    assert [rec["fields"]["prompt"]["from"] for rec in lines if "prompt" in rec["fields"]] == ["local \ud800 é"]


def test_failed_journal_write_never_drops_the_file_version(live, monkeypatch):
    """d90e08f8763a: only the losing local text is lost with the journal line."""
    from cron import lifecycle_journal
    cj.save_jobs([*cj.load_jobs(), _definition(K, prompt="local")])
    cj.pause_job(K, reason="r")
    _write(live, _definition(J), _definition(K, prompt="file"))
    _mode(monkeypatch, "0")

    def full(path):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(lifecycle_journal, "_journal_lock", full)
        assert cj.get_job(K)["prompt"] == "file"
    assert not live.with_name("edits.jsonl").exists() and not _table(live, "job_local")
    assert _file(live)[K]["prompt"] == "file" and _file(live)[K]["paused_reason"] == "r"
    assert cj.get_job(K)["prompt"] == "file" and _due(live) == {J}


@pytest.mark.parametrize("definitions_only", ["0", "1"])
def test_mode_0_repairs_a_damaged_file_and_then_folds(live, monkeypatch, definitions_only):
    cj.save_jobs([_definition(J), _definition(K), _definition("gone")])
    cj.pause_job(J)
    cj.remove_job("gone")
    _mode(monkeypatch, "0")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    live.write_text(json.dumps({"jobs": {J: _definition(J), "gone": _definition("gone"), "x": "junk"}}))
    for _ in range(2):
        assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True}
    assert {jid: j["enabled"] for jid, j in _file(live).items()} == {J: False, K: True}
    assert not _table(live, "job_override") and [r[0] for r in _table(live, "job_local")] == ["gone"]


# --- export: refuse or carry the records (D5 C1.4) ---

def _finished(live, monkeypatch):
    """The scheduler's own cleanup of a one-shot that ran."""
    done = _definition(K, schedule={"kind": "once"}, repeat={"times": 1, "completed": 1}, enabled=False,
                       state="completed", last_run_at="2020-01-01T00:00:00Z")
    _write(live, _definition(J), done)
    cj.get_due_jobs()
    assert _table(live, "job_retired")[0][3] == "finished"


_unshown = lambda live, monkeypatch: cj.pause_job(J)  # noqa: E731
_unreadable = lambda live, monkeypatch: _tear_pause(live)  # noqa: E731


def _removed(live, monkeypatch):
    _write(live, _definition(J), _definition(K))
    _mode(monkeypatch, "both")
    cj.pause_job(J)
    cj.remove_job(K)


def _cleared(live, monkeypatch):
    _removed(live, monkeypatch)
    cj.clear_retired_job(K, by="ace", why="w")


def _orphan_override(live, monkeypatch):
    _write(live, _definition(J), _definition(K))
    _mode(monkeypatch, "both")
    cj.pause_job(K)
    _write(live, _definition(J))
    live.with_name("jobs.runtime.json").unlink(missing_ok=True)


def _other_local_text(live, monkeypatch):
    _mode(monkeypatch, "both")
    cj.save_jobs([_definition(J), _definition(K)])
    _write(live, _definition(J), _definition(K, prompt="from the PR"))


@pytest.mark.parametrize("make,retire,drop_orphans", [
    (_unshown, False, False), (_unshown, True, False), (_unshown, True, True),
    (_unreadable, False, False), (_unreadable, True, True),
    (_removed, True, False), (_cleared, True, False), (_orphan_override, True, False),
    (_other_local_text, True, False), (_other_local_text, True, True)])
def test_refused_export_changes_nothing(live, monkeypatch, make, retire, drop_orphans):
    cj.mark_job_run(J, True)
    make(live, monkeypatch)
    before = _snapshot(live)
    assert before[1] and any(before[2])
    monkeypatch.setattr(cj, "_mirror_after_section", lambda: None)  # what the export itself writes
    with pytest.raises(cj.RuntimeRetireRefused):
        cj.export_runtime_to_json(retire=retire, drop_orphans=drop_orphans)
    assert _snapshot(live) == before


@pytest.mark.parametrize("make", [_removed, _orphan_override, _unreadable])
def test_refused_staged_fold_changes_nothing(live, monkeypatch, make):
    make(live, monkeypatch)
    before = _snapshot(live)
    with pytest.raises(rs.RetiredJobsNotPortable, match=K) if make is _removed else contextlib.nullcontext():
        assert not rs.fold_staged_copy(live.parent)
    assert _snapshot(live) == before


@pytest.mark.parametrize("mode", ["only", "both", "0"])
@pytest.mark.parametrize("staged", [True, False])
def test_finished_retirement_never_blocks_an_export(live, monkeypatch, mode, staged):
    """225eaa0039e5: every one-shot the scheduler cleans up leaves one. The export takes the job out of a
    jobs.json that still lists it, or it would run again once the database that hides it is gone."""
    _finished(live, monkeypatch)
    _mode(monkeypatch, mode)
    cj.load_jobs()
    assert set(_file(live)) == ({J, K} if mode == "only" else {J})
    if staged:
        assert rs.fold_staged_copy(live.parent)
    else:
        cj.export_runtime_to_json(retire=False)
        assert [j["id"] for j in cj.load_jobs()] == [J] and _table(live, "job_retired")
        cj.export_runtime_to_json(retire=True)
    assert set(_file(live)) == {J} and not rs.db_path(live.parent).exists()
    _mode(monkeypatch, "0")
    assert [j["id"] for j in cj.load_jobs()] == [J]


def test_export_carries_what_the_file_shows_and_drops_its_records(live, monkeypatch):
    _mode(monkeypatch, "both")
    made = cj.create_job(prompt="x", schedule="every 5m", name="m", provider="prov-a", model="model-a")["id"]
    cj.update_job(made, {"prompt": "y"})
    cj.pause_job(made, reason="hold")
    cj.mark_job_run(J, True)
    want = {j["id"]: j for j in cj.load_jobs()}
    assert _table(live, "job_local") and _table(live, "job_override")
    cj.export_runtime_to_json(retire=True)
    assert not rs.db_path(live.parent).exists()
    _mode(monkeypatch, "0")
    got = {j["id"]: j for j in cj.load_jobs()}
    assert got == {jid: {k: v for k, v in j.items() if k != rs.STALE_KEY} for jid, j in want.items()}
    assert got[made]["prompt"] == "y" and got[made]["enabled"] is False and got[J]["last_run_at"]


@pytest.mark.parametrize("change", ["override", "local", "retired"])
def test_record_changed_during_the_export_is_kept(live, monkeypatch, change):
    """0dc0dab89345: another process with a degraded lock and CRON_DEGRADED_LOCK_WRITES=proceed."""
    _mode(monkeypatch, "both")
    cj.save_jobs([_definition(J), _definition(K)])
    cj.pause_job(J)
    cj.resume_job(J)
    real = cj._retire_runtime_rows

    def sibling_first(conn, folded):
        sql, args = {
            "override": ("UPDATE job_override SET value_json=?", ['{"enabled": false, "state": "paused"}']),
            "local": ("UPDATE job_local SET definition_json=?", [json.dumps(_definition(K, prompt="sibling"))]),
            "retired": ("INSERT INTO job_retired(job_id, at) VALUES (?, '1')", [J])}[change]
        conn.execute(sql, args)
        return real(conn, folded)
    monkeypatch.setattr(cj, "_retire_runtime_rows", sibling_first)
    with pytest.raises(cj.RuntimeRetireRefused, match="changed while exporting"):
        cj.export_runtime_to_json(retire=True)
    if change == "local":
        assert json.loads(_table(live, "job_local")[0][1])["prompt"] == "sibling"
    else:
        cj._defs_cache.clear()
        assert not (cj.get_job(J) or {}).get("enabled")


@pytest.mark.parametrize("cleared", [False, True])
def test_discarded_retirements_do_not_come_back(live, monkeypatch, cleared):
    """83bf41b6b8de"""
    _write(live, _definition(J), _definition(K))
    _mode(monkeypatch, "both")
    _retire(live, (K, "2026-12-25T10:00:00Z"))
    assert [j["id"] for j in cj.load_jobs()] == [J]
    if cleared:  # a2e8c16b9b13: without the clear, the entry still listed would retire K again
        cj.clear_retired_job(K, by="ace", why="w")
        before = _snapshot(live)
        with pytest.raises(cj.RuntimeRetireRefused, match=f"still lists job.*{K}"):
            cj.export_runtime_to_json(retire=True, drop_orphans=True)
        assert _snapshot(live) == before
        _retire(live)
    cj.export_runtime_to_json(retire=True, drop_orphans=True)
    for mode in ("0", "both"):
        _mode(monkeypatch, mode)
        assert {j["id"] for j in cj.load_jobs()} == ({J, K} if cleared else {J})
        assert mode == "both" or not _table(live, "job_retired")


def test_retire_keeps_the_clear_of_a_finished_oneshot_that_is_listed(live, monkeypatch):
    """62ce4db8a715: someone put it back, and an older retired.json entry names it."""
    _finished(live, monkeypatch)
    _write(live, _definition(J), _definition(K))
    cj.clear_retired_job(K, by="ace", why="w")
    _retire(live, (K, "2026-12-25T10:00:00Z"))
    _mode(monkeypatch, "both")
    assert {j["id"] for j in cj.load_jobs()} == {J, K}
    before = _snapshot(live)
    with pytest.raises(cj.RuntimeRetireRefused, match=f"still lists job.*{K}"):
        cj.export_runtime_to_json(retire=True)
    assert _snapshot(live) == before and {j["id"] for j in cj.load_jobs()} == {J, K}


def test_json_kill_switch_without_a_file_shows_the_local_jobs(live, monkeypatch):
    """7b4ff7475cee: as mode 0 does in sqlite mode; an explicit export stays strict."""
    cj.pause_job(J, reason="r")
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    live.unlink()
    _mode(monkeypatch, "0")
    with pytest.raises(RuntimeError, match="is missing"):
        cj.export_runtime_to_json(retire=True)
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    for _ in range(3):
        assert [j["id"] for j in cj.load_jobs()] == [K] and set(_file(live)) == {K}
    _write(live, _definition(J), _definition(K))  # the override waited for its definition
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True}


@pytest.mark.parametrize("mode", ["both", "only"])
def test_json_kill_switch_records_a_new_retirement_before_the_fold(live, monkeypatch, mode):
    """6ab9486c51a4: the fold dropped the database, and json mode never reads retired.json."""
    _mode(monkeypatch, mode)
    _write(live, _definition(J), _definition(K))
    cj.mark_job_run(K, True)
    _retire(live, (K, "2036-12-25T10:00:00Z"))
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    for _ in range(3):
        assert [j["id"] for j in cj.load_jobs()] == [J]
    assert set(_file(live)) == {J} and _table(live, "job_retired")


@pytest.mark.parametrize("switch", ["json", "sqlite"])
@pytest.mark.parametrize("mode", ["both", "only", "0"])
@pytest.mark.parametrize("drop_orphans", [False, True])
def test_retire_refuses_an_entry_no_load_has_recorded(live, monkeypatch, switch, mode, drop_orphans):
    """8eca8db58de5: the job ran again, as nothing reads retired.json once the database is gone. Mode ``0`` runs it."""
    cj.mark_job_run(J, True)
    _retire(live, (J, "2036-12-25T10:00:00Z"))
    _mode(monkeypatch, mode)
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", switch)
    before = _snapshot(live)
    with contextlib.nullcontext() if mode == "0" else pytest.raises(cj.RuntimeRetireRefused, match=f"{J}.*load"):
        cj.export_runtime_to_json(retire=True, drop_orphans=drop_orphans)
    assert mode == "0" or _snapshot(live) == before


@pytest.mark.parametrize("mode", ["both", "only"])
def test_json_kill_switch_sees_an_entry_added_after_the_fold(live, monkeypatch, mode):
    """83a5073824e3: the remembered fold covered jobs.json and the database, not retired.json."""
    _mode(monkeypatch, mode)
    _write(live, _definition(J), _definition(K))
    _retire(live, (K, "2036-12-25T10:00:00Z"))
    cj.load_jobs()
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    for _ in range(3):
        assert [j["id"] for j in cj.load_jobs()] == [J]
    assert cj._kill_switch_orphans_only()
    _retire(live, (K, "2036-12-25T10:00:00Z"), (J, "2036-12-25T10:00:00Z"))
    for _ in range(3):
        assert cj.load_jobs() == []


@pytest.mark.parametrize("table", rs._RECORD_TABLES)
def test_staged_fold_refuses_a_database_with_a_record_table_missing(live, monkeypatch, table):
    """912db70cca46: without job_retired the fold dropped the other records unread."""
    _mode(monkeypatch, "only")
    cj.pause_job(J)
    with rs.connect(live.parent) as conn:
        conn.execute(f"DROP TABLE {table}")
    file = live.read_bytes()
    assert not rs.fold_staged_copy(live.parent)
    assert live.read_bytes() == file and rs.db_path(live.parent).exists()


@pytest.mark.parametrize("mode", ["both", "only"])
def test_json_kill_switch_folds_in_a_record_mode(live, monkeypatch, mode):
    """7b4ff7475cee: the switch left ``only`` set, and every load raised."""
    cj.save_jobs([*cj.load_jobs(), _definition(K)])
    cj.pause_job(J, reason="hold")
    assert set(_file(live)) == {J}
    _mode(monkeypatch, mode)
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    for _ in range(3):
        assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {J: False, K: True}
    assert {jid: j["enabled"] for jid, j in _file(live).items()} == {J: False, K: True}
    assert not rs.db_path(live.parent).exists(), "folded, then retired"
    cj.resume_job(J)
    assert cj.get_job(J)["enabled"] is True


@pytest.mark.parametrize("mode", ["0", "both", "only"])
@pytest.mark.parametrize("make", [_unshown, _removed, _cleared, _finished, _unreadable])
def test_json_kill_switch_with_records_keeps_every_job_as_it_was(live, monkeypatch, make, mode):
    make(live, monkeypatch)
    cj.mark_job_run(J, True)
    want = {j["id"]: (j["enabled"], j.get("last_run_at")) for j in cj.load_jobs()}
    _mode(monkeypatch, mode)
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    for _ in range(3):
        assert {j["id"]: (j["enabled"], j.get("last_run_at")) for j in cj.load_jobs()} == want
    if make is _unshown:
        assert not rs.db_path(live.parent).exists(), "folded, then retired"
    if make is _removed:  # its retirement stays, and still hides an older copy
        _write(live, *_file(live).values(), _definition(K))
        assert set(want) == {j["id"] for j in cj.load_jobs()} == {J}
    if make in (_removed, _cleared):  # an edit in json mode is not undone by a record left behind
        cj.resume_job(J)
        assert cj.get_job(J)["enabled"] is True

@pytest.mark.parametrize("multiplex", [True, False])
def test_foreign_only_without_definitions_is_off(live, tmp_path, monkeypatch, caplog, multiplex):
    from cron import env_settings
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    other = tmp_path / "profiles/p"
    other.mkdir(parents=True)
    (other / ".env").write_text("HERMES_CRON_OVERRIDES=only\n")
    monkeypatch.setattr(env_settings, "is_multiplex_active", lambda: multiplex)
    token = set_hermes_home_override(other)
    try:
        with cj.use_cron_store(other):
            assert [rs.overrides_mode() for _ in range(2)] == ["0", "0"]
            assert not rs.definitions_only()
    finally:
        reset_hermes_home_override(token)
    assert sum("HERMES_CRON_DEFINITIONS_ONLY" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("op", ["full", "json", "remove"])
@pytest.mark.parametrize("mode", ["only", "both"])
def test_kill_at_each_restore_or_remove_write(live, tmp_path, monkeypatch, op, mode):
    from cron import store_pair

    _mode(monkeypatch, mode)

    def seed(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        (home / "cron").mkdir(parents=True)
        _write(home / "cron/jobs.json", _definition(J), _definition(K))
        cj.mark_job_run(J, True)
        if op == "full":
            store_pair.capture(home, home / "backup")
            cj.remove_job(J)
        elif op == "json":
            cj.pause_job(J)
            (home / "backup").mkdir()
            _write(home / "backup/jobs.json", _definition(K))

    def observe(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        job = cj.get_job(J)
        if op == "full":
            assert job is None
        elif op == "json":
            assert job is None or not job["enabled"]
            if job is not None:
                assert _table(home / "cron/jobs.json", "job_override")
        else:
            assert job is None or job["last_run_at"]
        return job is None

    assert _kill_at_every_step(tmp_path, mode, "1", op, [], [J], seed, observe)[-1]

@pytest.mark.parametrize("mode", ["only", "both"])
def test_interrupt_after_each_remove_write_keeps_history(live, monkeypatch, mode):
    _mode(monkeypatch, mode)
    real, rename = rs.transaction, cj.atomic_replace
    for at in range(1, 25):
        jid = f"job-{at}"
        home = live.parent.parent / jid
        monkeypatch.setenv("HERMES_HOME", str(home))
        (home / "cron").mkdir(parents=True)
        _write(home / "cron/jobs.json", _definition(jid))
        cj.mark_job_run(jid, True)
        cj.maybe_flush_runtime_mirror(force=True)
        before = cj.get_job(jid)["last_run_at"]
        step = 0

        def interrupt():
            nonlocal step
            step += 1
            if step == at:
                raise KeyboardInterrupt

        @contextlib.contextmanager
        def transaction(path):
            with real(path) as conn:
                yield conn
            interrupt()

        def publish(*args, **kwargs):
            result = rename(*args, **kwargs)
            interrupt()
            return result

        with monkeypatch.context() as m:
            m.setattr(rs, "transaction", transaction)
            m.setattr(cj, "atomic_replace", publish)
            try:
                assert cj.remove_job(jid)
            except KeyboardInterrupt:
                pass
        with rs.connect(home / "cron") as conn:
            if jid not in rs.read_records(conn).standing:
                assert rs.read_row(conn, jid), at
        job = cj.get_job(jid)
        assert job is None or job.get("last_run_at") == before, at
        if step < at:
            assert job is None
            return
    pytest.fail("remove never finished")

@pytest.mark.parametrize("leg", ["full", "json", "remove", "cleared", "off"])
def test_restore_pending_retirement(live, tmp_path, monkeypatch, leg):
    from cron import store_pair

    snap = tmp_path / "backup"
    _write(live, _definition(J), _definition(K))
    cj.mark_job_run(K, True)
    if leg != "cleared":
        store_pair.capture(tmp_path, snap)
    with monkeypatch.context() as m:
        def stop(*args):
            raise KeyboardInterrupt
        m.setattr(rs, "apply_pending", stop)
        with pytest.raises(KeyboardInterrupt):
            cj.save_jobs([_definition(K)], replace=True, removed_ids=[J])
    assert list(_file(live)) == [K] and not _table(live, "job_retired")
    if leg == "cleared":
        store_pair.capture(tmp_path, snap)
        assert cj.clear_retired_job(J, by="operator", why="restore service") and cj.get_job(J)
    if leg == "remove":
        store_pair.remove(tmp_path)
    if leg in ("json", "off"):
        (snap / rs.DB_NAME).unlink()
        if leg == "off":
            assert not cj.get_job(J)
            _mode(monkeypatch, "0")
    store_pair.restore(snap, tmp_path)
    assert bool(cj.get_job(J)) == (leg == "cleared")
    assert len(_table(live, "job_retired")) == 1


@pytest.mark.parametrize("op", ["json", "full"])
def test_restore_kill_preserves_mirror_history(live, tmp_path, monkeypatch, op):
    def seed(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        (home / "cron").mkdir(parents=True)
        _write(home / "cron/jobs.json", _definition(J))
        cj.mark_job_run(J, True)
        cj.maybe_flush_runtime_mirror(force=True)
        with rs.transaction(home / "cron") as conn:
            conn.execute("DELETE FROM job_runtime")
        (home / "backup").mkdir()
        if op == "full":
            with rs.transaction(home / "backup"):
                pass
        _write(home / "backup/jobs.json", _definition(J if op == "full" else K, prompt="snapshot"))

    def observe(home):
        monkeypatch.setenv("HERMES_HOME", str(home))
        job, = cj.load_jobs()
        assert bool(job.get("last_run_at")) == (job["prompt"] != "snapshot")
        return job["prompt"]

    assert _kill_at_every_step(tmp_path, "only", "1", op, [], [], seed, observe)[-1] == "snapshot"


def test_foreign_template_cannot_fold_records(live, tmp_path, monkeypatch):
    monkeypatch.delenv("CRON_RECORD_MODE", raising=False)
    (tmp_path / ".env").write_text("HERMES_CRON_OVERRIDES=${CRON_RECORD_MODE:-only}\n"
                                   "HERMES_CRON_DEFINITIONS_ONLY=1\n")
    cj.pause_job(J)
    before = live.read_bytes(), _table(live, "job_override")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "other"))
    monkeypatch.delenv("HERMES_CRON_OVERRIDES")
    with cj.use_cron_store(tmp_path), pytest.raises(rs.OverridesModeRefused):
        cj.load_jobs()
    assert (live.read_bytes(), _table(live, "job_override")) == before
