"""With cron records on, a load that refuses leaves the store as it found it and names every job it could read.

Every combination of a jobs.json, a jobs.runtime.json and a database below is one store on disk; each is loaded in all
three record modes."""
import contextlib
import functools
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from cron import traceless_db

RAN = {"next_run_at": "2099-01-01T00:00:00+00:00", "last_run_at": "2026-01-01T00:00:00+00:00"}
MODES = [("only", "1"), ("both", "1"), ("both", "0")]


def _job(jid, **over):
    return {"id": jid, "name": jid, "prompt": "do it", "schedule": {"kind": "interval", "minutes": 5},
            "repeat": {"times": None}, "enabled": True, "state": "scheduled", **over}


A, B = _job("job-a", **RAN), _job("job-b")  # job-b never ran
AB = {"job-a", "job-b"}


def _text(value):
    return json.dumps(value).encode()


# name -> (bytes, the ids a reader of the file gets)
JOBS_FILES = {
    "intact": (_text({"jobs": [A, B]}), AB),
    "never-run": (_text({"jobs": [B]}), {"job-b"}),
    "names-a-save": (_text({"jobs": [A, B], "runtime_gen": "g"}), AB),
    "truncated": (_text({"jobs": [A, B]})[:-40], set()),
    "missing": (None, set()),
    "empty-list": (_text({"jobs": []}), set()),
    "bare-list": (_text([A, B]), AB),
    "jobs-is-text": (_text({"jobs": "bad"}), set()),
    "number": (b"5", set()),
    "duplicate-ids": (_text({"jobs": [A, B, A]}), AB),
    "map": (_text({"jobs": {"job-a": A, "job-b": B}}), AB),
    "map-with-junk": (_text({"jobs": {"job-a": A, "job-b": "junk"}}), AB),
}
MIRRORS = {
    "none": (None, set()),
    "agrees": (_text({"jobs": [A, B]}), AB),
    "other-job": (_text({"jobs": [A, _job("mirror-job", **RAN)]}), {"job-a", "mirror-job"}),
    "truncated": (_text({"jobs": [A, B]})[:-40], set()),
    "map": (_text({"jobs": {"mirror-job": _job("mirror-job")}}), {"mirror-job"}),
}


def _row(conn, jid):
    conn.execute("INSERT INTO job_runtime VALUES (?, ?, NULL, NULL, 1)", (jid, json.dumps(RAN)))


def _local(conn, jid):
    conn.execute("INSERT INTO job_local(job_id, definition_json, at) VALUES (?, ?, '1')", (jid, json.dumps(_job(jid))))


def _staged(conn, gen, jid, fields, published=None):
    conn.execute("INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at) VALUES (?, ?, ?, 1, ?)",
                 (gen, jid, fields, published))


def _torn_pause(conn, jid):
    conn.execute('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) '
                 "VALUES (?, 'pause', 'torn', '1', 'old')", (jid,))


# name -> (what the database says, its ids, those of them that an accepted load does not return)
CONTENTS = {
    "row": (lambda c: (_row(c, "job-a"), _row(c, "row-job")), {"job-a", "row-job"}, set()),
    "row-not-utf8": (lambda c: (_row(c, "row-job"), c.execute(
        "INSERT INTO job_runtime VALUES ('job-a', CAST(X'FF' AS TEXT), NULL, NULL, 1)")), {"job-a", "row-job"}, set()),
    "known-row": (lambda c: _row(c, "job-a"), {"job-a"}, set()),
    "local": (lambda c: _local(c, "local-job"), {"local-job"}, set()),
    "unreadable-pause": (lambda c: _torn_pause(c, "job-b"), {"job-b"}, {"job-b"}),
    "removed": (lambda c: (_local(c, "job-b"), c.execute("INSERT INTO job_retired(job_id, at) VALUES ('job-b', '1')")),
                {"job-b"}, {"job-b"}),
    "save-not-finished": (lambda c: _staged(c, "g", "staged-job", json.dumps(RAN)), {"staged-job"}, {"staged-job"}),
    "save-unreadable": (lambda c: (_row(c, "job-a"), _staged(c, "h", "staged-job", "torn", 1)),
                        {"job-a", "staged-job"}, {"staged-job"}),
}
LAYOUTS = ("rollback", "wal", "wal-log-left", "wal-log-and-index-left")
OLD_SCHEMA = """CREATE TABLE job_runtime(job_id TEXT PRIMARY KEY, fields TEXT NOT NULL, fire_claim_owner TEXT,
                run_claim_owner TEXT, updated_at REAL NOT NULL);
                CREATE TABLE pending_runtime(gen TEXT, job_id TEXT, fields TEXT, PRIMARY KEY(gen, job_id));"""


def _database(folder: Path, content, layout, schema=rs._SCHEMA):
    """``{suffix: bytes}`` of a database no process has open; the ``-left`` layouts are what a killed one leaves."""
    folder.mkdir()
    path = folder / "db"
    conn = sqlite3.connect(path, isolation_level=None)
    if layout != "rollback":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(schema)
    content(conn)
    if "left" not in layout:
        conn.close()
    files = {f.name[2:]: f.read_bytes() for f in folder.iterdir()}
    conn.close()
    if layout == "wal-log-left":
        del files["-shm"]
    return files


GROUPS = (*CONTENTS, "other")


def _databases(folder: Path, group):
    """name -> (files, ids, those an accepted load does not return)"""
    folder.mkdir()
    if group != "other":
        content, ids, unlisted = CONTENTS[group]
        return {f"{group}/{layout}": (_database(folder / layout, content, layout), ids, unlisted) for layout in LAYOUTS}
    row, ids, _ = CONTENTS["row"]
    whole = _database(folder / "whole", row, "rollback")[""]
    return {"none": ({}, set(), set()),
            "old-schema": (_database(folder / "old", row, "wal", OLD_SCHEMA), ids, set()),
            "garbage": ({"": b"not a database" * 30}, set(), set()),
            "truncated": ({"": whole[:5000]}, set(), set())}


def _stores(folder: Path, groups=GROUPS):
    """``(name, files, ids that can be read, those of them an accepted load does not return)``"""
    folder.mkdir()
    for group in groups:
        for db_name, (database, db_ids, unlisted) in _databases(folder / group, group).items():
            for file_name, (jobs, file_ids) in JOBS_FILES.items():
                for mirror_name, (mirror, mirror_ids) in MIRRORS.items():
                    files = {rs.DB_NAME + end: data for end, data in database.items()}
                    files |= {name: data for name, data in (("jobs.json", jobs), (rs.RUNTIME_MIRROR_NAME, mirror))
                              if data is not None}
                    yield (f"jobs.json {file_name}, mirror {mirror_name}, database {db_name}", files,
                           file_ids | mirror_ids | db_ids, unlisted)


def _everything(home: Path):
    """Every path under *home*, with the bytes of the files."""
    return {str(p.relative_to(home)): p.read_bytes() if p.is_file() else None for p in home.rglob("*")}


@pytest.fixture
def records_on(monkeypatch):
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    # Asked once per home, and this file has thousands: 15 ms each on a host with many mounts.
    monkeypatch.setattr("hermes_platform.host.runtime._container_files_present", lambda: False)

    def switch(home, mode="only", definitions_only="1"):
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
        monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    return switch


def _write(home: Path, files):
    (home / "cron").mkdir(parents=True)
    for name, data in files.items():
        (home / "cron" / name).write_bytes(data)


@pytest.mark.parametrize("mode,definitions_only", MODES)
@pytest.mark.parametrize("group", GROUPS)
def test_refused_load_changes_nothing_and_names_every_job(tmp_path, records_on, monkeypatch, group, mode,
                                                          definitions_only):
    """2,160 stores in each of the three modes, 6,480 loads. No exception for the lock file, the -wal or the -shm:
    what was not there before is not there after. Only ids a parser can get count, so none from a truncated file."""
    monkeypatch.setattr(cj.logger, "disabled", True)
    touched, unnamed, lost, refused, loaded = [], [], [], 0, 0
    for n, (name, files, ids, unlisted) in enumerate(_stores(tmp_path / "databases", [group])):
        home = tmp_path / str(n)
        _write(home, files)
        records_on(home, mode, definitions_only)
        before = _everything(home)
        try:
            jobs = cj.load_jobs()
        except RuntimeError as exc:
            refused += 1
            after = _everything(home)
            if after != before:
                touched.append((name, [k for k in before.keys() | after.keys() if before.get(k, 0) != after.get(k, 0)]))
            if missing := {jid for jid in ids if jid not in str(exc)}:
                unnamed.append((name, missing, str(exc)))
        else:
            loaded += 1
            if missing := ids - {j["id"] for j in jobs} - unlisted:
                lost.append((name, missing))
        shutil.rmtree(home)
    assert refused + loaded == len(LAYOUTS) * len(JOBS_FILES) * len(MIRRORS) and refused
    assert (len(touched), len(unnamed), len(lost)) == (0, 0, 0), (touched[:3], unnamed[:3], lost[:3])


LOST_A_JOB = {"jobs.json": _text({"jobs": [B]}), rs.RUNTIME_MIRROR_NAME: _text({"jobs": [A, B]})}


def test_refused_load_of_a_store_that_has_a_lock_file(tmp_path, records_on):
    """The usual case: another process may be writing, so the load waits for the lock before it judges."""
    _write(tmp_path, {**LOST_A_JOB, ".jobs.lock": b""})
    records_on(tmp_path)
    before = _everything(tmp_path)
    with pytest.raises(RuntimeError, match="job-a"):
        cj.load_jobs()
    assert _everything(tmp_path) == before


def test_a_writer_that_comes_during_the_first_look_is_waited_for(tmp_path, records_on, monkeypatch):
    _write(tmp_path, LOST_A_JOB)
    records_on(tmp_path)
    judge = cj._refuse_lossy_repair

    def writer_finishes_first(data, jobs):
        monkeypatch.setattr(cj, "_refuse_lossy_repair", judge)
        (tmp_path / "cron/.jobs.lock").touch()
        (tmp_path / "cron/jobs.json").write_bytes(_text({"jobs": [A, B]}))
        judge(data, jobs)
    monkeypatch.setattr(cj, "_refuse_lossy_repair", writer_finishes_first)
    assert {j["id"] for j in cj.load_jobs()} == AB


WRITER = """
import sqlite3, sys
c = sqlite3.connect(sys.argv[1], isolation_level=None)
c.execute("PRAGMA journal_mode=WAL"); c.executescript(sys.argv[2])
for jid in ("one", "two"):
    c.execute("INSERT INTO job_runtime VALUES (?, '{}', NULL, NULL, 1)", (jid,))
    print(jid, flush=True); sys.stdin.readline()
"""


def test_reading_beside_a_process_that_writes(tmp_path):
    """The reader sees what is committed, and neither that process nor a later writer here is made read-only."""
    with subprocess.Popen([sys.executable, "-c", WRITER, str(rs.db_path(tmp_path)), rs._SCHEMA], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        for seen in ({"one"}, {"one", "two"}):
            assert proc.stdout.readline()
            with rs.reading(tmp_path) as conn:
                assert set(rs._rows_of(conn)) == seen
                if "two" in seen:
                    rs.write_rows(tmp_path, {"three": RAN})
            proc.stdin.write("\n")
            proc.stdin.flush()
        assert proc.wait(timeout=30) == 0
    assert set(rs.read_all(tmp_path)) == {"one", "two", "three"}


@pytest.mark.parametrize("header_damaged", [False, True])
def test_a_log_that_cannot_be_read_in_place_is_read_from_a_copy(tmp_path, monkeypatch, header_damaged):
    """b0e953e95f04: SQLite recovers what a killed process left without a write, except a log with a damaged header. To
    every reader that log is empty, so job-a, committed only to it, is unknown; the log stays for a repair."""
    def log_only(conn):
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _row(conn, "job-a")
    left = _database(tmp_path / "made", log_only, "wal-log-and-index-left")
    if header_damaged:
        left["-wal"] = b"XXXX" + left["-wal"][4:]
    _write(tmp_path, {rs.DB_NAME + end: data for end, data in left.items()})
    _write(tmp_path / "plain", {rs.DB_NAME + end: data for end, data in left.items()})
    before = _everything(tmp_path / "cron")
    open_uri = traceless_db.open_uri

    def refuses_in_place(path, query):
        if "readonly_shm" in query:  # it takes SQLite 10 s to say so
            exc = sqlite3.OperationalError("locking protocol")
            exc.sqlite_errorcode = sqlite3.SQLITE_PROTOCOL
            raise exc
        return open_uri(path, query)
    monkeypatch.setattr(traceless_db, "open_uri", refuses_in_place)
    with rs.reading(tmp_path / "cron") as conn:
        assert set(rs._rows_of(conn)) == (set() if header_damaged else {"job-a"})
        with contextlib.closing(sqlite3.connect(tmp_path / "plain" / "cron" / rs.DB_NAME)) as plain:
            assert rs._rows_of(plain) == rs._rows_of(conn)
    assert _everything(tmp_path / "cron") == before


def _killed_with_a_damaged_log_header(home: Path, tmp: Path):
    """A store whose row of job-a is only in the log, and the log cannot be read."""
    def log_only(conn):
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _row(conn, "job-a")
    left = _database(tmp / "made", log_only, "wal-log-and-index-left")
    left["-wal"] = b"XXXX" + left["-wal"][4:]
    _write(home, {"jobs.json": _text({"jobs": [A, B]}), **{rs.DB_NAME + end: data for end, data in left.items()}})


def test_a_load_waits_once_for_a_log_with_a_damaged_header(tmp_path, records_on):
    """SQLite takes 10 s to give up on such a log, and a load reads the database five times: it took 50 s."""
    _killed_with_a_damaged_log_header(tmp_path / "home", tmp_path)
    records_on(tmp_path / "home")
    started = time.monotonic()
    assert {j["id"] for j in cj.load_jobs()} == AB
    assert time.monotonic() - started < 19  # two waits are 20 s


def test_the_answer_about_a_log_ends_with_any_change_of_it(tmp_path, monkeypatch):
    _killed_with_a_damaged_log_header(tmp_path, tmp_path)
    path, open_uri, asked = rs.db_path(tmp_path / "cron"), traceless_db.open_uri, []

    def refuses_in_place(opened, query):
        if "readonly_shm" in query:
            asked.append(query)
            exc = sqlite3.OperationalError("locking protocol")
            exc.sqlite_errorcode = sqlite3.SQLITE_PROTOCOL
            raise exc
        return open_uri(opened, query)
    monkeypatch.setattr(traceless_db, "open_uri", refuses_in_place)
    for waits in (1, 1, 2):
        if waits == 2:
            with Path(f"{path}-wal").open("ab") as log:
                log.write(b"more")
        with rs.reading(path.parent) as conn:
            assert rs._rows_of(conn) == {}
        assert len(asked) == waits


def test_a_log_cut_short_while_its_writer_lives_is_an_error(tmp_path):
    """b0e953e95f04: SQLite cannot read it, and a copy would open without the rows committed only to the log."""
    (tmp_path / "cron").mkdir()
    path = rs.db_path(tmp_path / "cron")
    with subprocess.Popen([sys.executable, "-c", WRITER, str(path), rs._SCHEMA], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as writer:
        assert writer.stdout.readline()
        Path(f"{path}-wal").write_bytes(b"")
        with pytest.raises(sqlite3.OperationalError), rs.reading(tmp_path / "cron"):
            pass
        writer.stdin.close()


@pytest.mark.parametrize("mode,definitions_only", MODES)
@pytest.mark.parametrize("source", ["jobs.json", rs.RUNTIME_MIRROR_NAME])
@pytest.mark.parametrize("wrap", [lambda jobs: {"jobs": jobs}, lambda jobs: jobs, lambda jobs: {"jobs": [*jobs, jobs[1]]},
                                  lambda jobs: {"jobs": {j["id"]: j for j in jobs}}])
def test_job_hidden_by_an_unreadable_pause_keeps_its_runtime(tmp_path, records_on, mode, definitions_only, source, wrap):
    """b829290edfc9, 50264f633e35: it has no row, so the file a repair strips or the mirror a flush rewrites has the
    only copy."""
    plain = {k: v for k, v in A.items() if k not in RAN}
    _write(tmp_path, {"jobs.json": _text(wrap([A if source == "jobs.json" else plain, B])),
                      **({source: _text({"jobs": [A, B]})} if source != "jobs.json" else {})})
    records_on(tmp_path, mode, definitions_only)
    with rs.transaction(tmp_path / "cron") as conn:
        _torn_pause(conn, "job-a")
    assert [j["id"] for j in cj.load_jobs()] == ["job-b"]
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.transaction(tmp_path / "cron") as conn:
        conn.execute("DELETE FROM job_override")
    assert cj.get_job("job-a").items() >= RAN.items()


@pytest.mark.parametrize("definition,row", [("job_local", None), ("job_local, no jobs.json", None),
                                            ("jobs.json", '{"last_run_at":"2026-02-')])
def test_hidden_job_keeps_the_runtime_only_the_mirror_can_give(tmp_path, records_on, definition, row):
    """e876778054b0, b925fc0d4f7b: a job only ``job_local`` defines. 47b6056b5e6b: a job whose row is damaged takes the mirror's
    values like a visible one; the next flush drops them there, and nothing reads the damaged row."""
    plain = {k: v for k, v in A.items() if k not in RAN}
    listed = {"job_local": [B], "jobs.json": [plain, B]}.get(definition)
    _write(tmp_path, {**({"jobs.json": _text({"jobs": listed})} if listed else {}),
                      rs.RUNTIME_MIRROR_NAME: _text({"jobs": [A, B] if listed else [A]})})
    records_on(tmp_path)
    with rs.transaction(tmp_path / "cron") as conn:
        _torn_pause(conn, "job-a")
        if definition != "jobs.json":
            _local(conn, "job-a")
        if row:
            conn.execute("INSERT INTO job_runtime VALUES ('job-a', ?, NULL, NULL, 1)", (row,))
    assert [j["id"] for j in cj.load_jobs()] == (["job-b"] if listed else [])
    cj.maybe_flush_runtime_mirror(force=True)
    with rs.transaction(tmp_path / "cron") as conn:
        conn.execute("DELETE FROM job_override")
    assert cj.get_job("job-a").items() >= RAN.items()


@pytest.mark.parametrize("text", ["FF", "FFFE7B007D00"])
def test_a_row_that_is_not_utf8_is_a_damaged_row(tmp_path, records_on, text):
    """0aefd21f56e1, ad1dd2f8ff04 (UTF-16 for ``{}``): the other jobs load, that one takes the mirror's runtime, and a
    save afterwards still works."""
    ran_b = {**B, **RAN}
    _write(tmp_path, {"jobs.json": _text({"jobs": [B, _job("job-c")]}), rs.RUNTIME_MIRROR_NAME: _text({"jobs": [ran_b]})})
    records_on(tmp_path)
    with rs.transaction(tmp_path / "cron") as conn:
        _row(conn, "job-c")
        conn.execute(f"INSERT INTO job_runtime VALUES ('job-b', CAST(X'{text}' AS TEXT), NULL, NULL, 1)")
        assert rs.read_row(conn, "job-b") is None
    jobs = {j["id"]: j for j in cj.load_jobs()}
    assert jobs.keys() == {"job-b", "job-c"} and all(j.items() >= RAN.items() for j in jobs.values())
    cj.mark_job_run("job-b", True)
    assert cj.get_job("job-b")["last_run_at"] > RAN["last_run_at"]
