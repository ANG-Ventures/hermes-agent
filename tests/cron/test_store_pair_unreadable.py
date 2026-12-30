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


# A load takes a BLOB key, so a restore does too; only an entry a load cannot apply is left out.
@pytest.mark.parametrize("key, fields", [("CAST(x'ff' AS TEXT)", "{}"), ("x'ff'", "{}"), ("x'61'", "{}"), ("x''", "{}"),
                                         ("x''", "{bad")], ids=["not_utf8", "blob", "ascii_blob", "empty", "empty_bad"])
@pytest.mark.parametrize("column", ["gen", "job_id"])
@pytest.mark.parametrize("leg", ["restore", "json_only", "db_failed", "backup_too", "remove"])
def test_a_staged_entry_with_an_odd_key_leaves_the_others_alone(home, tmp_path, caplog, leg, column, key, fields):
    jid, snap = _job(), tmp_path / "snap"
    cj.maybe_flush_runtime_mirror(force=True)  # a json-only copy has the counts
    if leg != "backup_too":
        store_pair.capture(home, snap)
    gen, job_id = (key, "'b'") if column == "gen" else ("'torn'", key)
    add = "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES "
    _sql(home, f"{add} ({gen}, {job_id}, '{fields}', 1.0, 1.0)")
    _sql(home, f"{add} ('torn', ?, ?, 1.0, 1.0)", (jid, _row(home, jid, **{"repeat.completed": 7})))
    if leg == "backup_too":
        store_pair.capture(home, snap)
    if leg in ("json_only", "db_failed"):
        (snap / "runtime_state.db").unlink()
    if leg == "remove":
        store_pair.remove(home)
    else:
        store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert ("left out the unreadable staged row" in caplog.text) == ("CAST" in key or fields == "{bad")
    want = {"remove": [], "restore": [1], "json_only": [1]}.get(leg, [7])
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == want


def _killed_before_the_rename(monkeypatch, snap, home):
    def killed(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(store_pair, "_publish_jobs", killed)
        m.setattr(store_pair, "_roll_back", lambda *_a, **_k: None)
        with pytest.raises(KeyboardInterrupt):
            store_pair.restore(snap, home)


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

    _killed_before_the_rename(monkeypatch, tmp_path / "snap", home)
    with pytest.raises((ValueError, sqlite3.Error)):
        cj.load_jobs()
    assert _sql(home, "SELECT CAST(fields AS BLOB), typeof(fields) FROM pending_runtime WHERE gen='torn'") \
        == [(text, "text")]
    store_pair.restore(tmp_path / "snap", home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1]
    assert _sql(home, "SELECT count(*) FROM pending_runtime") == [(0,)]


@pytest.mark.parametrize("column", ["fields", "job_id", "base"])
@pytest.mark.parametrize("commit", ["published", "named"])
def test_a_utf16_snapshot_does_not_make_an_unreadable_entry_readable(home, tmp_path, monkeypatch, commit, column):
    jid, jobs, snap = _job(), home / "cron/jobs.json", tmp_path / "snap"
    store_pair.capture(home, snap)
    with contextlib.closing(sqlite3.connect(snap / "runtime_state.db")) as con:
        script = "\n".join(con.iterdump())
    (snap / "runtime_state.db").unlink()
    with contextlib.closing(sqlite3.connect(snap / "runtime_state.db")) as con:
        con.execute("PRAGMA encoding='UTF-16le'")
        con.executescript(script)
    # Not UTF-8; a UTF-16 database replaces the bad byte, and the rest is valid.
    entry = {"job_id": jid.encode(), "fields": _row(home, jid, **{"repeat.completed": 7}).encode(), "base": b"{}"}
    entry[column] = b'{"last_error":"\xff"}'
    _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, base, staged_at, published_at) VALUES"
               " ('torn', CAST(? AS TEXT), CAST(? AS TEXT), CAST(? AS TEXT), 1.0, ?)",
         (entry["job_id"], entry["fields"], entry["base"], 1.0 if commit == "published" else None))
    if commit == "named":
        jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))
    _killed_before_the_rename(monkeypatch, snap, home)
    with pytest.raises((ValueError, sqlite3.Error)):
        cj.load_jobs()
    store_pair.restore(snap, home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1]
    assert _sql(home, "SELECT count(*) FROM pending_runtime") == [(0,)]


@pytest.mark.parametrize("odd", ["gen", "empty_gen", "fields"])
def test_a_kill_does_not_replay_an_older_blob_save_over_a_newer_one(home, tmp_path, monkeypatch, odd):
    jid = _job()
    store_pair.capture(home, tmp_path / "snap")
    old = _row(home, jid, **{"repeat.completed": 5})
    gen = {"gen": b"a", "empty_gen": b"", "fields": "old"}[odd]
    for entry in ((gen, jid, old.encode("utf-16") if odd == "fields" else old, 1.0, 1.0),
                  ("new", jid, _row(home, jid, **{"repeat.completed": 7}), 2.0, 2.0)):
        _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES (?,?,?,?,?)", entry)
    _killed_before_the_rename(monkeypatch, tmp_path / "snap", home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [7]


def test_a_blob_save_committed_in_the_backup_waits_for_the_rename(home, tmp_path, monkeypatch):
    jid, snap = _job(), tmp_path / "snap"
    _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES (x'', ?, ?, 1.0, 1.0)",
         (jid, _row(home, jid, **{"repeat.completed": 7})))
    store_pair.capture(home, snap)
    _sql(home, "DELETE FROM pending_runtime")
    _killed_before_the_rename(monkeypatch, snap, home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1]
    store_pair.restore(snap, home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [7]


def test_a_staged_time_a_load_cannot_read_does_not_come_back_with_a_restore(home, tmp_path):
    jid, snap = _job(), tmp_path / "snap"
    _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, staged_at) VALUES ('torn', ?, '{}', 'bad')", (jid,))
    store_pair.capture(home, snap)
    store_pair.restore(snap, home)
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1]


@pytest.mark.parametrize("records", [None, "{}", "{bad"], ids=["rows_only", "records", "bad_records"])
@pytest.mark.parametrize("leg", ["db_failed", "backup_too"])
def test_the_commit_marker_of_a_dropped_entry_still_counts_for_its_save(home, tmp_path, leg, records):
    jid, snap = _job(), tmp_path / "snap"
    if leg == "db_failed":
        store_pair.capture(home, snap)
        (snap / "runtime_state.db").unlink()
    entries = [("b", "{bad", 1.0), (jid, _row(home, jid, **{"repeat.completed": 7}), None)]
    if records:  # only jobs.json commits a save with record changes
        entries.insert(1, ("", records, None))
    for entry in entries:
        _sql(home, "INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES ('g',?,?,1.0,?)",
             entry)
    if leg == "backup_too":
        store_pair.capture(home, snap)
    store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [1 if records else 7]
