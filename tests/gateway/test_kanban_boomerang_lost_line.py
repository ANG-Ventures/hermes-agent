"""t_42fb9f29: the chat line of a wake whose helper gave no result says lost only when the wake was not delivered."""

import asyncio

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway.config import Platform
from gateway.session import SessionSource
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom

env = boom.env   # the fixture


@pytest.mark.parametrize("stop_file", [False, True])
@pytest.mark.parametrize("failed_part", ["turn", "line"])
def test_lost_resurface_failed_send_is_queued_and_delivered_once_by_reconcile(env, failed_part, stop_file):
    """t_525de3f0 item 1 + 3: a lost re-surface whose first send fails stays in the pending-handback
    queue; the next reconcile delivers it exactly once, also with the kill switch on (every wake
    surfaces, no new child)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    setattr(env["adapter"], "fail_turns" if failed_part == "turn" else "fail_sends", 1)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    state = ah.BoomerangWakeState()
    assert state.handbacks()[entry["delegation_id"]]["parts"] == [failed_part]
    if stop_file:
        boom._config(False)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    assert env["adapter"].sent == [   # the line is posted once, and says what was true when it was posted
        f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"
        if failed_part == "turn" else
        f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was delivered to this session"]
    assert state.handbacks() == {}
    assert state.get_claim(entry["key"])["resurface_delivered"] is True
    assert len(env["dispatched"]) == 1


@pytest.mark.parametrize("reason, delivered, line", [
    ("gateway restart, retry spent", True,
     "boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was delivered to this session"),
    ("gateway restart, redispatch failed", False,
     "⚠️ boomerang-wake lost {tid} (reason: gateway restart, redispatch failed); the wake was NOT delivered"),
    ("timeout", True, "boomerang-wake {tid}: no helper result (timeout); the wake was delivered to this session"),
    ("timeout", False, "⚠️ boomerang-wake lost {tid} (reason: timeout)"),
])
def test_lost_line_says_whether_the_wake_was_delivered(env, caplog, reason, delivered, line):
    """t_42fb9f29: "lost" with a warning sign only when the owner session did not get the wake. The log line,
    which scripts read, is the same in both cases."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = 0 if delivered else 1
    with caplog.at_level("INFO", logger="gateway.kanban_boomerang_wake"):
        asyncio.run(ah._lost(env["runner"], entry, reason, ah.BoomerangWakeState()))
    assert env["adapter"].sent == [line.format(tid=tid)]
    assert [t.text for t in env["adapter"].handled] == ([f"Task {tid} wake"] if delivered else [])
    assert (f"kanban boomerang-wake: {tid} lost reason={reason} resurfaced delivered={delivered} "
            f"delegation={entry['delegation_id']}") in caplog.messages


@pytest.mark.parametrize("home_gone", [False, True])
@pytest.mark.parametrize("line_retried", [False, True])
def test_a_subscribed_chat_that_is_not_the_owners_is_not_told_it_has_the_wake(env, monkeypatch, line_retried, home_gone):
    """Prism d7b5cdb7cf11: the line goes to the claim's route, the wake to the card's home. Neither route changes."""
    owner = env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id="1553876718639390763", chat_type="group", user_id=boom.HUMAN))
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, home_sid=owner.session_key)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    env["adapter"].fail_sends = int(line_retried)
    chats, send, admit = [], env["adapter"].send, ah.resurface

    async def spy(chat_id, *args, **kw):
        chats.append(chat_id)
        return await send(chat_id, *args, **kw)

    async def turn_then_home_gone(*args, **kw):
        ok = await admit(*args, **kw)
        if home_gone:   # after the turn's receipt
            monkeypatch.setattr(ah, "_entry_home", lambda *_a: None)
        return ok

    monkeypatch.setattr(env["adapter"], "send", spy)
    monkeypatch.setattr(ah, "resurface", turn_then_home_gone)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    asyncio.run(ah.reconcile(env["runner"]))
    assert [(t.text, t.source.chat_id) for t in env["adapter"].handled] == [(f"Task {tid} wake", owner.origin.chat_id)]
    assert env["adapter"].sent == [f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was "
                                   "delivered to the card's owner session, not to this chat"]
    assert set(chats) == {boom.CHAT}
    assert ah.BoomerangWakeState().handbacks() == {}
