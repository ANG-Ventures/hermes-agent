"""block_task() classifies an untyped breaker block in place (#117363)."""
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _time_out_once(conn, tid: str) -> None:
    kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, os.getpid())
    started = int(time.time()) - 30
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (started, tid))
        conn.execute(
            "UPDATE task_runs SET started_at = ? "
            "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
            (started, tid),
        )
    assert tid in kbd.enforce_max_runtime(conn, signal_fn=lambda pid, sig: None)


def test_typed_block_classifies_untyped_breaker_block(kanban_home, monkeypatch):
    """Two timeouts trip the breaker untyped; the supervisor's typed block then
    attaches the kind without a status flap, a synthetic run, or lost evidence."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ceiling", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        _time_out_once(conn, tid)
        parked = kb.get_task(conn, tid)
        assert (parked.status, parked.block_kind, parked.block_recurrences) == ("blocked", None, 0)

        assert kb.block_task(conn, tid, reason="needs a human decision", kind="needs_input") is True

        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("blocked", "needs_input", 1)
        assert after.consecutive_failures == parked.consecutive_failures
        assert after.last_failure_error == parked.last_failure_error
        assert after.current_run_id is None
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert (kinds.count("blocked"), kinds.count("gave_up"), kinds.count("timed_out")) == (1, 1, 2)
        assert len(kb.list_runs(conn, tid)) == 2


def test_typed_block_still_refuses_typed_or_live_blocked_cards(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        parked = kb.create_task(conn, title="parked", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, parked)
        _time_out_once(conn, parked)
        assert kb.get_task(conn, parked).status == "blocked"
        stale_run_id = conn.execute(
            "SELECT MAX(id) FROM task_runs WHERE task_id = ?", (parked,)).fetchone()[0]
        assert stale_run_id is not None
        # A worker asserting ownership of its (ended) run cannot classify a parked card.
        assert kb.block_task(conn, parked, reason="mine", kind="needs_input",
                             expected_run_id=stale_run_id) is False
        assert kb.get_task(conn, parked).block_kind is None

        typed = kb.create_task(conn, title="typed once", assignee="worker")
        kb.claim_task(conn, typed)
        assert kb.block_task(conn, typed, reason="decision", kind="needs_input") is True
        assert kb.block_task(conn, typed, reason="again", kind="capability") is False
        assert kb.get_task(conn, typed).block_kind == "needs_input"

        live = kb.create_task(conn, title="live run", assignee="worker")
        kb.claim_task(conn, live)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (live,))
        assert kb.block_task(conn, live, reason="race", kind="needs_input") is False
        assert kb.block_task(conn, live, reason="no kind") is False
        assert kb.get_task(conn, live).block_kind is None


@pytest.mark.parametrize("parent_first", [True, False])
def test_dependency_block_on_creation_hold_routes_to_todo(kanban_home, parent_first):
    """t_9ce6e597 / t_8b6a1648: created blocked, linked to an open blocks parent,
    then ``block --kind dependency``. The card goes to ``todo`` (not classified
    in place into a sticky explicit block) and is promoted when the parent closes."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        if parent_first:
            child = kb.create_task(conn, title="child", assignee="worker",
                                   parents=[parent], initial_status="blocked")
        else:
            child = kb.create_task(conn, title="child", assignee="worker",
                                   initial_status="blocked")
            kb.link_tasks(conn, parent, child)
        assert kb.get_task(conn, child).status == "blocked"

        assert kb.block_task(conn, child, reason="waits on parent", kind="dependency") is True

        after = kb.get_task(conn, child)
        assert (after.status, after.block_kind) == ("todo", "dependency")
        kinds = [e.kind for e in kb.list_events(conn, child)]
        assert "dependency_wait" in kinds
        assert not any(
            e.kind == "blocked" and (e.payload or {}).get("classified_in_place")
            for e in kb.list_events(conn, child)
        )
        assert kb.recompute_ready(conn) == 0  # parent still open

        kb.claim_task(conn, parent)
        kb.complete_task(conn, parent, result="done")
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "ready"


def test_dependency_block_on_breaker_park_still_classified_in_place(kanban_home, monkeypatch):
    """Control: an untyped, run-free breaker park keeps the classify-in-place
    path even for kind=dependency with an open parent."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        tid = kb.create_task(conn, title="ceiling", assignee="worker", max_runtime_seconds=1)
        _time_out_once(conn, tid)
        _time_out_once(conn, tid)
        assert kb.get_task(conn, tid).status == "blocked"
        kb.link_tasks(conn, parent, tid)
        assert kb.get_task(conn, tid).status == "blocked"

        assert kb.block_task(conn, tid, reason="waits", kind="dependency") is True

        after = kb.get_task(conn, tid)
        assert (after.status, after.block_kind, after.block_recurrences) == ("blocked", "dependency", 1)
        classified = [e for e in kb.list_events(conn, tid) if e.kind == "blocked"]
        assert len(classified) == 1 and classified[0].payload.get("classified_in_place") is True
        assert "dependency_wait" not in [e.kind for e in kb.list_events(conn, tid)]
