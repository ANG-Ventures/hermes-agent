"""A ``[wake digest]`` is checked at its dequeue as a single card wake is, and a wake past the budget keeps its text
(t_88c1c931). A digest whose cards had all closed took a full turn of its chat.

Wakes go in through the real admission path and come out through the real turn-end drain; the cards are on a real board.
"""
from __future__ import annotations

import pytest

from gateway import kanban_wake_freshness as fresh
from gateway.platforms.base import MessageEvent
from gateway.wake import deliver_wake
from gateway.wake_kind import KANBAN, wake_meta
from hermes_cli import kanban_db as kb
from tests.gateway.test_wake_budget_and_digest import _kanban, _queued
from tests.gateway.test_wake_queue_fold import _fold_after, _interrupted_drain, _next, _rows, _turns, _waited, chat as busy_chat  # noqa: F401

READ = "[boomerang-wake] child surfaced\nfinding 1"


@pytest.fixture
def chat(request):
    return request.getfixturevalue("busy_chat")


@pytest.fixture(autouse=True)
def _clean_log():
    fresh._LOGGED.clear()
    fresh._RELEASED.clear()


def _cards(n):
    kb.init_db()
    with kb.connect_closing() as conn:
        return [kb.create_task(conn, title=f"card {i}", assignee="worker") for i in range(n)]


def _status(status, *cards):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        for card in cards:
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


async def _wake(adapter, source, *cards, text="W", sub="review", kind="mechanical_wake", **entry):
    await deliver_wake(adapter, text=text, source=source, wake_kind=KANBAN, metadata={
        **wake_meta(sub=sub, card_id=cards[0] if len(cards) == 1 else None),
        fresh.META_KEY: [fresh.card_entry(None, card, [kind], 1, text, **entry) for card in cards]})


async def _all_in_one_digest(chat, *wakes):
    """*wakes* (``(cards, entry fields)``) past a wake budget that one plain wake has used up."""
    runner, adapter, source, key = chat
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    await deliver_wake(adapter, text="first", source=source, wake_kind="watcher")
    for cards, entry in wakes:
        await _wake(adapter, source, *cards, **entry)
    assert (await _next(runner, adapter, source, key)).text == "first"
    [digest] = _queued(runner, adapter, key)
    return digest


def _outcomes():
    return sorted((r["card"], r["action"]) for r in _rows())


@pytest.mark.asyncio
async def test_a_digest_of_closed_cards_takes_no_turn(chat):
    cards = _cards(3)
    await _all_in_one_digest(chat, *(([c], {}) for c in cards))
    _status("done", *cards[:2])
    _status("archived", cards[2])
    assert await _turns(*chat) == [None]
    assert _outcomes() == sorted((c, "dropped") for c in cards)


@pytest.mark.asyncio
async def test_only_the_open_card_keeps_its_line(chat):
    a, b, still_open = cards = _cards(3)
    await _all_in_one_digest(chat, *(([c], {}) for c in cards))
    _status("done", a, b)
    [turn] = await _turns(*chat)
    assert turn.text.startswith(f"[wake digest] 1 more card need you: {still_open}\n")
    assert [ln for ln in turn.text.splitlines() if ln.startswith("- ")] == [f"- {still_open} (review): W"]
    assert _outcomes() == sorted([(a, "dropped"), (b, "dropped"), (still_open, "delivered")])


@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [
    {"closed_news": True}, {"kind": "completed"},
    {"text": READ, "sub": "boomerang", "delegation_id": "del-1", "action": "surface"},
    {"text": "finding 1", "delegation_id": "del-1", "action": "surface"},
], ids=["owner-notice", "its-own-close", "helpers-read", "a-read-without-the-marker"])
async def test_a_closed_card_with_news_or_a_read_keeps_its_line(chat, kept):
    closed, other = _cards(2)
    await _all_in_one_digest(chat, ([closed], kept), ([other], {}))
    _status("done", closed, other)
    [turn] = await _turns(*chat)
    assert f"- {closed} (" in turn.text and kept.get("text", "") in turn.text and other not in turn.text
    assert _outcomes() == sorted([(closed, "delivered"), (other, "dropped")])


def test_a_read_whose_entry_still_has_its_text_keeps_its_line(monkeypatch):
    """A digest of the wake window: its entries are whole, so the read matches one."""
    from gateway.kanban_wake_window import _combined
    from tests.gateway.test_wake_budget_and_digest import _ev

    monkeypatch.setattr(fresh, "read_status", lambda board, card: "done")
    digest = _combined([
        _ev(READ, "t_0000000a", **{fresh.META_KEY: [
            fresh.card_entry(None, "t_0000000a", ["blocked"], 1, READ, delegation_id="del-1", action="surface")]}),
        _ev("W", "t_0000000b", **{fresh.META_KEY: [fresh.card_entry(None, "t_0000000b", ["blocked"], 1, "W")]})])
    assert fresh.filter_event(digest) is False
    assert READ in digest.text and "t_0000000b" not in digest.text


@pytest.mark.asyncio
async def test_a_wake_about_several_cards_says_nothing_about_a_cards_own_line(chat):
    """Its text stays. Its entry for a card is not the one that the card's own wake, which has none, is missing."""
    a, b = _cards(2)
    runner, adapter, source, _key = chat
    digest = await _all_in_one_digest(chat, ([a, b], {"text": "two cards"}), ([b], {}))
    await _kanban(adapter, source, a, "handback", "no entry")
    assert _queued(runner, adapter, _key) == [digest]
    _status("done", a, b)
    [turn] = await _turns(*chat)
    assert f"- {a} (handback): no entry" in turn.text and "---\ntwo cards" in turn.text and f"- {b} (" not in turn.text
    assert _outcomes() == sorted([(a, "delivered"), (b, "delivered"), (b, "dropped")])


@pytest.mark.asyncio
async def test_a_digest_inside_a_digest_says_nothing_about_a_cards_own_line(chat):
    """Prism 0be805470042: a message of the wake window comes past the budget and stands whole below the card lines. Its
    entry for a card is not the one that the card's own wake, which has none, is missing."""
    from gateway.kanban_wake_window import _combined
    from gateway.wake import offer

    a, b = _cards(2)
    runner, adapter, source, key = chat
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    await deliver_wake(adapter, text="first", source=source, wake_kind="watcher")
    await _kanban(adapter, source, a, "handback", "separate handoff")
    window = _combined([MessageEvent(text=f"window {c}", source=source, internal=True, wake_kind=KANBAN, metadata={
        **wake_meta(sub="review", card_id=c),
        fresh.META_KEY: [fresh.card_entry(None, c, ["mechanical_wake"], 1, f"window {c}")]}) for c in (a, b)])
    assert await offer(adapter, window)
    _first, digest = _queued(runner, adapter, key)
    assert digest._wake_digest["other"] == [window.text]
    _status("done", a)
    _first, turn = await _turns(*chat)
    assert f"- {a} (handback): separate handoff" in turn.text and f"window {a}" in turn.text
    assert _outcomes() == sorted([(a, "delivered"), (b, "delivered")])


@pytest.mark.asyncio
async def test_a_stop_during_the_check_holds_the_cards_not_an_empty_digest(chat, monkeypatch):
    runner, adapter, source, key = chat
    cards = _cards(2)
    for card in cards:
        await _wake(adapter, source, card)
    _fold_after(1800)
    _waited(_queued(runner, adapter, key), 31)
    _status("done", *cards)
    await _interrupted_drain(runner, adapter, source, key, {"final_response": "ok"}, monkeypatch,
                             fresh, "read_status", "stop_command")
    [held] = runner._session_state(key).conversation.held_queue
    assert all(card in held.text for card in cards)
    assert fresh.filter_event(held) is True   # released later, it is checked again: still no turn


# --- a wake past the budget ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_ninth_wake_keeps_its_handoff(chat):
    runner, adapter, source, key = chat
    handoff = ("the handoff says what to do next, " * 9)[:300]
    for i in range(9):
        await _kanban(adapter, source, f"t_{i:08x}", "review", f"W{i}\n{handoff if i == 8 else 'x'}")
    assert f"- t_00000008 (review): W8 · {handoff.strip()}" in _queued(runner, adapter, key)[-1].text.splitlines()
    newer = "a newer wake for the same card. " * 8
    await _kanban(adapter, source, "t_00000008", "review", f"W9\n{newer}")
    assert f"- t_00000008 (review, review): W9 · {newer.strip()}" in _queued(runner, adapter, key)[-1].text.splitlines()


@pytest.mark.asyncio
@pytest.mark.parametrize("built, length, end", [
    (None, 400, " … more on the card"), ("PR first " * 60, 540, "PR first "), (f"o/r#1: {'x' * 382}!", 390, "x!"),
    ("o/r#1: held.", 400, " … more on the card"),
], ids=["text", "a-longer-built-line", "a-built-line-the-cut-would-reach", "a-short-built-line"])
async def test_a_long_wake_past_the_budget_is_cut_and_says_so(chat, built, length, end):
    runner, adapter, source, key = chat
    runner._BUSY_QUEUE_MAX_SYSTEM = 1
    await deliver_wake(adapter, text="first", source=source, wake_kind="watcher")
    await deliver_wake(adapter, text="word\n" * 400, source=source, wake_kind=KANBAN, metadata={
        **wake_meta(sub="review", card_id="t_0000000a"), **({"wake_digest_line": built} if built else {})})
    _first, digest = _queued(runner, adapter, key)
    said = digest.text.split("- t_0000000a (review): ")[1]
    assert length - 3 <= len(said) <= length and said.startswith(built or "word") and said.endswith(end)
