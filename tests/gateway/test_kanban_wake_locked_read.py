"""A board read of a wake path raises "database is locked" once, then works: one turn, never none, never two (t_3c1ed728).

``connect_readonly`` can raise it whenever the board is busy. Each scenario drives the real tick (and, for a child, the
real dispatched task) with the fault on one named reader, then ticks on until the wake is settled.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import sys

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_owner_wake as ow
from gateway import kanban_wake_defer as defer
from gateway import kanban_wake_freshness as fresh
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom
from tests.gateway import test_kanban_wake_defer as deferred
from tests.gateway import test_obligation_wake_freshness as duties
from hermes_cli import kanban_db as kb

env, board = boom.env, deferred.board
store, decisions = duties.store, duties.decisions


@pytest.fixture(autouse=True)
def _fresh_memo():
    fresh._RELEASED.clear()
    fresh._LOGGED.clear()


class LockedOnce:
    """``kb.connect_readonly``, refusing the first read made by the function named ``reader`` (``always``: every one)."""

    def __init__(self, monkeypatch, reader, message="database is locked", always=False):
        self.reader, self.real, self.raised, self.seen = reader, kb.connect_readonly, 0, []
        self.message, self.always = message, always
        monkeypatch.setattr(kb, "connect_readonly", self)

    def __call__(self, *args, **kwargs):
        frame = sys._getframe(1)
        while frame.f_code.co_name in ("_readonly", "on_board", "<lambda>"):
            frame = frame.f_back
        self.seen.append(frame.f_code.co_name)
        if frame.f_code.co_name == self.reader and (self.always or not self.raised):
            self.raised += 1
            raise sqlite3.OperationalError(self.message)
        return self.real(*args, **kwargs)


def _released(turns) -> list:
    """The turns a busy session really runs: each passes the check at its dequeue."""
    return [t for t in turns if not fresh.filter_event(t)]


def _ticks(env, n=3) -> list:
    for _ in range(n):
        ow.runner_state(env["runner"]).last_wake.clear()   # a second wake would not hide behind the window
        boom._tick(env)
    return env["adapter"].handled


@pytest.mark.parametrize("reader", ["scan", "read_card", "_drop_redundant", "read_status", "_session_acted"])
def test_owner_wake(env, monkeypatch, reader):
    tid = boom._card(env, auto=False)
    boom._tick(env)
    with kb.connect_closing() as conn:
        kb.block_task(conn, tid, reason="A or B?", kind="needs_input")
    lock = LockedOnce(monkeypatch, reader)
    turns = _released(_ticks(env))
    assert lock.raised, lock.seen
    assert [tid in t.text for t in turns] == [True]


def test_owner_wake_of_a_stuck_card(env, monkeypatch):
    tid = boom._card(env, auto=False)
    boom._tick(env)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
        kb._append_event(conn, tid, "crashed", {"error": "boom"})
    lock = LockedOnce(monkeypatch, "terminal_pending_items")
    turns = _released(_ticks(env))
    assert lock.raised, lock.seen
    assert [tid in t.text for t in turns] == [True]


def _with_a_child(env):
    """The real dispatched task; its child surfaces what it read."""
    def child(_parent, _goal, _mode):
        entry = next(e for e in boom._claims().values() if e["state"] == "running")
        return "completed", boom._verdict(entry, "surface", summary="the owner decides")

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: boom._resolved())
    env["monkeypatch"].setattr(ah, "run_child", child)
    env["monkeypatch"].setattr(ah, "run_entry", boom._REAL_RUN_ENTRY)
    env["monkeypatch"].setattr(ah, "_alive", boom._REAL_ALIVE)


def _settle(env):
    async def go():
        ah._INFLIGHT.clear()   # the tasks of the loop before
        for _ in range(4):
            for tick in (ow.tick, ah.reconcile):   # each on its own, as the watcher runs them: a failed one costs a tick
                with contextlib.suppress(sqlite3.OperationalError):
                    await tick(env["runner"])
            await asyncio.gather(*ah._INFLIGHT.values())
    asyncio.run(go())
    return env["adapter"].handled


@pytest.mark.parametrize("reader", ["scan", "read_card", "_owner_candidates", "card_snapshot", "stale_surface_reason",
                                    "_board_delivered", "_closed_news", "read_status"])
@pytest.mark.parametrize("kind", ["crash", "notice"])
def test_boomerang_wake(env, monkeypatch, reader, kind):
    if kind == "notice":
        tid = boom._owner_notice_card(env)
    else:
        tid = boom._mechanical_card(env)
    _with_a_child(env)
    lock = LockedOnce(monkeypatch, reader)
    turns = _released(_settle(env))
    assert lock.raised, lock.seen
    assert [tid in t.text for t in turns] == [True]


@pytest.mark.parametrize("reader", ["_read_drop_reason", "read_verified_home_sid"])
def test_deferred_wake(board, monkeypatch, caplog, reader):
    lock = LockedOnce(monkeypatch, reader)
    tid, adapter, runner = deferred._deferred_runner(board, monkeypatch, caplog)
    runner._kanban_wake_gate._dispatcher_state = deferred.FakeDispatcher("admitting")
    deferred._set_load(runner, 10.0)
    fired = [asyncio.run(defer.tick(runner)) for _ in range(3)]
    assert lock.raised, lock.seen
    assert sum(fired) == 1 and [tid in t.text for t in adapter.handled] == [True]


@pytest.mark.parametrize("reader,how,turns", [("_closed_verdict", "receipt", 0), ("_closed_verdict", "surfaced", 1),
                                              ("board_has_receipt", "receipt", 0)])
def test_a_verdict_on_the_board_before_a_restart(env, monkeypatch, reader, how, turns):
    """The child had answered when the gateway died. The next boot does not run the wake a second time."""
    tid = boom._card(env)
    boom._worker_close(tid)
    held = ah.STATE_EXECUTING if reader == "board_has_receipt" else ah.STATE_RUNNING
    entry = boom._claimed_entry(env, tid, state=held, action="acknowledge")
    boom._verdict_on_board(entry, how)
    boom._kill(env, entry)
    lock = LockedOnce(monkeypatch, reader)
    _settle(env)
    assert lock.raised, lock.seen
    assert len(env["dispatched"]) == 1 and len(env["adapter"].handled) == turns
    assert not [line for line in env["adapter"].sent if line.startswith("⚠️")]


@pytest.mark.parametrize("window", [0.0, 0.001])   # alone, or in a batch of completions
def test_a_turn_delivered_before_a_restart(env, monkeypatch, window):
    """Delivered and marked on the board, then the gateway died before the pending row was dropped."""
    monkeypatch.setattr(ah, "COALESCE_WINDOW_S", window)
    tid = boom._card(env)
    boom._worker_close(tid)
    entry, state = boom._claimed_entry(env, tid, state=ah.STATE_TERMINAL), ah.BoomerangWakeState()
    ah.enqueue_handback(entry, {"summary": "ready", "action": "complete"}, state=state, turn_text="the read")
    for part in (ah.PART_TURN, ah.PART_LINE):
        ah._mark_delivered(None, tid, entry["delegation_id"], part)
    lock = LockedOnce(monkeypatch, "_board_delivered")
    _settle(env)
    assert lock.raised, lock.seen
    assert env["adapter"].handled == [] and env["adapter"].sent == [] and state.handbacks() == {}


@pytest.mark.parametrize("answered", [False, True])
def test_a_deadman_page_waiting_for_the_first_read_child(env, monkeypatch, answered):
    tid, first = boom._running_handoff(env, 3510)
    boom._deadman_event(tid, first["event_id"])
    boom._tick(env)
    if answered:
        ah.BoomerangWakeState().update_claim(first["key"], state=ah.STATE_TERMINAL, outcome="surfaced",
                                             resurface_delivered=True)
        boom._kill(env, first)
    env["adapter"].handled.clear()
    lock = LockedOnce(monkeypatch, "_episode_claims")
    _settle(env)
    assert lock.raised, lock.seen
    assert env["dispatched"][1:] == [] and env["adapter"].handled == []


def test_a_wake_rerun_after_a_restart(env, monkeypatch):
    tid = boom._mechanical_card(env)
    boom._tick(env)
    boom._kill(env, env["dispatched"][0])
    _with_a_child(env)
    monkeypatch.setattr(ah.wake_queue, "_CHECK_RETRY_S", 0)
    lock = LockedOnce(monkeypatch, "read_wake_card")
    turns = _released(_settle(env))
    assert lock.raised, lock.seen
    assert [tid in t.text for t in turns] == [True]


def test_an_obligation_wake(store, decisions, monkeypatch):
    event = duties._enqueue(store, duties._text(["ob_66296ecbf9d0"]))
    lock = LockedOnce(monkeypatch, "filter_obligations")
    assert _released([event, event]) == [event, event] and lock.raised


def _deadman_child_answers(env, action="surface", **verdict):
    """A review_deadman claim whose child comes back with its finding: the real run_entry from there on."""
    tid = boom._card(env)
    boom._human_handback(tid, 3520)
    boom._raw_event(tid, "review_deadman", {})
    entry = boom._claimed_entry(env, tid, row="review_deadman", kind="review_deadman")
    boom._run(env, entry, "completed", boom._verdict(entry, action, summary="the finding", **verdict))


@pytest.mark.parametrize("fault,reads", [
    ({}, 2),                                               # busy once: read again
    ({"always": True}, 3),                                 # busy for good: the finding goes out without the read
    ({"message": "unable to open database file"}, 1),      # does not pass by itself: the same, at once
])
def test_a_deadman_finding_survives_a_failed_owner_read(env, monkeypatch, fault, reads):
    monkeypatch.setattr(ah.wake_queue, "_CHECK_RETRY_S", 0)
    lock = LockedOnce(monkeypatch, "deadman_owner_acted", **fault)
    _deadman_child_answers(env)
    assert lock.seen.count("deadman_owner_acted") == reads
    assert ["the finding" in t.text for t in env["adapter"].handled] == [True]
    assert not [line for line in env["adapter"].sent if "failed" in line]


@pytest.mark.parametrize("broken", ["open", "write"])
def test_a_why_waits_finding_reaches_the_owner_when_the_board_cannot_take_it(env, monkeypatch, broken):
    monkeypatch.setattr(ah.wake_queue, "_CHECK_RETRY_S", 0)
    LockedOnce(monkeypatch, "deadman_owner_acted", always=True)
    connect, write = kb.connect, ah._write_action

    def no_open(*args, **kwargs):
        if "_execute_verdict" in (sys._getframe(1).f_code.co_name, sys._getframe(2).f_code.co_name):   # over ``on_board``
            raise sqlite3.OperationalError("unable to open database file")
        return connect(*args, **kwargs)

    def no_write(*_args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kb, "connect", no_open if broken == "open" else connect)
    monkeypatch.setattr(ah, "_write_action", no_write if broken == "write" else write)
    _deadman_child_answers(env, "comment_why_waits", why_waits={
        "pr_state": "open, red on lint", "last_operator_action": "none", "flips_when": "lint is green"})
    (turn,) = [t.text for t in env["adapter"].handled]
    assert "the finding" in turn and "PR: open, red on lint" in turn and "flips when: lint is green" in turn


def test_a_deadman_finding_is_still_dropped_when_the_retried_read_says_the_owner_acted(env, monkeypatch):
    monkeypatch.setattr(ah.wake_queue, "_CHECK_RETRY_S", 0)
    real = ah.deadman_owner_acted
    calls = []

    def acted(entry):
        calls.append(entry)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        real(entry)
        return True

    monkeypatch.setattr(ah, "deadman_owner_acted", acted)
    _deadman_child_answers(env)
    assert len(calls) == 2 and env["adapter"].handled == []


# An OperationalError that is not "busy" does not pass by itself: the wake goes on without the read, it never waits.
_BROKEN = {"message": "unable to open database file", "always": True}


@pytest.mark.parametrize("window", [0.0, 0.001])
def test_a_pending_turn_whose_board_never_opens(env, monkeypatch, window):
    monkeypatch.setattr(ah, "COALESCE_WINDOW_S", window)
    tid = boom._card(env)
    boom._worker_close(tid)
    entry, state = boom._claimed_entry(env, tid, state=ah.STATE_TERMINAL), ah.BoomerangWakeState()
    ah.enqueue_handback(entry, {"summary": "ready", "action": "complete"}, state=state, turn_text="the read")
    lock = LockedOnce(monkeypatch, "_board_delivered", **_BROKEN)
    turns = _settle(env)
    assert lock.raised, lock.seen
    assert ["the read" in t.text for t in turns] == [True]
    lock.always = False   # the board opens again: the row closes, no second turn
    assert len(_settle(env)) == 1 and state.handbacks() == {}


def test_a_waiting_deadman_page_whose_board_never_opens(env, monkeypatch):
    tid, first = boom._running_handoff(env, 3510)
    boom._deadman_event(tid, first["event_id"])
    boom._tick(env)
    env["adapter"].handled.clear()
    monkeypatch.setattr(ah.wake_queue, "_CHECK_RETRY_S", 0)
    lock = LockedOnce(monkeypatch, "_episode_claims", **_BROKEN)
    _settle(env)
    assert lock.raised, lock.seen
    # Dispatched; its child cannot read the board either, so the page itself goes to the owner.
    page = boom._claims()[f"default|{tid}|{first['event_id'] + 1}"]
    assert page["outcome"] == "redispatched_after_wait"
    assert [tid in t.text for t in env["adapter"].handled] == [True]


def test_a_restart_claim_whose_board_never_opens(env, monkeypatch):
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, action="acknowledge")
    boom._verdict_on_board(entry, "receipt")
    boom._kill(env, entry)
    ah.BoomerangWakeState().bump_restart_retry(tid)   # the redispatch is spent: the owner is told
    lock = LockedOnce(monkeypatch, "_closed_verdict", **_BROKEN)
    _settle(env)
    assert lock.raised, lock.seen
    assert [line for line in env["adapter"].sent if "boomerang-wake" in line] == [
        f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"]
