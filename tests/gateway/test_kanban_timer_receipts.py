"""t_ab4a0ffa: every parked card's timer end that reaches its chat leaves a receipt, also when 13 end in one second.

7 days to 2026-12-31: 29 timer ends had no release-log row, 25 of them named inside combined messages of 18 to 49 cards.
Real parks, the board's own waker, the real notifier and owner-wake; the receipts are read from the log on disk.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from gateway import kanban_owner_wake as ow
from gateway import kanban_wake_defer, kanban_wake_window
from gateway import kanban_wake_freshness as fresh
from hermes_cli import kanban_db as kb

from tests.gateway import test_kanban_boomerang_wake_dispatch as dispatch
from tests.gateway._kanban_wake_tick import tick
from tests.gateway.test_kanban_wake_rows import _fresh_memo, _queue, _rows as _all_rows  # noqa: F401
from tests.gateway.test_kanban_wake_window import _window

env = dispatch.env
CLUSTER = 13


def _rows():
    """Without the handback the end of a park writes again: these cards have no subscription, and its row says so."""
    return [r for r in _all_rows() if r["kinds"] != ["review_requested"]]


def _parked(env, reason) -> str:
    tid = dispatch._card(env, title=reason)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:apollo' WHERE id = ?", (tid,))
    with kb.connect_closing() as conn:
        assert kb.schedule_task(conn, tid, reason=reason, wake_at=int(time.time()) + 3600)
    return tid


def _cluster(env, n=CLUSTER) -> dict:
    """*n* parks that end in the same second: card -> the id of its ``schedule_elapsed``."""
    tids = [_parked(env, f"reason-{i:02d}.") for i in range(n)]
    with kb.connect_closing() as conn:
        assert sorted(kb.wake_due_scheduled(conn, now=int(time.time()) + 3600)) == sorted(tids)
        return {tid: next(e.id for e in kb.list_events(conn, tid) if e.kind == "schedule_elapsed") for tid in tids}


def _alone(env, turn):
    return [turn]


def _past_the_wake_budget(env, turn):
    """The chat is busy and its wake slots are taken: the turn joins the queue's ``[wake digest]``."""
    env["runner"]._BUSY_QUEUE_MAX_SYSTEM = 0
    env["owner"] = env["group"]
    return [_queue(env, turn)]


@pytest.mark.parametrize("route", [_alone, _past_the_wake_budget])
def test_a_cluster_of_timer_ends_leaves_one_receipt_each(env, route):
    ends = _cluster(env)
    (turn,) = tick(env)
    (message,) = route(env, turn)
    assert _rows() == [], "nothing is delivered yet"
    before = time.time()
    assert fresh.filter_event(message) is False
    rows = _rows()
    assert sorted((r["card"], r["event"]) for r in rows) == sorted(ends.items())
    assert {(r["action"], r["chat"], r["message_cards"]) for r in rows} == {
        ("delivered", f"discord:{dispatch.CHAT}", CLUSTER)}
    assert len({r["message"] for r in rows}) == 1 and all(r["released_at"] >= before for r in rows)
    assert all(tid in message.text for tid in ends) and all(f"reason-{i:02d}." in message.text for i in range(CLUSTER))


def test_a_cluster_that_waited_in_the_window_leaves_one_receipt_each(env):
    """12 cards fit in one message: the 13th leaves right behind it, and is not lost."""
    env["adapter"].gateway_runner = env["runner"]
    _window(min_wait=120, max_wait=600, max_cards=12)
    ends = _cluster(env)

    async def go():
        await ow.tick(env["runner"], use_default_pr_health=False)
        assert env["adapter"].handled == [], "all wait"
        store = kanban_wake_defer._state(env["runner"])
        store.window_watch.cancel()   # one releaser: this test
        _window(min_wait=0)
        for send in await kanban_wake_window.release_due(env["runner"]) or ():
            await send
        assert store.window == [], "none is left behind"

    asyncio.run(go())
    messages = env["adapter"].handled
    for message in messages:
        assert fresh.filter_event(message) is False
    rows = _rows()
    assert sorted((r["card"], r["event"], r["action"]) for r in rows) == sorted((t, e, "delivered") for t, e in ends.items())
    assert sorted(r.get("message_cards", 1) for r in rows) == [1] + [12] * 12
    said = "\n".join(m.text for m in messages)
    assert all(f"reason-{i:02d}." in said for i in range(CLUSTER))


def test_a_timer_end_alone_in_its_message_says_where_it_went(env):
    ((tid, eid),) = _cluster(env, 1).items()
    (turn,) = tick(env)
    fresh.filter_event(turn)
    (row,) = _rows()
    assert (row["card"], row["event"], row["kinds"], row["chat"]) == (
        tid, eid, ["schedule_elapsed"], f"discord:{dispatch.CHAT}") and "message" not in row


def test_a_timer_line_replaced_in_a_busy_queue_is_recorded_as_replaced(env):
    """The one way a waiting timer end loses its text: a later wake of the SAME card takes its slot. The chat still
    hears of the card, but not why it was parked."""
    ((tid, eid),) = _cluster(env, 1).items()
    (timer,) = tick(env)
    card = {"board": "default", "task_id": tid, "title": "t",
            "items": [{"event_id": eid + 1, "kind": "mechanical_wake", "trigger": "mechanical_wake", "event_ts": 1}]}
    assert asyncio.run(ow.deliver_turn(env["runner"], env["group"], ow.render_prompt([card]), [card])) is True
    env["owner"] = env["group"]
    waiting = _queue(env, timer, env["adapter"].handled[-1])
    assert tid in waiting.text and "reason-00." not in waiting.text
    (row,) = _rows()
    assert (row["card"], row["event"], row["action"]) == (tid, eid, "replaced") and row["replaced_by"]
