"""``hermes backup --quick --leave-out NAME``: a file the caller already holds a copy of is not copied (t_57a580f9)."""

import argparse
import json
import sqlite3
from contextlib import closing

import pytest

import hermes_cli.backup as bk
from hermes_cli.subcommands.backup import build_backup_parser


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model: old\n")
    (home / "cron" / "jobs.json").write_text('{"jobs": []}')
    for name in ("state.db", "projects.db"):
        _put(home / name, "old")
    return home


def _put(db, value):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES (?)", (value,))


def _value(db):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT v FROM t").fetchone()[0]


def _hermes(*argv):
    parser = argparse.ArgumentParser()
    build_backup_parser(parser.add_subparsers(), cmd_backup=bk.cmd_backup)
    args = parser.parse_args(["backup", *argv])
    args.func(args)


def _snapshots(home):
    return sorted((home / "state-snapshots").glob("[!.]*"))


def _manifest(snap):
    return json.loads((snap / "manifest.json").read_text())


def test_a_file_left_out_is_not_opened_and_the_manifest_names_it(home, capsys):
    (home / "state.db").write_bytes(b"not a database: a snapshot that reads this fails")
    _hermes("--quick", "--leave-out", "state.db", "--leave-out", "projects.db")
    snap, = _snapshots(home)
    meta = _manifest(snap)
    assert meta["left_out_on_request"] == ["state.db", "projects.db"]
    assert meta["failed_dbs"] == [] and "config.yaml" in meta["files"]
    assert not (snap / "state.db").exists() and not (snap / "projects.db").exists()
    assert "left out on request: state.db, projects.db" in capsys.readouterr().out


def test_a_restore_leaves_the_live_file_alone_and_says_so(home, capsys):
    snap_id = bk.create_quick_snapshot(leave_out=["state.db"])
    (home / "config.yaml").write_text("model: new\n")
    _put(home / "state.db", "new")
    _put(home / "projects.db", "new")
    capsys.readouterr()
    assert bk.restore_quick_snapshot(snap_id) is True
    assert (home / "config.yaml").read_text() == "model: old\n" and _value(home / "projects.db") == "old"
    assert _value(home / "state.db") == "new"
    assert "state.db was left out of this snapshot on request" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ("--quick", "--leave-out", "state.dbb"), ("--quick", "--leave-out", "../state.db"), ("--leave-out", "state.db")],
    ids=["unknown", "path", "without --quick"])
def test_a_wrong_request_is_refused_before_any_work(home, argv):
    before = sorted(home.parent.rglob("*"))
    with pytest.raises(SystemExit) as stop:
        _hermes(*argv)
    assert stop.value.code == 2 and sorted(home.parent.rglob("*")) == before


def test_the_function_refuses_an_unknown_name_too(home):
    with pytest.raises(ValueError, match="nope"):
        bk.create_quick_snapshot(leave_out=["state.db", "nope"])
    assert not (home / "state-snapshots").exists()


def test_without_the_option_nothing_is_left_out(home):
    _hermes("--quick")
    snap, = _snapshots(home)
    assert "left_out_on_request" not in _manifest(snap)
    assert {"state.db", "projects.db", "cron/jobs.json"} <= set(_manifest(snap)["files"])


@pytest.mark.parametrize("name", ["cron/jobs.json", "cron/runtime_state.db"])
def test_the_cron_store_is_left_out_as_one(home, name):
    """A snapshot with jobs.json alone reads as one from before the runtime database, and clears its rows at restore."""
    bk.create_quick_snapshot(leave_out=[name])
    snap, = _snapshots(home)
    assert _manifest(snap)["left_out_on_request"] == ["cron/jobs.json", "cron/runtime_state.db"]
    assert not (snap / "cron").exists()


def test_a_dead_link_that_is_left_out_is_no_failed_database(home):
    (home / "state.db").unlink()
    (home / "state.db").symlink_to(home / "gone.db")
    failed = []
    bk.create_quick_snapshot(leave_out=["state.db"], failed_dbs=failed)
    assert failed == []


def test_snapshots_without_a_file_do_not_push_whole_ones_out(home):
    whole = bk.create_quick_snapshot(label="whole")
    part = [bk.create_quick_snapshot(label=f"part{i}", leave_out=["state.db"]) for i in range(3)]
    assert bk.prune_quick_snapshots(keep=2) == 1
    assert {s.name for s in _snapshots(home)} == {whole, *part[1:]}
