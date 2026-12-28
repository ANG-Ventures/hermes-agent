"""t_9d1c4129: an operator hold, and a block that asks for its approval, wake the card's home session once.

Replays t_b8cc2b1e (2026-12-28): a card homed on ``operator:apollo`` with one notify+wake subscription, an operator
hold on its PR at 09:31 and a needs_input block at 11:36 that asked for that PR's approval. The gateway log has why
the block woke nobody: 11:37:33 "wake for t_b8cc2b1e ... sent as notify (host cpu 93% busy)", then 11:37:56
"dropped without an owner-wake turn: no live session-store entry for home 'operator:apollo'".
"""
from __future__ import annotations

import json

import pytest

from gateway import kanban_hold_wake as hw
from gateway.config import Platform
from gateway.session import SessionSource
from tests.gateway.test_kanban_owner_wake import CHAT, HUMAN, OTHER_CHAT, _blocked, _event, _tick, env
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn

PR = "ANG-Ventures/hermes-home#21505"
REASON = (
    "hermes-home#21505 is finished and ready at head 94c3560c21673f63774a8dce3cd750c4b5ad4042, but it cannot land: an "
    "operator hold has been on it since 09:31 PT.\nHold 447dd5b5 came from derived-approve-tick because the PR body "
    "names t_23ec4430.\n\nNeed: approve hermes-home#21505 at head 94c3560c21, or lift hold 447dd5b5.\n"
    "Why: it is the only landing blocker I know of besides CI.\n"
    "unblock_when: pr_merged:ANG-Ventures/hermes-home#21505")
BUSY = "host cpu 93% busy (load1 56)"


@pytest.fixture
def gate(monkeypatch):
    from gateway import kanban_watchers as kw

    verdict = {"why": BUSY}
    monkeypatch.setattr(kw, "_wake_downgrade_reason", lambda *a, **k: verdict["why"])
    return verdict


def _operator_card(chat=CHAT, mode="notify+wake", assignee="daedalus"):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="closer", assignee=assignee, session_id="operator:apollo", boomerang_wake=True)
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat, chat_type="group", user_id=HUMAN,
                           delivery_mode=mode, notifier_profile="default")
    return tid


def _hold(env, tid):  # health: allow F811 -- a pytest fixture
    """The event hermes-home writes, with the recipient its resolver found for an operator home."""
    _event(tid, "mechanical_wake", {
        "by": "card-mechanical-wake", "source": hw.WAKE_SOURCE, "episode": f"operator-read-hold:{PR}", "pr": PR,
        "text": f"{PR} is held", "recipient_route": "fallback", "recipient_chat": CHAT,
        "recipient_profile": "default", "recipient_session_key": env["owner"].session_key})


def _block(tid, reason=REASON):
    _blocked(tid)
    _event(tid, "blocked", {"kind": "needs_input", "recurrences": 1, "source_status": "ready", "reason": reason})


def _receipts(tid):
    with kb.connect_closing() as conn:
        rows = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'notify_suppressed'", (tid,))
        return [json.loads(r[0])["reason"] for r in rows]


def test_block_on_an_operator_card_wakes_the_subscribed_session_when_the_host_is_busy(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _operator_card()
    _block(tid)
    handled = _tick(env)
    assert len(handled) == 1 and tid in handled[0].text and "Need: approve hermes-home#21505" in handled[0].text
    assert handled[0].metadata["gateway_session_key"] == env["owner"].session_key
    assert len(_tick(env)) == 1, "one turn per block"


def test_block_the_subscription_woke_itself_is_one_turn(env, gate):  # health: allow F811 -- a pytest fixture
    gate["why"] = None
    tid = _operator_card()
    _block(tid)
    handled = _tick(env)
    assert len(handled) == 1 and not (handled[0].metadata or {}).get("kanban_owner_wake")


@pytest.mark.parametrize("card", [{"mode": "notify"}, {"chat": OTHER_CHAT}])
def test_block_with_no_live_session_that_asked_to_be_woken_stays_a_line(env, gate, card):  # health: allow F811 -- a pytest fixture
    _block(_operator_card(**card))
    assert _tick(env) == []


def test_a_human_owned_card_is_left_to_the_notifiers_deferral(env, gate):  # health: allow F811 -- a pytest fixture
    _block(_operator_card(assignee="human:apollo"))
    handled = _tick(env)
    assert len(handled) == 1 and not (handled[0].metadata or {}).get("kanban_owner_wake"), "one turn, the deferred one"


@pytest.mark.parametrize("why", [BUSY, None])
def test_replay_hold_then_block_is_one_wake(env, gate, why):  # health: allow F811 -- a pytest fixture
    gate["why"] = why
    tid = _operator_card()
    _hold(env, tid)
    handled = _tick(env)
    assert len(handled) == 1 and f"{PR} is held" in handled[0].text, "the hold wakes the session itself, no child"
    lines = len(env["adapter"].sent)
    env["runner"]._kanban_owner_wake_state = None   # 09:31 -> 11:36: the record survives a gateway restart
    _block(tid)
    assert len(_tick(env)) == 1, "the block repeats an ask the session already has"
    assert len(env["adapter"].sent) == lines + 1, "its line still posts"
    assert hw.REASON in _receipts(tid)


@pytest.mark.parametrize("reason", [
    REASON.replace("21505", "21506"),
    REASON.replace("Need: approve hermes-home#21505 at head 94c3560c21, or lift hold 447dd5b5.",
                   "Need: the retention days for hermes-home#21505, 30 or 90."),
    # Prism 845f492e1781: the PR as context of another approval; a PR of the same name and number elsewhere
    "Hold is still open.\nNeed: approve restoring the database backup before retrying ANG-Ventures/hermes-home#21505.",
    REASON.replace("Need: approve hermes-home#21505", "Need: approve Kyzcreig/hermes-home#21505"),
    REASON.replace("or lift hold 447dd5b5.", "or lift hold 447dd5b5, and pick the retention days."),
    REASON + "\nNeed: choose 30 or 90 retention days.",
    REASON.replace("or lift hold 447dd5b5.", "or lift hold 447dd5b5\nand pick the retention days."),
    "Need: a ruling, A or B."])
def test_a_block_with_another_ask_still_wakes_after_a_hold_wake(env, gate, reason):  # health: allow F811 -- a pytest fixture
    tid = _operator_card()
    _hold(env, tid)
    _tick(env)
    _block(tid, reason)
    assert len(_tick(env)) == 2


def test_a_block_after_the_operator_answered_the_hold_wake_wakes_again(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _operator_card()
    _hold(env, tid)
    _tick(env)
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, "human:apollo", "I read it when Prism is clean; block when it is.")
    before = len(_tick(env))
    _block(tid)
    assert len(_tick(env)) == before + 1


def test_a_hold_wake_that_was_not_delivered_does_not_withhold_the_block(env, gate, monkeypatch):  # health: allow F811 -- a pytest fixture
    async def refuse(event):
        event._gateway_accepted = False

    tid = _operator_card()
    accept = env["adapter"].handle_message
    monkeypatch.setattr(env["adapter"], "handle_message", refuse)
    _hold(env, tid)
    _tick(env)
    monkeypatch.setattr(env["adapter"], "handle_message", accept)
    _block(tid)
    assert any("Need: approve" in e.text for e in _tick(env))


def test_the_record_ends_after_a_day():
    woken = {"b|t": {"pr": PR, "event_id": 1, "at": 1000.0}}
    assert hw.fresh(woken, 1000.0 + hw.WOKEN_SECONDS - 1) == woken
    assert hw.fresh(woken, 1000.0 + hw.WOKEN_SECONDS) == {}


@pytest.mark.parametrize("need", [
    "approve hermes-home#21505", "approve ANG-Ventures/hermes-home#21505 at its live head.",
    "lift the operator hold 447dd5b5 on hermes-home#21505, or approve it at 94c3560c21",
    "read and approve https://github.com/ANG-Ventures/hermes-home/pull/21505"])
def test_plain_asks_for_the_held_pr_match(need):
    assert hw.asks_for(f"An operator hold is on it.\nNeed: {need}\nWhy: x", PR)


def _other_session(env, chat, user):  # health: allow F811 -- a pytest fixture
    return env["store"].get_or_create_session(SessionSource(
        platform=Platform.DISCORD, chat_id=chat, chat_type="group", user_id=user))


@pytest.mark.parametrize("why", [BUSY, None])
def test_the_subscribers_session_is_woken_not_the_newest_in_the_channel(env, gate, why):  # health: allow F811 -- a pytest fixture
    """Prism 42525cbffa14: group sessions are per user."""
    gate["why"] = why
    other = _other_session(env, CHAT, "222")
    assert other.session_key != env["owner"].session_key
    _block(_operator_card())
    handled = _tick(env)
    assert [e.source.user_id for e in handled] == [HUMAN]


def test_a_new_subscriber_is_woken_by_the_block_though_the_old_one_got_the_hold(env, gate):  # health: allow F811 -- a pytest fixture
    """Prism e686bda0c537."""
    new = _other_session(env, OTHER_CHAT, HUMAN)
    tid = _operator_card()
    _hold(env, tid)
    assert len(_tick(env)) == 1
    with kb.connect_closing() as conn:
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=OTHER_CHAT, chat_type="group", user_id=HUMAN,
                           delivery_mode="notify+wake", notifier_profile="default", takeover=True)
    _block(tid)
    handled = _tick(env)
    assert len(handled) == 2 and handled[1].metadata["gateway_session_key"] == new.session_key
