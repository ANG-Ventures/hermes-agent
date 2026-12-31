"""t_42fb9f29: the chat line of a wake whose helper gave no result says lost only when the wake was not delivered.
t_14c4efd2: and only when no later wake of the card was delivered or started; otherwise the chat gets nothing."""

import asyncio

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway.config import Platform
from gateway.session import SessionSource
from hermes_cli import kanban_db as kb
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom

env = boom.env   # the fixture


@pytest.mark.parametrize("stop_file", [False, True])
@pytest.mark.parametrize("failed_part", ["turn", None])
def test_lost_resurface_failed_send_is_queued_and_delivered_once_by_reconcile(env, failed_part, stop_file):
    """t_525de3f0 item 1 + 3: a lost re-surface whose first send fails stays in the pending-handback
    queue; the next reconcile delivers it exactly once, also with the kill switch on (every wake
    surfaces, no new child)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    env["adapter"].fail_turns = int(failed_part == "turn")
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    state = ah.BoomerangWakeState()
    assert [h["parts"] for h in state.handbacks().values()] == ([["turn"]] if failed_part else [])
    if stop_file:
        boom._config(False)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    assert env["adapter"].sent == ([   # posted once, for what was true then
        f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"]
        if failed_part == "turn" else [])
    assert state.handbacks() == {}
    assert state.get_claim(entry["key"])["resurface_delivered"] is True
    assert len(env["dispatched"]) == 1


@pytest.mark.parametrize("reason, delivered, lines", [
    ("gateway restart, retry spent", True, []),
    ("gateway restart, redispatch failed", False,
     ["⚠️ boomerang-wake lost {tid} (reason: gateway restart, redispatch failed); the wake was NOT delivered"]),
    ("timeout", True, []),
    ("timeout", False, ["⚠️ boomerang-wake lost {tid} (reason: timeout)"]),
])
def test_lost_line_only_when_the_wake_was_not_delivered(env, caplog, reason, delivered, lines):
    """The log line, which scripts read, is the same in both cases."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = 0 if delivered else 1
    with caplog.at_level("INFO"):
        asyncio.run(ah._lost(env["runner"], entry, reason, ah.BoomerangWakeState()))
    assert env["adapter"].sent == [line.format(tid=tid) for line in lines]
    assert [t.text for t in env["adapter"].handled] == ([f"Task {tid} wake"] if delivered else [])
    assert (f"kanban boomerang-wake: {tid} lost reason={reason} resurfaced delivered={delivered} "
            f"delegation={entry['delegation_id']}") in caplog.messages
    assert (f"kanban boomerang-wake: {tid} no lost line in chat: the wake was delivered "
            f"delegation={entry['delegation_id']}" in caplog.messages) is delivered


def _two_wakes(env):
    """One card with the claims of two events, both children running."""
    tid = boom._card(env)
    boom._worker_close(tid)
    first = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "completed", {})
    return tid, first, boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)


@pytest.mark.parametrize("turn_refused", [False, True])
def test_the_recorded_restart_posts_nothing(env, caplog, turn_refused):
    """2026-12-30 03:48, t_2c73d6d7: a restart cut two helpers of one card. The first wake got the card's one retry and
    waited in the queue, so the second was `retry spent` and re-surfaced (delivered=True); 0.3 s later the retry
    started. The chat was told `lost`. Also with the re-surfaced turn refused: the retry has the card."""
    tid, first, second = _two_wakes(env)
    boom._kill(env, first)
    boom._kill(env, second)
    env["adapter"].fail_turns = int(turn_refused)
    with caplog.at_level("INFO"):
        assert boom._reconcile(env) == 2
    retry = env["dispatched"][-1]
    assert len(env["dispatched"]) == 3 and retry["key"] == f"{first['key']}#restart1"
    assert (f"kanban boomerang-wake: {tid} lost reason=gateway restart, retry spent "
            f"resurfaced delivered={not turn_refused} delegation={second['delegation_id']}") in caplog.messages
    assert env["adapter"].sent == []
    why = (f"a later wake has the card (delegation={retry['delegation_id']} state=claimed)" if turn_refused
           else "the wake was delivered")
    assert f"kanban boomerang-wake: {tid} no lost line in chat: {why} delegation={second['delegation_id']}" in caplog.messages
    boom._reconcile(env)   # a refused turn is still owed
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"] and env["adapter"].sent == []


@pytest.mark.parametrize("lost, other, silent", [
    ("first", {"state": "running"}, True),
    ("first", {"state": "terminal", "outcome": "surfaced"}, True),
    ("first", {"state": "terminal", "outcome": "lost", "resurface_delivered": True}, True),
    ("first", {"state": "terminal", "outcome": "lost", "resurface_delivered": False}, False),
    ("first", {"state": "terminal", "outcome": "dropped"}, False),
    ("second", {"state": "running"}, False),   # the other wake is the older one
    ("second", {"state": "terminal", "outcome": "surfaced", "resurface_delivered": True}, False),
])
def test_an_undelivered_wake_is_lost_unless_a_later_one_has_the_card(env, lost, other, silent):
    tid, first, second = _two_wakes(env)
    entry, rest = (first, second) if lost == "first" else (second, first)
    state = ah.BoomerangWakeState()
    state.update_claim(rest["key"], **other)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], entry, "timeout", state))
    assert env["adapter"].sent == ([] if silent else [f"⚠️ boomerang-wake lost {tid} (reason: timeout)"])


def test_another_cards_wake_or_an_unread_state_does_not_hide_a_lost_wake(env, monkeypatch):
    tid, first, second = _two_wakes(env)
    state = ah.BoomerangWakeState()
    state.update_claim(second["key"], state="terminal", outcome="dropped")
    other = boom._card(env, title="other")
    boom._worker_close(other)
    boom._claimed_entry(env, other, state=ah.STATE_RUNNING)
    line = f"⚠️ boomerang-wake lost {tid} (reason: timeout)"
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], first, "timeout", state))
    assert env["adapter"].sent == [line]

    def unread(*_a):
        raise OSError("state file unread")

    monkeypatch.setattr(ah.wake_queue, "_later_wake", unread)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], second, "timeout", state))
    assert env["adapter"].sent == [line, line]


def test_a_subscribed_chat_that_is_not_the_owners_gets_nothing(env):
    """The wake goes to the card's home; the claim's route is only subscribed, and nothing was lost."""
    owner = env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id="1553876718639390763", chat_type="group", user_id=boom.HUMAN))
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, home_sid=owner.session_key)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    assert [(t.text, t.source.chat_id) for t in env["adapter"].handled] == [(f"Task {tid} wake", owner.origin.chat_id)]
    assert env["adapter"].sent == [] and ah.BoomerangWakeState().handbacks() == {}
