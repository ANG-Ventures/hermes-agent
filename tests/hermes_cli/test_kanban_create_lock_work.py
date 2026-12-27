"""What ``create_task`` and the dispatcher read while other board writers wait (t_0413fb9d)."""
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_mint_lint, model_policy


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with kbc.connect_closing() as conn:
        yield conn


def _lock_is_free():
    other = sqlite3.connect(kb.kanban_db_path(), isolation_level=None, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


def test_the_route_is_checked_before_the_write_lock(conn, monkeypatch):
    free = []
    monkeypatch.setattr(model_policy, "validate_worker_alias_pin", lambda *_a: free.append(_lock_is_free()))
    monkeypatch.setattr(model_policy, "validate_assignee_route", lambda *_a, **_kw: free.append(_lock_is_free()))
    kb.create_task(conn, title="card", assignee="alpha")
    assert free == [True, True]


def test_a_route_refusal_still_comes_after_the_parent_check_and_leaves_no_card(conn, monkeypatch):
    def refuse(*_a, **_kw):
        raise ValueError("flagship refused")
    monkeypatch.setattr(model_policy, "validate_assignee_route", refuse)
    with pytest.raises(ValueError, match="unknown parent"):
        kb.create_task(conn, title="card", assignee="alpha", parents=["t_00000000"])
    with pytest.raises(ValueError, match="flagship refused"):
        kb.create_task(conn, title="card", assignee="alpha")
    assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def _plans(conn, call):
    """The query plan of every SELECT that ``call`` runs."""
    seen = []
    conn.set_trace_callback(lambda sql: seen.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
    call()
    conn.set_trace_callback(None)
    return [" / ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)) for sql in seen]


def test_the_duplicate_checks_do_not_read_every_card(conn):
    title = "one two three four five six"
    [near] = _plans(conn, lambda: kb.find_near_duplicates(conn, title=title, body="b"))
    [still_open] = _plans(conn, lambda: kanban_mint_lint.find_open_duplicates(conn, title=title))
    assert "idx_events_kind_created" in near and "SCAN tasks" not in near and "idx_tasks_tenant" not in near
    assert "idx_tasks_status" in still_open and "SCAN tasks" not in still_open


def test_collision_scopes_read_the_recent_blocks_once(conn):
    old, recent, ready = (kb.create_task(conn, title=t, assignee="alpha") for t in ("old", "recent", "ready"))
    now = int(time.time())
    with kbc.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id IN (?, ?)", (old, recent))
        for tid, at in ((old, now - kb.DISPATCH_COLLISION_RECENT_BLOCKED_SECONDS - 60), (recent, now)):
            conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, 'blocked', ?)", (tid, at))
    assert set(kb._load_dispatch_collision_scopes(conn)) == {recent}
    plans = _plans(conn, lambda: kb._load_dispatch_collision_scopes(conn))
    assert len(plans) == 3 and not any("CORRELATED" in plan for plan in plans)
