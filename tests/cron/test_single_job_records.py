"""A single-job save with cron records on builds that one job from the cached jobs.json, its records and its row: it
never loads the whole store under ``.jobs.lock`` (370 ms against 4 ms on the live store, t_a78a0072), and it sees
exactly what a full load shows."""
import json

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from tests.cron.test_override_records import _definition

FILE, REPINNED, MOVED, LOCAL, LOCAL_REPINNED = "ffffffffffff", "rrrrrrrrrrrr", "mmmmmmmmmmmm", "llllllllllll", "pppppppppppp"
EVERY = (FILE, REPINNED, MOVED, LOCAL, LOCAL_REPINNED)


def _override(conn, jid, group, value, digest):
    conn.execute('INSERT OR REPLACE INTO job_override(job_id, "group", value_json, at, base_digest) VALUES (?,?,?,?,?)',
                 (jid, group, json.dumps(value), "2026-10-02T00:00:00+00:00", digest))


@pytest.fixture(params=["only", "both"])
def store(tmp_path, monkeypatch, request):
    """One job of each kind, each with a runtime row; the definition cache is warm."""
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", request.param)
    path = tmp_path / "cron/jobs.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"jobs": [_definition(j) for j in (FILE, REPINNED, MOVED)]}))
    route = {"model": "model-z", "provider": "prov-z", "base_url": None}
    with rs.transaction(path.parent) as conn:
        _override(conn, REPINNED, "route", route, rs.group_digest(_definition(REPINNED), "route"))
        _override(conn, MOVED, "route", route, "made against another definition")
        _override(conn, LOCAL_REPINNED, "route", route, rs.group_digest(_definition(LOCAL_REPINNED), "route"))
        rs.keep_definitions(conn, {j: _definition(j) for j in (LOCAL, LOCAL_REPINNED)}, "test")
        rs.upsert_rows(conn, {j: {"last_status": "error", "failure_streak": 2} for j in EVERY})
    cj.load_jobs()
    cj.maybe_flush_runtime_mirror(force=True)
    return path


def _no_full_load(monkeypatch):
    def refuse(**_):
        raise AssertionError("the whole store was loaded for one job")
    monkeypatch.setattr(cj, "load_jobs", refuse)


@pytest.mark.parametrize("jid", EVERY)
def test_a_run_is_recorded_without_loading_the_store(store, monkeypatch, jid):
    before = store.read_bytes()
    with monkeypatch.context() as patch:
        _no_full_load(patch)
        assert cj.mark_job_run(jid, True)
    assert store.read_bytes() == before
    job = next(j for j in cj.load_jobs() if j["id"] == jid)
    assert (job["last_status"], job["failure_streak"]) == ("ok", 0)
    assert job["model"] == ("model-a" if jid in (FILE, LOCAL) else "model-z")


def test_the_one_job_view_is_the_one_a_full_load_shows(store):
    loaded = {j["id"]: j for j in cj.load_jobs()}
    assert {jid: cj._fast_job_view(jid) for jid in EVERY} == {jid: (True, loaded[jid]) for jid in EVERY}


def test_a_pause_another_process_recorded_counts_at_once(store):
    assert cj._fast_job_view(FILE)[1]["enabled"] is True
    with rs.transaction(store.parent) as conn:
        _override(conn, FILE, "pause", {"enabled": False, "state": "paused"}, rs.group_digest(_definition(FILE), "pause"))
    assert cj._fast_job_view(FILE)[1]["enabled"] is False


@pytest.mark.parametrize("how", ["recorded", "listed", "unreadable"])
def test_a_job_a_load_hides_takes_no_run(store, how):
    if how == "listed":
        store.with_name("retired.json").write_text(json.dumps([{"id": FILE, "retired_at": "2026-10-03T00:00:00Z"}]))
    with rs.transaction(store.parent) as conn:
        if how == "recorded":
            conn.execute("INSERT INTO job_retired(job_id, at) VALUES (?, '2026-10-03')", (FILE,))
        elif how == "unreadable":
            conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                         "VALUES (?, 'pause', 'broken', '1', 'old')", (FILE,))
    assert not cj.mark_job_run(FILE, True)
    assert cj.mark_job_run(REPINNED, True)


def test_a_job_without_a_row_still_gets_the_runtime_of_the_mirror(store):
    with rs.transaction(store.parent) as conn:
        conn.execute("DELETE FROM job_runtime WHERE job_id=?", (FILE,))
    assert cj.mark_job_run(FILE, False, "boom")
    assert cj.get_job(FILE)["failure_streak"] == 3


def test_a_one_shot_the_scheduler_finished_keeps_no_definition(store):
    once = _definition("oooooooooooo", schedule={"kind": "once", "run_at": "2026-10-01T00:00:00+00:00"},
                       repeat={"times": 1})
    with rs.transaction(store.parent) as conn:
        rs.keep_definitions(conn, {once["id"]: once}, "test")
        rs.upsert_rows(conn, {once["id"]: {rs.REPEAT_COMPLETED: 1}})
    assert cj.claim_dispatch(once["id"]) is False
    with rs.connect(store.parent) as conn:
        assert conn.execute("SELECT reason FROM job_retired WHERE job_id=?", (once["id"],)).fetchall() == [("finished",)]
        assert not conn.execute("SELECT 1 FROM job_local WHERE job_id=?", (once["id"],)).fetchall()
