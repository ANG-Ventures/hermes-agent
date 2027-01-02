"""t_9d1c4129: an operator hold, and a block that asks for its approval, each wake the card's home session.

Replays t_b8cc2b1e (2026-12-28): a card homed on ``operator:apollo`` with one notify+wake subscription, an operator
hold on its PR at 09:31 and a needs_input block at 11:36 that asked for that PR's approval. The gateway log has why
the block woke nobody: 11:37:33 "wake for t_b8cc2b1e ... sent as notify (host cpu 93% busy)", then 11:37:56
"dropped without an owner-wake turn: no live session-store entry for home 'operator:apollo'".
"""
from __future__ import annotations

import time

import pytest

from gateway import kanban_owner_wake as ow
from gateway.config import Platform
from gateway.session import SessionSource
from tests.gateway.test_kanban_owner_wake import CHAT, HUMAN, OTHER_CHAT, _blocked, _event, _tick, env
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_constants import get_hermes_home

PR = "ANG-Ventures/hermes-home#21505"
REASON = (
    "hermes-home#21505 is finished and ready at head 94c3560c21673f63774a8dce3cd750c4b5ad4042, but it cannot land: an "
    "operator hold has been on it since 09:31 PT.\nHold 447dd5b5 came from derived-approve-tick because the PR body "
    "names t_23ec4430.\n\nNeed: approve hermes-home#21505 at head 94c3560c21, or lift hold 447dd5b5.\n"
    "Why: it is the only landing blocker I know of besides CI.\n"
    "unblock_when: pr_merged:ANG-Ventures/hermes-home#21505")
BUSY = "host cpu 93% busy (load1 56)"


@pytest.fixture(autouse=True, params=["off", "on"])
def waits_mode(request, env):  # health: allow F811 -- a pytest fixture
    rec.switch(get_hermes_home(), waits=request.param)
    return request.param


@pytest.fixture
def gate(monkeypatch):
    from gateway import kanban_watchers as kw

    verdict = {"why": BUSY}
    monkeypatch.setattr(kw, "_wake_downgrade_reason", lambda *a, **k: verdict["why"])
    return verdict


def _operator_card(chat=CHAT, mode="notify+wake", assignee="daedalus", **kw):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="closer", assignee=assignee, session_id="operator:apollo", boomerang_wake=True,
                             **kw)
        kbn.add_notify_sub(conn, task_id=tid, platform="discord", chat_id=chat, chat_type="group", user_id=HUMAN,
                           delivery_mode=mode, notifier_profile="default")
    return tid


def _hold(env, tid):  # health: allow F811 -- a pytest fixture
    """The event hermes-home writes, with the recipient its resolver found for an operator home."""
    _event(tid, "mechanical_wake", {
        "by": "card-mechanical-wake", "source": "operator-read-hold", "episode": f"operator-read-hold:{PR}", "pr": PR,
        "text": f"{PR} is held", "recipient_route": "fallback", "recipient_chat": CHAT,
        "recipient_profile": "default", "recipient_session_key": env["owner"].session_key})


def _block(tid, reason=REASON):
    _blocked(tid)
    _event(tid, "blocked", {"kind": "needs_input", "recurrences": 1, "source_status": "ready", "reason": reason})


def test_block_on_an_operator_card_wakes_the_subscribed_session_when_the_host_is_busy(env, gate):  # health: allow F811 -- a pytest fixture
    tid = _operator_card()
    _block(tid)
    handled = _tick(env)
    assert len(handled) == 1 and tid in handled[0].text and "Need: approve hermes-home#21505" in handled[0].text
    assert handled[0].metadata["gateway_session_key"] == env["owner"].session_key
    assert len(_tick(env)) == 1, "one turn per block"


@pytest.mark.parametrize("why", [BUSY, None])
def test_a_date_that_passes_under_a_start_hold_is_one_turn(env, gate, waits_mode, why):  # health: allow F811 -- a pytest fixture
    """A hold declared beside the date (waits on): the card goes back to it and asks for the release. A date alone
    starts the card (t_6688a0d1)."""
    gate["why"] = why
    due = int(time.time()) + 600
    tid = _operator_card(initial_status="blocked")
    with kb.connect_closing() as conn:
        assert kb.schedule_task(conn, tid, wake_at=due, wait="start_hold" if waits_mode == "on" else None)
    assert _tick(env) == []
    with kb.connect_closing() as conn:
        kb.wake_due_scheduled(conn, now=due)
        assert kb.get_task(conn, tid).status == ("blocked" if waits_mode == "on" else "ready")
    handled = _tick(env)
    assert len(handled) == (waits_mode == "on")
    assert all(tid in e.text and (why is None or "release the start hold" in e.text) for e in handled)
    assert len(_tick(env)) == len(handled), "one turn per date"


def test_block_the_subscription_woke_itself_is_one_turn(env, gate):  # health: allow F811 -- a pytest fixture
    gate["why"] = None
    tid = _operator_card()
    _block(tid)
    handled = _tick(env)
    assert len(handled) == 1 and not (handled[0].metadata or {}).get("kanban_owner_wake")


@pytest.mark.parametrize("card", [{"mode": "notify"}, {"chat": OTHER_CHAT}])
def test_block_with_no_live_session_that_asked_to_be_woken_stays_a_line(env, gate, card, monkeypatch):  # health: allow F811 -- a pytest fixture
    """While the host is busy. A subscription that asked for wakes gets its turn when the host clears (t_3df05052)."""
    from gateway import kanban_watchers_common

    monkeypatch.setattr(kanban_watchers_common, "_wake_downgrade_reason", lambda *a, **k: gate["why"])
    _block(_operator_card(**card))
    assert _tick(env) == []
    gate["why"] = None
    assert [e.source.chat_id for e in _tick(env)] == ([] if card.get("mode") == "notify" else [OTHER_CHAT])


def test_a_human_owned_card_is_left_to_the_notifiers_deferral(env, gate):  # health: allow F811 -- a pytest fixture
    _block(_operator_card(assignee="human:apollo"))
    handled = _tick(env)
    assert len(handled) == 1 and not (handled[0].metadata or {}).get("kanban_owner_wake"), "one turn, the deferred one"


@pytest.mark.parametrize("why", [BUSY, None])
def test_replay_the_hold_and_every_block_each_wake_the_session(env, gate, why):  # health: allow F811 -- a pytest fixture
    """No wake is withheld because an earlier one asked for the same approval (operator ruling, 2026-12-28)."""
    gate["why"] = why
    tid = _operator_card()
    _hold(env, tid)
    handled = _tick(env)
    assert len(handled) == 1 and f"{PR} is held" in handled[0].text, "the hold wakes the session itself, no child"
    _block(tid)
    assert len(_tick(env)) == 2, "the block wakes too"
    _block(tid)
    _tick(env)
    state = ow.runner_state(env["runner"])   # a repeat inside the coalesce window is held, then sent
    state.last_wake = {k: v - ow.COALESCE_SECONDS for k, v in state.last_wake.items()}
    handled = _tick(env)
    assert len(handled) == 3, "so does a second block with the same ask"
    assert all(tid in e.text and e.source.chat_id == CHAT for e in handled)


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


def test_a_subscription_with_a_rejected_route_does_not_stop_the_other_cards(env, gate, monkeypatch):  # health: allow F811 -- a pytest fixture
    from gateway.profile_routing import ProfileRouteRejected

    bad, good = _operator_card(chat=OTHER_CHAT), _operator_card()
    build = env["runner"]._build_wake_source

    def reject(plat, adapter, sub, **kw):
        if sub["task_id"] == bad:
            raise ProfileRouteRejected("profile not served")
        return build(plat, adapter, sub, **kw)

    monkeypatch.setattr(env["runner"], "_build_wake_source", reject)
    _block(bad)
    _block(good)
    handled = _tick(env)
    assert len(handled) == 1 and good in handled[0].text
