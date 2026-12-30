"""Exit 126/127 is INFRASTRUCTURE, not a task failure.

Provenance: card t_263e7303, incident 2026-09-21 12:08→12:47 PT. The deploy-only
runtime tree went missing for ~38 minutes. ``~/.local/bin/hermes`` execs
``<runtime>/venv/bin/hermes``; with that path absent the shim exited 127, so EVERY
worker spawned in the window died before running a single line of task code.
The dispatcher classified those as ``nonzero_exit`` → ``crashed``, counted a
failure against each task, and flipped innocent CARDS (t_671fd52c, t_6cb36405,
t_25dbd0f7) to blocked. The cards recovered on their own once the venv returned,
proving the blocked state was pure noise.

These tests pin the class: an exit that happened BEFORE the worker started cannot
be attributed to the task.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

from tests.hermes_cli import test_kanban_loop_reattach as reattach
from tests.hermes_cli.test_kanban_loop_host import card  # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_pause_hold import GONE_PID, home  # noqa: F401  (fixture)


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    kb.init_db()
    kb._recent_worker_exits.clear()
    with kb.connect_closing() as conn:
        yield conn
    kb._recent_worker_exits.clear()


def claim(conn, title="infra probe"):
    tid = kb.create_task(conn, title=title, assignee="worker")
    task = kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, 99999999)
    return task


def receipt(task, code):
    path = kb.kanban_db_path().parent / "runs" / f"{task.id}.{task.current_run_id}.exit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"exit_code": code, "failure_reason": None, "ts": time.time()}))
    return path


# --------------------------------------------------------------- classifier
@pytest.mark.parametrize("code", [126, 127])
def test_classifier_names_the_infra_class(code):
    """Both shell "could not execute" codes map to infra, not a crash."""
    assert kb._classify_worker_exit.__module__  # sanity: symbol exists
    kbd._record_worker_exit(4242, code << 8)
    try:
        assert kb._classify_worker_exit(4242) == ("infra_unavailable", code)
    finally:
        kb._recent_worker_exits.pop(4242, None)


@pytest.mark.parametrize("code", [1, 2, 3, 70, 125, 128])
def test_neighbouring_codes_are_still_real_failures(code):
    """The class must stay NARROW: only 126/127 are pre-start failures."""
    kbd._record_worker_exit(4243, code << 8)
    try:
        kind, got = kb._classify_worker_exit(4243)
        assert (kind, got) == ("nonzero_exit", code)
    finally:
        kb._recent_worker_exits.pop(4243, None)


# --------------------------------------------------------------- reclaim path
@pytest.mark.parametrize("code", [126, 127])
def test_infra_exit_requeues_without_blaming_the_card(board, monkeypatch, code):
    """The load-bearing assertion: no failure counted, card not blocked."""
    task = claim(board)
    receipt(task, code)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd.detect_crashed_workers(board)

    current = kb.get_task(board, task.id)
    assert current.status == "ready", "an infra outage must not park the card"
    assert current.consecutive_failures == 0, "the task did not fail — it never ran"

    run = board.execute(
        "SELECT * FROM task_runs WHERE id=?", (task.current_run_id,)
    ).fetchone()
    assert run["outcome"] == "infra_unavailable"
    meta = json.loads(run["metadata"])
    assert meta["exit_code"] == code
    assert meta["exit_class"] == "infra_unavailable"

    assert task.id in kbd.detect_crashed_workers._last_infra_unavailable
    assert task.id not in kbd.detect_crashed_workers._last_rate_limited, (
        "an infra outage is not a quota wall; the board must not say it is"
    )
    assert task.id not in kbd.detect_crashed_workers._last_auto_blocked


def test_infra_exit_emits_its_own_event_kind(board, monkeypatch):
    task = claim(board)
    receipt(task, 127)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd.detect_crashed_workers(board)
    kinds = [
        r["kind"] for r in board.execute(
            "SELECT kind FROM task_events WHERE task_id=?", (task.id,)
        ).fetchall()
    ]
    assert "infra_unavailable" in kinds
    assert "crashed" not in kinds, "a deploy-window outage is not a crash"


def test_infra_exit_defers_the_respawn(board, monkeypatch):
    """Requeue, but don't spin: re-spawning instantly just re-hits the outage."""
    task = claim(board)
    receipt(task, 127)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd.detect_crashed_workers(board)
    current = kb.get_task(board, task.id)
    assert current.next_eligible_at >= int(time.time()) + 295
    assert kbd.check_respawn_guard(board, task.id) == "rate_limit_cooldown"


def test_repeated_infra_exits_never_trip_the_breaker(board, monkeypatch):
    """A 38-minute outage is many ticks. None of them may block the card."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    tid = kb.create_task(board, title="long outage", assignee="worker")
    for _ in range(8):
        board.execute(
            "UPDATE tasks SET status='ready', next_eligible_at=NULL WHERE id=?", (tid,)
        )
        task = kb.claim_task(board, tid)
        kbd._set_worker_pid(board, tid, 99999999)
        receipt(task, 127)
        kbd.detect_crashed_workers(board)
    current = kb.get_task(board, tid)
    assert current.consecutive_failures == 0
    assert current.status == "ready"


def test_infra_run_is_neutral_for_the_protocol_violation_streak(board, monkeypatch):
    """An un-runnable harness must neither consume nor extend the violation budget."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    tid = kb.create_task(board, title="streak probe", assignee="worker")

    # one real protocol violation (clean exit, still running)
    task = kb.claim_task(board, tid)
    kbd._set_worker_pid(board, tid, 99999999)
    receipt(task, 0)
    kbd.detect_crashed_workers(board)
    assert kbd._protocol_violation_streak(board, tid) == 1

    # an infra exit on top of it is NEUTRAL — the streak is unchanged
    board.execute(
        "UPDATE tasks SET status='ready', next_eligible_at=NULL WHERE id=?", (tid,)
    )
    task = kb.claim_task(board, tid)
    kbd._set_worker_pid(board, tid, 99999999)
    receipt(task, 127)
    kbd.detect_crashed_workers(board)
    assert kbd._protocol_violation_streak(board, tid) == 1


def test_status_fallback_classifies_infra_without_a_receipt(board, monkeypatch):
    """Legacy path: no exit receipt, only the reaped wait status."""
    task = claim(board)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd._record_worker_exit(99999999, 127 << 8)
    kbd.detect_crashed_workers(board)
    assert kb.get_task(board, task.id).consecutive_failures == 0
    assert task.id in kbd.detect_crashed_workers._last_infra_unavailable


# --------------------------------------------------------------- a stub's own 126
@pytest.mark.parametrize("ended, lost, reason", [
    ({"how": "unreachable", "seconds": 1044}, {"rc": 255}, "no connection to it for 1044 s"),
    (None, {"rc": 255, "why": "its stub proved nothing for 15 minutes, so it ended itself"},
     "its stub proved nothing for 15 minutes, so it ended itself"),
    (None, {"rc": 93, "why": "x", "fault": "its disk is full"}, "its disk is full"),
    (None, {"rc": 1}, "its connection ended with rc 1"),
])
def test_a_lost_pool_host_loop_is_named_with_its_host_and_reason(board, monkeypatch, ended, lost, reason):
    """2026-12-29 10:25: ci-box was off the network for 17 minutes. Its runs were booked as a worker CLI that could
    not be executed, and nothing the board showed named the host or the reason (t_9b53ab91)."""
    from hermes_cli import kanban_loop_stub as stub
    task = claim(board)
    with kb.write_txn(board):
        for kind, said in ((stub.ENDED, ended), (stub.LOST, lost)):
            if said:
                kb._append_event(board, task.id, kind, {"host": "ci-box", **said}, run_id=task.current_run_id)
    receipt(task, stub.INFRA_EXIT)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd.detect_crashed_workers(board)

    run = board.execute("SELECT * FROM task_runs WHERE id=?", (task.current_run_id,)).fetchone()
    assert f"its worker loop on ci-box was lost: {reason} (infrastructure" in run["error"]
    assert "could not be executed" not in run["error"]
    said = json.loads(run["metadata"])["loop_host_lost"]
    assert (said["host"], said["rc"], said["reason"]) == ("ci-box", lost["rc"], reason)
    current = kb.get_task(board, task.id)
    assert (run["outcome"], current.status, current.consecutive_failures) == ("infra_unavailable", "ready", 0)
    assert kbd.check_respawn_guard(board, task.id) == "rate_limit_cooldown"


@pytest.mark.platforms("linux")      # as the scenario it runs
def test_a_host_that_goes_away_under_a_real_loop_is_what_the_board_names(card, tmp_path, monkeypatch, capfd):  # health: allow F811 -- pytest fixtures
    """The outage itself: a real stub and loop, a host that stops answering, and what the sweep books of the exit."""
    reattach.test_a_run_whose_host_stays_away_is_given_up_with_the_place_of_its_unread_output(
        card, tmp_path, monkeypatch, capfd)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_recorded_worker_alive", lambda *a, **k: False)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    monkeypatch.setitem(kb._recent_worker_exits, GONE_PID, (126, time.time()))
    with kb.connect_closing() as conn:
        kbd._set_worker_pid(conn, card, GONE_PID)
        kbd.detect_crashed_workers(conn)
        error = kb.get_task(conn, card).last_failure_error
    assert re.search(r"exited 126 — its worker loop on pool-1 was lost: no connection to it for \d+ s ", error), error


def test_the_loss_of_an_earlier_run_is_not_the_reason_of_this_one(board, monkeypatch):
    from hermes_cli import kanban_loop_stub as stub
    task = claim(board)
    with kb.write_txn(board):
        kb._append_event(board, task.id, stub.LOST, {"host": "ci-box", "rc": 255}, run_id=task.current_run_id + 1000)
    receipt(task, 127)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kbd.detect_crashed_workers(board)
    run = board.execute("SELECT * FROM task_runs WHERE id=?", (task.current_run_id,)).fetchone()
    assert "the worker CLI could not be executed" in run["error"]
    assert "loop_host_lost" not in json.loads(run["metadata"])


# --------------------------------------------------------------- mutation guard
def test_mutation_removing_the_class_reblames_the_card(board, monkeypatch):
    """Prove the gate is LOAD-BEARING: with 127 out of the infra set, the card
    goes back to being blamed (failure counted, crashed outcome). If this test
    ever passes with the class removed, the class is not doing anything."""
    task = claim(board)
    receipt(task, 127)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(kb, "KANBAN_INFRA_EXIT_CODES", frozenset())

    kbd.detect_crashed_workers(board)

    current = kb.get_task(board, task.id)
    assert current.consecutive_failures == 1, (
        "mutant did not change behaviour — the infra class is inert"
    )
    run = board.execute(
        "SELECT * FROM task_runs WHERE id=?", (task.current_run_id,)
    ).fetchone()
    assert run["outcome"] == "crashed"
