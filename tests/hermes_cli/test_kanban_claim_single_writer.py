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


def _lose_run(conn, tid):
    """A restored board that has the card's claim and not its run: the worker still names the run it started with."""
    run_id = kb.claim_task(conn, tid).current_run_id
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_runs WHERE id=?", (run_id,))
    return run_id


@pytest.mark.parametrize('counts_from_before', [False, True])   # the next new id is one of the lost ones
def test_a_lost_run_comes_back_under_the_id_its_worker_uses(board, counts_from_before):
    conn, burnt = board
    conn.execute("INSERT INTO task_runs (task_id, status, started_at, ended_at) VALUES (?, 'done', 1, 2)", (burnt,))
    cards = [kb.create_task(conn, title=title, assignee="worker") for title in ("one", "two")]
    lost = {tid: _lose_run(conn, tid) for tid in cards}
    no_id = kb.create_task(conn, title="from before runs", assignee="worker")
    conn.execute("UPDATE tasks SET status='running', claim_lock='old' WHERE id=?", (no_id,))
    if counts_from_before:
        conn.execute("UPDATE sqlite_sequence SET seq=1 WHERE name='task_runs'")
    kb.init_db()
    assert kb.get_task(conn, no_id).current_run_id not in (None, *lost.values())
    for tid, run_id in lost.items():
        assert dispatch.heartbeat_worker(conn, tid, expected_run_id=run_id)
        assert kb.block_task(conn, tid, reason="unblock_when: after:+6h", expected_run_id=run_id)
        assert [(r.id, r.outcome) for r in kb.list_runs(conn, tid)] == [(run_id, 'blocked')]


@pytest.mark.parametrize('taken_by', ['a run', 'events', 'another pointer'])
def test_a_lost_run_does_not_take_an_id_of_another_card(board, taken_by):
    conn, tid = board
    lost = _lose_run(conn, tid)
    other = kb.create_task(conn, title='other', assignee='worker')
    if taken_by == 'a run':
        conn.execute("INSERT INTO task_runs (id, task_id, status, started_at, ended_at) VALUES (?, ?, 'done', 1, 2)",
                     (lost, other))
    elif taken_by == 'events':
        with kb.write_txn(conn):
            kb._append_event(conn, other, 'spawned', {'pid': 1}, run_id=lost)
    else:
        conn.execute("UPDATE tasks SET status='running', claim_lock='x', current_run_id=? WHERE id=?", (lost, other))
    kb.init_db()
    run, = kb.list_runs(conn, tid)
    assert run.id != lost and kb.get_task(conn, tid).current_run_id == run.id
    assert kb.heartbeat_claim(conn, tid, claimer=run.claim_lock)


def _before_claim_mirror(conn):
    """A board from a backup that has no claim triggers yet."""
    for name in ('trg_runs_claim_open', 'trg_runs_claim_change', 'trg_tasks_orphan_claim'):
        conn.execute(f'DROP TRIGGER {name}')


def _unended_blocked_run(conn, tid):
    conn.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES (?, 'blocked', 1)", (tid,))


@pytest.mark.parametrize('board_state', ['no triggers', 'no triggers, unended run of its own', 'unended run of another card'])
def test_a_lost_run_keeps_its_id_when_the_cleanup_clears_pointers(board, board_state):
    conn, tid = board
    other = kb.create_task(conn, title='other', assignee='worker')
    lost = _lose_run(conn, tid)
    if 'no triggers' in board_state:
        _before_claim_mirror(conn)
    if 'unended' in board_state:
        _unended_blocked_run(conn, tid if 'own' in board_state else other)
    kb.init_db()
    assert dispatch.heartbeat_worker(conn, tid, expected_run_id=lost)
    assert kb.block_task(conn, tid, reason="unblock_when: after:+6h", expected_run_id=lost)


@pytest.mark.parametrize('status', ['running', 'ready'])
@pytest.mark.parametrize('board_state', ['no triggers', 'unended run'])
def test_a_pointer_the_cleanup_clears_still_keeps_its_id_from_another_card(board, board_state, status):
    conn, tid = board
    other, third = (kb.create_task(conn, title=t, assignee='worker') for t in ('other', 'third'))
    lost = _lose_run(conn, tid)
    conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='task_runs'", (lost + 10,))
    conn.execute("UPDATE tasks SET status=?, claim_lock='x', current_run_id=? WHERE id=?", (status, lost, other))
    if board_state == 'no triggers':
        _before_claim_mirror(conn)
    else:
        _unended_blocked_run(conn, third)
    kb.init_db()
    run, = kb.list_runs(conn, tid)
    assert run.id != lost and kb.get_task(conn, tid).current_run_id == run.id


def test_a_pointer_that_is_no_number_gets_a_new_run(board):
    conn, tid = board
    _lose_run(conn, tid)
    conn.execute("UPDATE tasks SET current_run_id='r-1' WHERE id=?", (tid,))
    _before_claim_mirror(conn)
    kb.init_db()
    run, = kb.list_runs(conn, tid)
    assert dispatch.heartbeat_worker(conn, tid, expected_run_id=run.id)
