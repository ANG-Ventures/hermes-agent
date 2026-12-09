"""A control wake from the session's parent goes where a person's message goes (t_e47ee113).

2026-12-07: main's rulings reached the busy orchestrator 3 h 12 min and 3.4 h late, behind machine
wakes (235 of 277 queued items were card wakes, detached-run exits and delegation completions), and
the queue hit its cap and refused 10 wakes (quiet-main evaluation, t_d72681c2, sections 6-7).

Queue half: every wake goes through the real admission path (``deliver_wake`` -> adapter
``handle_message`` -> ``GatewayRunner._handle_active_session_busy_message`` -> the runner FIFO), and
the drain's pick is ``queue_mgmt.select_person_first`` as ``run_turn`` calls it.
Parent half: the control-socket handler ``_deliver_control_wake`` with a real ``SessionStore``.
"""
import asyncio
import json

import pytest

from gateway import queue_mgmt as qm
from gateway.config import Platform
from gateway.control_parent import CONTROL_PARENT_KEY
from gateway.fork_ext import restart_followups
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.wake import WakeNotAccepted, deliver_wake
from gateway.wake_kind import KANBAN, WATCHER

from tests.gateway.test_control_socket_wake import HUMAN, RecordingAdapter, _runner, store  # noqa: F401
from tests.gateway.test_wake_budget_and_digest import _busy, _kanban, _queued, _route, _user


async def _parent(adapter, source, text="[main] ruling: hand-ups go in the digest only"):
    await deliver_wake(adapter, text=text, source=source, wake_kind=WATCHER, control=True)


@pytest.mark.asyncio
async def test_with_n_machine_wakes_queued_the_parent_wake_is_delivered_next():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        cards = [f"t_{i:08x}" for i in range(runner._BUSY_QUEUE_MAX_SYSTEM)]
        for card in cards:
            await _kanban(adapter, source, card, "boomerang", f"[boomerang-wake] child surfaced {card}")
        await _parent(adapter, source)
        assert [e.text for e in _queued(runner, adapter, key)][-1].startswith("[main] ruling")
        assert qm.select_person_first(runner, key, adapter)          # the drain's pick (run_turn)
        queued = _queued(runner, adapter, key)
        assert queued[0].text.startswith("[main] ruling") and queued[0]._control_wake
        # machine wakes keep their order behind it
        assert [(e.metadata or {}).get("card_id") for e in queued[1:]] == cards
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_parent_wake_queues_behind_the_persons_messages_like_a_person():
    """'Exactly where a person message goes': a person's earlier message still runs first."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        await _kanban(adapter, source, "t_0000000a", "review", "[kanban] t_0000000a review")
        _user(runner, key, source, "owner 0")
        await _parent(adapter, source)
        assert qm.select_person_first(runner, key, adapter)
        assert _queued(runner, adapter, key)[0].text == "owner 0"
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_at_the_cap_a_parent_wake_is_accepted_and_a_machine_wake_is_not_given_a_slot():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_PENDING = 2
        runner._BUSY_QUEUE_MAX_SYSTEM = 2
        for i in range(2):
            _user(runner, key, source, f"owner {i}")                 # person cap full
            await deliver_wake(adapter, text=f"watcher {i}", source=source, wake_kind=WATCHER)  # wake budget full
        before = len(_queued(runner, adapter, key))
        # a machine wake the digest cannot hold is refused at the cap
        with pytest.raises(WakeNotAccepted):
            await deliver_wake(adapter, text="plugin says hi", source=source, wake_kind="plugin",
                               metadata={"hermes_plugin_id": "p1"})
        # an ordinary machine wake gets no slot of its own: it folds into the one wake digest
        await _kanban(adapter, source, "t_0000000b", "review", "[kanban] t_0000000b review")
        queued = _queued(runner, adapter, key)
        assert len(queued) == before + 1 and queued[-1].text.startswith("[wake digest]")
        # the parent wake is accepted with its own slot, twice over the cap
        for n in range(2):
            await _parent(adapter, source, f"[main] ruling {n}")
        queued = _queued(runner, adapter, key)
        rulings = [e for e in queued if e.text.startswith("[main] ruling")]
        assert [e.text for e in rulings] == ["[main] ruling 0", "[main] ruling 1"]
        assert all(e._control_wake for e in rulings)
        assert len(queued) == before + 3
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_queued_parent_wake_takes_none_of_the_persons_slots():
    """Prism 78e1c5b747a6: pick order is a person's, but the slot is on neither budget."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_PENDING = 2
        runner._BUSY_QUEUE_MAX_SYSTEM = 2
        await _parent(adapter, source)
        await deliver_wake(adapter, text="watcher 0", source=source, wake_kind=WATCHER)
        await deliver_wake(adapter, text="watcher 1", source=source, wake_kind=WATCHER)   # wake budget full
        for i in range(2):
            _user(runner, key, source, f"owner {i}")
        texts = [e.text for e in _queued(runner, adapter, key)]
        assert texts.count("owner 0") == 1 and texts.count("owner 1") == 1
        assert sum(t.startswith("watcher") for t in texts) == 2
    finally:
        release.set()
        await adapter.disconnect()


def test_a_popped_parent_wake_is_marked_in_flight_and_reclaimed_by_stop():
    """Prism 77db3921f227: popped ahead of a person item, a /stop before the claim must hold it."""
    runner, adapter, source, key = _route()
    runner._session_states = {}
    ev = MessageEvent(text="[main] ruling", source=source, internal=True)
    ev._control_wake = True
    assert qm.mark_inflight(runner, key, ev)
    assert runner._session_state(key).conversation.inflight_followup is ev
    assert qm.reclaim_inflight(runner, key) == 1
    assert runner._session_state(key).conversation.held_queue[0] is ev
    assert not qm.claim_inflight(runner, key, ev)          # reclaimed: never runs twice
    assert qm.mark_inflight(runner, key, ev) and qm.claim_inflight(runner, key, ev)
    plain = MessageEvent(text="[kanban] wake", source=source, internal=True)
    assert qm.mark_inflight(runner, key, plain)
    assert runner._session_state(key).conversation.inflight_followup is None   # a machine wake is not marked


@pytest.mark.asyncio
async def test_a_parent_wake_naming_a_card_keeps_its_own_slot():
    """A machine wake for the same card never replaces (and so demotes) a parent's control wake."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    card = "t_0000000c"
    try:
        await deliver_wake(adapter, text=f"[main] ruling on {card}", source=source, wake_kind=WATCHER,
                           metadata={"card_id": card}, control=True)
        await _kanban(adapter, source, card, "review", f"[kanban] {card} review")
        texts = [e.text for e in _queued(runner, adapter, key)]
        assert texts[0] == f"[main] ruling on {card}" and len(texts) == 2
    finally:
        release.set()
        await adapter.disconnect()


def test_control_flag_survives_a_restart_spool_round_trip():
    src = SessionSource(platform=Platform.DISCORD, chat_id="1", chat_type="group")
    ev = MessageEvent(text="[main] ruling", source=src, internal=True)
    ev._control_wake = True
    fields, bad = restart_followups.event_fields(ev)
    assert bad is None and fields["_control_wake"] is True
    rebuilt = MessageEvent(text=ev.text, source=src, **restart_followups.event_kwargs(json.loads(json.dumps(fields))))
    restart_followups.restore_carried_flags(rebuilt, fields)
    assert rebuilt._control_wake is True


# -- who is the parent: the control-socket handler ------------------------------------------------

MAIN_CHAT, ORCH_CHAT, OTHER_CHAT = "1561038985004974203", "1579329134105071626", "1502228850338435153"


def _session(store, chat):
    return store.get_or_create_session(SessionSource(platform=Platform.DISCORD, chat_id=chat, chat_type="group",
                                                     user_id=HUMAN))


def _wake(runner, chat, **kw):
    params = {"platform": "discord", "chat_id": chat, "chat_type": "group", "user_id": HUMAN,
              "text": "[main] ruling"}
    params.update(kw)
    return asyncio.run(runner._deliver_control_wake(params))


def test_hand_up_names_the_parent_and_only_the_parent_gets_the_lane(store):  # noqa: F811
    main, orch, other = (_session(store, c) for c in (MAIN_CHAT, ORCH_CHAT, OTHER_CHAT))
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)

    # before any hand-up, main's wake is an ordinary wake
    r = _wake(runner, ORCH_CHAT, sender_session_key=main.session_key)
    assert r["delivered"] and r["control"] is False and adapter.handled[-1]._control_wake is False

    # the orchestrator hands up to main: main becomes ITS control parent (the hand-up itself is ordinary)
    r = _wake(runner, MAIN_CHAT, sender_session_key=orch.session_key, hand_up=True)
    assert r["delivered"] and r["control"] is False
    assert store.get_session_metadata(orch.session_key, CONTROL_PARENT_KEY) == main.session_key
    assert store.get_session_metadata(main.session_key, CONTROL_PARENT_KEY) is None

    # now main's wake into the orchestrator is a control wake, by session key or by session id
    r = _wake(runner, ORCH_CHAT, sender_session_key=main.session_key)
    assert r["control"] is True and adapter.handled[-1]._control_wake is True
    r = _wake(runner, ORCH_CHAT, sender_session_id=main.session_id)
    assert r["control"] is True and adapter.handled[-1]._control_wake is True

    # a non-parent session cannot claim the lane: not by naming itself, not by a hand-up of its own
    r = _wake(runner, ORCH_CHAT, sender_session_key=other.session_key)
    assert r["control"] is False and adapter.handled[-1]._control_wake is False
    r = _wake(runner, ORCH_CHAT, sender_session_key=other.session_key, hand_up=True)
    assert r["control"] is False and adapter.handled[-1]._control_wake is False
    assert store.get_session_metadata(orch.session_key, CONTROL_PARENT_KEY) == main.session_key
    # no sender at all: ordinary
    r = _wake(runner, ORCH_CHAT)
    assert r["control"] is False and adapter.handled[-1]._control_wake is False


def test_hand_up_from_an_unknown_sender_records_nothing(store):  # noqa: F811
    main = _session(store, MAIN_CHAT)
    runner = _runner(store, RecordingAdapter())
    r = _wake(runner, MAIN_CHAT, sender_session_key="agent:main:discord:group:999:1", hand_up=True)
    assert r["delivered"] and r["control"] is False
    assert store.get_session_metadata(main.session_key, CONTROL_PARENT_KEY) is None


# -- F45 (ruling t_e47ee113-r2): /stop hold and release, the held /queue cap, sender consistency ----

def _ev(source, text, *, control=False, absorbed=False):
    ev = MessageEvent(text=text, source=source, internal=control or absorbed)
    ev._control_wake = control
    ev._absorbed_person_input = absorbed
    return ev


def _released(mode, held):
    runner, adapter, source, key = _route()
    runner._session_states = {}
    runner._queue_release_mode = mode
    items = [_ev(source, text, control=text.startswith("[main]"), absorbed=text.startswith("[absorbed]"))
             for text in held]
    runner._session_state(key).conversation.held_queue.extend(items)
    assert qm.restage_held(runner, key, adapter) == len(items)
    return [e.text for e in _queued(runner, adapter, key)]


@pytest.mark.parametrize("mode", ["per_item", "merged"])
def test_held_release_keeps_a_person_ahead_of_a_later_parent_wake(mode):
    assert _released(mode, ["owner 0", "[main] ruling"]) == ["owner 0", "[main] ruling"]


def test_merged_release_merges_only_contiguous_people_never_across_a_parent_wake():
    assert _released("merged", ["owner 0", "owner 1", "[main] ruling", "owner 2", "owner 3"]) == [
        "owner 0\n\nowner 1", "[main] ruling", "owner 2\n\nowner 3"]


@pytest.mark.parametrize("mode", ["per_item", "merged"])
def test_held_release_drops_no_internal_priority_item(mode):
    """The mutant F45 found alive: dropping the absorbed/control items on held release."""
    texts = _released(mode, ["[absorbed] wake + owner text", "owner 0", "[main] ruling", "owner 1"])
    assert "[absorbed] wake + owner text" in texts and "[main] ruling" in texts
    assert texts[0] == "[absorbed] wake + owner text"           # absorbed keeps its place ahead, as on main


@pytest.mark.asyncio
async def test_stop_hold_then_queue_run_keeps_person_before_parent():
    """The F45 path end to end: /stop latched, hold, release -> [person, parent] stays in that order."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        _user(runner, key, source, "owner 0")
        await _parent(adapter, source)
        runner._session_state(key).conversation.automatic_turns_paused = True
        assert qm.hold_user_items(runner, key, adapter) == 2
        assert qm.restage_held(runner, key, adapter) == 2
        assert [e.text for e in _queued(runner, adapter, key)][:2] == ["owner 0", "[main] ruling: hand-ups go in the digest only"]
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_held_control_wakes_take_no_queue_slot_but_absorbed_input_does():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_PENDING = 3
        runner._BUSY_QUEUE_MAX_SYSTEM = 3
        for i in range(4):
            await deliver_wake(adapter, text=f"card ruling {i}", source=source, wake_kind=WATCHER,
                               metadata={"card_id": "t_00000001"}, control=True)
        runner._session_state(key).conversation.automatic_turns_paused = True
        assert qm.hold_user_items(runner, key, adapter) == 4
        assert qm.cap_reply(runner, key, adapter) is None            # the person's /queue is still open
        held = runner._session_state(key).conversation.held_queue
        for e in held[:3]:
            e._absorbed_person_input = True                          # each now carries a person's text
        assert qm.cap_reply(runner, key, adapter)                    # those count: at the cap of 3
    finally:
        release.set()
        await adapter.disconnect()


def test_sender_key_and_session_id_must_name_the_same_session(store):  # noqa: F811
    main, orch, other = (_session(store, c) for c in (MAIN_CHAT, ORCH_CHAT, OTHER_CHAT))
    adapter = RecordingAdapter()
    runner = _runner(store, adapter)
    _wake(runner, MAIN_CHAT, sender_session_key=orch.session_key, hand_up=True)   # main is orch's parent
    r = _wake(runner, ORCH_CHAT, sender_session_key=main.session_key, sender_session_id=other.session_id)
    assert r["control"] is False and adapter.handled[-1]._control_wake is False
    r = _wake(runner, ORCH_CHAT, sender_session_key=main.session_key, sender_session_id="no-such-session")
    assert r["control"] is False
    r = _wake(runner, ORCH_CHAT, sender_session_key=main.session_key, sender_session_id=main.session_id)
    assert r["control"] is True and adapter.handled[-1]._control_wake is True
