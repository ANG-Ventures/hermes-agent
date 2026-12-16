"""t_0a4c1ea7: routine completion turns coalesce per exact home session.

RCA (harness doctor, Discord 1582569049110352043): 27 completed cards sent 27 boomerang turns into one
home session. A ``complete`` verdict on a worker's ``completed`` event is informational (t_aad55db4 turn);
it now waits up to ``COALESCE_WINDOW_S`` and goes out with the other such turns owed to the SAME home
(same session, same route), at most ``COALESCE_MAX`` per turn. Every delegation keeps its own durable
row and its own board receipt; anything else (surface, failed, blocked, review, a retried row) is sent at
once as before. The board, session store and adapter are the dispatch suite's fixtures; the clock is
simulated (``Clock`` from the backoff suite), so the late-singleton flush is driven by ticks alone.

Not the missed-wake case t_5b6e3fc2 (a home change left the chat subscription behind; fixed in #1030):
that was routing, this is how many turns a correctly routed home receives.
"""
from __future__ import annotations

import asyncio
import json
import math

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_home_route as hr
from gateway.config import Platform
from gateway.session import SessionSource
from tests.gateway.test_kanban_boomerang_wake_backoff import T0, TICK_S, Clock, clock  # noqa: F401 (fixture)
from tests.gateway.test_kanban_boomerang_wake_dispatch import CHAT, HUMAN, _card, env  # noqa: F401 (fixture)
from hermes_cli import kanban_db as kb

CHAT2 = "1553876718639390999"


@pytest.fixture
def co(env, clock, monkeypatch):  # noqa: F811
    """Coalescing at its shipped defaults (the dispatch fixture turns it off for the older suites)."""
    monkeypatch.setattr(ah, "COALESCE_WINDOW_S", 90.0, raising=False)
    monkeypatch.setattr(ah, "COALESCE_MAX", 10, raising=False)
    monkeypatch.setattr(ah, "_DELIVERING", set())
    return env


def _route(chat: str = CHAT) -> dict:
    return {"platform": "discord", "chat_id": chat, "thread_id": "", "profile": None}


def _completion(env, tid: str, did: str, *, created_at: float, home_sid=None, chat: str = CHAT,  # noqa: F811
                action: str = "complete", kind: str = "completed") -> dict:
    """The row ``_execute_verdict`` persists for a ``complete`` verdict that wakes a live home."""
    entry = {"task_id": tid, "board": None, "route": _route(chat), "delegation_id": did,
             "home_sid": home_sid or env["group"].session_id, "title": f"card {tid}", "kind": kind,
             "event_ts": created_at, "event_id": 1, "assignee": "worker", "pr": None, "key": None,
             "row": kind}
    turn = f"{ah.MARKER} child completed {tid}: verified {did}\n---\nTask {tid} wake"
    _did, row = ah.handback_row(entry, {"summary": f"verified {did}", "action": action}, turn_text=turn)
    row["created_at"] = created_at
    return row


def _put(state, did, row) -> None:
    assert state.put_handback(did, row)


def _ticks(env, clock, seconds: float) -> None:  # noqa: F811
    end = clock.now + seconds
    while clock.now < end:
        asyncio.run(ah.reconcile(env["runner"], now=clock.now))
        clock.now += TICK_S


def _turns(env) -> list:  # noqa: F811
    return list(env["adapter"].handled)


def _turn_cards(event) -> list:
    from gateway import kanban_wake_freshness as fresh
    return [c.get("task_id") for c in (event.metadata or {}).get(fresh.META_KEY) or []]


def _turn_receipts(tid: str) -> list:
    with kb.connect_closing() as conn:
        return [(e.payload or {}).get("delegation_id") for e in kb.list_events(conn, tid)
                if e.kind == ah.DELIVERED_KIND and (e.payload or {}).get("part") == ah.PART_TURN]


def _cluster(env, clock, n: int, *, spread_s: float = 2.0):  # noqa: F811
    state = ah.BoomerangWakeState()
    cards = []
    for i in range(n):
        tid = _card(env, title=f"c{i}")
        did = f"del-{i:02d}"
        _put(state, did, _completion(env, tid, did, created_at=clock.now + i * spread_s))
        cards.append((tid, did))
    return state, cards


# --- the RCA: 27 clustered completions -------------------------------------------------------------

def test_27_clustered_completions_reach_the_home_in_few_turns_with_no_loss(co, clock):  # noqa: F811
    state, cards = _cluster(co, clock, 27)
    _ticks(co, clock, 600)
    turns = _turns(co)
    assert len(turns) == math.ceil(27 / ah.COALESCE_MAX), [_turn_cards(t) for t in turns]   # base: 27
    carried = [tid for t in turns for tid in _turn_cards(t)]
    assert sorted(carried) == sorted(tid for tid, _ in cards)          # every card once, none twice
    for tid, did in cards:
        assert _turn_receipts(tid) == [did]                             # its own durable receipt
        assert any(f"child completed {tid}: verified {did}" in t.text for t in turns)
    assert all(t.metadata["gateway_session_key"] == co["group"].session_key for t in turns)
    assert state.handbacks() == {} and state.dead_letters() == {}


def test_kill_switch_restores_one_turn_per_completion(co, clock):  # noqa: F811
    from hermes_constants import get_hermes_home

    stop = get_hermes_home() / "state" / ah.COALESCE_STOP_FILE
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("", encoding="utf-8")
    state, cards = _cluster(co, clock, 5)
    _ticks(co, clock, 30)
    assert len(_turns(co)) == 5 and state.handbacks() == {}


def test_immediate_delegation_drain_holds_a_young_completion(co, clock):  # noqa: F811
    """run_entry drains its own delegation at once; a routine completion waits for its window."""
    state, [(tid, did)] = _cluster(co, clock, 1)
    asyncio.run(ah.deliver_handbacks(co["runner"], state, delegation_id=did))
    assert _turns(co) == [] and did in state.handbacks()
    assert co["adapter"].sent == []                                     # no line slipped out alone


# --- late singleton --------------------------------------------------------------------------------

def test_late_singleton_flushes_on_the_tick_with_no_later_arrival(co, clock):  # noqa: F811
    state, [(tid, did)] = _cluster(co, clock, 1)
    _ticks(co, clock, ah.COALESCE_WINDOW_S - 2 * TICK_S)
    assert _turns(co) == []
    _ticks(co, clock, 3 * TICK_S)
    turns = _turns(co)
    assert len(turns) == 1 and _turn_cards(turns[0]) == [tid]
    assert turns[0].text.startswith(f"{ah.MARKER} child completed {tid}")   # a lone turn reads as before
    assert _turn_receipts(tid) == [did] and state.handbacks() == {}


# --- failure, retry --------------------------------------------------------------------------------

def test_refused_batch_retries_per_delegation_and_loses_nothing(co, clock):  # noqa: F811
    state, cards = _cluster(co, clock, 3)
    co["adapter"].fail_turns = 1                                        # the coalesced turn is refused
    _ticks(co, clock, ah.COALESCE_WINDOW_S + TICK_S)
    assert _turns(co) == []
    rows = state.handbacks()
    assert sorted(rows) == sorted(did for _t, did in cards)
    assert all(r["attempts"] == 1 and ah.PART_TURN in r["parts"] for r in rows.values())
    _ticks(co, clock, 60)                                               # the t_827d5940 backoff retry
    assert sorted(tid for t in _turns(co) for tid in _turn_cards(t)) == sorted(t for t, _d in cards)
    for tid, did in cards:
        assert _turn_receipts(tid) == [did]
    assert state.handbacks() == {} and state.dead_letters() == {}


# --- stale / duplicate / concurrent ----------------------------------------------------------------

def test_already_receipted_turn_is_not_sent_again_in_a_batch(co, clock):  # noqa: F811
    state, cards = _cluster(co, clock, 3)
    (tid0, did0) = cards[0]
    ah._mark_delivered(None, tid0, did0, ah.PART_TURN)                 # delivered before a restart
    assert not state.put_handback(did0, _completion(co, tid0, did0, created_at=clock.now))   # duplicate put
    _ticks(co, clock, ah.COALESCE_WINDOW_S + 2 * TICK_S)
    turns = _turns(co)
    assert len(turns) == 1 and sorted(_turn_cards(turns[0])) == sorted(t for t, _d in cards[1:])
    assert _turn_receipts(tid0) == [did0]
    assert state.handbacks() == {}


def test_concurrent_drains_send_each_completion_once(co, clock):  # noqa: F811
    state, cards = _cluster(co, clock, 4)
    clock.now += ah.COALESCE_WINDOW_S + 1

    async def both():
        await asyncio.gather(ah.deliver_handbacks(co["runner"], state, paced=True),
                             ah.deliver_handbacks(co["runner"], state, delegation_id=cards[0][1]),
                             ah.deliver_handbacks(co["runner"], state))

    asyncio.run(both())
    _ticks(co, clock, 10)
    carried = [tid for t in _turns(co) for tid in _turn_cards(t)]
    assert sorted(carried) == sorted(t for t, _d in cards)
    for tid, did in cards:
        assert _turn_receipts(tid) == [did]


def test_restart_recovers_pending_completions_from_the_state_file(co, clock):  # noqa: F811
    """The rows are durable: a gateway that stopped inside the window flushes them on its first ticks."""
    _state, cards = _cluster(co, clock, 3)
    co["monkeypatch"].setattr(ah, "_DELIVERING", set())                 # a fresh process
    clock.now += 3600
    _ticks(co, clock, TICK_S)
    turns = _turns(co)
    assert len(turns) == 1 and sorted(_turn_cards(turns[0])) == sorted(t for t, _d in cards)
    assert ah.BoomerangWakeState().handbacks() == {}


# --- what is never held, never mixed ---------------------------------------------------------------

def test_other_homes_are_never_mixed_into_one_turn(co, clock):  # noqa: F811
    store = co["runner"].session_store
    other = store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=CHAT2, chat_type="group", user_id=HUMAN))
    real = hr.read_session_row
    extra = {other.session_id: {"session_key": other.session_key, "profile_name": "default",
                                "origin_json": json.dumps({"platform": "discord", "chat_id": CHAT2,
                                                           "chat_type": "group", "user_id": HUMAN})}}
    co["monkeypatch"].setattr(hr, "read_session_row", lambda sid: extra.get(sid) or real(sid))
    state = ah.BoomerangWakeState()
    mine, theirs = [], []
    for i in range(4):
        tid = _card(co, title=f"m{i}")
        _put(state, f"del-m{i}", _completion(co, tid, f"del-m{i}", created_at=clock.now + i))
        mine.append(tid)
        tid = _card(co, title=f"o{i}")
        _put(state, f"del-o{i}", _completion(co, tid, f"del-o{i}", created_at=clock.now + i,
                                             home_sid=other.session_id, chat=CHAT2))
        theirs.append(tid)
    _ticks(co, clock, ah.COALESCE_WINDOW_S + 2 * TICK_S)
    turns = _turns(co)
    assert len(turns) == 2
    by_key = {t.metadata["gateway_session_key"]: sorted(_turn_cards(t)) for t in turns}
    assert by_key == {co["group"].session_key: sorted(mine), other.session_key: sorted(theirs)}


@pytest.mark.parametrize("action,kind", [("surface", "completed"), ("complete", "review_requested"),
                                         ("complete", "blocked")])
def test_actionable_rows_are_sent_at_once_beside_held_completions(co, clock, action, kind):  # noqa: F811
    state, _cards = _cluster(co, clock, 2)
    tid = _card(co, title="urgent")
    _put(state, "del-now", _completion(co, tid, "del-now", created_at=clock.now, action=action, kind=kind))
    _ticks(co, clock, TICK_S)
    turns = _turns(co)
    assert len(turns) == 1 and _turn_cards(turns[0]) == [tid]
    assert sorted(state.handbacks()) == ["del-00", "del-01"]           # the routine ones still wait


# --- review HOLD on 84a111327c82: an admitted batch keeps receipt-only work, never resends -----------

class _Stop(BaseException):
    """The gateway process stopping mid-drain (not an Exception: nothing on the path may swallow it)."""


def _claimed_cluster(env, clock, n: int):  # noqa: F811
    """``_cluster`` whose rows carry a claim key, as a real dispatch writes them."""
    state = ah.BoomerangWakeState()
    cards = []
    for i in range(n):
        tid = _card(env, title=f"k{i}")
        did, key = f"del-k{i:02d}", f"|{tid}|{i}"
        assert state.claim(key, {"task_id": tid, "state": "terminal"})
        row = _completion(env, tid, did, created_at=clock.now + i)
        row["claim_key"] = key
        _put(state, did, row)
        cards.append((tid, did, key))
    return state, cards


def _converged(env, state, cards, turns: int) -> None:  # noqa: F811
    assert len(_turns(env)) == turns, [_turn_cards(t) for t in _turns(env)]
    carried = [tid for t in _turns(env) for tid in _turn_cards(t)]
    assert sorted(carried) == sorted(tid for tid, _d, _k in cards)        # no repeat turn
    for tid, did, key in cards:
        assert _turn_receipts(tid) == [did], tid                         # exactly one receipt each
        assert (state.get_claim(key) or {}).get("resurface_delivered") is True, key
    assert state.handbacks() == {} and state.dead_letters() == {}


@pytest.mark.parametrize("stop_at", [0, 1, 2])   # before the first mark, a middle mark, the last mark
def test_stop_after_admission_before_a_mark_converges_on_restart_without_a_repeat_turn(co, clock, stop_at):  # noqa: F811
    state, cards = _claimed_cluster(co, clock, 3)
    real, calls = ah._mark_delivered, []

    def mark(board, tid, did, part):
        calls.append(did)
        if len(calls) == stop_at + 1:
            raise _Stop()
        return real(board, tid, did, part)

    co["monkeypatch"].setattr(ah, "_mark_delivered", mark)
    clock.now += ah.COALESCE_WINDOW_S + 1
    with pytest.raises(_Stop):
        asyncio.run(ah.reconcile(co["runner"], now=clock.now))
    assert len(_turns(co)) == 1                                           # the batch was admitted
    co["monkeypatch"].setattr(ah, "_mark_delivered", real)               # restart: a fresh process
    co["monkeypatch"].setattr(ah, "_DELIVERING", set())
    _ticks(co, clock, 5 * TICK_S)
    _converged(co, ah.BoomerangWakeState(), cards, 1)


def test_a_failed_mark_keeps_receipt_only_work_until_the_board_confirms(co, clock):  # noqa: F811
    state, cards = _claimed_cluster(co, clock, 3)
    real, failed = ah._mark_delivered, []

    def mark(board, tid, did, part):
        if did == cards[1][1] and not failed:
            failed.append(did)
            raise RuntimeError("board locked")
        return real(board, tid, did, part)

    co["monkeypatch"].setattr(ah, "_mark_delivered", mark)
    clock.now += ah.COALESCE_WINDOW_S + 1
    asyncio.run(ah.reconcile(co["runner"], now=clock.now))
    assert failed and len(_turns(co)) == 1
    owed = state.handbacks().get(cards[1][1]) or {}
    assert owed.get(ah.TURN_RECEIPT) and ah.PART_TURN not in (owed.get("parts") or [])   # receipt-only
    _ticks(co, clock, 5 * TICK_S)
    _converged(co, state, cards, 1)


def test_concurrent_full_and_targeted_drains_over_two_homes_send_each_card_once(co, clock):  # noqa: F811
    store = co["runner"].session_store
    other = store.get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=CHAT2, chat_type="group", user_id=HUMAN))
    real_row = hr.read_session_row
    extra = {other.session_id: {"session_key": other.session_key, "profile_name": "default",
                                "origin_json": json.dumps({"platform": "discord", "chat_id": CHAT2,
                                                           "chat_type": "group", "user_id": HUMAN})}}
    co["monkeypatch"].setattr(hr, "read_session_row", lambda sid: extra.get(sid) or real_row(sid))
    state = ah.BoomerangWakeState()
    mine, theirs = [], []
    for i in range(3):
        tid = _card(co, title=f"a{i}")
        _put(state, f"del-a{i}", _completion(co, tid, f"del-a{i}", created_at=clock.now + i))
        mine.append((tid, f"del-a{i}"))
        tid = _card(co, title=f"b{i}")
        _put(state, f"del-b{i}", _completion(co, tid, f"del-b{i}", created_at=clock.now + i,
                                             home_sid=other.session_id, chat=CHAT2))
        theirs.append((tid, f"del-b{i}"))
    real_resurface = ah.resurface
    spawned: list = []

    async def slow(runner, entry, *a, **k):
        if not spawned:   # the full drain has grouped both homes and is sending the first: the targeted
            # drains start now, so the full drain's snapshot of the second home is stale when it gets there
            spawned.extend(asyncio.ensure_future(ah.deliver_handbacks(co["runner"], state, delegation_id=d))
                           for d in (theirs[1][1], mine[2][1]))
        await asyncio.sleep(0.3 if entry.get("home_sid") == other.session_id else 0.05)
        return await real_resurface(runner, entry, *a, **k)

    co["monkeypatch"].setattr(ah, "resurface", slow)
    clock.now += ah.COALESCE_WINDOW_S + 1

    async def drains():
        await ah.deliver_handbacks(co["runner"], state, paced=True)
        await asyncio.gather(*spawned)

    asyncio.run(drains())
    assert spawned
    _ticks(co, clock, 5 * TICK_S)
    carried = [tid for t in _turns(co) for tid in _turn_cards(t)]
    assert sorted(carried) == sorted(tid for tid, _d in mine + theirs), carried   # each card once
    for tid, did in mine + theirs:
        assert _turn_receipts(tid) == [did]
    by_key: dict = {}
    for t in _turns(co):
        by_key.setdefault(t.metadata["gateway_session_key"], []).extend(_turn_cards(t))
    assert sorted(by_key[co["group"].session_key]) == sorted(t for t, _d in mine)   # never mixed
    assert sorted(by_key[other.session_key]) == sorted(t for t, _d in theirs)
    assert state.handbacks() == {}


def test_a_completion_arriving_during_a_flush_joins_the_next_batch(co, clock):  # noqa: F811
    state, cards = _cluster(co, clock, 2)
    late = _card(co, title="late")
    real_resurface, injected = ah.resurface, []

    async def inject(*a, **k):
        if not injected:
            injected.append(late)
            _put(state, "del-late", _completion(co, late, "del-late", created_at=clock.now))
        return await real_resurface(*a, **k)

    co["monkeypatch"].setattr(ah, "resurface", inject)
    clock.now += ah.COALESCE_WINDOW_S + 1
    asyncio.run(ah.reconcile(co["runner"], now=clock.now))
    assert injected and len(_turns(co)) == 1                              # the late one did not go alone
    assert "del-late" in state.handbacks() and co["adapter"].sent == []
    tid2 = _card(co, title="next")
    _put(state, "del-next", _completion(co, tid2, "del-next", created_at=clock.now + 5))
    _ticks(co, clock, ah.COALESCE_WINDOW_S + 2 * TICK_S)
    turns = _turns(co)
    assert len(turns) == 2 and sorted(_turn_cards(turns[1])) == sorted([late, tid2])
    assert state.handbacks() == {}
