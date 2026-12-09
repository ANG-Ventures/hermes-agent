"""A goal continuation the gateway queued itself never queues its own successor (t_1e82dd00).

Session 20261008_184838_dbe0955f, 12-08 23:37-23:51: one delegation handback started a goal
continuation, then 8 more were queued by the goal's own turns with no human message between. All 9
were ``write`` turns, so the read-only hold (t_c4ac59ae) never applied.

"The loop's own turn" is provenance: the mark the continuation enqueue sets on the event, never the
text. When no idle check-in can follow, the existing held-turn rule queues the continuation anyway.
``goals.self_chain: true`` restores the old chaining.
"""
from __future__ import annotations

import asyncio
import copy
import json
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionEntry, SessionSource, build_session_key
from hermes_cli.goal_turn_effects import classify_turn_effect


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_cli import goals

    goals._DB_CACHE.clear()
    goals._get_session_db()  # warm from a sync context (see test_goal_verdict_send.py)
    yield home
    goals._DB_CACHE.clear()


class _Adapter:
    def __init__(self) -> None:
        self._pending_messages: dict = {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SimpleNamespace(success=True, message_id="m")


def _runner(goals_cfg=None):
    from gateway.run import GatewayRunner

    src = SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="t", chat_type="dm")
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="***")})
    runner._goals_config = lambda: dict(goals_cfg or {})
    runner.adapters, runner._running_agents, runner._running_agents_ts, runner._queued_events = {}, {}, {}, {}
    entry = SessionEntry(
        session_key=build_session_key(src), session_id=f"sc-{uuid.uuid4().hex[:8]}",
        created_at=datetime.now(), updated_at=datetime.now(), platform=Platform.TELEGRAM, chat_type="dm",
    )
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = entry
    runner.session_store._generate_session_key.return_value = build_session_key(src)
    adapter = _Adapter()
    runner.adapters[Platform.TELEGRAM] = adapter
    return runner, adapter, entry, src


def _call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}},
    ]}


# A shell probe is enough to class a turn `write` (what all 9 logged turns were).
_WRITE_TURN = [_call("terminal", command="gh pr checks 812"), _call("kanban_comment", task_id="t_1", body="ack")]
_DELEGATION = "[delegation batch finished] 3/3 tasks completed"


def _ran(event):
    """``event`` as the turn that ran it leaves it: a write turn with tool calls."""
    event._goal_turn_api_calls = len(_WRITE_TURN) + 1
    event._goal_turn_effect = classify_turn_effect(_WRITE_TURN)
    assert event._goal_turn_effect == "write"
    return event


def _event(text, *, internal=True, src=None):
    return _ran(MessageEvent(text=text, message_type=MessageType.TEXT, source=src, internal=internal))


def _set_goal(sid, **kw):
    from hermes_cli.goals import GoalManager

    mgr = GoalManager(sid)
    mgr.set("land the queue")
    for k, v in kw.items():
        setattr(mgr.state, k, v)
    if kw:
        mgr._save()
    return GoalManager(sid)


async def _turn(runner, adapter, entry, src, event):
    """One post-turn judge with verdict `continue`; returns the events it queued (and drains them)."""
    with patch("hermes_cli.goals.judge_goal", return_value=("continue", "more to do", False, None, False)):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response="did a step", event=event)
    queued = list(adapter._pending_messages.values())
    adapter._pending_messages.clear()
    state = runner._peek_session_state(entry.session_key)
    if state is not None:
        queued += state.conversation.queued_events
        state.conversation.queued_events.clear()
    return queued


async def _replay(goals_cfg=None, **goal_kw):
    """The nine logged enqueue decisions: 1 delegation handback, then 8 turns of the goal's own
    continuations (each a copy of the event the continuation enqueue built)."""
    runner, adapter, entry, src = _runner(goals_cfg)
    await asyncio.to_thread(_set_goal, entry.session_id, **goal_kw)
    counts, template, event = [], None, _event(_DELEGATION)
    for _ in range(9):
        queued = await _turn(runner, adapter, entry, src, event)
        counts.append(len(queued))
        template = queued[0] if queued else template
        assert template is not None
        event = _ran(copy.copy(template))
    return counts


@pytest.mark.asyncio
async def test_replay_nine_logged_enqueues_only_the_delegation_one_survives(hermes_home):
    assert await _replay() == [1, 0, 0, 0, 0, 0, 0, 0, 0]


@pytest.mark.asyncio
async def test_kill_switch_self_chain_true_is_base_behaviour(hermes_home):
    assert await _replay({"self_chain": True}) == [1] * 9


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg, goal_kw", [
    ({"checkin_minutes": 0}, {}),                               # check-ins off
    ({"checkin_minutes": 30, "max_idle_checkins": 0}, {}),     # no check-in budget
])
async def test_no_check_in_can_follow_so_the_goal_turn_still_continues(hermes_home, cfg, goal_kw):
    """Item 2: the existing rule that a held turn is never the last word; no new timer."""
    assert await _replay(cfg, **goal_kw) == [1] * 9


@pytest.mark.asyncio
async def test_check_in_budget_spent_so_the_goal_turn_still_continues(hermes_home):
    """Item 2, budget spent: the check-ins since the last real event used it up (a real event resets it)."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner({"checkin_minutes": 30, "max_idle_checkins": 3})
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))

    def _spend():
        mgr = GoalManager(entry.session_id)
        mgr.state.idle_wakes = 3
        mgr._save()

    await asyncio.to_thread(_spend)
    assert len(await _turn(runner, adapter, entry, src, _ran(goal_turn))) == 1


@pytest.mark.asyncio
async def test_a_person_message_is_judged_as_a_person_even_with_goal_text(hermes_home):
    """Provenance, not text: a person typing the continuation preamble still gets a continuation."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    goal_text = await asyncio.to_thread(lambda: GoalManager(entry.session_id).next_continuation_prompt())
    assert len(await _turn(runner, adapter, entry, src, _event(goal_text, internal=False, src=src))) == 1


@pytest.mark.asyncio
async def test_a_goal_turn_that_absorbed_a_person_message_continues(hermes_home):
    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    goal_turn = _ran(goal_turn)
    goal_turn._absorbed_person_input = True
    assert len(await _turn(runner, adapter, entry, src, goal_turn)) == 1


@pytest.mark.asyncio
async def test_a_real_turn_drained_in_band_after_a_goal_turn_continues(hermes_home):
    """The judge sees the chain's last reply under the opener; a real follow-up makes it not self."""
    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    goal_turn = _ran(goal_turn)
    goal_turn._goal_chain_not_self = True
    assert len(await _turn(runner, adapter, entry, src, goal_turn)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending, expected", [
    ("person", True), ("eventless", True), ("self", None), ("self_absorbed", True)])
async def test_in_band_drain_marks_the_chain_by_the_drained_turn(pending, expected):
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from gateway.queue_mgmt import mark_inflight

    GatewayRunner, runner, turn_ctx, pending_event = _chain_runner_and_ctx({"final_response": "ok", "messages": []})
    if pending.startswith("self"):
        pending_event._goal_self_continuation = True
        pending_event._absorbed_person_input = pending == "self_absorbed"
    turn_ctx.channel_prompt = None
    if pending == "eventless":
        pending_event = None
    else:
        mark_inflight(runner, turn_ctx.session_key, pending_event)
    merged = await GatewayRunner._run_agent_queued_followup(
        runner, turn_ctx, adapter=None, pending="next", pending_event=pending_event,
        response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
    assert merged.get("goal_chain_not_self") is expected


@pytest.mark.asyncio
async def test_completion_after_a_held_turn_queues_exactly_one_and_paused_none(hermes_home):
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == []
    assert len(await _turn(runner, adapter, entry, src, _event(_DELEGATION))) == 1
    await asyncio.to_thread(lambda: GoalManager(entry.session_id).pause("user-paused"))
    assert await _turn(runner, adapter, entry, src, _event(_DELEGATION)) == []


@pytest.mark.parametrize("self_chain", [False, True])
def test_a_person_message_is_never_removed_or_reordered(self_chain):
    """Plain FIFO: a person's message queues behind a goal turn; nothing is dropped or moved."""
    runner, adapter, entry, src = _runner({"self_chain": self_chain})
    key = entry.session_key
    goal = runner._synthetic_prompt_event(src, "[Continuing toward your standing goal]\nGoal: x", internal=True)
    goal._goal_self_continuation = True
    items = [MessageEvent(text="[kanban] t_1 done", message_type=MessageType.TEXT, source=src, internal=True), goal,
             MessageEvent(text="stop and look at #812", message_type=MessageType.TEXT, source=src, internal=False)]
    for ev in items:
        runner._enqueue_fifo(key, ev, adapter)
    order = [adapter._pending_messages[key]] + runner._session_state(key).conversation.queued_events
    assert order == items
