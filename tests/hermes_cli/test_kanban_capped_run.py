"""A kanban worker that ends on its iteration cap is booked ``capped``, not ``timed_out``.

Only the label changes (run outcome, event kind, error wording). A capped run still goes through
the failure path and counts toward the consecutive-failure circuit breaker, so a worker that keeps
hitting its cap is blocked. A capped run writes ``last_failure_error`` as ``timed_out`` does.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _outcomes(conn, tid: str) -> list[str]:
    return [r["outcome"] for r in conn.execute(
        "SELECT outcome FROM task_runs WHERE task_id = ? ORDER BY id", (tid,))]


def _event_kinds(conn, tid: str) -> list[str]:
    return [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def test_iteration_cap_is_recorded_capped(kanban_home: Path) -> None:
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="capped worker")
        conn.execute("UPDATE tasks SET max_retries = 99 WHERE id = ?", (tid,))
        conn.commit()
        assert kb.claim_task(conn, tid) is not None
        _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 1
        assert _outcomes(conn, tid) == ["capped"]
        kinds = _event_kinds(conn, tid)
        assert "capped" in kinds and "timed_out" not in kinds
        err = conn.execute("SELECT error FROM task_runs WHERE task_id = ?", (tid,)).fetchone()["error"]
        assert "capped" in err


def test_repeated_caps_trip_the_breaker(kanban_home: Path) -> None:
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="caps every run")
        conn.execute("UPDATE tasks SET max_retries = 2 WHERE id = ?", (tid,))
        conn.commit()
        for _ in range(2):
            assert kb.claim_task(conn, tid) is not None
            _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 2
        gave_up = conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'gave_up'", (tid,)
        ).fetchone()
        assert gave_up is not None and '"trigger_outcome": "capped"' in gave_up["payload"]


@pytest.mark.parametrize(("failed", "exit_reason"), [
    (False, "max_iterations_reached(60/60)"),
    (True, "repeated_output"),
])
def test_finalizer_at_the_limit_books_capped_and_counts(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch, failed: bool, exit_reason: str,
) -> None:
    """Every budget-exhausted settlement is ``capped`` and counted, whatever the final turn did."""
    from types import SimpleNamespace

    from agent import turn_finalizer as tf

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="at the limit")
        conn.execute("UPDATE tasks SET max_retries = 2 WHERE id = ?", (tid,))
        conn.commit()
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        monkeypatch.setattr(tf, "is_dispatcher_owned_worker_context", lambda: True)
        for _ in range(2):
            assert kb.claim_task(conn, tid) is not None
            agent = SimpleNamespace(
                max_iterations=60, iteration_budget=SimpleNamespace(remaining=0),
                _memory_write_origin=None,
            )
            tf._resolve_budget_fallback(
                agent, final_response="x", api_call_count=60, interrupted=False, failed=failed,
                messages=[], _turn_exit_reason=exit_reason, _pending_verification_response=None,
                _pending_verification_response_previewed=False, logger=logging.getLogger("test"),
            )
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 2
        assert _outcomes(conn, tid)[0] == "capped"


def test_capped_run_writes_last_failure_error_as_timed_out_does(kanban_home: Path) -> None:
    """A capped run overwrites last_failure_error with the cap text, exactly as timed_out does."""
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="failed, then capped")
        conn.execute("UPDATE tasks SET max_retries = 99 WHERE id = ?", (tid,))
        conn.commit()
        kb.claim_task(conn, tid)
        kbd._record_task_failure(conn, tid, error="real crash: boom", outcome="crashed",
                                 release_claim=True, end_run=True)
        assert kb.claim_task(conn, tid) is not None
        _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
        row = conn.execute("SELECT last_failure_error, consecutive_failures FROM tasks WHERE id = ?",
                           (tid,)).fetchone()
        assert row["last_failure_error"].startswith("Iteration budget exhausted (300/300)")
        assert row["consecutive_failures"] == 2


def test_repeated_caps_diagnostic_names_the_cap() -> None:
    """The repeated-failures diagnostic labels a capped streak ``cap`` and points at the worker log."""
    from hermes_cli.kanban_diagnostics import _rule_repeated_failures

    task = {"id": "t_cap", "status": "blocked", "consecutive_failures": 3, "assignee": "coder",
            "last_failure_error": "Iteration budget exhausted (300/300) — run capped before the task completed"}
    runs = [{"outcome": "capped", "started_at": 3}, {"outcome": "capped", "started_at": 2}]
    [diag] = _rule_repeated_failures(task, [], runs, 0, {"failure_threshold": 3})
    assert diag.title.startswith("Agent cap x3")
    assert any("hermes kanban log t_cap" in (a.label or "") for a in diag.actions)


@pytest.mark.parametrize("outcome", ["timed_out", "capped"])
def test_respawn_guard_reads_a_capped_runs_error_as_current(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """A capped run is a failure outcome for the respawn guard, as timed_out is.

    Were it read as a non-failure outcome, its stamped auth text would count as
    superseded history and the guard would let the card respawn into the same wall.
    """
    from hermes_cli import kanban_db_dispatch as kbd

    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="auth wall", assignee="a")
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute("UPDATE task_runs SET outcome=?, status=?, ended_at=? WHERE id=?",
                     (outcome, outcome, 5_000_000, run_id))
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
            "claim_expires=NULL, worker_pid=NULL, last_failure_error=? WHERE id=?",
            ("provider authentication failed", tid),
        )
        conn.commit()
        monkeypatch.setattr(kb.time, "time", lambda: 5_000_030)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"


def test_quota_repair_streak_walk_passes_a_capped_run(kanban_home: Path) -> None:
    """The quota repair's current-streak walk counts a capped run, as it counts timed_out."""
    from hermes_cli.kanban_quota_repair import reclassify_quota_crashes

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quota, cap, quota, bug", assignee="a", max_retries=4)
        for outcome, stderr in [("crashed", "HTTP 429 rate limit"), ("capped", ""),
                                ("crashed", "quota exceeded"), ("crashed", "Traceback: real bug")]:
            assert kb.claim_task(conn, tid)
            with kb.write_txn(conn):
                rid = kb._end_run(conn, tid, outcome=outcome, status=outcome, error="x")
                kb._append_event(conn, tid, outcome, {"stderr_tail": stderr}, run_id=rid)
                conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, worker_pid=NULL WHERE id=?",
                             (tid,))
            kb._record_task_failure(conn, tid, "x", outcome=outcome)
        assert kb.get_task(conn, tid).status == "blocked"
        reclassify_quota_crashes(conn, dry_run=False)
        task = kb.get_task(conn, tid)
        # Both quota crashes sit in the current streak (the cap between them does not end it).
        assert task.consecutive_failures == 2
        assert task.status == "ready"
