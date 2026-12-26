"""The board's one write lock is not held while the disk is slow (t_5f2a0f7b)."""
import os
import sqlite3
import threading
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_journal, kanban_slow_write
from hermes_cli.kanban_lock_time import heartbeat_txn

SLOW_FSYNC = 0.15


def _running_card(conn, claimer="w"):
    tid = kb.create_task(conn, title="card", assignee="alpha")
    assert kb.claim_task(conn, tid, claimer=claimer)
    return tid


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        yield conn, _running_card(conn)


@pytest.fixture
def slow_disk(board, monkeypatch):
    """Every fsync Python makes takes ``SLOW_FSYNC``; yields the board connection's ``in_transaction`` at each one."""
    seen, real = [], os.fsync

    def fsync(fd):
        seen.append(board[0].in_transaction)
        threading.Event().wait(SLOW_FSYNC)      # health: allow HX013 -- the slow disk is the condition under test
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    return seen


def _settings(conn):
    return [conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("synchronous", "wal_autocheckpoint")]


def test_a_heartbeat_on_a_loaded_board_holds_the_lock_under_100_ms(board, slow_disk, monkeypatch):
    conn, _ = board
    cards = [_running_card(conn, f"w{i}") for i in range(8)]
    holds, ended = [], kanban_slow_write.TxnClock.ended

    def timed(clock):
        if clock._begun:
            holds.append(time.monotonic() - clock._begun)
        ended(clock)

    monkeypatch.setattr(kanban_slow_write.TxnClock, "ended", timed)
    failed = []

    def beat(i):
        for _ in range(13):
            with kbc.connect_closing() as own:
                if not (kb.heartbeat_claim(own, cards[i], claimer=f"w{i}") and kbd.heartbeat_worker(own, cards[i])):
                    failed.append(i)

    threads = [threading.Thread(target=beat, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join(120) for t in threads]
    assert not failed and len(holds) == 8 * 13 * 2
    assert sorted(holds)[int(len(holds) * 0.99) - 1] < 0.1


def test_a_heartbeat_commits_without_an_fsync_and_the_next_write_has_one_again(board):
    conn, tid = board
    before = _settings(conn)
    assert before == [2, 100]                   # FULL
    with heartbeat_txn(conn):
        assert _settings(conn) == [1, 0]        # NORMAL, and never the one that checkpoints
    assert _settings(conn) == before
    with pytest.raises(KeyError):
        with heartbeat_txn(conn):
            raise KeyError(tid)
    assert _settings(conn) == before


def test_a_rollback_journal_board_keeps_its_fsync(tmp_path):
    conn = sqlite3.connect(tmp_path / "kanban.db", isolation_level=None)
    conn.execute("PRAGMA journal_mode=DELETE")
    with heartbeat_txn(conn):
        assert _settings(conn)[0] == 2
    conn.close()


def test_the_dispatcher_sees_the_heartbeat_at_once_and_keeps_the_claim(board):
    conn, tid = board
    conn.execute("UPDATE tasks SET claim_expires = 1, last_heartbeat_at = 1 WHERE id = ?", (tid,))
    now = int(time.time())
    assert kb.heartbeat_claim(conn, tid, claimer="w") and kbd.heartbeat_worker(conn, tid, progress_at=now)
    with kbc.connect_closing() as dispatcher:
        assert kb.release_stale_claims(dispatcher) == 0
        row = dispatcher.execute("SELECT status, last_heartbeat_at, claim_expires, current_run_id FROM tasks "
                                 "WHERE id = ?", (tid,)).fetchone()
        assert row["status"] == "running" and row["last_heartbeat_at"] >= now < row["claim_expires"]
        assert dispatcher.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND run_id = ? "
                                  "AND kind = 'heartbeat'", (tid, row["current_run_id"])).fetchone()[0] == 1


def test_a_comment_is_journaled_under_the_lock_and_synced_once_after_it(board, slow_disk, monkeypatch):
    conn, tid = board
    appended, real = [], kanban_journal.append

    def append(*args, **kw):
        appended.append(conn.in_transaction)
        return real(*args, **kw)

    monkeypatch.setattr(kanban_journal, "append", append)
    kb.add_comment(conn, tid, "ace", "hello")
    assert appended == [True, True]     # the event and the body, in commit order
    assert slow_disk == [False]         # one fsync for both, before add_comment returned
    assert [e["kind"] for e in kanban_journal.read_entries(kb._journal_board_slug(conn))][-2:] == [
        "commented", "comment_body"]


def test_a_line_outside_write_txn_is_synced_at_once(board, slow_disk):
    conn, tid = board
    conn.execute("BEGIN IMMEDIATE")
    kb._journal_append(conn, tid, "note", {})
    assert slow_disk == [True]
    conn.execute("ROLLBACK")
