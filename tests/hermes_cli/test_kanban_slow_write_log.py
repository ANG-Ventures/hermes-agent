"""A board write that waits for the write lock, or holds it, for 1 s or more logs one line (t_49f10888)."""
import logging
import os
import re
import sqlite3
import threading

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_journal, kanban_slow_write

HELD = 1.5


@pytest.fixture
def board(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="card", assignee="alpha")
        caplog.set_level(logging.INFO, logger=kanban_slow_write.logger.name)
        caplog.clear()
        yield conn, tid


def _slow(caplog):
    """(level, wait_s, hold_s, verb, pid) of each line."""
    found = []
    for record in caplog.records:
        m = re.match(r"kanban.db slow write: wait_s=(\S+) hold_s=(\S+) verb=(\S+) pid=(\d+)", record.getMessage())
        if m:
            found.append((record.levelname, float(m[1]), float(m[2]), m[3], int(m[4])))
    return found


def _hold_lock_for(seconds):
    """Hold the write lock from another connection; returns once it is held."""
    locked = threading.Event()

    def hold():
        conn = sqlite3.connect(kb.kanban_db_path(), isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        locked.set()
        threading.Event().wait(seconds)     # health: allow HX013 -- how long the lock is held is the behaviour under test
        conn.execute("ROLLBACK")
        conn.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert locked.wait(30)
    return thread


def test_a_wait_logs_one_line_that_names_the_verb(board, caplog):
    conn, tid = board
    holder = _hold_lock_for(HELD)
    kb.heartbeat_claim(conn, tid)
    holder.join(30)
    [(_level, wait_s, _hold, verb, pid)] = _slow(caplog)
    assert (verb, pid) == ("kanban_db.heartbeat_claim", os.getpid())
    assert 1 <= wait_s < HELD + 5       # not HELD: a paused runner can start the write late


def test_a_wait_that_gives_up_logs_too(board, caplog, monkeypatch):
    conn, tid = board
    monkeypatch.setattr(kbc, "_BUSY_MAX_RETRIES", 0)
    conn.execute("PRAGMA busy_timeout=1100")
    holder = _hold_lock_for(4)
    with pytest.raises(sqlite3.OperationalError):
        kb.heartbeat_claim(conn, tid)
    holder.join(30)
    assert [(level, verb, wait_s >= 1) for level, wait_s, _, verb, _ in _slow(caplog)] == [
        ("INFO", "kanban_db.heartbeat_claim", True)]


@pytest.mark.parametrize("fails", [False, True])
def test_a_long_hold_is_a_warning_also_when_it_rolls_back(board, caplog, fails):
    conn, _ = board
    try:
        with kbc.write_txn(conn):
            threading.Event().wait(1.1)     # health: allow HX013 -- how long the lock is held is the behaviour under test
            if fails:
                raise KeyError("rolled back")
    except KeyError:
        pass
    [(level, _wait, hold_s, verb, _pid)] = _slow(caplog)
    assert level == "WARNING" and hold_s >= 1.1
    assert verb == "test_kanban_slow_write_log.test_a_long_hold_is_a_warning_also_when_it_rolls_back"


def test_a_fast_write_logs_nothing(board, caplog):
    conn, tid = board
    kb.heartbeat_claim(conn, tid)
    assert _slow(caplog) == []


def _detail(caplog):
    [message] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("kanban.db slow write")]
    return dict(re.findall(r"(\w+)=('[^']*'|\"[^\"]*\"|\S+)", message))


def test_a_hold_says_which_board_and_where_the_time_went(board, caplog):
    conn, _ = board
    with kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET priority = 1")
        threading.Event().wait(1.1)     # health: allow HX013 -- how long the lock is held is the behaviour under test
    found = _detail(caplog)
    assert found["board"] == "default" and float(found["code_s"]) >= 1.1 > float(found["statements_s"])
    assert found["after"] == "'UPDATE tasks SET priority = 1'" and float(found["longest_pause_s"]) >= 1.1


def test_a_hold_names_its_longest_statement_and_the_cpu_it_got(board, caplog):
    conn, _ = board
    conn.create_function("wait", 1, lambda s: threading.Event().wait(s))      # health: allow HX013 -- how long the statement takes is the behaviour under test
    with kbc.write_txn(conn):
        conn.execute("SELECT wait(0.1)")
        conn.execute("SELECT wait(1.1), 'the slow one'")
        conn.execute("SELECT 1")
    found = _detail(caplog)
    assert "wait(1.1)" in found["sql"] and 1100 <= int(found["longest_statement_ms"]) <= float(found["hold_s"]) * 1000 + 50
    assert int(found["statements_n"]) >= 3
    assert float(found["cpu_s"]) < 1        # it waited, it did not compute


def test_a_slow_journal_append_is_named(board, caplog, monkeypatch):
    conn, tid = board
    monkeypatch.setattr(kanban_journal, "append", lambda *_a, **_kw: threading.Event().wait(1.1))  # health: allow HX013 -- the length of the append is the behaviour under test
    with kbc.write_txn(conn):
        kb._append_event(conn, tid, "edited", {})
    assert float(_detail(caplog)["journal_s"]) >= 1.1


@pytest.mark.requires_wal
def test_a_slow_write_to_the_journal_file_is_not_part_of_the_hold(board, caplog, monkeypatch):
    conn, tid = board
    monkeypatch.setattr(kanban_journal.OpenJournal, "write_out", lambda _self: threading.Event().wait(1.1))  # health: allow HX013 -- the length of the write is the behaviour under test
    with kbc.write_txn(conn):
        kb._append_event(conn, tid, "edited", {})
    found = _detail(caplog)
    assert float(found["journal_after_s"]) >= 1.1 > float(found["checkpoint_s"])
    [(level, _wait, hold_s, _verb, _pid)] = _slow(caplog)
    assert level == "INFO" and hold_s < 1


@pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 51, 0), reason="wal_checkpoint(NOOP) is SQLite 3.51")
def test_the_checkpoint_runs_after_the_hold_and_still_runs(board, caplog):
    """Another writer gets the lock while this one checkpoints; the hold does not count that time."""
    conn, _ = board
    conn.execute("PRAGMA wal_autocheckpoint=1")
    other = sqlite3.connect(kb.kanban_db_path(), isolation_level=None, timeout=0)
    lock_free = []

    def slow_checkpoint(sql):       # SQLite calls it as the statement starts, inside ``execute``
        if sql == "PRAGMA wal_checkpoint(PASSIVE)":
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                lock_free.append(True)
            except sqlite3.OperationalError:
                lock_free.append(False)
            threading.Event().wait(1.2)     # health: allow HX013 -- the length of the checkpoint is the behaviour under test

    conn.set_trace_callback(slow_checkpoint)
    with kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET priority = 2")
        threading.Event().wait(1.1)     # health: allow HX013 -- how long the lock is held is the behaviour under test
    conn.set_trace_callback(None)
    other.close()
    assert lock_free == [True]
    busy, log, done = conn.execute("PRAGMA wal_checkpoint(NOOP)").fetchone()
    assert busy == 0 and log == done > 0
    found = _detail(caplog)
    assert float(found["checkpoint_s"]) >= 1.2 and 1.1 <= float(found["hold_s"]) < 2.2
    assert float(found["statements_s"]) < 1 <= float(found["code_s"])      # the checkpoint is booked once
    assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1
