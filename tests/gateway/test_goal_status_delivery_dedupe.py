"""Offline replay of the 2026-12-12 Discord goal-loop chatter (delivery side only).

Observed: every goal continuation posted a "↻ Continuing toward goal (n/m): …" line, and each
continuation turn that found nothing new re-posted the same status recap with only the turn counter
changed (91/200, 92/200, 94/200, 95/200). These tests replay that sequence through the real gateway
delivery function and the real goal-continuation hook with a recording adapter, and pin that the
routine bookkeeping line is withheld (the goal decision, enqueue, unchanged) while every agent reply
is delivered: the recap dedupe was removed because it recorded before the send was confirmed and
could hide the reply to a person steered into a goal turn.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.session import SessionEntry, SessionSource, build_session_key

GOAL_PROMPT = "[Continuing toward your standing goal]\nGoal: finish the lab window\n\nContinue working."
CHECKIN_PROMPT = "[Goal check-in 1/3: the session has been idle 30 min with this goal still active]\nGoal: x"
FOOTER = "-# opus · 23.7s"


def _recap(n: int, *, extra: str = "") -> str:
    return (
        f"Both port-move cards are still in `todo` with the home-network session. "
        f"The goal is active at {n}/200 turns.\n\n**Status:**\n- **Spark pool:** all 8 units proven.\n"
        f"{extra}\n**Next:** the home-network session moves the ports. Nothing is waiting on you."
    )


def _goal_event(text: str = GOAL_PROMPT, **attrs):
    ev = SimpleNamespace(text=text, internal=True, wake_kind="goal", metadata={})
    for k, v in attrs.items():
        setattr(ev, k, v)
    return ev


def _human_event(text: str = "what's the difference between the two names?"):
    return SimpleNamespace(text=text, internal=False, wake_kind=None, metadata={})


class _Turns:
    """Drive GatewayTurnMixin._hmwa_deliver_turn_response like the real handler does."""

    def __init__(self):
        from gateway.run_turn import GatewayTurnMixin

        self.mixin = GatewayTurnMixin()
        self.mixin._delivery_adapter_for = lambda source: None
        self.mixin._should_send_voice_reply = lambda *a, **k: False
        self.mixin._voice_realtime_controller_for_event = lambda event: None

    async def deliver(self, event, response, *, session_key="agent:main:discord:group:c1:u1", footer=FOOTER,
                      result=None):
        agent_result = {"completed": True, "final_response": response, **(result or {})}
        body = f"{response}\n\n{footer}" if footer else response
        with patch("gateway.run_turn_persistence.diagnostic_wake_muted", return_value=False):
            return await self.mixin._hmwa_deliver_turn_response(
                event, SimpleNamespace(chat_id="c1"), SimpleNamespace(session_id="s1"), session_key, 1,
                agent_result, [], body, footer, False)


@pytest.mark.asyncio
async def test_repeated_goal_recaps_are_all_delivered():
    """The goal loop never withholds the agent's own reply: the replayed recaps (only the turn counter
    moved) each reach the adapter, and a person's reply in between too."""
    turns = _Turns()
    for n, event in ((91, _goal_event()), (92, _goal_event()), (93, _human_event()),
                     (94, _goal_event()), (95, _goal_event(CHECKIN_PROMPT))):
        out = await turns.deliver(event, _recap(n))
        assert out and f"{n}/200" in out


# --- the "↻ Continuing toward goal" notice --------------------------------------------------------


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli.goals import manager as goals

    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield home
    goals._DB_CACHE.clear()


class _RecordingAdapter:
    def __init__(self) -> None:
        self._pending_messages: dict = {}
        self.sends: list[dict] = []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sends.append({"chat_id": chat_id, "content": content})
        return SimpleNamespace(success=True, message_id="m")


def _runner(goals_cfg=None):
    import uuid

    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    runner.adapters = {}
    runner._running_agents, runner._running_agents_ts, runner._queued_events = {}, {}, {}
    src = SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="t", chat_type="dm")
    entry = SessionEntry(session_key=build_session_key(src), session_id=f"g-{uuid.uuid4().hex[:8]}",
                         created_at=datetime.now(), updated_at=datetime.now(), platform=Platform.TELEGRAM,
                         chat_type="dm")
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = entry
    runner.session_store._generate_session_key.return_value = build_session_key(src)
    adapter = _RecordingAdapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    if goals_cfg is not None:
        runner._goals_config = lambda: goals_cfg
    return runner, adapter, entry, src


async def _drain(cond, timeout=5.0):
    end = asyncio.get_event_loop().time() + timeout
    while not cond() and asyncio.get_event_loop().time() < end:
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_routine_continuation_notice_is_not_sent_but_continuation_still_queued(hermes_home):
    runner, adapter, entry, src = _runner()
    from hermes_cli.goals import GoalManager

    GoalManager(entry.session_id).set("finish the lab window")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "ports not moved yet", False, None, False)):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response=_recap(91))
        await _drain(lambda: adapter._pending_messages)
        await asyncio.sleep(0.05)
    assert adapter._pending_messages, "the goal decision (enqueue the continuation) must not change"
    assert not any("Continuing toward goal" in s["content"] for s in adapter.sends)


@pytest.mark.asyncio
async def test_continuation_notice_can_be_turned_back_on(hermes_home):
    runner, adapter, entry, src = _runner({"announce_continuations": True})
    from hermes_cli.goals import GoalManager

    GoalManager(entry.session_id).set("finish the lab window")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "ports not moved yet", False, None, False)):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response=_recap(91))
        await _drain(lambda: adapter.sends and adapter._pending_messages)
    assert any("Continuing toward goal" in s["content"] for s in adapter.sends)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict,expect", [("done", "Goal achieved")])
async def test_non_routine_goal_notices_still_sent(hermes_home, verdict, expect):
    runner, adapter, entry, src = _runner()
    from hermes_cli.goals import GoalManager

    GoalManager(entry.session_id).set("finish the lab window")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=(verdict, "acceptance passed", False, None, False)):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response="all done")
        await _drain(lambda: adapter.sends)
    assert any(expect in s["content"] for s in adapter.sends)


@pytest.mark.asyncio
async def test_budget_pause_notice_still_sent(hermes_home):
    runner, adapter, entry, src = _runner()
    from hermes_cli.goals import GoalManager, save_goal

    mgr = GoalManager(entry.session_id, default_max_turns=2)
    state = mgr.set("tiny goal", max_turns=2)
    state.turns_used = 2
    save_goal(entry.session_id, state)
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "keep going", False, None, False)):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response="partial")
        await _drain(lambda: adapter.sends)
    assert adapter.sends and "paused" in adapter.sends[0]["content"].lower()


# --- a person steered into the goal loop's own turn (busy_input_mode: steer) -----------------------


@pytest.mark.asyncio
async def test_reply_to_a_person_steered_into_a_goal_turn_is_delivered_even_if_identical(tmp_path, monkeypatch):
    """A person's message arriving while a goal continuation runs is steered into that turn through
    the real busy path (run_busy._steer_busy_followup). The turn's reply answers the person, so it is
    delivered even when its text equals the last goal recap: no marker on the goal event is needed."""
    from gateway.config import GatewayConfig as _GC
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run import GatewayRunner

    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    runner = GatewayRunner(config=_GC())
    src = SessionSource(platform=Platform.DISCORD, chat_id="c1", chat_type="dm", user_id="ace")
    sk = build_session_key(src)
    runner.adapters = {Platform.DISCORD: SimpleNamespace(_pending_messages={})}
    runner._should_send_voice_reply = lambda *a, **k: False

    class _Agent:
        def __init__(self):
            self.steered = []

        def steer(self, text):
            self.steered.append(text)
            return True

    async def deliver(event, response):
        body = f"{response}\n\n{FOOTER}"
        with patch("gateway.run_turn_persistence.diagnostic_wake_muted", return_value=False):
            return await runner._hmwa_deliver_turn_response(
                event, src, SimpleNamespace(session_id="s1"), sk, 1,
                {"completed": True, "final_response": response}, [], body, FOOTER, False)

    def goal_event():
        return MessageEvent(text=GOAL_PROMPT, source=src, message_id="g", message_type=MessageType.TEXT,
                            internal=True, wake_kind="goal")

    assert await deliver(goal_event(), _recap(91))

    agent = _Agent()
    running = goal_event()
    state = runner._session_state(sk)
    state.turn.agent, state.turn.event = agent, running
    person = MessageEvent(text="is anything waiting on me?", source=src, message_id="p1",
                          message_type=MessageType.TEXT)
    outcome = await runner._resolve_busy_steer_or_redirect(person, sk, "steer", agent)
    assert outcome.steered is True and agent.steered, "the person's message must reach the running goal turn"

    out = await deliver(running, _recap(92))
    assert out and "92/200" in out, "the reply to a person who joined the goal turn was withheld"


@pytest.mark.asyncio
async def test_identical_goal_recap_after_a_failed_send_is_delivered_again():
    """Nothing is recorded as delivered before the platform confirms the send: a goal recap whose
    send failed must not make the next identical recap look like a repeat."""
    turns = _Turns()
    first = await turns.deliver(_goal_event(), _recap(91))
    assert first  # handed to the adapter; suppose the platform send then failed
    out = await turns.deliver(_goal_event(), _recap(92))
    assert out and "92/200" in out
