"""t_f3b12514: what a declared wait does to a timer, a body predicate and an older park (records.waits on)."""
import json
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_waits as waits
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_typed_input import PR, board, cli, snapshot  # noqa: F401 -- fixtures

EVENT = "unblock_when: event:deploy"


def rows(conn, tid):
    return {(w.kind, w.target, w.source) for w in waits.open_waits(conn, tid)}


def payload(conn, tid, kind):
    return json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id DESC",
                                   (tid, kind)).fetchone()[0])


@pytest.fixture
def at():
    return int(time.time()) + 3600


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("repair", [False, True])
def test_event_park_given_a_time_wakes_at_it(board, cli, at, mode, repair):
    home, c = board
    rec.switch(home, waits=mode)
    tid = kb.create_task(c, title="event", body=EVENT)
    cli("schedule", tid, "pending")
    if repair:
        waits.on_tick(c, [tid])
    cli("schedule", tid, "--at", str(at))
    waits.on_tick(c, [tid])
    assert kb.wake_due_scheduled(c, now=at - 1) == []
    assert kb.wake_due_scheduled(c, now=at) == [tid]


def test_event_park_reprojected_keeps_its_source(board, cli, at):
    """A second park on the same body event is still the body's, not the caller's."""
    _, c = board
    tid = kb.create_task(c, title="event", body=EVENT)
    cli("schedule", tid)
    cli("unblock", tid)
    cli("block", tid, "--kind", "transient", "again")
    cli("schedule", tid)
    assert rows(c, tid) == {("event", "deploy", "event")}
    cli("schedule", tid, "--at", str(at))
    assert kb.wake_due_scheduled(c, now=at) == [tid]


@pytest.mark.parametrize("body", [None, EVENT])
def test_declared_event_still_gates_the_time(board, cli, at, body):
    _, c = board
    tid = kb.create_task(c, title="event", body=body)
    cli("schedule", tid, "--at", str(at), "--wait", "event:deploy")
    cli("schedule", tid, "--at", str(at + 60))
    assert ("event", "deploy", "declared") in rows(c, tid)
    assert kb.wake_due_scheduled(c, now=at + 60) == []


def test_declared_event_wins_over_the_same_body_event(board, cli, at):
    _, c = board
    tid = kb.create_task(c, title="event", body=EVENT)
    cli("schedule", tid, "--wait", "event:deploy")
    assert rows(c, tid) == {("event", "deploy", "declared")}
    cli("schedule", tid, "--at", str(at))
    assert kb.wake_due_scheduled(c, now=at) == []


def test_body_event_beside_a_declared_wait(board, cli, at):
    """Only what the caller declared is carried over a re-time."""
    _, c = board
    tid = kb.create_task(c, title="event", body=EVENT)
    cli("schedule", tid, "--wait", PR)
    assert rows(c, tid) == {("event", "deploy", "event"), ("pr_merged", "o/r#1", "declared")}
    cli("schedule", tid, "--at", str(at))
    assert kb.wake_due_scheduled(c, now=at) == []
    wait, = [w for w in waits.open_waits(c, tid) if w.kind == "pr_merged"]
    cli("waits", "close", str(wait.id), "--reason", "merged")
    assert kb.wake_due_scheduled(c, now=at) == [tid]


def test_timer_beats_a_wait_nobody_can_name(board, at):
    """The park event is pruned: the repair writes an `unknown` row, which must not hold the timer."""
    _, c = board
    tid = kb.create_task(c, title="pruned")
    kb.schedule_task(c, tid, wake_at=at)
    c.execute("DELETE FROM task_waits")
    c.execute("DELETE FROM task_events WHERE kind='scheduled'")
    waits.on_tick(c, [tid])
    assert [w.kind for w in waits.open_waits(c, tid)] == ["unknown"]
    assert kb.wake_due_scheduled(c, now=at) == [tid]


@pytest.mark.parametrize("body", [None, EVENT])
def test_wait_alone_on_a_scheduled_card(board, cli, at, body):
    """No new time: refused with nothing written, never a success that recorded no wait."""
    _, c = board
    tid = kb.create_task(c, title="again", body=body)
    cli("schedule", tid, "--at", str(at))
    before = snapshot(c)
    cli("schedule", tid, "--wait", PR, error="cannot schedule")
    assert snapshot(c) == before


def test_tool_wait_alone_on_a_scheduled_card(board, at):
    from tools import kanban_tools

    _, c = board
    tid = kb.create_task(c, title="again", body=EVENT)
    kb.schedule_task(c, tid, wake_at=at)
    before = snapshot(c)
    assert json.loads(kanban_tools._handle_schedule(dict(task_id=tid, board="default", wait=[PR]))).get("error")
    assert snapshot(c) == before


@pytest.mark.parametrize("where", ["body", "reason"])
def test_deferred_keeps_the_text_predicate_an_early_exit(board, cli, at, where):
    _, c = board
    tid = kb.create_task(c, title="both", body="unblock_when: event:q" if where == "body" else None)
    cli("block", tid, "unblock_when: event:q" if where == "reason" else "later", "--kind", "deferred",
        "--until", str(at), "--wait", PR)
    assert rows(c, tid) == {("pr_merged", "o/r#1", "declared"), ("event", "q", "event")}
    waits.reconcile(c, [tid])
    assert kb.wake_due_scheduled(c, now=at) == []
    wait, = [w for w in waits.open_waits(c, tid) if w.kind == "pr_merged"]
    cli("waits", "close", str(wait.id), "--reason", "merged")
    waits.reconcile(c, [tid])
    assert kb.wake_due_scheduled(c, now=at) == [tid]


@pytest.mark.parametrize("kind", [None, "needs_input"])
def test_block_loop_records_the_declared_wait(board, kind):
    _, c = board
    tid = kb.create_task(c, title="loop")
    for _ in range(kb.BLOCK_RECURRENCE_LIMIT):
        assert kb.block_task(c, tid, reason="again", kind=kind, wait=[PR])
        if kb.get_task(c, tid).status == "blocked":
            kb.unblock_task(c, tid)
    assert kb.get_task(c, tid).status == "triage"
    assert payload(c, tid, "block_loop_detected")["waits"] == [["pr_merged", "o/r#1"]]
    # The question a needs_input loop raises stays open beside it: the pager reads that row.
    want = {("pr_merged", "o/r#1", "declared")} | ({("person_step", "triage", "event")} if kind else set())
    assert rows(c, tid) == want
    assert waits.reconcile(c, [tid], apply=False) == []


def test_check_skips_a_running_timer(board, cli, at):
    home, c = board
    tid = kb.create_task(c, title="timer")
    cli("schedule", tid, "--at", str(at), "--wait", PR)
    wait, = waits.open_waits(c, tid)
    cli("waits", "close", str(wait.id), "--reason", "merged")
    assert cli("waits", "--check") == ""
    held = kb.create_task(c, title="no wait at all")
    kb.block_task(c, held, kind="transient", reason="x")
    c.execute("UPDATE task_waits SET state='released' WHERE task_id=?", (held,))
    assert cli("waits", "--check").split() == [held]
    rec.switch(home, waits="off")  # unchanged while off: every parked card without a row
    assert set(cli("waits", "--check").split()) == {tid, held}


@pytest.mark.parametrize("status", ["ready", "todo", "done"])
def test_park_wait_needs_a_parked_card(board, cli, status):
    _, c = board
    tid = kb.create_task(c, title="not parked")
    c.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
    before = snapshot(c)
    cli("waits", "open", tid, PR, error=f"is {status}")
    assert snapshot(c) == before


def test_cli_parks_on_an_event_wait_without_a_body_line(board, cli):
    _, c = board
    tid = kb.create_task(c, title="event")
    assert kb.block_task(c, tid, kind="capability", reason=EVENT)
    cli("schedule", tid)
    assert kb.get_task(c, tid).status == "scheduled"
    assert rows(c, tid) == {("event", "deploy", "event")}


def test_lifecycle_repair_leaves_a_card_parked_on_an_event_wait(board):
    from hermes_cli.kanban_lifecycle_repair import plan

    _, c = board
    tid = kb.create_task(c, title="event")
    assert kb.schedule_task(c, tid, event="deploy")
    assert [change for change in plan(c) if change["id"] == tid] == []
