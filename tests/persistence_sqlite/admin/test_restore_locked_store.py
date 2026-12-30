"""A restore of state.db refuses, after a bounded wait, a store another process keeps locked."""

import contextlib
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from hermes_cli import backup, backup_restore, backup_sqlite
from hermes_cli.sqlite_safe_read import connect_tracked


def _make_db(path, marker, journal):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(f"PRAGMA journal_mode={journal}")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES (?)", (marker,))
        conn.commit()


def _marker(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT v FROM t").fetchall()


@contextlib.contextmanager
def _held_by_another_process(db, begin):
    code = ("import sqlite3, sys\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "con.execute(sys.argv[2])\n"
            "con.execute('SELECT * FROM sqlite_master').fetchall()\n"
            "print('held', flush=True)\n"
            "sys.stdin.read()\n")
    proc = subprocess.Popen([sys.executable, "-c", code, str(db), begin],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "held\n"
        yield proc.pid
    finally:
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize("keeps_replaced_copy", [False, True])
@pytest.mark.parametrize("journal,begin", [("wal", "BEGIN IMMEDIATE"), ("delete", "BEGIN"), ("delete", "BEGIN EXCLUSIVE")])
def test_a_restore_refuses_a_store_another_process_keeps_locked(tmp_path, caplog, journal, begin, keeps_replaced_copy):
    snap, state = tmp_path / "snap.db", tmp_path / "state.db"
    _make_db(snap, "snapshot", journal)
    _make_db(state, "live", journal)
    before = state.read_bytes()
    results = []

    def restore():
        hook = backup_restore.before_store_publish(lambda: None) if keeps_replaced_copy else contextlib.nullcontext()
        with hook:
            results.append(backup_restore._safe_restore_db(snap, state))

    with _held_by_another_process(state, begin) as pid:
        thread = threading.Thread(target=restore, daemon=True)
        thread.start()
        thread.join(45)
        assert not thread.is_alive(), "still waiting for the lock"
        assert results == [False]
        assert f"PID {pid} " in caplog.text
        assert state.read_bytes() == before
    assert _marker(state) == [("live",)]
    assert backup_restore._safe_restore_db(snap, state) is True
    assert _marker(state) == [("snapshot",)]


def test_only_a_lock_ends_a_restore(tmp_path, monkeypatch):
    """The copy kept aside is taken during the page copy and may outlast every time limit a backup has."""
    for limit in ("_SAFE_COPY_STALL_DEADLINE_S", "_SAFE_COPY_BASE_BUDGET_S", "_SAFE_COPY_BUDGET_PER_GB_S"):
        monkeypatch.setattr(backup_sqlite, limit, 0.0)
    snap, state = tmp_path / "snap.db", tmp_path / "state.db"
    _make_db(snap, "snapshot", "wal")
    _make_db(state, "live", "wal")
    # An open store: the restore may not fall back to replacing the file.
    with contextlib.closing(connect_tracked(state)), backup_restore.before_store_publish(lambda: None):
        assert backup_restore._safe_restore_db(snap, state) is True
    assert _marker(state) == [("snapshot",)]


def test_a_snapshot_restore_that_left_a_held_store_as_it_was_is_not_a_success(tmp_path, capsys):
    state, config = tmp_path / "state.db", tmp_path / "config.yaml"
    _make_db(state, "snapshot", "wal")
    config.write_text("a: 1\n")
    snapshot = backup.create_quick_snapshot(hermes_home=tmp_path)
    with contextlib.closing(sqlite3.connect(state)) as conn, conn:
        conn.execute("UPDATE t SET v = 'live'")
    config.write_text("a: 2\n")
    with _held_by_another_process(state, "BEGIN IMMEDIATE"):
        assert backup.restore_quick_snapshot(snapshot, hermes_home=tmp_path) is False
    assert "state.db was NOT restored" in capsys.readouterr().out
    assert (_marker(state), config.read_text()) == ([("live",)], "a: 1\n")
    assert backup.restore_quick_snapshot(snapshot, hermes_home=tmp_path) is True
    assert _marker(state) == [("snapshot",)]


def test_a_snapshot_restore_that_left_a_held_cron_store_as_it_was_says_so(tmp_path, monkeypatch, capsys):
    """The other files went back, so the restore answered that all of it had."""
    from cron import jobs, runtime_state
    from hermes_cli.cli_commands_mixin import CLICommandsMixin
    from hermes_cli.cli_commands_session_tools import _t

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "cron").mkdir()
    config = tmp_path / "config.yaml"
    job = jobs.create_job(prompt="p", schedule="every 5m", name="snapshot")["id"]
    config.write_text("a: 1\n")
    snapshot = backup.create_quick_snapshot(hermes_home=tmp_path)
    jobs.update_job(job, {"name": "live"})
    config.write_text("a: 2\n")
    monkeypatch.setattr(runtime_state, "BUSY_TIMEOUT_S", 0.5)
    with _held_by_another_process(tmp_path / "cron" / "runtime_state.db", "BEGIN IMMEDIATE") as pid:
        CLICommandsMixin._snapshot_restore(SimpleNamespace(), ["/snapshot", "restore", snapshot])
    out = capsys.readouterr().out
    assert _t("snapshot.restore_incomplete", snapshot_id=snapshot) in out
    assert "the cron store (cron/) was NOT restored" in out and f"PID {pid} " in out
    assert (jobs.get_job(job)["name"], config.read_text()) == ("live", "a: 1\n")
    assert backup.restore_quick_snapshot(snapshot, hermes_home=tmp_path) is True
    assert jobs.get_job(job)["name"] == "snapshot"
