"""Only run triggers may write a card's claim, even during a status drag."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_linear_moves, kanban_status_move
from hermes_cli.kanban_records_schema import CLAIM_COLUMNS


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="single writer", assignee="worker")
        yield conn, tid


def _protect(conn):
    def authorize(op, table, column, db, source):
        if op == sqlite3.SQLITE_UPDATE and table == "tasks" and column in CLAIM_COLUMNS:
            if source not in ("trg_runs_claim_open", "trg_runs_claim_change"):
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)


@pytest.mark.parametrize("linear", [False, True])
def test_move(board, monkeypatch, linear):
    conn, tid = board
    run = kb.claim_task(conn, tid).current_run_id
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", lambda *a, **kw: {"terminated": True})
    _protect(conn)
    if linear:
        # Exercise the shared write verb; inbound Linear policy separately refuses running cards.
        assert kanban_linear_moves._apply(conn, tid, "Ready", "operator")[:2] == ("ready", True)
    else:
        assert kanban_status_move._apply_status(conn, tid, "ready", SimpleNamespace(), "invalid")
    assert conn.execute("SELECT ended_at FROM task_runs WHERE id=?", (run,)).fetchone()[0]
    assert not any(conn.execute(f"SELECT {', '.join(CLAIM_COLUMNS)} FROM tasks WHERE id=?", (tid,)).fetchone())


@pytest.mark.parametrize("indexed", [True, False])
def test_claim_race(board, indexed):
    conn, tid = board
    barrier = threading.Barrier(2)

    def claim(owner):
        with kb.connect_closing() as c:
            barrier.wait(timeout=10)
            if not indexed and owner == "a":
                c.execute("DROP INDEX idx_runs_one_open")
            _protect(c)
            barrier.wait(timeout=10)
            return kb.claim_task(c, tid, claimer=owner)

    with ThreadPoolExecutor(2) as pool:
        winner, = filter(None, pool.map(claim, ["a", "b"]))
    assert bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='idx_runs_one_open'").fetchone()) == indexed
    assert conn.execute("SELECT count(*) FROM task_runs WHERE task_id=?", (tid,)).fetchone()[0] == 1
    _protect(conn)
    assert not kb.heartbeat_claim(conn, tid, claimer="lost")
    assert kb.heartbeat_claim(conn, tid, claimer=winner.claim_lock)
    assert not dispatch.heartbeat_worker(conn, tid, expected_run_id=winner.current_run_id + 1)
    assert dispatch.heartbeat_worker(conn, tid, expected_run_id=winner.current_run_id)
    assert kb.archive_task(conn, tid)
