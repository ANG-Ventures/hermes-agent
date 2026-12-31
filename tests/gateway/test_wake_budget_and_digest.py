"""Wakes into a busy session: one slot per card across ALL wake kinds, wakes off the person cap, a
digest instead of a refusal, no deadman slot for a card whose wake is still queued (t_fae510f4).

2026-12-07, #dgx-spark: one turn ran from 17:29 while the queue sat at the cap of 32 for 50 min,
every slot an internal wake (boomerang surfaced, delegation batches, kanban wakes, review-deadman
tier 2, verdict superseded); 90 follow-ups were refused, the owner's /q queued at depth 33, and one
card held several slots (t_85f15494: own_repo_review_human + verdict superseded + review_deadman).

Every wake here goes through the real admission path: ``deliver_wake`` -> adapter
``handle_message`` -> ``GatewayRunner._handle_active_session_busy_message`` -> the runner FIFO; the
deadman's page is built by ``control_wake_identity`` from the deadman's own text and params, as
``_deliver_control_wake`` does.
"""
import asyncio
import json
import logging

import pytest

from evals.heartbeat_idle_wire import WireAdapter
from gateway import queue_mgmt as qm
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from gateway.wake import WakeNotAccepted, deliver_wake
from gateway.wake_kind import DELEGATION, KANBAN, WATCHER, control_wake_identity, wake_meta

from tests.gateway.test_kanban_wake_coalescing import _fake_fleet_root, _inbox_calls


def _route():
    adapter = WireAdapter(PlatformConfig(enabled=True, typing_indicator=False), Platform.DISCORD)
    adapter.wire = []
    runner = object.__new__(GatewayRunner)
    runner._running_agents = {}
    runner.adapters = {adapter.platform: adapter}
    runner._delivery_adapter_for = lambda source: adapter
    runner._busy_input_mode = "queue"
    source = SessionSource(platform=adapter.platform, chat_id="1557932597236080680", user_id="117431298246705156",
                           chat_type="group")
    return runner, adapter, source, build_session_key(source)


def _queued(runner, adapter, key):
    return qm.active_items(runner, key, adapter)


async def _busy(runner, adapter, source):
    release, started = asyncio.Event(), asyncio.Event()

    async def handler(event):
        started.set()
        await release.wait()

    adapter.set_message_handler(handler)
    adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
    await adapter.connect()
    await deliver_wake(adapter, text="fork-delegate review desk", source=source, wake_kind=KANBAN)
    await asyncio.wait_for(started.wait(), 2)
    return release


async def _kanban(adapter, source, card, sub, text):
    await deliver_wake(adapter, text=text, source=source, wake_kind=KANBAN, metadata=wake_meta(sub=sub, card_id=card))


async def _deadman(adapter, source, card, tier=2):
    """The deadman's control wake: the sender supplies both card and tier."""
    text = (f"[kanban review deadman] review deadman FAILSAFE (tier 2): card {card} \"t\" (board default) has waited "
            f"190m in review on you (human:apollo), 2h past threshold" if tier == 2 else
            f"[kanban review deadman] review deadman tier 1: act on this card or comment why it waits. Card {card} "
            "\"t\" (board default) has waited 20m")
    kind, detail = control_wake_identity({
        "human_owner": True, "wake_name": "kanban review deadman", "card_id": card,
        "wake_sub": "deadman-failsafe" if tier == 2 else "deadman",
    }, text)
    await deliver_wake(adapter, text=text, source=source, wake_kind=kind, metadata=detail)


def _user(runner, key, source, text):
    runner._queue_or_replace_pending_event(key, MessageEvent(text=text, source=source))


@pytest.mark.asyncio
async def test_three_kinds_for_one_card_leave_exactly_one_queued_item():
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    card = "t_85f15494"
    try:
        await _kanban(adapter, source, card, "review", f"[kanban] {card} own_repo_review_human")
        await _kanban(adapter, source, card, "boomerang", f"[boomerang-wake] child surfaced {card} read")
        await deliver_wake(adapter, text=f"handoff for {card}", source=source, wake_kind="handoff",
                           metadata=wake_meta(card_id=card))
        queued = _queued(runner, adapter, key)
        assert len(queued) == 1, [e.text for e in queued]
        text = queued[0].text
        assert text.startswith(f"handoff for {card}"), text          # newest text first
        # t_649f0706: then the kinds it folded, then the child's read whole.
        assert text.split("\n\n", 1)[1] == ("[2 earlier notices for this card: review, boomerang]\n\n"
                                            f"--- {card}, the child's read:\n[boomerang-wake] child surfaced {card} read")
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_deadman_page_for_a_queued_card_takes_no_slot_and_is_recorded_once(tmp_path, monkeypatch, caplog):
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    card, other = "t_ca7db810", "t_0000beef"
    try:
        await _kanban(adapter, source, card, "boomerang", f"[boomerang-wake] child surfaced {card} unread read")
        caplog.set_level(logging.INFO, logger="gateway.run")
        for _ in range(3):                                   # 3 ticks of the tier-2 failsafe, each accepted
            await _deadman(adapter, source, card)
        queued = _queued(runner, adapter, key)
        assert len(queued) == 1
        assert queued[0].text.startswith(f"[boomerang-wake] child surfaced {card} unread read"), queued[0].text
        assert "review deadman" in queued[0].text.splitlines()[-1]
        suppressed = [r for r in caplog.records if "Suppressed review-deadman page" in r.getMessage()]
        assert len(suppressed) == 1, [r.getMessage() for r in suppressed]
        calls = _inbox_calls(home)
        assert len(calls) == 1 and card in calls[0][2] and key in calls[0][2], calls
        # A deadman page for a card with nothing queued is a normal wake: its own slot.
        await _deadman(adapter, source, other)
        assert [(e.metadata or {}).get("card_id") for e in _queued(runner, adapter, key)] == [card, other]
        # A newer non-deadman wake for the paged card replaces the unread one (no second slot).
        await _kanban(adapter, source, card, "handback", f"[kanban] {card} handback")
        queued = _queued(runner, adapter, key)
        assert len(queued) == 2 and queued[0].text.startswith(f"[kanban] {card} handback")
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_wakes_never_take_the_persons_slots_and_past_the_budget_fold_into_one_digest(caplog):
    """Replay of the 17:29-18:20 shape: more distinct cards than the wake budget, repeated wakes per
    card, delegation batches with no card, and the owner's messages in between. 0 refusals."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    budget = runner._BUSY_QUEUE_MAX_SYSTEM
    cards = [f"t_{i:08x}" for i in range(budget + 28)]       # 60 review cards waiting on the owner
    caplog.set_level(logging.INFO, logger="gateway.run")
    try:
        for n in range(3):                                   # every card wakes three times
            for card in cards:
                await _kanban(adapter, source, card, "boomerang", f"[boomerang-wake] child surfaced {card} pass {n}")
                await _deadman(adapter, source, card)
            await deliver_wake(adapter, text=f"ASYNC DELEGATION BATCH COMPLETE {n}\nresult body {n}", source=source,
                               wake_kind=DELEGATION)
        for i in range(runner._BUSY_QUEUE_MAX_PENDING):     # the owner still gets every one of his slots
            _user(runner, key, source, f"owner {i}")
        queued = _queued(runner, adapter, key)
        people = [e for e in queued if not e.internal]
        wakes = [e for e in queued if e.internal]
        assert len(people) == runner._BUSY_QUEUE_MAX_PENDING
        assert len(wakes) == budget + 1                      # the budget + ONE digest item
        digests = [e for e in wakes if e.text.startswith("[wake digest]")]
        assert len(digests) == 1
        digest = digests[0].text
        slotted = [(e.metadata or {}).get("card_id") for e in wakes if (e.metadata or {}).get("card_id")]
        assert len(slotted) == len(set(slotted))             # one slot per card
        in_digest = [c for c in cards if f"- {c} (" in digest]
        assert sorted(slotted + in_digest) == sorted(cards)  # never-drop: every card named exactly once
        assert all(digest.count(f"- {c} (") == 1 for c in in_digest)
        assert digest.splitlines()[0].startswith(f"[wake digest] {len(in_digest)} more cards need you: ")
        for n in range(3):                                   # no-card wakes keep their whole text
            assert any(f"ASYNC DELEGATION BATCH COMPLETE {n}\nresult body {n}" in e.text for e in wakes)
        assert not [r for r in caplog.records if "pending queue at cap" in r.getMessage()]
        # Person-first (#703 / t_1eb0a176): the owner's first message runs ahead of every wake.
        assert qm.select_person_first(runner, key, adapter)
        assert _queued(runner, adapter, key)[0].text == "owner 0"
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_plugin_wake_past_the_budget_is_still_refused_once_per_episode(tmp_path, monkeypatch):
    """The digest never takes a plugin injection: that wake keeps today's refusal + one inbox item."""
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 2
        for i in range(2):
            await deliver_wake(adapter, text=f"watcher {i}", source=source, wake_kind=WATCHER)
        for _ in range(3):
            with pytest.raises(WakeNotAccepted):
                await deliver_wake(adapter, text="plugin says hi", source=source, wake_kind="plugin",
                                   metadata={"hermes_plugin_id": "p1"})
        assert len(_inbox_calls(home)) == 1
        assert len(_queued(runner, adapter, key)) == 2
    finally:
        release.set()
        await adapter.disconnect()


def test_deadman_card_is_read_only_from_the_deadmans_own_wake():
    """The card id comes from the deadman's fields, never from another caller's prose."""
    _, d = control_wake_identity({"card_id": "t_1234abcd"}, "[kanban review deadman] review deadman tier 1: ... Card t_1234abcd \"x\"")
    assert d.get("card_id") == "t_1234abcd"
    _, d = control_wake_identity({}, "[goal] keep going on card t_1234abcd")
    assert "card_id" not in d
    _, d = control_wake_identity({}, "[kanban review deadman] card t_1234abcd and card t_9999abcd")
    assert "card_id" not in d                                # bundled: no single card
    assert json.dumps(d)


# --- Prism round 1 on #745 --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mixed_owner_wake_batch_with_a_deadman_item_is_not_suppressed():
    """Prism 9f4bb886b423: an owner-wake batch reads wake_sub=deadman when ANY item is a deadman page; only a
    deadman-only batch (wake_deadman_only) may fold into the queued wake."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    card = "t_0000c0de"
    try:
        await _kanban(adapter, source, card, "handback", f"[kanban] {card} old handback")
        await deliver_wake(adapter, text=f"[kanban] {card} review requested + deadman", source=source,
                           wake_kind=KANBAN, metadata=wake_meta(sub="deadman", card_id=card))
        [queued] = _queued(runner, adapter, key)
        assert queued.text.startswith(f"[kanban] {card} review requested + deadman"), queued.text
        await deliver_wake(adapter, text=f"[kanban] {card} deadman page only", source=source, wake_kind=KANBAN,
                           metadata={**wake_meta(sub="deadman", card_id=card), "wake_deadman_only": True})
        [queued] = _queued(runner, adapter, key)
        assert queued.text.startswith(f"[kanban] {card} review requested + deadman"), queued.text
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_tier2_page_for_a_card_in_the_digest_is_escalated_once(tmp_path, monkeypatch):
    """Prism b618f0186631: the digest line gets the same once-per-episode inbox item as a standalone slot."""
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        await _kanban(adapter, source, "t_00000001", "handback", "[kanban] t_00000001")
        await _kanban(adapter, source, "t_00000002", "handback", "[kanban] t_00000002 in the digest")
        for _ in range(3):
            await _deadman(adapter, source, "t_00000002")
        calls = _inbox_calls(home)
        assert len(calls) == 1 and "t_00000002" in calls[0][2], calls
        digest = [e for e in _queued(runner, adapter, key) if e.text.startswith("[wake digest]")][0].text
        assert ("- t_00000002 (handback, review deadman FAILSAFE, review deadman FAILSAFE, review deadman FAILSAFE): "
                "[kanban] t_00000002 in the digest") in digest, digest
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_wakes_pinned_to_different_sessions_never_share_a_digest():
    """Prism 77c8e2481627: the digest keeps its wakes' routing guards; a different binding gets its own digest."""
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        await deliver_wake(adapter, text="filler", source=source, wake_kind=WATCHER)
        for sid in ("sess-A", "sess-A", "sess-B"):
            await deliver_wake(adapter, text=f"wake for {sid}", source=source, wake_kind=WATCHER,
                               metadata={"gateway_session_key": key, "gateway_session_id": sid})
        digests = [e for e in _queued(runner, adapter, key) if e.text.startswith("[wake digest]")]
        assert [d.metadata.get("gateway_session_id") for d in digests] == ["sess-A", "sess-B"]
        assert digests[0].text.count("wake for sess-A") == 2 and "sess-B" not in digests[0].text
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_superseded_read_reaches_logs_whole_in_bounded_parts(monkeypatch):
    """Prism 25c483f9d220: a long read is split, never cut."""
    from gateway import kanban_boomerang_wake as ah
    posted: list = []
    monkeypatch.setattr(ah, "post_logs", posted.append)
    monkeypatch.setattr(ah, "_breadcrumb", lambda *a, **k: None)
    monkeypatch.setattr(ah, "_scratch_dir", lambda entry: None)

    class _State:
        def update_claim(self, *a, **k):
            return None

    read = "x" * 1500 + "\n---\n- finding: CI failed"   # Prism b1d457173edb: a --- inside the read
    await ah._superseded_informational({"task_id": "t_0000abcd", "key": "k"}, "done", "complete", _State(),
                                       "state moved", read)
    assert len(posted) == 2 and all(len(p) < 1800 for p in posted)
    assert "- finding: CI failed" in posted[1] and "part 2/2" in posted[1]


# --- Prism round 2 on #745 --------------------------------------------------------------------------------------


def test_release_keeps_a_lone_wake_per_destination_whole():
    """Prism d78990f79b5a: two wakes for two destinations save no turn; neither becomes a digest."""
    from gateway.run_busy import digest_released_wakes
    src = SessionSource(platform=Platform.DISCORD, chat_id="c", user_id="u", chat_type="group")
    a = MessageEvent(text="line 1\nline 2", source=src, internal=True, wake_kind=KANBAN,
                     metadata={"card_id": "t_0000000a", "gateway_session_id": "sess-A"})
    b = MessageEvent(text="other", source=src, internal=True, wake_kind=KANBAN,
                     metadata={"card_id": "t_0000000b", "gateway_session_id": "sess-B"})
    assert digest_released_wakes([a, b]) == [a, b]
    c = MessageEvent(text="third", source=src, internal=True, wake_kind=KANBAN,
                     metadata={"card_id": "t_0000000c", "gateway_session_id": "sess-A"})
    out = digest_released_wakes([a, b, c])
    assert len(out) == 2 and out[0].text.startswith("[wake digest] 2 more cards") and out[1] is b


@pytest.mark.asyncio
async def test_unpinned_deadman_page_finds_its_card_in_a_pinned_digest(tmp_path, monkeypatch):
    """Prism 7011d7f92e51: the control page has no gateway_session_* binding; the owner wake in the digest has."""
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        await _kanban(adapter, source, "t_00000001", "handback", "[kanban] t_00000001")
        await deliver_wake(adapter, text="[kanban] t_00000009 owner wake", source=source, wake_kind=KANBAN,
                           metadata={**wake_meta(sub="review", card_id="t_00000009"),
                                     "gateway_session_key": key, "gateway_session_id": "sess-1"})
        await _deadman(adapter, source, "t_00000009")
        digests = [e for e in _queued(runner, adapter, key) if e.text.startswith("[wake digest]")]
        assert len(digests) == 1 and "review deadman" in digests[0].text
        assert len(_inbox_calls(home)) == 1
    finally:
        release.set()
        await adapter.disconnect()


# --- Prism round 3 on #745 --------------------------------------------------------------------------------------


def _ev(text, card, **meta):
    src = SessionSource(platform=Platform.DISCORD, chat_id="c", user_id="u", chat_type="group")
    return MessageEvent(text=text, source=src, internal=True, wake_kind=KANBAN, metadata={"card_id": card, **meta})


def test_digest_keeps_the_childs_read_whole_and_the_failsafe_tier():
    """Prism c4c851944a6d: a boomerang turn's text is the only copy of the child's read. Prism 8759a3217b36: a
    FAILSAFE folded behind a notice stays visible as such."""
    from gateway.run_busy import digest_released_wakes
    read = "[boomerang-wake] child surfaced t_0000000a\nfinding 1\nfinding 2"
    out = digest_released_wakes([_ev(read, "t_0000000a", wake_sub="boomerang"),
                                 _ev("[kanban review deadman] review deadman FAILSAFE (tier 2): card t_0000000a",
                                     "t_0000000a", wake_name="kanban review deadman", wake_sub="deadman-failsafe"),
                                 _ev("[kanban] t_0000000b handback\nsecond line", "t_0000000b", wake_sub="handback")])
    [digest] = out
    assert read in digest.text
    assert "(boomerang, review deadman FAILSAFE)" in digest.text


def test_media_wakes_are_never_folded():
    from gateway.run_busy import digest_released_wakes
    a = _ev("chart", "t_0000000a")
    a.media_urls = ["/tmp/chart.png"]
    b, c = _ev("x", "t_0000000b"), _ev("y", "t_0000000c")
    out = digest_released_wakes([a, b, c])
    assert out[0] is a and len(out) == 2


@pytest.mark.asyncio
async def test_failsafe_behind_a_queued_tier1_page_is_escalated_and_never_overwritten(tmp_path, monkeypatch):
    """Prism 63b1808fb7c3."""
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        await _deadman(adapter, source, "t_00000009", tier=1)
        await _deadman(adapter, source, "t_00000009", tier=2)
        await _deadman(adapter, source, "t_00000009", tier=1)
        [queued] = _queued(runner, adapter, key)
        assert "FAILSAFE (tier 2)" in queued.text
        assert len(_inbox_calls(home)) == 1
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_deadman_page_skips_a_digest_without_its_card(tmp_path, monkeypatch):
    """Prism 7011d7f92e51 (rewritten): an unpinned digest ahead of the pinned one holding the card."""
    home = _fake_fleet_root(tmp_path)
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
    runner, adapter, source, key = _route()
    release = await _busy(runner, adapter, source)
    try:
        runner._BUSY_QUEUE_MAX_SYSTEM = 1
        await deliver_wake(adapter, text="filler", source=source, wake_kind=WATCHER)
        await deliver_wake(adapter, text="unpinned other", source=source, wake_kind=WATCHER)
        await deliver_wake(adapter, text="[kanban] t_00000009 owner wake", source=source, wake_kind=KANBAN,
                           metadata={**wake_meta(sub="review", card_id="t_00000009"),
                                     "gateway_session_key": key, "gateway_session_id": "sess-1"})
        await _deadman(adapter, source, "t_00000009")
        digests = [e for e in _queued(runner, adapter, key) if e.text.startswith("[wake digest]")]
        assert len(digests) == 2 and "t_00000009" not in digests[0].text
        assert "review deadman FAILSAFE" in digests[1].text and len(_inbox_calls(home)) == 1
    finally:
        release.set()
        await adapter.disconnect()
