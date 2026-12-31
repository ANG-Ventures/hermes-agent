"""A worker started by hand holds the run its own ``hermes kanban claim`` printed, or it does not start."""
from __future__ import annotations

import logging
import os
import re

import pytest

from agent import delegation_context as dc
from agent import execution
from hermes_cli import kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture(autouse=True)
def _outside_any_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (*dc.KANBAN_ENV_KEYS, dc.KANBAN_OWNER_PID_ENV, dc.DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.setenv(key, "")  # recorded first, so what the launch sets is undone
        monkeypatch.delenv(key)
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    execution.enter_process_from_env()


def _claim(board: str, tid: str) -> str:
    """The run id as a person reads it off the command."""
    said = kanban.run_slash(f"--board {board} claim {tid}")
    run = re.search(r"^Run: (\d+)$", said, re.M)
    assert run and f"Claimed {tid}\nWorkspace: " in said, said
    return run[1]


def _start_chat(monkeypatch: pytest.MonkeyPatch, tid: str, run_id: str | None) -> None:
    """``hermes chat --kanban-worker``: its first step, before any model or session."""
    from hermes_cli import main

    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    if run_id is not None:
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", run_id)
    execution.enter_process_from_env()
    main._claim_card_for_chat(main._light_chat_parser().parse_args(["chat", "--kanban-worker"]))


def _rows(conn) -> list:
    return [[tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("tasks", "task_runs", "task_events")]


@pytest.mark.parametrize("board", ["default", "side"])
def test_the_printed_run_gets_one_cap_receipt(kanban_pins: None, monkeypatch: pytest.MonkeyPatch, board: str) -> None:
    from agent.turn_finalizer import _record_kanban_budget_exhausted

    kb.init_db()
    if board != "default":
        kb.create_board(board)
    with kbc.connect_closing(board=board) as conn:
        tid = kb.create_task(conn, title="by hand", assignee="default", max_retries=5)
        run_id = _claim(board, tid)
        _start_chat(monkeypatch, tid, run_id)
        assert execution.current().owns_card and execution.current().run_id == int(run_id)

        for _ in range(2):  # more than one exit path reports the cap
            _record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger("test"))

        assert [(r["id"], r["outcome"]) for r in conn.execute("SELECT id, outcome FROM task_runs")] \
            == [(int(run_id), "timed_out")]
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE kind = 'timed_out'").fetchone()[0] == 1
        task = kb.get_task(conn, tid)
        assert (task.status, task.consecutive_failures) == ("ready", 1)


@pytest.mark.parametrize("given, said", [
    (None, 'the number on the "Run:" line'), ("", 'the number on the "Run:" line'), ("abc", "(got 'abc')"),
    ("0", "run 0 does not hold"), ("999", "run 999 does not hold"),
    ("replaced", "does not hold"), ("ended", "does not hold"),
])
def test_no_start_without_the_run_that_holds_the_card(monkeypatch: pytest.MonkeyPatch, given, said) -> None:
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="by hand", assignee="default", max_retries=5)
        run_id = _claim("default", tid)
        if given in ("replaced", "ended"):
            kbd._record_task_failure(conn, tid, "host lost", outcome="reclaimed", infrastructure=True,
                                     release_claim=True, end_run=True)
            if given == "replaced":
                assert _claim("default", tid) != run_id
            given = run_id
        before = _rows(conn)

        with pytest.raises(SystemExit) as refused:
            _start_chat(monkeypatch, tid, given)

        assert said in str(refused.value.code) and "No session was started." in str(refused.value.code)
        assert dc.KANBAN_OWNER_PID_ENV not in os.environ and not execution.current().owns_card
        assert _rows(conn) == before
