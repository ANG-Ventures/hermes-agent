"""A kanban worker that ends on its iteration cap is named as capped, with no new stored value.

The run outcome and the event kind stay ``timed_out`` (every reader of them is unchanged). The
error text says it: ``capped: run stopped at its iteration cap (used/max) ...``. The readable
surfaces (gateway notifier, watcher notice, TUI, diagnostics) read that text through one helper,
``is_capped_error``, and name the cap instead of a time limit.
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

CAP_ERR = "capped: run stopped at its iteration cap (300/300) before the task completed"


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_iteration_cap_keeps_timed_out_and_says_capped_in_the_error(kanban_home: Path) -> None:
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
        run = conn.execute("SELECT outcome, error FROM task_runs WHERE task_id = ?", (tid,)).fetchone()
        assert run["outcome"] == "timed_out"  # no new stored value
        assert run["error"] == CAP_ERR
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
        assert "timed_out" in kinds and "capped" not in kinds
        assert task.last_failure_error == CAP_ERR


def test_helper_reads_new_and_legacy_cap_text() -> None:
    from gateway.kanban_notify_failures import capped_turns, is_capped_error

    assert is_capped_error(CAP_ERR) and capped_turns(CAP_ERR) == "300"
    assert is_capped_error("Iteration budget exhausted (60/60) — task could not complete")
    assert not is_capped_error("worker exceeded max_runtime (600s)")
    assert not is_capped_error(None) and capped_turns("boom") is None


def test_notifier_names_the_cap_for_a_capped_timed_out() -> None:
    from gateway import kanban_watchers_notifier as wn

    fmt = wn._EVENT_FORMATTERS["timed_out"]
    capped = SimpleNamespace(kind="timed_out", payload={"error": CAP_ERR})
    n = SimpleNamespace(head="HEAD", task_id="t_x", board_tag="", assignee_tag="")
    msg, _, _ = fmt(capped, n)
    assert msg.startswith("⏱ Kanban t_x") and "iteration cap (300 turns)" in msg
    wall = SimpleNamespace(kind="timed_out", payload={"limit_seconds": 600})
    msg, _, _ = fmt(wall, SimpleNamespace(head="HEAD"))
    assert "iteration cap" not in msg and "10" in msg  # today's wording for the wall clock


def test_watcher_and_tui_notice_name_the_cap() -> None:
    from gateway.kanban_notify_failures import format_timed_out_notice
    from tui_gateway import session_notifications as sn

    msg = format_timed_out_notice({"error": CAP_ERR}, task_id="t_x", board_tag="", tag="")
    assert "hit its iteration cap (300 turns)" in msg
    ev = SimpleNamespace(kind="timed_out", payload={"error": CAP_ERR})
    text = sn._format_kanban_event_text({"task_id": "t_x"}, None, ev, "")
    assert text is not None and "iteration cap (300 turns)" in text


def test_repeated_caps_diagnostic_labels_cap() -> None:
    from hermes_cli.kanban_diagnostics import _rule_repeated_failures

    task = {"id": "t_cap", "status": "blocked", "consecutive_failures": 3, "assignee": "coder",
            "last_failure_error": CAP_ERR}
    runs = [{"outcome": "timed_out", "started_at": 3}, {"outcome": "timed_out", "started_at": 2}]
    [diag] = _rule_repeated_failures(task, [], runs, 0, {"failure_threshold": 3})
    assert diag.title.startswith("Agent cap x3")
    task["last_failure_error"] = "worker exceeded max_runtime (600s)"
    [diag] = _rule_repeated_failures(task, [], runs, 0, {"failure_threshold": 3})
    assert diag.title.startswith("Agent timeout x3")
