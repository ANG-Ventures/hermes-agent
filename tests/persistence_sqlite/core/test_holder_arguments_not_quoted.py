"""Text that names a lock holder and can leave the terminal never quotes its arguments: one can be a password."""

import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from persistence.core.errors import LockWait
from persistence.sqlite._state import holders, lockowners
from persistence.sqlite.admin import _reconcile
from sqlite_support import name_holder_pid

# /proc/locks; the child is a stub the fixture reaps
pytestmark = [pytest.mark.platforms("linux"), pytest.mark.spawns_gateway_lookalike]

SECRET = "Qb7w2Px9"  # opaque and positional: no redaction pattern knows it
HOLD = """
import sqlite3, sys
sys.path.insert(0, sys.argv[-2])
from persistence.sqlite._state import lockowners
lockowners._HOLD_RECORD_MIN_S = 0.0
lockowners.hold_ended(lockowners.hold_started(sys.argv[-1], "fixture_hold"))
con = sqlite3.connect(sys.argv[-1], isolation_level=None)
con.execute("BEGIN IMMEDIATE")
con.execute("INSERT INTO t VALUES (1)")
print("held", flush=True)
sys.stdin.read()
"""


@pytest.fixture
def held(tmp_path):
    """(state.db, PID) of a store whose write lock another process holds: a Hermes gateway by its command line."""
    db, script = tmp_path / "state.db", tmp_path / "hermes_cli/main.py"
    script.parent.mkdir()
    script.write_text(HOLD, encoding="utf-8")
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=wal")
    con.execute("CREATE TABLE t(x)")
    con.close()
    # A short command line: only its first 80 characters were quoted.
    child = subprocess.Popen([sys.executable, "hermes_cli/main.py", "gateway", "run", SECRET,
                              str(Path(__file__).resolve().parents[3]), str(db)],
                             cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "held\n"
        assert SECRET in holders.describe_holder_pid(child.pid)  # it is there to be quoted
        yield db, child.pid
    finally:
        child.kill()
        child.communicate()


def _names_only_the_program(text, pid):
    assert f"PID {pid} (" in text, text
    assert SECRET not in text and "gateway run" not in text, text


def test_the_chat_reply_of_a_turn_stopped_by_a_held_store(held):
    from run_agent import AIAgent

    db, pid = held
    holder = lockowners.describe_write_lock_holders(db, 60.0)
    assert "holds WAL write lock" in holder and "fixture_hold" in holder  # both sources: /proc/locks and the ledger
    _names_only_the_program(AIAgent._format_turn_completion_explanation(
        "session_persistence_failed", "locked", lock_wait=LockWait("append", 180.0, holder)), pid)
    ledger = Path(lockowners._ledger_dir(db))
    assert SECRET not in "".join(p.read_text(encoding="utf-8") for p in ledger.glob("*.json*"))


def test_a_process_title_is_not_quoted():
    """``setproctitle`` puts the whole command line in the name that ``psutil`` extends past 15 characters."""
    title = f"holderlongname1 {SECRET}"
    code = """
import ctypes, sys
libc = ctypes.CDLL(None)
libc.prctl(15, b"holderlongname1", 0, 0, 0)
print("up", flush=True)
sys.stdin.read()
"""
    child = subprocess.Popen([title, "-c", code], executable=sys.executable,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline() == "up\n"
        assert SECRET in psutil.Process(child.pid).name()  # it is there to be quoted
        named = name_holder_pid(child.pid)
        assert named.startswith(f"PID {child.pid} (python") and SECRET not in named, named
    finally:
        child.kill()
        child.communicate()


@pytest.mark.parametrize("recorded", [f"hermes gateway run {SECRET}", f"{SECRET}"])
def test_a_ledger_record_of_an_older_release_names_the_pid_only(tmp_path, recorded):
    db = tmp_path / "state.db"
    ledger = Path(lockowners._ledger_dir(db))
    ledger.mkdir()
    now = time.time()
    (ledger / "42.json").write_text(json.dumps({
        "pid": 42, "who": f"PID 42 ({recorded})", "op": "w", "since": now - 9, "state": "released",
        "held_s": 8, "released_at": now}), encoding="utf-8")
    assert lockowners.recent_ledger_holders(db, 60.0)[0].startswith("PID 42 held the write lock")


def test_the_maintenance_refusal(held):
    db, pid = held
    _names_only_the_program(holders.held_store_refusal(db, command="optimize"), pid)


def test_the_browse_refusal_that_names_a_lockless_gateway(held):
    db, pid = held
    _names_only_the_program(_reconcile._lockless_gateway_holder(db), pid)


def test_doctor_names_the_holders_of_a_database(held, capsys):
    from hermes_cli import doctor_platform

    db, pid = held
    doctor_platform._report_database_holders("state.db", db)
    _names_only_the_program(capsys.readouterr().out, pid)


def test_doctor_names_the_holders_of_a_retired_wal(held, monkeypatch, capsys):
    from hermes_cli import doctor_state
    from hermes_cli.doctor_report import Finding

    db, pid = held
    monkeypatch.setattr(doctor_state, "open_store_admin", lambda _path: SimpleNamespace(
        deleted_sidecar_holders=lambda: [(pid, f"{db}-wal")]))
    finding = Finding()
    assert doctor_state._retired_wal_holders(finding, db, "~/.hermes")
    _names_only_the_program(capsys.readouterr().out, pid)
    _names_only_the_program("".join(finding.issues), pid)
