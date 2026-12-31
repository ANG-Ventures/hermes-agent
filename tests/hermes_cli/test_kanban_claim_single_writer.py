"""Only board triggers may write a card's claim, even during a status drag."""
import ast
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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
            if source not in ("trg_runs_claim_open", "trg_runs_claim_change", "trg_tasks_orphan_claim"):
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


# The offline export/import scrub must also sanitize archives without runs.
OFFLINE_SCRUB = ('hermes_cli/kanban_transfer.py', '_scrub_local_state')
TASK_SET = re.compile(r'\bUPDATE\s+tasks\s+SET\s+(.*?)(?=\bWHERE\b|;|$)', re.I | re.S)
CLAIM_WRITE = re.compile(r'(?:^|,)\s*(?:' + '|'.join(CLAIM_COLUMNS) + r')\s*=', re.I)


def _claim_writers(path, source):
    # Parse adjacent literals together, including the static portions of f-strings.
    if 'update' not in source.lower() or 'tasks' not in source.lower():
        return
    tree = ast.parse(source)
    parts = {part for f in ast.walk(tree) if isinstance(f, ast.JoinedStr) for part in f.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            sql = ''.join(part.value if isinstance(part, ast.Constant) else '?' for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in parts:
            sql = node.value
        else:
            continue
        for match in TASK_SET.finditer(sql):
            if CLAIM_WRITE.search(match[1]):
                owner = next((f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                              and f.lineno <= node.lineno <= f.end_lineno), None)
                yield path, owner


def test_no_runtime_claim_writers():
    root = Path(__file__).resolve().parents[2]
    writers = []
    for package in ('hermes_cli', 'gateway', 'plugins', 'tools', 'agent', 'cron'):
        for path in (root / package).rglob('*.py'):
            writers.extend(_claim_writers(path.relative_to(root).as_posix(), path.read_text(encoding='utf-8')))
    assert writers == [OFFLINE_SCRUB]


def _orphan(conn, tid, status):
    conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
    conn.execute("UPDATE tasks SET claim_lock='legacy', claim_expires=1, "
                 "worker_started_at='old', last_heartbeat_at=1 WHERE id=?", (tid,))
    _protect(conn)


@pytest.mark.parametrize('status', ['ready', 'running'])
@pytest.mark.parametrize('action', ['reclaim', 'block', 'deferred', 'schedule', 'archive', 'complete'])
def test_transition_releases_orphan(board, status, action):
    conn, tid = board
    _orphan(conn, tid, status)
    later = int(time.time()) + 3600
    transition, expected = {
        'reclaim': (lambda: kb.reclaim_task(conn, tid), 'ready'),
        'block': (lambda: kb.block_task(conn, tid, reason="unblock_when: after:+6h"), 'blocked'),
        'deferred': (lambda: kb.block_task(conn, tid, kind='deferred', until=later), 'scheduled'),
        'schedule': (lambda: kb.schedule_task(conn, tid, wake_at=later), 'scheduled'),
        'archive': (lambda: kb.archive_task(conn, tid), 'archived'),
        'complete': (lambda: kb.complete_task(conn, tid, summary='done'), 'done'),
    }[action]
    assert transition()
    row = conn.execute(f"SELECT status, {', '.join(CLAIM_COLUMNS)} FROM tasks WHERE id=?", (tid,)).fetchone()
    assert tuple(row) == (expected, *(None for _ in CLAIM_COLUMNS))
    if expected == 'ready':
        assert kb.claim_task(conn, tid)


def test_expired_orphan_can_be_claimed_again(board):
    conn, tid = board
    _orphan(conn, tid, 'running')
    assert kb.release_stale_claims(conn) == 1
    assert kb.claim_task(conn, tid)


def test_migration_preserves_orphan_owner(board):
    conn, tid = board
    _orphan(conn, tid, 'running')
    kb.init_db()
    kb.init_db()
    with kb.connect_closing() as reopened:
        assert kb.heartbeat_claim(reopened, tid, claimer='legacy')
        assert len(kb.list_runs(reopened, tid)) == 1
        assert kb.complete_task(reopened, tid, summary='done')
        assert kb.get_task(reopened, tid).claim_lock is None
