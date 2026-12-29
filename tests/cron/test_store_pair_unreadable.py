"""A restore or removal beside a staged entry nobody can read: its key can be the unreadable part, and a kill
before the new jobs.json is in place must leave a store a load still refuses (t_46c826ad)."""

import contextlib
import json
import sqlite3

import pytest

from cron import jobs as cj
from cron import store_pair


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    h = tmp_path / "home"
    (h / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    monkeypatch.delenv("HERMES_CRON_MIRROR_INTERVAL_S", raising=False)
    return h


def _job():
    jid = cj.create_job(prompt="p", schedule="every 5m", name="a", repeat=100)["id"]
    cj.mark_job_run(jid, True)
    return jid


def _sql(home, sql, args=()):
    with contextlib.closing(sqlite3.connect(home / "cron/runtime_state.db")) as con:
        found = con.execute(sql, args).fetchall()
        con.commit()
        return found


def _row(home, jid, **changes):
    return json.dumps({**json.loads(_sql(home, "SELECT fields FROM job_runtime WHERE job_id=?", (jid,))[0][0]),
                       **changes})


@pytest.mark.parametrize("key", ["CAST(x'ff' AS TEXT)", "x'ff'", "x'61'"], ids=["not_utf8", "blob", "ascii_blob"])
@pytest.mark.parametrize("column", ["gen", "job_id"])
@pytest.mark.parametrize("leg", ["restore", "json_only", "db_failed", "backup_too", "remove"])
def test_a_staged_entry_with_an_unreadable_key_is_dropped_alone(home, tmp_path, caplog, leg, column, key):
    jid, snap = _job(), tmp_path / "snap"
    cj.maybe_flush_runtime_mirror(force=True)  # a json-only copy has the counts
    if leg != "backup_too":
        store_pair.capture(home, snap)
    gen, job_id = (key, "'b'") if column == "gen" else ("'torn'", key)
    add = "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES "
    _sql(home, f"{add} ({gen}, {job_id}, '{{}}', 1.0, 1.0)")
    _sql(home, f"{add} ('torn', ?, ?, 1.0, 1.0)", (jid, _row(home, jid, **{"repeat.completed": 7})))
    if leg == "backup_too":
        store_pair.capture(home, snap)
    if leg in ("json_only", "db_failed"):
        (snap / "runtime_state.db").unlink()
    if leg == "remove":
        store_pair.remove(home)
    else:
        store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert "left out the unreadable staged row" in caplog.text
    want = {"remove": [], "restore": [1], "json_only": [1]}.get(leg, [7])
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == want


# json.loads takes the second one as bytes, though SQLite cannot return it as text.
@pytest.mark.parametrize("text", [b"{bad", '{"last_error":"\xff"}'.encode("utf-16-le")], ids=["bad", "utf16"])
@pytest.mark.parametrize("commit", ["published", "named", "both"])
def test_a_full_restore_killed_before_the_rename_leaves_a_store_a_load_refuses(home, tmp_path, monkeypatch, commit,
                                                                              text):
    jid, jobs = _job(), home / "cron/jobs.json"
    store_pair.capture(home, tmp_path / "snap")
    _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at)"
               " VALUES ('torn', ?, CAST(? AS TEXT), 1.0, ?)", (jid, text, None if commit == "named" else 1.0))
    if commit != "published":
        jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))

    def killed(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(store_pair, "_publish_jobs", killed)
        m.setattr(store_pair, "_roll_back", lambda *_a, **_k: None)
        with pytest.raises(KeyboardInterrupt):
            store_pair.restore(tmp_path / "snap", home)
    with pytest.raises((ValueError, sqlite3.Error)):
        cj.load_jobs()
    assert _sql(home, "SELECT CAST(fields AS BLOB), typeof(fields) FROM pending_runtime WHERE gen='torn'") \
        == [(text, "text")]
    store_pair.restore(tmp_path / "snap", home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1]
    assert _sql(home, "SELECT count(*) FROM pending_runtime") == [(0,)]
