"""A board write that waits for the write lock, or holds it, for 1 s or more logs one line (t_49f10888)."""
import logging
import os
import re
import sqlite3
import threading

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_slow_write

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
