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
