"""A kanban worker that ends on its iteration cap is booked ``capped``, not a failure.

It used to be booked ``timed_out`` through ``_record_task_failure``, counting toward the
consecutive-failure circuit breaker, so a card that capped ``failure_limit`` times was blocked as if
it had crashed. Now the run closes with outcome ``capped``, the claim is released, and
``consecutive_failures`` is unchanged.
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


def test_iteration_cap_is_recorded_capped_and_never_trips_the_breaker(kanban_home: Path) -> None:
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="capped worker")
        # Three caps in a row; the default breaker limit would block on timed_out failures.
        for _ in range(3):
            assert kb.claim_task(conn, tid) is not None
            _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
            task = kb.get_task(conn, tid)
            assert task.status == "ready"
            assert task.consecutive_failures == 0
        outcomes = [r["outcome"] for r in conn.execute(
            "SELECT outcome FROM task_runs WHERE task_id = ? ORDER BY id", (tid,))]
        assert outcomes == ["capped", "capped", "capped"]
        kinds = {r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))}
        assert "capped" in kinds and "gave_up" not in kinds and "timed_out" not in kinds


def test_timed_out_still_counts_toward_the_breaker(kanban_home: Path) -> None:
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="real failure")
        kb.claim_task(conn, tid)
        kbd._record_task_failure(conn, tid, error="boom", outcome="timed_out",
                                 release_claim=True, end_run=True)
        assert kb.get_task(conn, tid).consecutive_failures == 1


def _finalize_at_limit(monkeypatch, tid: str, *, failed: bool, exit_reason: str,
                       last_round_rejected: bool = False) -> None:
    """Drive the real finalizer's budget path at 60/60 against the real board."""
    from types import SimpleNamespace

    from agent import turn_finalizer as tf

    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setattr(tf, "is_dispatcher_owned_worker_context", lambda: True)
    agent = SimpleNamespace(
        max_iterations=60, iteration_budget=SimpleNamespace(remaining=0),
        _memory_write_origin=None, _last_tool_round_rejected=last_round_rejected,
    )
    tf._resolve_budget_fallback(
        agent, final_response="x", api_call_count=60, interrupted=False, failed=failed,
        messages=[], _turn_exit_reason=exit_reason, _pending_verification_response=None,
        _pending_verification_response_previewed=False, logger=logging.getLogger("test"),
    )


def test_real_failure_on_the_last_iteration_still_trips_the_breaker(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prism 2d2891b40c9c repro: max_retries=2, two failed finalizations at 60/60 must block the card."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="fails on the last iteration")
        conn.execute("UPDATE tasks SET max_retries = 2 WHERE id = ?", (tid,))
        conn.commit()
        for _ in range(2):
            assert kb.claim_task(conn, tid) is not None
            _finalize_at_limit(monkeypatch, tid, failed=True, exit_reason="repeated_output")
        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == 2
        assert task.status == "blocked"
        outcomes = [r["outcome"] for r in conn.execute(
            "SELECT outcome FROM task_runs WHERE task_id = ? ORDER BY id", (tid,))]
        assert "capped" not in outcomes


def test_cap_reached_without_error_is_capped(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="stopped by the cap")
        assert kb.claim_task(conn, tid) is not None
        _finalize_at_limit(monkeypatch, tid, failed=False, exit_reason="max_iterations_reached(60/60)")
        task = kb.get_task(conn, tid)
        assert task.status == "ready" and task.consecutive_failures == 0
        assert conn.execute("SELECT outcome FROM task_runs WHERE task_id = ?",
                            (tid,)).fetchone()["outcome"] == "capped"


def test_capped_run_keeps_the_previous_failure_in_diagnostics(kanban_home: Path) -> None:
    """Prism 60676c765e71: a capped run must not overwrite last_failure_error."""
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    from hermes_cli import kanban_db_dispatch as kbd

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="failed, then capped")
        kb.claim_task(conn, tid)
        kbd._record_task_failure(conn, tid, error="real crash: boom", outcome="crashed",
                                 release_claim=True, end_run=True)
        assert kb.claim_task(conn, tid) is not None
        _record_kanban_budget_exhausted(tid, 300, 300, logging.getLogger("test"))
        row = conn.execute("SELECT last_failure_error, consecutive_failures FROM tasks WHERE id = ?",
                           (tid,)).fetchone()
        assert row["last_failure_error"] == "real crash: boom"
        assert row["consecutive_failures"] == 1


def test_rejected_tool_batch_on_the_last_iteration_still_trips_the_breaker(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prism edc811d29505: an invalid-JSON / unknown-tool batch on the last iteration is not a clean cap."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bad tool call on the last iteration")
        conn.execute("UPDATE tasks SET max_retries = 2 WHERE id = ?", (tid,))
        conn.commit()
        for _ in range(2):
            assert kb.claim_task(conn, tid) is not None
            _finalize_at_limit(monkeypatch, tid, failed=False,
                               exit_reason="max_iterations_reached(60/60)", last_round_rejected=True)
        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == 2
        assert task.status == "blocked"

