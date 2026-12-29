"""``cron/job_view.py`` and ``hermes cron view --json`` (ontology A1, slice C6)."""
import argparse
import contextlib
import copy
import json
import sqlite3
import subprocess
import sys

import pytest

from cron import jobs as cj
from cron import occurrence_store
from cron import runtime_state as rs
from hermes_cli.cron import cron_command
from hermes_cli.subcommands.cron import build_cron_parser

J, K, GONE, LOCAL = "jjjjjjjjjjjj", "kkkkkkkkkkkk", "gggggggggggg", "llllllllllll"
RAN = "2026-12-27T09:00:00+00:00"


def _definition(jid, **over):
    return {"id": jid, "name": f"name-{jid[0]}", "prompt": "do it \u2192", "model": "a", "provider": "p",
            "schedule": {"kind": "interval", "minutes": 5}, "repeat": {"times": 9}, "enabled": True,
            "state": "scheduled", "deliver": "local", **over}


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    (path / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(path))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    _write(path, [_definition(J), _definition(K), _definition(GONE)])
    rs.write_rows(path / "cron", {J: {"last_run_at": RAN, "last_status": "ok", "repeat.completed": 3},
                                  K: {"next_run_at": RAN}})
    return path


def _write(home, jobs, **top):
    (home / "cron/jobs.json").write_text(json.dumps({**top, "jobs": jobs}), encoding="utf-8")


def _sql(home, *statements):
    with rs.transaction(home / "cron") as conn:
        for sql, args in statements:
            conn.execute(sql, args)


def _view(capsys, *argv):
    """``hermes cron view --json ...`` through its parser: ``(rc, stdout, stderr)``."""
    parser = argparse.ArgumentParser()
    build_cron_parser(parser.add_subparsers(), cmd_cron=cron_command)
    args = parser.parse_args(["cron", "view", "--json", *argv])
    capsys.readouterr()
    rc = args.func(args)
    return (rc, *capsys.readouterr())


def _read(capsys, *argv):
    rc, out, _ = _view(capsys, *argv)
    assert rc == 0
    data = json.loads(out)
    assert (data["v"], data["complete"]) == (1, True)
    return data


def _merged(jobs):
    """The records ``merged_jobs`` gives, from the view's three parts."""
    out = []
    for job in copy.deepcopy(jobs):
        job = {k: v for k, v in job.items() if k != "open"}
        rs.apply_runtime(job, job.pop("runtime"))
        out.append(job)
    return out


def test_the_view_is_merged_jobs_with_overrides_and_retirements_applied(home, capsys):
    _sql(home,
         ('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) VALUES (?,?,?,?,?)',
          (K, "pause", json.dumps({"enabled": False, "state": "paused"}), "1", "another definition")),
         ("INSERT INTO job_retired(job_id, at) VALUES (?, '1')", (GONE,)),
         ("INSERT INTO job_local(job_id, definition_json, at) VALUES (?,?,'1')",
          (LOCAL, json.dumps(_definition(LOCAL)))))
    jobs = _read(capsys)["jobs"]
    assert _merged(jobs) == rs.merged_jobs(home / "cron/jobs.json", complete=True)
    assert [(job["id"], job["enabled"]) for job in jobs] == [(J, True), (K, False), (LOCAL, True)]
    assert jobs[0]["runtime"] == {"last_run_at": RAN, "last_status": "ok", "repeat.completed": 3}
    assert "last_run_at" not in jobs[0] and jobs[0]["repeat"] == {"times": 9}
    assert [job["id"] for job in _read(capsys, "--job", K)["jobs"]] == [K]
    assert _read(capsys, "--job", GONE)["jobs"] == [] == _read(capsys, "--job", "nosuchjob")["jobs"]


def test_a_save_that_stopped_after_its_rename_counts(home, capsys):
    with rs.transaction(home / "cron") as conn:
        rs.stage_pending(conn, "g1", {K: {"next_run_at": "later"}}, [J], bases={K: {"next_run_at": RAN}})
    _write(home, [_definition(J), _definition(K)], runtime_gen="g1")
    jobs = _read(capsys)["jobs"]
    assert [job["runtime"] for job in jobs] == [{}, {"next_run_at": "later"}]
    assert _merged(jobs) == rs.merged_jobs(home / "cron/jobs.json", complete=True)


@pytest.fixture
def on_sleep(monkeypatch):
    """Run *step* instead of the *nth* wait of the view; returns the waits so far."""
    from cron import job_view

    def arrange(step, nth=1):
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == nth:
                step()

        monkeypatch.setattr(job_view.time, "sleep", sleep)
        return waits
    return arrange


@pytest.mark.parametrize("nth", [1, 10])
def test_a_save_seen_before_its_rename_waits_for_it(home, capsys, on_sleep, nth):
    """Between the commit mark and the rename, the row of a removed job is gone and its definition is not."""
    with rs.transaction(home / "cron") as conn:
        rs.stage_pending(conn, "g1", {}, [J])
        rs.mark_published(conn, "g1")
    waits = on_sleep(lambda: _write(home, [_definition(K)], runtime_gen="g1"), nth)
    jobs = _read(capsys)["jobs"]
    assert [job["id"] for job in jobs] == [K] and len(waits) == nth
    assert _merged(jobs) == rs.merged_jobs(home / "cron/jobs.json", complete=True)


def test_a_replacement_seen_before_its_records_waits_for_them(home, capsys, on_sleep):
    """Between the rename and the apply, jobs.json is new and the records are still those of the old one."""
    cron_dir = home / "cron"
    _sql(home, ('INSERT INTO job_override(job_id, "group", value_json, at, base_digest) VALUES (?,?,?,?,?)',
                (K, "pause", json.dumps({"enabled": False, "state": "paused"}), "1", "x")))
    with rs.transaction(cron_dir) as conn:
        plan = rs.plan_replacement(conn, rs.read_records(conn), {K: _definition(K)}, {}, "test")
        rs.stage_pending(conn, "g1", {}, [J, GONE], records=plan)
        rs.mark_published(conn, "g1")
    _write(home, [_definition(K)], runtime_gen="g1")

    def apply():
        with rs.transaction(cron_dir) as conn:
            rs.apply_pending(conn, "g1")

    waits = on_sleep(apply)
    assert [(job["id"], job["enabled"]) for job in _read(capsys)["jobs"]] == [(K, True)] and len(waits) == 1


def test_open_occurrences_are_those_of_the_occurrence_store(home, capsys):
    with rs.transaction(home / "cron") as conn:
        for hour, state in enumerate(("done", "missed", "cancelled", "interrupted", "running", "due"), 1):
            occ = occurrence_store.plan(conn, J, f"2026-12-28T{23 - hour}:00:00+00:00", "schedule", schedule_key="k")
            if state != "due":
                assert occurrence_store.move(conn, occ.id, expect="due", to=state)
        occurrence_store.plan(conn, J, RAN, "retry", schedule_key="k", hold_reason="quota")
        expected = [vars(occ) for occ in occurrence_store.open_for(conn, J)]
    jobs = _read(capsys)["jobs"]
    assert jobs[0]["open"] == expected and len(expected) == 4
    assert jobs[1]["open"] == []


def test_a_store_from_before_the_occurrences_table_has_none_open(home, capsys):
    _sql(home, ("DROP TABLE occurrences", ()))
    assert [job["open"] for job in _read(capsys)["jobs"]] == [[], [], []]


def test_run_rows_of_no_job_are_left_out_and_counted(home, capsys):
    assert _read(capsys)["orphan_rows"] == 0
    rs.write_rows(home / "cron", {"orphan1": {"last_status": "ok"}, "orphan2": {}})
    _sql(home, ("INSERT INTO job_runtime(job_id, fields, updated_at) VALUES ('orphan3', 'torn', 0)", ()))
    data = _read(capsys)
    assert data["orphan_rows"] == 3 and [job["id"] for job in data["jobs"]] == [J, K, GONE]


def test_it_reads_beside_a_writer_and_changes_nothing(home, capsys):
    files = [home / "cron/jobs.json", home / "cron/runtime_state.db"]
    before = [path.read_bytes() for path in files]
    writer = sqlite3.connect(files[1], isolation_level=None)
    with cj.use_cron_store(home), cj._jobs_lock(), contextlib.closing(writer):
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("DELETE FROM job_runtime")
        # Another process: the jobs lock is re-entrant in this one.
        read = subprocess.run([sys.executable, "-c", "import sys; from cron.job_view import view\n"
                               "print(len(view(sys.argv[1]).jobs[0]['runtime']))", str(home)],
                              capture_output=True, text=True, timeout=120)
        writer.execute("ROLLBACK")
    assert read.stdout.strip() == "3", read.stderr
    assert [path.read_bytes() for path in files] == before


def test_loaded_by_path_it_needs_only_the_standard_library(home):
    code = ("import sys; from importlib.util import module_from_spec, spec_from_file_location\n"
            "spec = spec_from_file_location('any_name', sys.argv[1]); mod = module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "assert 'cron' not in sys.modules\n"
            "print([job['id'] for job in mod.view(sys.argv[2]).jobs])\n"
            "try: mod.view(sys.argv[2] + '/none')\n"
            "except mod.StoreUnavailable: print('unavailable')")
    module = cj.Path(cj.__file__).with_name("job_view.py")
    ran = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(module), str(home)],
                         capture_output=True, text=True, timeout=120)
    assert ran.stdout.splitlines() == [str([J, K, GONE]), "unavailable"], ran.stderr


def _damage(home):
    path = home / "cron/runtime_state.db"
    rs.release_anchor(path.parent)
    raw = path.read_bytes()
    path.write_bytes(raw[:100] + b"\xff" * (len(raw) - 100))


def _lose_database(home):
    rs.drop_database(home / "cron")


BROKEN = {
    "damaged database": _damage,
    "database never filled": lambda home: (_lose_database(home), (home / "cron/runtime_state.db").touch()),
    "database lost": _lose_database,
    "run row": lambda home: _sql(home, ("UPDATE job_runtime SET fields='torn' WHERE job_id=?", (J,))),
    "override": lambda home: _sql(home, (
        'INSERT INTO job_override(job_id, "group", value_json, at, base_digest) VALUES (?, \'pause\', \'torn\', \'1\', \'\')',
        (J,))),
    "no definitions": lambda home: (home / "cron/jobs.json").unlink(),
    "torn definitions": lambda home: (home / "cron/jobs.json").write_text('{"jobs": [{"id"'),
    "definitions in another shape": lambda home: _write(home, {J: _definition(J)}),
    "save killed before its rename": lambda home: _sql(home, (
        "INSERT INTO pending_runtime(gen, job_id, published_at) VALUES ('g1', ?, 1)", (J,))),
    "replacement not finished": lambda home: (
        _sql(home, ("INSERT INTO pending_runtime(gen, job_id, fields) VALUES ('g1', '', '{}')", ())),
        _write(home, [_definition(J)], runtime_gen="g1")),
}


@pytest.mark.parametrize("broken", BROKEN)
def test_a_store_that_cannot_be_read_exits_3_with_no_output(home, capsys, monkeypatch, broken):
    monkeypatch.setattr("cron.job_view._SETTLE_SECONDS", 0.1)
    BROKEN[broken](home)
    rc, out, err = _view(capsys)
    assert (rc, out) == (3, "") and "cannot be read" in err


def test_a_locked_store_exits_3_with_no_output(home, capsys):
    path = home / "cron/runtime_state.db"
    rs.release_anchor(path.parent)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        holder.execute("UPDATE job_runtime SET updated_at=0")
        rc, out, err = _view(capsys)
        holder.execute("ROLLBACK")
    assert (rc, out) == (3, "") and "locked" in err


def _save_merged(home, monkeypatch):
    """The scheduler's own save with ``HERMES_CRON_DEFINITIONS_ONLY`` off: jobs.json is a mirror of the database."""
    monkeypatch.delenv("HERMES_CRON_DEFINITIONS_ONLY")
    cj.update_job(J, {"name": "renamed"})
    data = json.loads((home / "cron/jobs.json").read_text(encoding="utf-8"))
    assert rs.MIRROR_EPOCH_KEY in data and data["jobs"][0]["last_run_at"] == RAN


def test_a_mirror_whose_database_is_lost_exits_3(home, capsys, monkeypatch):
    _save_merged(home, monkeypatch)
    assert _read(capsys)["jobs"][0]["runtime"]["last_run_at"] == RAN
    _lose_database(home)
    rc, out, err = _view(capsys)
    assert (rc, out) == (3, "") and "cannot be read" in err


def test_the_json_kill_switch_store_reads_from_the_file(home, capsys, monkeypatch):
    _save_merged(home, monkeypatch)
    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    cj.load_jobs()  # folds the rows into jobs.json and drops the database
    assert not rs.db_path(home / "cron").exists()
    jobs = _read(capsys)["jobs"]
    assert jobs[0]["runtime"]["last_run_at"] == RAN
    assert _merged(jobs) == rs.merged_jobs(home / "cron/jobs.json", complete=True)


def test_definitions_replaced_during_the_read_are_read_again(home, capsys, monkeypatch):
    from cron import job_view

    read, calls = job_view._read, []

    def replaced_once(*args):
        found = read(*args)
        if not calls:
            _write(home, [_definition(K)])
        calls.append(found)
        return found

    monkeypatch.setattr(job_view, "_read", replaced_once)
    assert [job["id"] for job in _read(capsys)["jobs"]] == [K] and len(calls) == 2
