"""Board-wake children have their own cap and a FIFO queue; no wake is lost in it (t_af5e0309)."""

from __future__ import annotations

import asyncio
import gc
import json
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, strategies as st

from gateway import kanban_wake_freshness as fresh
from gateway import kanban_wake_queue as wq
from gateway import status as gateway_status
from gateway.config import Platform
from gateway.kanban_home_route import HomeTarget
from gateway.kanban_wake_disposition import AUTO, Disposition
from gateway.session import SessionSource
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from tests.waiting import async_wait_until
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    _REAL_ALIVE, _REAL_RUN_ENTRY, HANDED_OVER, HUMAN, _card, _claimed_entry, _claims, _config, _green, _human_handback,
    _kill, _mechanical_card, _reconcile, _resolved, _sub, _tick, _verdict, _worker_close, ah, env as wake_env,
)
from tests.gateway.test_kanban_boomerang_merge_hold import _comment, _post, _with_hold_rows


@pytest.fixture
def children(request, monkeypatch):
    """``run_entry`` replaced by a child that runs until ``finish(task_id)``; ``started`` is the start order."""
    env = request.getfixturevalue("wake_env")
    monkeypatch.setattr(wq, "read_cap", lambda: env["cap"])
    monkeypatch.setattr(ah, "_alive", _REAL_ALIVE)
    monkeypatch.setattr(wq, "_CHECK_RETRY_S", 0.0)
    env["cap"], env["started"], ends = 1, [], {}

    async def child(_runner, entry, state):
        env["started"].append(entry)
        await ends.setdefault(entry["task_id"], asyncio.Event()).wait()
        state.update_claim(entry["key"], state=ah.STATE_TERMINAL, outcome="surfaced")

    async def finish(tid):
        ends.setdefault(tid, asyncio.Event()).set()
        await _settle(env)

    monkeypatch.setattr(ah, "run_entry", child)
    env["finish"], env["ends"] = finish, ends
    return env


async def _settle(env):
    """Wait until every wake's task has ended, runs a child nobody ended yet, or waits with its claim saying so."""
    def quiet():
        claims = _claims()
        running = {e["key"] for e in env["started"]
                   if not (e["task_id"] in env["ends"] and env["ends"][e["task_id"]].is_set())}
        waiting = {t.entry["key"] for t in wq.QUEUE._waiting if claims[t.entry["key"]].get("queued_at")}
        return all(task.done() or key in running | waiting for key, task in ah._INFLIGHT.items())

    await async_wait_until(quiet)


async def _wake(env, tid, event_id, row="review_deadman", text="wake", home=None, route=None, kind="review_deadman"):
    assert await ah.dispatch(
        env["runner"], board=None, task={"id": tid, "title": "t"}, event_id=event_id, kind=kind,
        event_ts=0, disposition=Disposition(AUTO, "fork", 0, row), wake_text=text,
        home_sid=home or env["group"].session_id, route=route or {}, path="test")
    await _settle(env)


def _stop(env, before):
    """``before`` in one gateway process, which then ends: its tasks, queue and children are gone."""
    asyncio.run(before())
    ah._INFLIGHT.clear()
    env["monkeypatch"].setattr(wq, "QUEUE", wq.WakeQueue())
    env["started"].clear()
    env["ends"].clear()


def _restart(env, before, after):
    """``before`` in one gateway process, ``after`` in the next."""
    _stop(env, before)

    async def boot():
        await wq.reconcile_tick(env["runner"])
        await _settle(env)
        await after()

    asyncio.run(boot())


def _ids(env):
    return [e["task_id"] for e in env["started"]]


def test_wakes_past_the_cap_wait_and_start_in_arrival_order(children):
    tids = [_card(children, title=f"c{i}") for i in range(5)]
    children["cap"] = 2

    async def go():
        for n, tid in enumerate(tids):
            await _wake(children, tid, 100 + n)
        assert _ids(children) == tids[:2]
        assert (wq.QUEUE.snapshot()["running"], wq.QUEUE.snapshot()["queued"]) == (2, 3)
        await children["finish"](tids[1])   # any free slot goes to the longest waiting wake
        assert _ids(children) == tids[:3]
        for tid in tids:
            await children["finish"](tid)

    asyncio.run(go())
    assert _ids(children) == tids
    assert {c["state"] for c in _claims().values()} == {ah.STATE_TERMINAL}


def test_cap_zero_starts_every_wake_at_once(children):
    tids = [_card(children, title=f"c{i}") for i in range(6)]
    children["cap"] = 0

    async def go():
        for n, tid in enumerate(tids):
            await _wake(children, tid, 100 + n)
        assert _ids(children) == tids
        for tid in tids:
            await children["finish"](tid)

    asyncio.run(go())


def test_a_finished_wake_leaves_nothing_of_itself_in_memory(children, monkeypatch):
    """t_be1b2f25: a gateway kept every finished wake's task, its context and so its parsed claim archive: 36 GB in 8 h."""
    from gateway.kanban_wake_child_route import CURRENT_ROUTE

    states = []

    async def child(_runner, entry, state):
        states.append(weakref.ref(state))
        CURRENT_ROUTE.set({"fall_back": ah._FallBackGate(_runner, state, entry["key"], None, "fork")})
        state.update_claim(entry["key"], state=ah.STATE_TERMINAL, outcome="surfaced")

    monkeypatch.setattr(ah, "run_entry", child)
    tids = [_card(children, title=f"c{i}") for i in range(3)]

    async def go():
        for n, tid in enumerate(tids):
            await _wake(children, tid, 100 + n)
        await asyncio.sleep(0)   # the last task's done callbacks
        gc.collect()
        assert len(states) == 3 and [ref() for ref in states] == [None] * 3
        assert ah._INFLIGHT == {}

    asyncio.run(go())


def test_a_newer_wake_for_the_card_takes_the_waiting_ones_place_and_text(children):
    busy, card, other = (_card(children, title=t) for t in ("busy", "card", "other"))

    async def go():
        await _wake(children, busy, 100)
        await _wake(children, card, 101, text="first page")
        await _wake(children, other, 102)
        await _wake(children, card, 103, text="second page")
        for tid in (busy, card, other):
            await children["finish"](tid)

    asyncio.run(go())
    assert _ids(children) == [busy, card, other]   # one child for the card, in the older wake's place
    ran = children["started"][1]
    assert ran["event_id"] == 103 and "second page" in ran["wake_text"] and "first page" in ran["wake_text"]
    older = _claims()[ah.claim_key(None, card, 101)]
    assert (older["state"], older["outcome"], older["merged_into"]) == (ah.STATE_TERMINAL, "merged", ran["key"])


@pytest.mark.parametrize("old, new, merged", [
    ({}, {}, True),
    ({"row": "completed"}, {"row": "review_deadman"}, False),             # another read, same card state
    ({"row": "completed", "status": "done"}, {"row": "changes_requested", "status": "ready"}, True),
    ({"row": "mechanical_wake"}, {"row": "mechanical_wake"}, False),      # two jobs, two reports
    ({"row": "mechanical_wake", "status": "ready"}, {"row": "completed", "status": "done"}, False),
    ({"home_sid": "a"}, {"home_sid": "b"}, False),
    ({"home_key": "a"}, {"home_key": "b"}, False),                        # one operator: alias, two chats
    ({"home_key": None}, {"home_key": None}, False),                      # no live home: not known to be the same
    ({"board": "a"}, {"board": "b"}, False),
    ({"event_id": 9}, {"event_id": 8}, False),
])
def test_merge_rule(old, new, merged):
    base = {"board": "default", "task_id": "t_1", "home_sid": "h", "home_key": "k", "row": "review_deadman", "status": "review"}
    assert wq.supersedes({**base, "event_id": 2, **new}, {**base, "event_id": 1, **old}) is merged


def test_a_child_that_fails_or_is_cancelled_frees_its_slot(children, monkeypatch):
    tids = [_card(children, title=f"c{i}") for i in range(4)]
    seen = []

    async def child(_runner, entry, _state):
        seen.append(entry["task_id"])
        children["started"].append(entry)   # what _settle reads
        if entry["task_id"] == tids[0]:
            raise RuntimeError("boom")
        if entry["task_id"] == tids[1]:
            await asyncio.Event().wait()

    monkeypatch.setattr(ah, "run_entry", child)

    async def go():
        for n, tid in enumerate(tids):
            await _wake(children, tid, 100 + n)
        assert seen == tids[:2]
        ah._INFLIGHT[ah.claim_key(None, tids[2], 102)].cancel()   # a waiting wake
        ah._INFLIGHT[ah.claim_key(None, tids[1], 101)].cancel()   # the running one
        await async_wait_until(lambda: len(seen) == 3 and all(t.done() for t in ah._INFLIGHT.values()))

    asyncio.run(go())
    assert seen == [tids[0], tids[1], tids[3]]
    assert _claims()[ah.claim_key(None, tids[2], 102)]["state"] in ah.OPEN_STATES   # still owed: reconcile has it
    assert wq.QUEUE.snapshot()["running"] == wq.QUEUE.snapshot()["queued"] == 0


def test_a_wake_waiting_past_the_child_budget_is_not_cancelled_and_a_restart_reruns_it(children):
    busy, waiting = _card(children, title="busy"), _card(children, title="waiting")
    late = time.time() + (ah.MAX_MINUTES + 5) * 60
    key = ah.claim_key(None, waiting, 101)

    async def before():
        await _wake(children, busy, 100)
        await _wake(children, waiting, 101)
        state = ah.BoomerangWakeState()
        state.update_claim(ah.claim_key(None, busy, 100), state=ah.STATE_TERMINAL, outcome="surfaced")
        await ah.reconcile(children["runner"], now=late, state=state)
        assert _claims()[key]["state"] == ah.STATE_CLAIMED

    asyncio.run(before())   # its loop ends with the wake still queued: the restart
    ah._INFLIGHT.clear()
    assert _ids(children) == [busy]

    async def after():
        await ah.reconcile(children["runner"], now=late)
        await _settle(children)
        assert _ids(children) == [busy, waiting]
        assert _claims()[key]["state"] == ah.STATE_CLAIMED   # the same claim, now with its slot
        assert _claims()[key]["slot_at"]
        await children["finish"](waiting)

    asyncio.run(after())
    assert _claims()[key]["outcome"] == "surfaced"


def test_a_merged_wake_keeps_its_inherited_place_after_a_restart(children):
    busy, a, b = (_card(children, title=t) for t in ("busy", "a", "b"))

    async def before():
        await _wake(children, busy, 100)
        await _wake(children, a, 101)
        await _wake(children, b, 102)
        await _wake(children, a, 103)
        assert [t.entry["event_id"] for t in wq.QUEUE._waiting] == [103, 102]
        ah.BoomerangWakeState().update_claim(ah.claim_key(None, busy, 100), state=ah.STATE_TERMINAL, outcome="surfaced")

    async def after():
        assert _ids(children) == [a]
        await children["finish"](a)
        await children["finish"](b)

    _restart(children, before, after)
    assert [e["event_id"] for e in children["started"]] == [103, 102]


def test_a_boot_gives_no_slot_to_a_new_wake_before_the_ones_that_waited(children):
    """The real notifier: its first tick finds three waiting claims and one new event."""
    busy, *waiting = (_card(children, title=f"c{i}") for i in range(4))

    async def before():
        await _wake(children, busy, 100)
        for n, tid in enumerate(waiting):
            await _wake(children, tid, 101 + n)
        ah.BoomerangWakeState().update_claim(ah.claim_key(None, busy, 100), state=ah.STATE_TERMINAL, outcome="surfaced")

    _stop(children, before)
    new = _mechanical_card(children)
    _tick(children)
    assert _ids(children) == waiting[:1]
    assert [c["task_id"] for c in _claims().values()].count(new) == 1   # admitted, and still waiting

    ah._INFLIGHT.clear()
    children["monkeypatch"].setattr(wq, "QUEUE", wq.WakeQueue())
    children["started"].clear()

    async def drain():
        await wq.reconcile_tick(children["runner"])
        for tid in [*waiting, new]:
            await children["finish"](tid)

    asyncio.run(drain())
    assert _ids(children) == [*waiting, new]


def test_a_wake_admitted_before_the_first_reconcile_waits_behind_the_older_ones(children):
    busy, old, new = (_card(children, title=t) for t in ("busy", "old", "new"))

    async def before():
        await _wake(children, busy, 100)
        await _wake(children, old, 101)

    async def boot():
        await _wake(children, new, 102)
        assert _ids(children) == []
        await wq.reconcile_tick(children["runner"])
        await _settle(children)
        for tid in (busy, old, new):   # ``busy`` was running: its rerun keeps its place too
            assert _ids(children)[-1] == tid
            await children["finish"](tid)

    _stop(children, before)
    asyncio.run(boot())
    assert _ids(children) == [busy, old, new]


def test_a_failed_first_reconcile_does_not_hold_the_queue_shut(children, monkeypatch):
    card = _card(children, title="card")

    async def broken(_runner):
        raise RuntimeError("one bad claim")

    monkeypatch.setattr(wq, "QUEUE", wq.WakeQueue())
    monkeypatch.setattr(ah, "reconcile", broken)

    async def go():
        await _wake(children, card, 101)
        await wq.reconcile_tick(children["runner"])
        await children["finish"](card)

    asyncio.run(go())
    assert _ids(children) == [card]


def test_a_chain_of_merges_is_one_write(children):
    """A is merged into B and B into C while B's own write has not landed: C's write closes both."""
    busy, card = _card(children, title="busy"), _card(children, title="card")
    gate, write = threading.Event(), wq._write_wait
    claims_after_c = []

    def slow_b(entry, *rest):
        if entry["event_id"] == 102:
            gate.wait(10)
        done = write(entry, *rest)
        if entry["event_id"] == 103:
            claims_after_c.append(_claims())
            gate.set()
        return done

    async def go():
        await _wake(children, busy, 100)
        await _wake(children, card, 101)
        children["monkeypatch"].setattr(wq, "_write_wait", slow_b)
        b = asyncio.ensure_future(_wake(children, card, 102))
        await async_wait_until(lambda: [t.entry["event_id"] for t in wq.QUEUE._waiting] == [102])
        await asyncio.gather(b, _wake(children, card, 103))
        for tid in (busy, card):
            await children["finish"](tid)

    asyncio.run(go())
    assert [claims_after_c[0][ah.claim_key(None, card, e)]["outcome"] for e in (101, 102)] == ["merged"] * 2
    assert [e["event_id"] for e in children["started"]] == [100, 103]


@pytest.mark.parametrize("stale_snapshot", [False, True])
def test_a_reconcile_during_a_merge_does_not_run_the_older_wake_too(children, stale_snapshot):
    """False: the merge is decided but not on disk yet. True: reconcile read the claims before the merge."""
    busy, card = _card(children, title="busy"), _card(children, title="card")
    gate, write = threading.Event(), wq._write_wait

    async def go():
        await _wake(children, busy, 100)
        await _wake(children, card, 101)
        state, before = ah.BoomerangWakeState(), _claims()
        if stale_snapshot:
            state.claims = lambda: before
            await _wake(children, card, 102)
            await ah.reconcile(children["runner"], state=state)
        else:
            children["monkeypatch"].setattr(wq, "_write_wait", lambda *a: (gate.wait(10), write(*a))[1])
            merge = asyncio.ensure_future(_wake(children, card, 102))
            await async_wait_until(lambda: [t.entry["event_id"] for t in wq.QUEUE._waiting] == [102])
            await ah.reconcile(children["runner"], state=state)
            gate.set()
            await merge
        await _settle(children)
        for tid in (busy, card):
            await children["finish"](tid)

    asyncio.run(go())
    assert [e["event_id"] for e in children["started"]] == [100, 102]


def test_wakes_that_never_started_spend_no_restart_retry(children):
    """Two waiting wakes of one card: each gets its child after the restart, none goes to the owner as lost."""
    busy, card = _card(children, title="busy"), _card(children, title="card")

    async def before():
        await _wake(children, busy, 100)
        for event_id in (101, 102):
            await _wake(children, card, event_id, row="mechanical_wake", kind="mechanical_wake")
        ah.BoomerangWakeState().update_claim(ah.claim_key(None, busy, 100), state=ah.STATE_TERMINAL, outcome="surfaced")

    async def after():
        assert [e["event_id"] for e in children["started"]] == [101]
        assert ah.BoomerangWakeState().restart_spent(card) == 0
        await children["finish"](card)

    _restart(children, before, after)
    assert [e["event_id"] for e in children["started"]] == [101, 102]
    assert {c["outcome"] for c in _claims().values()} == {"surfaced"}


def test_retry_child_cut_again_is_lost_once_with_per_wake_budget(request):
    """Restart cut -> redispatch -> the retry child is cut too: one lost line, wake re-delivered."""
    env = request.getfixturevalue("wake_env")
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid, state=ah.STATE_RUNNING)
    _kill(env, entry)
    _reconcile(env)
    redo = env["dispatched"][-1]
    _kill(env, redo)
    assert _reconcile(env) == 1
    assert _reconcile(env) == 0
    assert env["dispatched"][-1] is redo and len(env["dispatched"]) == 2
    assert [s for s in env["adapter"].sent if "boomerang-wake" in s] == [
        f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {HANDED_OVER}"]
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    state = ah.BoomerangWakeState()
    assert state.get_claim(redo["key"])["outcome"] == "lost"
    assert state.restart_spent(tid) == 1, "a lost wake refunded the restart retry"


def test_a_wake_cut_between_its_slot_and_its_child_spends_no_restart_retry(children):
    card = _card(children, title="card")

    async def resolving(_runner, _entry, _state):   # holds a slot; the claim is not ``running`` yet
        await asyncio.Event().wait()

    fake = ah.run_entry
    children["monkeypatch"].setattr(ah, "run_entry", resolving)
    key = ah.claim_key(None, card, 101)

    async def before():
        assert await ah.dispatch(
            children["runner"], board=None, task={"id": card, "title": "t"}, event_id=101, kind="mechanical_wake",
            event_ts=0, disposition=Disposition(AUTO, "fork", 0, "mechanical_wake"), wake_text="w",
            home_sid=children["group"].session_id, route={}, path="test")
        assert _claims()[key]["slot_at"]
        children["monkeypatch"].setattr(ah, "run_entry", fake)

    async def after():
        assert ah.BoomerangWakeState().restart_spent(card) == 0
        await children["finish"](card)

    _restart(children, before, after)
    assert [e["key"] for e in children["started"]] == [key]


def test_a_slot_freed_by_a_gateway_that_is_stopping_starts_nothing(children):
    busy, card = _card(children, title="busy"), _card(children, title="card")

    async def go():
        await _wake(children, busy, 100)
        await _wake(children, card, 101)
        children["runner"]._draining = True
        await children["finish"](busy)

    asyncio.run(go())
    assert _ids(children) == [busy]
    assert not _claims()[ah.claim_key(None, card, 101)]["slot_at"]   # the next process puts it back in line


def test_operator_alias_wakes_for_two_chats_do_not_merge(children):
    store = children["runner"].session_store
    chats = ["1553876718639390761", "1553876718639390762"]
    for chat in chats:
        store.get_or_create_session(SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="group",
                                                  user_id="1"))
    busy, card = _card(children, title="busy"), _card(children, title="card")

    async def go():
        await _wake(children, busy, 100)
        for event_id, chat in ((101, chats[0]), (102, chats[1]), (103, chats[1])):
            await _wake(children, card, event_id, home="operator:apollo",
                        route={"platform": "discord", "chat_id": chat})
        for tid in (busy, card):
            await children["finish"](tid)

    asyncio.run(go())
    assert [e["event_id"] for e in children["started"]] == [100, 101, 103]


@pytest.fixture
def executor(children, monkeypatch):
    """The real ``run_entry`` for every card but ``busy``; its child answers ``env["action"]``."""
    fake, busy = ah.run_entry, _card(children, title="busy")
    children["busy"], children["children_run"] = busy, []

    async def run(runner, entry, state):
        await (fake if entry["task_id"] == busy else _REAL_RUN_ENTRY)(runner, entry, state)

    def child(_parent, goal, _mode):
        entry = next(c for c in _claims().values() if c.get("verdict_nonce") and c["verdict_nonce"] in goal)
        children["children_run"].append(entry["row"])
        return "completed", _verdict(entry, children["action"])

    monkeypatch.setattr(ah, "run_entry", run)
    monkeypatch.setattr(ah, "parent_resolver", lambda *_a, **_k: _resolved())
    monkeypatch.setattr(ah, "run_child", child)
    return children


def _crashed(tid):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        return conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'crashed', '{}', ?)",
                            (tid, int(time.time()))).lastrowid


def _edit_body(tid, body):
    with kb.connect_closing() as conn:
        assert kb.edit_task(conn, tid, body=body)


def _requeued(tid):
    with kb.connect_closing() as conn:
        return [e.kind for e in kb.list_events(conn, tid)].count("requeued")


@pytest.mark.parametrize("change, ran, outcome", [
    (lambda tid: None, ["crash_first_occurrence"], "retry"),
    (lambda tid: _edit_body(tid, "a clearer body"), ["crash_first_occurrence"], "retry"),
    (lambda tid: _edit_body(tid, "tags: spend"), [], "owner_review"),       # classified again: the owner's call
    (lambda tid: _crashed(tid), ["crash_first_occurrence"], "superseded"),  # the card ran again: no write on it
])
def test_a_wake_that_waited_acts_on_the_card_as_it_is_now(executor, change, ran, outcome):
    card = _card(executor, title="card")
    event_id = _crashed(card)
    key = ah.claim_key(None, card, event_id)
    executor["action"] = "retry"

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, event_id, row="crash_first_occurrence", kind="crashed", text="card crashed")
        await asyncio.to_thread(change, card)
        await executor["finish"](executor["busy"])
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    assert executor["children_run"] == ran
    assert _claims()[key]["outcome"] == outcome
    assert _requeued(card) == (1 if outcome == "retry" else 0)
    assert [e.text for e in executor["adapter"].handled] == (["card crashed"] if outcome == "owner_review" else [])


@pytest.mark.parametrize("comment, ran", [("merge-hold: I read it first", []),
                                          ("merge-hold: release", ["own_repo_review_human"])])
def test_a_merge_hold_posted_while_the_review_wake_waited_starts_no_child(executor, comment, ran):
    """t_4759f1ab: the class is read again after the wait, from the comments as they are then.

    With no hold the child's own surface may be dropped as stale (an owner comment a second newer than the handback),
    so only the held case counts turns."""
    _green(executor, 3231)
    card = _card(executor, title="card")
    _human_handback(card, 3231)
    with kb.connect_closing() as conn:
        event_id = [e.id for e in kb.list_events(conn, card) if e.kind == "review_requested"][-1]
    executor["action"] = "surface"

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, event_id, row="own_repo_review_human", kind="review_requested", text="handback")
        await asyncio.to_thread(_comment, card, "apollo", comment)
        await _drain(executor)

    asyncio.run(go())
    assert executor["children_run"] == ran
    if not ran:
        assert len(executor["adapter"].handled) == 1


@pytest.mark.parametrize("release, ran", [("    merge-hold: release", []),
                                          ("merge-hold: release", ["own_repo_review_human"])])
def test_an_indented_release_posted_while_the_review_wake_waited_starts_no_child(executor, release, ran):
    """t_dfc0d893: the second classification asks the hold row too."""
    _with_hold_rows(executor)
    _green(executor, 3232)
    card = _card(executor, title="card")
    _human_handback(card, 3232)
    with kb.connect_closing() as conn:
        event_id = [e.id for e in kb.list_events(conn, card) if e.kind == "review_requested"][-1]
    executor["action"] = "surface"

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, event_id, row="own_repo_review_human", kind="review_requested", text="handback")
        for body in ("merge-hold: I read it first", release):
            await asyncio.to_thread(_post, card, "apollo", body)
        await _drain(executor)

    asyncio.run(go())
    assert executor["children_run"] == ran


def _reports(env, *tids):
    """One job report (``mechanical_wake``) per card, all behind ``busy``; the cards are then changed by the caller."""
    async def go():
        await _wake(env, env["busy"], 100)
        for n, tid in enumerate(tids):
            await _wake(env, tid, 101 + n, row="mechanical_wake", kind="mechanical_wake", text=f"report {tid}")
    return go


async def _drain(env):
    await env["finish"](env["busy"])
    await asyncio.gather(*ah._INFLIGHT.values())


def test_the_emergency_stop_surfaces_every_waiting_wake_and_starts_no_child(executor):
    tids = [_card(executor, title=f"c{i}") for i in range(5)]
    executor["action"] = "acknowledge"

    async def go():
        await _reports(executor, *tids)()
        _config(False)
        await _drain(executor)

    asyncio.run(go())
    assert executor["children_run"] == []
    assert [e.text for e in executor["adapter"].handled] == [f"report {t}" for t in tids]
    assert {_claims()[ah.claim_key(None, t, 101 + n)]["outcome"] for n, t in enumerate(tids)} == {"owner_review"}
    assert wq.QUEUE.snapshot()["running"] == wq.QUEUE.snapshot()["queued"] == 0


def _other_chat(env, chat="1553876718639390763"):
    return env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="group", user_id=HUMAN))


@pytest.mark.parametrize("change", ["spend", "stop", "none"])
def test_a_card_that_changed_homes_while_its_wake_waited_acts_for_the_new_home(executor, change):
    card, new_home = _card(executor, title="card"), _other_chat(executor)
    _sub(card)
    executor["action"], parents = "acknowledge", []
    old_route = {"platform": "discord", "chat_id": executor["group"].origin.chat_id}

    def parent(_runner, entry):
        parents.append(ah.resolve_home(executor["runner"].session_store, entry["home_sid"], entry["route"]).session_key)
        return _resolved()

    executor["monkeypatch"].setattr(ah, "parent_resolver", parent)
    turns = []

    async def deliver_turn(_runner, home, text, _cards):
        turns.append((home.session_key, text))
        return True

    executor["monkeypatch"].setattr("gateway.kanban_owner_wake.deliver_turn", deliver_turn)

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, 101, row="mechanical_wake", kind="mechanical_wake", text="report", route=old_route)
        with kb.connect_closing() as conn:
            origin = json.dumps({"platform": "discord", "chat_id": new_home.origin.chat_id, "chat_type": "group"})
            assert kbn.rehome_card(conn, card, new_home.session_key, {"origin_json": origin},
                                   HomeTarget("discord", new_home.origin.chat_id, ""), notifier_profile=lambda: "default")
        if change == "spend":
            _edit_body(card, "tags: spend")
        elif change == "stop":
            _config(False)
        await _drain(executor)

    asyncio.run(go())
    claim = _claims()[ah.claim_key(None, card, 101)]
    if change == "none":
        assert parents == [new_home.session_key] and turns == []
        assert claim["outcome"] == "acknowledge"   # a new home alone does not refuse the child's verdict
    else:
        assert parents == [] and turns == [(new_home.session_key, "report")]
        assert claim["outcome"] == "owner_review"


def test_the_route_of_a_waiting_wake_is_one_the_card_still_has(children):
    """The claimed chat while it is subscribed; else the home's chat; else (``operator:``) the waking subscription."""
    card, other = _card(children, title="card"), _other_chat(children)
    here, there = children["group"].origin.chat_id, other.origin.chat_id

    def route(chat):
        claim = {"task_id": card, "event_id": 1, "kind": "completed", "route": {"platform": "discord", "chat_id": chat}}
        return wq._home_now(children["runner"], claim, kbn.read_wake_card(card, 1))["route"]["chat_id"]

    assert route(there) == here            # no subscription: the home session's chat
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=card, platform="discord", chat_id=there, thread_id="", delivery_mode="notify+wake")
    assert route(there) == there
    with kb.connect_closing() as conn:
        kb.set_task_session(conn, card, "operator:apollo")
    assert route(here) == there
    with kb.connect_closing() as conn:   # the wake moves back: ``there`` keeps a notify-only subscription
        kbn.add_notify_sub(conn, task_id=card, platform="discord", chat_id=here, thread_id="", delivery_mode="notify+wake",
                           also=True, takeover=True)
        assert {s["chat_id"]: s["delivery_mode"] for s in kbn.list_notify_subs(conn, card)} == {
            here: "notify+wake", there: "notify"}
    assert route(there) == here


@pytest.mark.parametrize("path, stop, outcome", [
    ("owner-wake", False, "dropped"), ("owner-wake", True, "dropped"), ("notifier", False, "acknowledge")])
def test_an_owner_wake_whose_card_moved_to_a_worker_profile_reaches_nobody_there(executor, monkeypatch, path, stop, outcome):
    """``kanban.wake_owner_profiles`` holds for the home the card has when its wake's turn comes."""
    card, turns = _card(executor, title="card"), []
    moved = executor["runner"].session_store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id="1553876718639390764", chat_type="group", user_id=HUMAN, profile="worker"))
    executor["action"] = "acknowledge"

    async def deliver_turn(_runner, home, text, _cards):
        turns.append(home.session_key)
        return True

    monkeypatch.setattr("gateway.kanban_owner_wake.deliver_turn", deliver_turn)

    async def go():
        await _wake(executor, executor["busy"], 100)
        assert await ah.dispatch(
            executor["runner"], board=None, task={"id": card, "title": "t"}, event_id=101, kind="mechanical_wake",
            event_ts=0, disposition=Disposition(AUTO, "fork", 0, "mechanical_wake"), wake_text="job 7 failed",
            home_sid=executor["group"].session_id, route={}, path=path)
        with kb.connect_closing() as conn:
            kb.set_task_session(conn, card, moved.session_key)
        if stop:
            _config(False)
        await _drain(executor)

    asyncio.run(go())
    assert _claims()[ah.claim_key(None, card, 101)]["outcome"] == outcome
    assert turns == [] and len(executor["children_run"]) == (outcome == "acknowledge")
    if outcome == "dropped":
        [body] = _comments(card)
        assert "'worker' is not an operator profile" in body and "job 7 failed" in body


@pytest.mark.parametrize("row, kind", [("blocked_assess", "blocked"), ("crash_first_occurrence", "crashed")])
def test_a_wake_the_stop_surfaced_reaches_its_owner_past_a_newer_assignee_comment(executor, row, kind):
    """No child ran, so there is no finding that could be stale: the owner has seen nothing of this wake yet."""
    card = _card(executor, title="card")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, card, "review_requested", {"summary": "handed back"})
        kb._append_event(conn, card, kind, {})
        conn.execute("UPDATE task_events SET created_at = created_at - 60 WHERE task_id = ?", (card,))
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", ("blocked" if kind == "blocked" else "ready", card))
        event_id = conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, event_id, row=row, kind=kind, text="which region?")
        _config(False)
        with kb.connect_closing() as conn:
            kb.add_comment(conn, card, "worker", "still waiting for the region")
        await _drain(executor)

    asyncio.run(go())
    [turn] = executor["adapter"].handled
    assert "which region?" in turn.text and executor["children_run"] == []
    assert fresh.filter_event(turn) is False
    assert _claims()[ah.claim_key(None, card, event_id)]["outcome"] == "owner_review"


def _comments(tid):
    with kb.connect_closing() as conn:
        return [c.body for c in kb.list_comments(conn, tid)]


@pytest.mark.parametrize("quote_refused", [False, True])
@pytest.mark.parametrize("change", ["closed", "deleted"])
@pytest.mark.parametrize("row, kind", [("mechanical_wake", "mechanical_wake"), ("crash_first_occurrence", "crashed")])
def test_a_wake_whose_card_ended_while_it_waited_leaves_a_trace(executor, monkeypatch, row, kind, change, quote_refused):
    """A job's report still reaches the home, through the check at the turn's release too. Any other wake is dropped
    with one comment on the card."""
    card = _card(executor, title="card")
    executor["action"] = "surface"
    add = kb.add_comment

    def lint(conn, tid, author, body, *a, **kw):
        if quote_refused and "job 7 failed" in body:
            raise ValueError("BLOCKED by a comment lint")
        return add(conn, tid, author, body, *a, **kw)

    monkeypatch.setattr(kb, "add_comment", lint)

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, 101, row=row, kind=kind, text="job 7 failed\nits log")
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?" if change == "closed"
                         else "DELETE FROM tasks WHERE id = ?", (card,))
        await _drain(executor)

    asyncio.run(go())
    claim, turns = _claims()[ah.claim_key(None, card, 101)], executor["adapter"].handled
    assert executor["children_run"] == [] and claim["state"] == ah.STATE_TERMINAL
    if row == "mechanical_wake":
        assert claim["outcome"] == "owner_review" and [t.text for t in turns] == ["job 7 failed\nits log"]
        assert fresh.filter_event(turns[0]) is False   # the release check does not take it for a stale notice
    else:
        assert claim["outcome"] == "dropped" and turns == []
        if change == "closed":
            [body] = _comments(card)
            assert row in body and "the card is done" in body and ("job 7 failed" in body) is not quote_refused
            assert "its log" not in body


@pytest.mark.parametrize("when", ["parent wait", "second child", "fallback", "cap 0"])
@pytest.mark.parametrize("row, kind", [("mechanical_wake", "mechanical_wake"), ("crash_first_occurrence", "crashed")])
def test_a_stop_set_before_a_child_starts_stops_that_child(executor, monkeypatch, when, row, kind):
    """New wakes with a free slot (or no cap): the stop is set after the notifier's own read of it."""
    from gateway import kanban_wake_child_route as wcr

    card, new_home, ran = _card(executor, title="card"), _other_chat(executor), []
    turns = []

    async def deliver_turn(_runner, home, text, _cards):
        turns.append((home.session_key, text))
        return True

    def stop():
        _config(False)
        with kb.connect_closing() as conn:
            kb.set_task_session(conn, card, new_home.session_id)

    async def parent(*_a, **_k):
        if when in ("parent wait", "cap 0"):
            await asyncio.to_thread(stop)
        return SimpleNamespace(session_id="s", provider="p", model="m"), "fork"

    def child(_parent, _goal, _mode, _route=None):
        ran.append(1)
        stop()
        return "interrupted" if when == "second child" else "failed", "lease lost"

    monkeypatch.setattr("gateway.kanban_owner_wake.deliver_turn", deliver_turn)
    monkeypatch.setattr(ah, "parent_resolver", parent)
    if when == "fallback":
        monkeypatch.setattr(ah, "run_child", ah._run_child_delegate)
        monkeypatch.setattr(ah, "_run_child_once", child)
        monkeypatch.setattr(ah, "_wake_route", lambda *_a: {"model": "x", "provider": "p", "label": "x"})
        monkeypatch.setattr(wcr, "shown", str)
    else:
        monkeypatch.setattr(ah, "run_child", child)
    executor["cap"] = 0 if when == "cap 0" else 1

    async def go():
        await _wake(executor, card, 101, row=row, kind=kind, text="report")
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    assert len(ran) == (0 if when in ("parent wait", "cap 0") else 1)
    assert turns == [(new_home.session_key, "report")]
    assert _claims()[ah.claim_key(None, card, 101)]["outcome"] == "owner_review"
    assert wq.QUEUE.snapshot()["running"] == 0


def test_a_stop_before_the_citation_retry_keeps_the_first_childs_read(executor, monkeypatch):
    card, goals = _card(executor, title="card"), []

    def child(_parent, goal, _mode):
        goals.append(goal)
        _config(False)
        entry = next(c for c in _claims().values() if c["task_id"] == card)
        return "completed", _verdict(entry, "acknowledge", summary="what the child read")

    monkeypatch.setattr(ah, "run_child", child)
    monkeypatch.setattr(ah, "_citation_refusal", lambda *_a: 'BLOCKED by ruling-citation: "x"')

    async def go():
        await _wake(executor, card, 101, row="mechanical_wake", kind="mechanical_wake", text="report")
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    [turn] = executor["adapter"].handled
    assert len(goals) == 1 and "report" in turn.text and "boomerang-read-" in turn.text
    with kb.connect_closing() as conn:
        assert len(kb.list_attachments(conn, card)) == 1


@pytest.mark.parametrize("slot_free", [False, True])
def test_a_restart_rerun_reads_its_card_again(executor, slot_free):
    """The rerun of a child the restart cut is a new claim with old facts: it must not skip the check, also when a
    slot is free at once (``slot_free``: the boot's first reconcile failed, so the queue is open already)."""
    cards = [_card(executor, title=t) for t in ("spend", "closed")]
    executor["action"] = "retry"
    state = ah.BoomerangWakeState()

    async def cut(_runner, entry, _state):
        state.update_claim(entry["key"], state=ah.STATE_RUNNING)
        await asyncio.Event().wait()

    real = ah.run_entry
    executor["monkeypatch"].setattr(ah, "run_entry", cut)
    executor["cap"] = 2

    async def before():
        for n, tid in enumerate(cards):
            assert await ah.dispatch(
                executor["runner"], board=None, task={"id": tid, "title": "t"}, event_id=101 + n, kind="crashed",
                event_ts=0, disposition=Disposition(AUTO, "fork", 0, "crash_first_occurrence"), wake_text=f"crash {tid}",
                home_sid=executor["group"].session_id, route={}, path="test")
        await async_wait_until(lambda: {c["state"] for c in _claims().values()} == {ah.STATE_RUNNING})

    _stop(executor, before)
    executor["monkeypatch"].setattr(ah, "run_entry", real)
    _edit_body(cards[0], "tags: spend")

    async def boot():
        if slot_free:
            wq.QUEUE.open()
        await wq.reconcile_tick(executor["runner"])
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(boot())
    redone = [_claims()[ah.claim_key(None, tid, 101 + n) + "#restart1"]["outcome"] for n, tid in enumerate(cards)]
    assert redone == ["owner_review", "retry"] and executor["children_run"] == ["crash_first_occurrence"]
    assert [t.text for t in executor["adapter"].handled] == [f"crash {cards[0]}"]


def test_a_child_that_never_ends_loses_its_slot_after_its_limit(children):
    hung, card = _card(children, title="hung"), _card(children, title="card")

    async def go():
        await _wake(children, hung, 100)
        await _wake(children, card, 101)
        ah._INFLIGHT[ah.claim_key(None, hung, 100)].cancel = lambda *_a: False
        early, late = (time.time() + (ah.MAX_MINUTES + m) * 60 for m in (-1, 1))
        await ah.reconcile(children["runner"], now=early, cancel_wait_s=0.0)
        assert _ids(children) == [hung]
        await ah.reconcile(children["runner"], now=late, cancel_wait_s=0.0)
        await async_wait_until(lambda: _ids(children) == [hung, card])
        assert wq.QUEUE.snapshot()["running"] == 1 and not ah._INFLIGHT[ah.claim_key(None, hung, 100)].done()
        await async_wait_until(lambda: _claims()[ah.claim_key(None, hung, 100)].get("outcome") == "lost")
        for tid in (hung, card):
            await children["finish"](tid)

    asyncio.run(go())


@pytest.mark.parametrize("part", ["turn", "line"])
def test_a_delivery_that_hangs_gives_up_the_slot_and_stays_owed(executor, monkeypatch, part):
    """A chat that never answers, and ignores its cancel: the next wake starts, the tick goes on, and the turn
    arrives once the chat works."""
    hung, card = _card(executor, title="hung"), _card(executor, title="card")
    executor["action"], adapter, release = "acknowledge", executor["adapter"], asyncio.Event()
    name = "handle_message" if part == "turn" else "send"
    works, send, slot_at_line = getattr(adapter, name), adapter.send, []

    async def line(*a, **kw):   # the line goes after the turn: by then a turn that hung has given up the slot
        slot_at_line.append(ah.claim_key(None, hung, 101) in wq.QUEUE._running)
        return await send(*a, **kw)

    async def hangs(*_a, **_kw):
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                pass
        raise RuntimeError("the chat was gone")

    _config(True)
    monkeypatch.setattr(wq, "DELIVERY_WAIT_S", 0.05)
    monkeypatch.setattr(wq, "DRAIN_WAIT_S", 0.05)
    monkeypatch.setattr(ah, "handled_line_chat_enabled", lambda: True)

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, hung, 101, row="mechanical_wake", kind="mechanical_wake", text="report")
        await _wake(executor, card, 102, row="mechanical_wake", kind="mechanical_wake", text="next")
        _edit_body(hung, "tags: spend")   # its wake is the owner's: a turn and a line are owed
        if part == "turn":
            monkeypatch.setattr(adapter, "send", line)
        monkeypatch.setattr(adapter, name, hangs)
        await executor["finish"](executor["busy"])
        await async_wait_until(lambda: executor["children_run"] == ["mechanical_wake"])
        await asyncio.gather(*ah._INFLIGHT.values())
        assert wq.QUEUE.snapshot()["running"] == 0
        [owed] = [r for r in ah.BoomerangWakeState().handbacks().values() if r["task_id"] == hung]
        assert part in owed["parts"] and True not in slot_at_line and bool(slot_at_line) is (part == "turn")

        monkeypatch.setattr(wq, "DELIVERY_WAIT_S", 60.0)
        await asyncio.wait_for(ah.reconcile(executor["runner"]), 20)   # the retry hangs; the tick does not
        assert not wq.QUEUE.drain.done()
        release.set()
        await wq.QUEUE.drain
        monkeypatch.setattr(adapter, name, works)
        await ah.reconcile(executor["runner"])
        await wq.QUEUE.drain

    asyncio.run(go())
    assert ah.BoomerangWakeState().handbacks() == {}
    assert [t.text for t in adapter.handled] == ["report"]


@pytest.mark.parametrize("damage", [b"", b'{"claims": {"k": {"sta', b"\xff\xfe not text", b"[]"])
def test_a_damaged_state_file_is_kept_logged_and_paged_once(children, monkeypatch, caplog, damage):
    pages = []
    monkeypatch.setattr("gateway.shutdown_forensics.start_page", lambda *a: pages.append(a) or True)
    card = _card(children, title="card")
    state = ah.BoomerangWakeState()
    state.path.parent.mkdir(parents=True, exist_ok=True)
    state.path.write_bytes(damage)

    async def boot():
        await wq.reconcile_tick(children["runner"])
        await _wake(children, card, 101)   # the queue starts empty and works
        await children["finish"](card)

    monkeypatch.setattr(wq, "QUEUE", wq.WakeQueue())
    asyncio.run(boot())
    [kept] = state.path.parent.glob("*.damaged-*")
    assert kept.read_bytes() == damage and _ids(children) == [card]
    [(_producer, key, page)] = pages
    assert key == kept.name and str(kept) in page
    assert [r.levelname for r in caplog.records if str(kept) in r.getMessage()] == ["ERROR"]


def test_a_damaged_state_file_that_cannot_be_moved_is_not_overwritten(children, monkeypatch):
    state = ah.BoomerangWakeState()
    state.path.parent.mkdir(parents=True, exist_ok=True)
    state.path.write_bytes(b"{")
    replace = wq.os.replace

    def refuse(src, dst):
        if "damaged" in str(dst):
            raise PermissionError("read-only")
        return replace(src, dst)

    monkeypatch.setattr(wq.os, "replace", refuse)
    with pytest.raises(PermissionError):
        state.bump_retry("t_1")
    assert state.path.read_bytes() == b"{"


def test_a_state_file_that_cannot_be_read_is_not_taken_for_an_empty_one(children, monkeypatch):
    state = ah.BoomerangWakeState()
    state.claim("k", {"key": "k", "task_id": "t_1", "state": ah.STATE_CLAIMED, "queued_at": 1.0})
    before, read = state.path.read_bytes(), Path.read_bytes

    def unreadable(path):
        if path == state.path:
            raise OSError(5, "Input/output error")
        return read(path)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", unreadable)
        with pytest.raises(OSError):
            state.bump_retry("t_2")
    assert state.path.read_bytes() == before


def test_an_unreadable_state_file_stops_no_owner_wake_and_is_paged_once(children, monkeypatch):
    """Cards without boomerang wake have nothing in that file, and their owner's turn is their only wake."""
    state, pages, read = ah.BoomerangWakeState(), [], Path.read_bytes
    state.claim("k", {"key": "k", "task_id": "t_1", "state": ah.STATE_CLAIMED, "queued_at": 1.0})
    before = state.path.read_bytes()
    monkeypatch.setattr("gateway.shutdown_forensics.start_page", lambda *a: pages.append(a) or True)
    cards = [_card(children, title=f"q{i}", auto=False) for i in range(2)]
    for tid in cards:
        with kb.connect_closing() as conn, kb.write_txn(conn):
            kb._append_event(conn, tid, "blocked", {"reason": "which region?", "kind": "needs_input"})
            conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))

    def unreadable(path):
        if path == state.path:
            raise PermissionError(13, "Permission denied")
        return read(path)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", unreadable)
        for _ in range(3):
            _tick(children)
    assert [sum(tid in turn.text for turn in children["adapter"].handled) for tid in cards] == [1, 1]
    [(producer, key, _text)] = pages
    assert producer == wq._PAGER and "unreadable" in key
    assert state.path.read_bytes() == before


@pytest.mark.parametrize("allowed", [False, True])
def test_a_child_that_meets_the_stop_wakes_only_a_home_the_gateway_allows(executor, monkeypatch, tmp_path, allowed):
    """The child asks from inside its home's profile scope; the gateway's own ``wake_owner_profiles`` decides."""
    card, turns = _card(executor, title="card"), []
    moved = executor["runner"].session_store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id="1553876718639390764", chat_type="group", user_id=HUMAN, profile="worker"))

    async def deliver_turn(_runner, home, _text, _cards):
        turns.append(home.session_key)
        return True

    monkeypatch.setattr("gateway.kanban_owner_wake.deliver_turn", deliver_turn)
    ours, theirs = (["default", "worker"], ["default"]) if allowed else (["default"], ["default", "worker"])
    (get_hermes_home() / "config.yaml").write_text(json.dumps({"kanban": {"wake_owner_profiles": ours}}))
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker" / "config.yaml").write_text(json.dumps({"kanban": {"wake_owner_profiles": theirs}}))
    key, state = ah.claim_key(None, card, 101), ah.BoomerangWakeState()
    entry = {"key": key, "board": None, "task_id": card, "event_id": 101, "kind": "mechanical_wake", "row": "mechanical_wake",
             "state": ah.STATE_CLAIMED, "delegation_id": "del-x", "wake_text": "job 7 failed", "route": {},
             "home_sid": executor["group"].session_id, "path": "owner-wake", "claimed_at": time.time()}
    state.claim(key, entry)
    with kb.connect_closing() as conn:
        kb.set_task_session(conn, card, moved.session_key)
    token = set_hermes_home_override(tmp_path / "worker")
    try:
        asyncio.run(wq.stopped(executor["runner"], entry, state, retry=False))
    finally:
        reset_hermes_home_override(token)
    assert turns == ([moved.session_key] if allowed else [])
    assert ah.BoomerangWakeState().get_claim(key)["outcome"] == ("owner_review" if allowed else "dropped")
    assert len(_comments(card)) == (not allowed)


def test_a_surfaced_wake_asks_again_whether_its_home_is_allowed_at_every_attempt(executor, monkeypatch):
    """The first attempt is not admitted; then the card moves to a worker's session."""
    card, turns = _card(executor, title="card"), []
    moved = executor["runner"].session_store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id="1553876718639390764", chat_type="group", user_id=HUMAN, profile="worker"))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, card, "blocked", {})
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (card,))
        event_id = conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]

    async def deliver_turn(_runner, home, _text, _cards):
        turns.append(home.session_key)
        return False

    monkeypatch.setattr("gateway.kanban_owner_wake.deliver_turn", deliver_turn)
    state = ah.BoomerangWakeState()

    async def go():
        await _wake(executor, executor["busy"], 100)
        assert await ah.dispatch(
            executor["runner"], board=None, task={"id": card, "title": "t"}, event_id=event_id, kind="blocked", event_ts=0,
            disposition=Disposition(AUTO, "fork", 0, "blocked_assess"), wake_text="which region?",
            home_sid=executor["group"].session_id, route={}, path="owner-wake")
        _config(False)
        await _drain(executor)
        assert turns == [executor["group"].session_key] and len(state.handbacks()) == 1
        with kb.connect_closing() as conn:
            kb.set_task_session(conn, card, moved.session_key)
        for _ in range(2):
            await ah.deliver_handbacks(executor["runner"], state)

    asyncio.run(go())
    assert turns == [executor["group"].session_key] and state.handbacks() == {}
    [body] = [b for b in _comments(card) if "dropped" in b]
    assert "'worker' is not an operator profile" in body and "which region?" in body


def test_an_owner_wake_whose_dispatch_failed_before_the_kill_is_sent_after_it(children, monkeypatch):
    """No child ran, so the claim owns nothing: the owner gets the plain wake, and no second child starts."""
    card = _card(children, title="card")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, card, "blocked", {"reason": "which region?", "kind": "needs_input"})
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (card,))

    class Killed(BaseException):
        pass

    def no_task(*_a, **_k):
        raise RuntimeError("no child task")

    async def dies(*_a, **_k):
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(wq, "run_queued", no_task)
        patched.setattr("gateway.kanban_owner_wake.deliver_turn", dies)
        with pytest.raises(Killed):
            _tick(children)
    assert [c["outcome"] for c in _claims().values()] == ["dispatch_failed"]
    vars(children["runner"]).pop("_kanban_owner_wake_state", None)   # the next process reads what this one wrote
    for _ in range(2):
        _tick(children)
    assert ["which region?" in turn.text for turn in children["adapter"].handled] == [True]
    assert children["started"] == [] and len(_claims()) == 1


def test_a_first_tick_reads_the_state_file_a_few_times_however_many_wait(children, monkeypatch):
    """A read of the whole file per waiting wake made it 126 s with 2,000 of them. The gateway was down for hours: a
    slot of the process before does not make its wake overdue."""
    state, read, calls = ah.BoomerangWakeState(), wq.read_state, []
    monkeypatch.setattr(wq, "read_state", lambda path: calls.append(1) or read(path))
    monkeypatch.setattr(wq, "QUEUE", wq.WakeQueue())
    monkeypatch.setattr(wq, "_start", lambda *_a: asyncio.Event().wait())
    with ah._LOCK:
        state._read()
        state._write({"claims": {f"k{i}": {
            "key": f"k{i}", "board": None, "task_id": f"t_{i}", "event_id": i, "row": "crash_first_occurrence",
            "delegation_id": f"del-{i}", "state": ah.STATE_CLAIMED, "queued_at": 1000.0 + i,
            "slot_at": 1000.0 if i < 3 else None} for i in range(60)}})
    calls.clear()

    published, waits = [], []
    children["runner"]._dispatch_runtime_status_write = lambda **kw: published.append(kw)

    async def wait_written(*args):
        waits.append(args)

    monkeypatch.setattr(wq, "_record_wait", wait_written)   # the claim on disk says it already

    async def boot():
        await wq.reconcile_tick(children["runner"])
        cost = len(calls)
        assert len(published) == 1 and not waits
        assert [t.entry["key"] for t in wq.QUEUE._waiting] == [f"k{i}" for i in range(1, 60)]
        assert {c["state"] for c in _claims().values()} == {ah.STATE_CLAIMED}
        assert not any(c["slot_at"] for c in _claims().values())
        return cost

    assert asyncio.run(boot()) < 20


@pytest.mark.parametrize("failures, ran, outcome", [(1, ["mechanical_wake"], "acknowledge"), (9, [], "owner_review")])
def test_a_card_that_cannot_be_read_starts_no_child_and_loses_no_wake(executor, failures, ran, outcome):
    card, check, calls = _card(executor, title="card"), wq.start_check, []
    executor["action"] = "acknowledge"

    def flaky(*args):
        calls.append(1)
        if len(calls) <= failures:
            raise OSError("board busy")
        return check(*args)

    executor["monkeypatch"].setattr(wq, "start_check", flaky)

    async def go():
        await _reports(executor, card)()
        await _drain(executor)

    asyncio.run(go())
    assert executor["children_run"] == ran
    assert _claims()[ah.claim_key(None, card, 101)]["outcome"] == outcome
    assert [e.text for e in executor["adapter"].handled] == ([] if ran else [f"report {card}"])


def test_two_waiting_job_reports_of_one_card_are_both_acknowledged(executor):
    """The first child's receipt and comment do not refuse the second one's verdict."""
    card = _card(executor, title="card")
    executor["action"] = "acknowledge"

    async def go():
        await _wake(executor, executor["busy"], 100)
        for event_id in (101, 102):
            await _wake(executor, card, event_id, row="mechanical_wake", kind="mechanical_wake")
        await executor["finish"](executor["busy"])
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    assert [_claims()[ah.claim_key(None, card, e)]["outcome"] for e in (101, 102)] == ["acknowledge"] * 2


def test_an_event_that_arrived_in_the_queue_does_not_refuse_the_verdict(executor):
    card = _card(executor, title="card")
    with kb.connect_closing() as conn:
        kb.complete_task(conn, card, summary="done")
        event_id = max(e.id for e in kb.list_events(conn, card))
    key, executor["action"] = ah.claim_key(None, card, event_id), "complete"

    async def go():
        await _wake(executor, executor["busy"], 100)
        await _wake(executor, card, event_id, row="completed", kind="completed")
        with kb.connect_closing() as conn:
            kb.add_comment(conn, card, "apollo", "a note while the wake waits")
        await executor["finish"](executor["busy"])
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    assert _claims()[key]["outcome"] == "complete"


def test_gateway_status_shows_the_queue(children, monkeypatch):
    busy, waiting = _card(children, title="busy"), _card(children, title="waiting")
    snaps = []
    children["runner"]._dispatch_runtime_status_write = lambda **kw: snaps.append(kw["wake_children"])

    async def go():
        await _wake(children, busy, 100)
        await _wake(children, waiting, 101)
        gateway_status.write_runtime_status(gateway_state="running", wake_children=snaps[-1])
        for tid in (busy, waiting):
            await children["finish"](tid)

    asyncio.run(go())
    state = gateway_status.read_runtime_status()
    at = state["wake_children"]["oldest_queued_at"]
    assert wq.status_lines(state, now=at + 90) == [
        "Board-wake children: 1 running (cap 1), 1 queued, oldest waiting 90 s"]
    assert wq.status_lines({**state, "pid": state["pid"] + 1}) == []   # a record of the gateway before this one
    assert (snaps[-1]["running"], snaps[-1]["queued"], snaps[-1]["oldest_queued_at"]) == (0, 0, None)


@pytest.mark.parametrize("value, cap", [(3, 3), (0, 0), (-1, 10), ("4", 10), (True, 10), (None, 10)])
def test_setting(monkeypatch, value, cap):
    from gateway import kanban_wake_child_route as route

    monkeypatch.setattr(route, "wake_child_cfg", lambda: {"max_concurrent": value})
    assert wq.read_cap() == cap


_WAKE = st.tuples(st.just("wake"), st.integers(0, 1), st.sampled_from(["completed", "mechanical_wake"]))
_END = st.tuples(st.just("end"), st.integers(0, 5), st.none())


@given(cap=st.integers(0, 2), steps=st.lists(st.one_of(_WAKE, _WAKE, _END), min_size=4, max_size=40))
def test_every_wake_runs_once_or_is_carried_by_one_that_does(cap, steps):
    async def go():
        queue, tickets, running, ran = wq.WakeQueue(), {}, [], []
        queue.cap = cap
        queue.open()

        def look():
            running.extend(k for k, t in tickets.items() if t.turn.done() and t.turn.result() and k not in ran)
            ran.extend(k for k in running if k not in ran)
            assert not cap or len(running) <= cap

        for n, (what, i, row) in enumerate(steps):
            if what == "wake":
                entry = {"key": str(n), "event_id": n, "task_id": i, "row": row, "wake_text": f"<{n}>",
                         "home_key": "k"}
                tickets[str(n)], _ = queue.enter(entry)
            elif running:
                queue.leave(running.pop(i % len(running)))
            look()
        while running:
            queue.leave(running.pop(0))
            look()
        texts = "".join(tickets[k].entry["wake_text"] for k in ran)
        assert all(texts.count(f"<{k}>") == 1 for k in tickets)

    asyncio.run(go())


def test_a_claim_whose_board_is_refused_does_not_stop_the_recovery_of_the_next_ones(request, caplog):
    """Prism e295fc7810b9: the middle claim was made under another pin than this gateway's."""
    env, state, entries = request.getfixturevalue("wake_env"), ah.BoomerangWakeState(), []
    for n, pin in enumerate(({}, {"db_pin": str(kb.kanban_db_path().with_name("other.db"))}, {})):
        tid = _card(env, title=f"card {n}")
        _worker_close(tid)
        entries.append(_claimed_entry(env, tid, state=ah.STATE_EXECUTING, queued_at=time.time() + n - 10, **pin))
    first, refused, third = entries
    for entry in entries:
        _kill(env, entry)
    with caplog.at_level("WARNING", logger="gateway.kanban_wake_queue"):
        assert _reconcile(env) == 2
    assert [e["task_id"] for e in env["dispatched"][3:]] == [first["task_id"], third["task_id"]]
    assert [state.get_claim(e["key"]).get("outcome") for e in entries] == [
        "redispatched_after_restart", None, "redispatched_after_restart"]
    assert state.get_claim(refused["key"])["state"] == ah.STATE_EXECUTING
    assert f"{refused['task_id']} receipt not read" in caplog.text
    state.update_claim(refused["key"], db_pin=str(kb.kanban_db_path()))     # its board is the gateway's again
    assert _reconcile(env) == 1 and env["dispatched"][-1]["task_id"] == refused["task_id"]
