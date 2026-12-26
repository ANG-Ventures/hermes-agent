"""A goal continuation the gateway queued itself never queues its own successor (t_1e82dd00).

Session 20261008_184838_dbe0955f, 12-08 23:37-23:51: one delegation handback started a goal
continuation, then 8 more were queued by the goal's own turns with no human message between. All 9
were ``write`` turns, so the read-only hold (t_c4ac59ae) never applied.

"The loop's own turn" is provenance: the mark the continuation enqueue sets on the event, never the
text. The hold stands when no idle check-in can follow (check-ins off, or the check-in budget spent):
a session logged 22 queued continuations ``held: goal-started turn, no
check-in left`` after the third idle check-in, each queued by the one before. The goal then stays
active and waits for a real event or a person. ``goals.self_chain: true`` restores the old chaining.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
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
    from hermes_cli.goals import manager as goals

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
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "more to do", False, None, False)):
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
    ({"checkin_minutes": 30}, {"checkin_minutes": 0}),          # check-ins off on the goal
])
async def test_no_check_in_can_follow_the_goal_turn_is_still_held(hermes_home, cfg, goal_kw):
    """Check-ins off: the loop's own continuation queues nothing; the goal waits, active, for a real
    event or a person (both still continue it)."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner(cfg)
    await asyncio.to_thread(_set_goal, entry.session_id, **goal_kw)
    counts, event = [], _event(_DELEGATION)
    for _ in range(9):   # base: [1] * 9, each goal-started turn queued the next
        queued = await _turn(runner, adapter, entry, src, event)
        counts.append(len(queued))
        if not queued:
            break
        event = _ran(queued[0])
    assert counts == [1, 0]
    state = await asyncio.to_thread(lambda: GoalManager(entry.session_id).state)
    assert state.status == "active" and state.turns_used == 2   # nothing more spends the budget
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))      # real completion
    assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == []
    assert len(await _turn(runner, adapter, entry, src, _event("any news?", internal=False, src=src))) == 1


@pytest.mark.asyncio
async def test_check_in_budget_spent_the_goal_turn_is_still_held(hermes_home):
    """Budget spent: the check-ins since the last real event used it up (a real event resets it)."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner({"checkin_minutes": 30, "max_idle_checkins": 3})
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))

    def _spend():
        mgr = GoalManager(entry.session_id)
        mgr.state.idle_wakes = 3
        mgr._save()

    await asyncio.to_thread(_spend)
    assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == []


def _fire_check_in(sid, checkin_minutes=30, max_checkins=3):
    """The idle poller's wake once the backed-off interval has passed: returns its prompt or None."""
    from hermes_cli.goals.manager import _CHECKIN_BACKOFF_CAP, GoalManager

    mgr = GoalManager(sid)
    s = mgr.state
    interval = checkin_minutes * 60 * min(2 ** s.idle_wakes, _CHECKIN_BACKOFF_CAP)
    now = max(s.last_turn_at, s.last_idle_wake_at, s.created_at, time.time()) + interval + 5
    return mgr.idle_wake_prompt(now, checkin_minutes=checkin_minutes, max_checkins=max_checkins)


def _check_in_event(runner, src, prompt, sid, max_checkins=3):
    """The event ``_goal_idle_wake_tick`` builds for a check-in, as the turn that ran it leaves it."""
    from gateway.run_goals import _goal_idle_wake_sub
    from hermes_cli.goals import GoalManager

    sub = _goal_idle_wake_sub(prompt, GoalManager(sid), max_checkins)
    event = runner._synthetic_prompt_event(src, prompt, internal=True, wake_kind="goal", wake_sub=sub)
    event._goal_idle_wake = True
    return _ran(event)


@pytest.mark.asyncio
async def test_three_of_three_check_ins_spent_no_runaway(hermes_home):
    """After the third idle check-in (3/3) its continuation
    queued the next and so on, 22 times ("held: goal-started turn, no check-in left"). Each check-in
    gets one continuation; that continuation holds, the 3/3 one too, and nothing more is queued or
    posted until a real event or a person; both re-arm the loop."""
    from unittest.mock import AsyncMock

    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner({"checkin_minutes": 30, "max_idle_checkins": 3})
    notices = runner._defer_goal_status_notice_after_delivery = AsyncMock()
    sid = entry.session_id
    await asyncio.to_thread(_set_goal, sid)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == []
    for n in (1, 2, 3):
        prompt = await asyncio.to_thread(_fire_check_in, sid)
        assert prompt, f"check-in {n} did not fire"
        [goal_turn] = await _turn(runner, adapter, entry, src, _check_in_event(runner, src, prompt, sid))
        assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == [], f"check-in {n}/3 chained"
    # The runaway's next step was 22 more goal-started turns, each queued by the one before. Nothing is
    # queued now, no check-in can fire, and the budget stays where the 3/3 turn left it.
    state = await asyncio.to_thread(lambda: GoalManager(sid).state)
    assert state.idle_wakes == 3 and state.status == "active" and state.turns_used == 8
    assert await asyncio.to_thread(_fire_check_in, sid) is None
    assert notices.await_count == 0
    # A real completion re-arms the check-ins and continues once; its continuation holds again.
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    state = await asyncio.to_thread(lambda: GoalManager(sid).state)
    assert state.idle_wakes == 0 and state.turns_used == 9
    assert await _turn(runner, adapter, entry, src, _ran(goal_turn)) == []
    # A person always continues.
    assert len(await _turn(runner, adapter, entry, src, _event("status?", internal=False, src=src))) == 1
    assert notices.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("person, effect, expected", [
    (True, "none", 1),     # a person drained behind the loop's turn: a person spoke
    (False, "write", 1),   # an internal notification that did something: a real event with an effect
    (False, "none", 0),    # an internal notification answered without tools: held for the check-in
])
async def test_mixed_turn_notification_vs_person_with_check_ins_spent(hermes_home, person, effect, expected):
    """A goal-started turn with a turn drained in-band behind it is judged by the drained turn, also once
    the check-in budget is spent: the drained turn is a real event, so it re-arms the check-ins; only a
    person or an effect continues, and that continuation then holds."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner({"checkin_minutes": 30, "max_idle_checkins": 3})
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    goal_turn = _ran(goal_turn)
    goal_turn._goal_chain_not_self, goal_turn._goal_chain_person = True, person
    if effect == "none":
        goal_turn._goal_turn_api_calls, goal_turn._goal_turn_effect = 1, "none"
    assert len(await _turn(runner, adapter, entry, src, copy.copy(goal_turn))) == expected

    def _spend():
        mgr = GoalManager(entry.session_id)
        mgr.state.idle_wakes = 3
        mgr._save()

    await asyncio.to_thread(_spend)
    queued = await _turn(runner, adapter, entry, src, copy.copy(goal_turn))
    assert len(queued) == expected
    assert (await asyncio.to_thread(lambda: GoalManager(entry.session_id).state)).idle_wakes == 0
    for continuation in queued:
        assert await _turn(runner, adapter, entry, src, _ran(continuation)) == []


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


def _no_effect(event, *, person):
    """``event`` as a goal turn leaves it after a drained follow-up answered without tools."""
    event._goal_turn_api_calls, event._goal_turn_effect = 1, "none"
    event._goal_chain_not_self, event._goal_chain_person = True, person
    return event


@pytest.mark.asyncio
async def test_a_person_steer_drained_after_a_goal_turn_continues_as_the_person(hermes_home, caplog):
    """A user steer landed as a leftover
    follow-up of the loop's own continuation; the chain (effect none) is judged as a person spoke."""
    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    caplog.set_level("INFO", logger="gateway.run")
    assert len(await _turn(runner, adapter, entry, src, _no_effect(goal_turn, person=True))) == 1
    assert "turn effect none, user_spoke=True, goal_turn=False" in caplog.text


@pytest.mark.asyncio
async def test_a_wake_drained_after_a_goal_turn_without_effect_is_held(hermes_home):
    """The loop's own continuation plus a drained
    delegation wake answered without tools queued the next continuation. A wake alone with no effect
    is held for the idle check-in; draining it in-band behind the loop's turn must not change that."""
    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    [goal_turn] = await _turn(runner, adapter, entry, src, _event(_DELEGATION))
    assert await _turn(runner, adapter, entry, src, _no_effect(goal_turn, person=False)) == []


@pytest.mark.asyncio
async def test_a_check_in_turn_with_a_drained_wake_still_continues(hermes_home):
    """Idle liveness: a check-in the loop did not mark as its own continuation keeps continuing."""
    from hermes_cli.goals import GoalManager

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id)
    text = await asyncio.to_thread(lambda: GoalManager(entry.session_id).next_continuation_prompt())
    check_in = _no_effect(MessageEvent(text=text, message_type=MessageType.TEXT, source=src, internal=True), person=False)
    assert len(await _turn(runner, adapter, entry, src, check_in)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending, expected", [
    ("person", True), ("eventless", True), ("wake", None), ("self", None), ("self_absorbed", True)])
async def test_in_band_drain_marks_a_person_in_the_chain(pending, expected):
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from gateway.queue_mgmt import mark_inflight

    GatewayRunner, runner, turn_ctx, pending_event = _chain_runner_and_ctx({"final_response": "ok", "messages": []})
    if pending.startswith("self"):
        pending_event._goal_self_continuation = True
        pending_event.internal = True
        pending_event._absorbed_person_input = pending == "self_absorbed"
    elif pending == "wake":
        pending_event.internal = True
    turn_ctx.channel_prompt = None
    if pending == "eventless":
        pending_event = None
    else:
        mark_inflight(runner, turn_ctx.session_key, pending_event)
    merged = await GatewayRunner._run_agent_queued_followup(
        runner, turn_ctx, adapter=None, pending="next", pending_event=pending_event,
        response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
    assert merged.get("goal_chain_person") is expected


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


@pytest.mark.asyncio
async def test_quiet_reports_survives_the_gateway_turn_that_called_it(hermes_home):
    """Prism ae20b454afb9: the post-turn hook undid it for the event that had opened the turn."""
    from hermes_cli.goals import GoalManager, load_goal

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id, report_minutes=60)
    event = _event("stop the reports until there is new work", internal=False, src=src)
    event._goal_event_started_at = time.time() - 5
    await asyncio.to_thread(lambda: GoalManager(entry.session_id).quiet_reports())
    await _turn(runner, adapter, entry, src, event)
    assert (await asyncio.to_thread(load_goal, entry.session_id)).report_quiet
    event._goal_event_started_at = time.time() + 5       # a later event ends it
    await _turn(runner, adapter, entry, src, event)
    assert not (await asyncio.to_thread(load_goal, entry.session_id)).report_quiet


@pytest.mark.asyncio
@pytest.mark.parametrize("own, deeper", [(False, None), (False, 9e9), (True, None)])
async def test_the_chain_carries_the_start_of_its_newest_real_event(own, deeper):
    """A quiet made in the opener's turn is older than a worker result drained behind it, so that result ends it."""
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from gateway.queue_mgmt import mark_inflight
    from gateway.run_turn import GatewayTurnMixin

    followup = {"final_response": "ok", "messages": [], **({"goal_event_started_at": deeper} if deeper else {})}
    GatewayRunner, runner, turn_ctx, pending_event = _chain_runner_and_ctx(followup)
    pending_event.internal, pending_event._goal_self_continuation = True, own
    runner._is_goal_continuation_event = lambda event: own
    turn_ctx.channel_prompt = None
    mark_inflight(runner, turn_ctx.session_key, pending_event)
    before = time.time()
    merged = await GatewayRunner._run_agent_queued_followup(
        runner, turn_ctx, adapter=None, pending="next", pending_event=pending_event,
        response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
    at = merged.get("goal_event_started_at")
    assert at is None if own else at == deeper if deeper else before <= at <= time.time()

    opener = _event("hi")
    opener._goal_event_started_at = 1.0
    opener._notification_reply_muted = True              # returns right after the stamps
    await GatewayTurnMixin()._hmwa_deliver_turn_response(opener, None, None, "k", 1, merged, [], "ok", "", False)
    assert opener._goal_event_started_at == (at or 1.0)
    assert getattr(opener, "_goal_chain_real_event", False) is not own


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", ["report", "checkin"])
@pytest.mark.parametrize("drained, quiet", [("human", False), ("absorbed", False), ("goal", True)])
async def test_a_real_event_drained_behind_an_idle_wake_ends_the_quiet(hermes_home, wake, drained, quiet):
    """Prism 4858f5aa6219: the opener's goal text hid the follow-up, so the reports stayed off."""
    from hermes_cli.goals import manager as goals

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id, report_minutes=60, idle_wakes=2)
    await asyncio.to_thread(lambda: goals.GoalManager(entry.session_id).quiet_reports())
    text = (goals.GOAL_REPORT_PROMPT_TEMPLATE.format(goal="land the queue") if wake == "report" else
            goals.GOAL_CHECKIN_PROMPT_TEMPLATE.format(n=1, max=3, idle_min=31, goal="land the queue"))
    opener = _event(text)
    opener._goal_chain_not_self = drained != "absorbed"
    opener._goal_event_started_at = time.time() + 5
    opener._goal_chain_real_event, opener._absorbed_person_input = drained == "human", drained == "absorbed"
    await _turn(runner, adapter, entry, src, opener)
    state = await asyncio.to_thread(goals.load_goal, entry.session_id)
    assert state.report_quiet is quiet and state.idle_wakes == (2 if quiet else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("internal", [False, True])
async def test_only_a_generated_gate_retry_is_discarded_without_a_goal(hermes_home, internal):
    """Prism 9884b6518135: a person's queued message with the pasted gate-retry header was dropped."""
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from gateway.queue_mgmt import mark_inflight
    from hermes_cli.goals.manager import GOAL_GATE_FAILED_PREFIX

    GatewayRunner, runner, turn_ctx, pending_event = _chain_runner_and_ctx({"final_response": "ok", "messages": []})
    del runner._is_goal_continuation_event               # the real classifier
    runner._goal_still_active_for_session = lambda *_: False
    pending_event.text, pending_event.internal = GOAL_GATE_FAILED_PREFIX + " investigate this log", internal
    turn_ctx.channel_prompt = None
    mark_inflight(runner, turn_ctx.session_key, pending_event)
    assert (runner._session_state(turn_ctx.session_key).conversation.inflight_followup is pending_event) is not internal
    await GatewayRunner._run_agent_queued_followup(
        runner, turn_ctx, adapter=None, pending="next", pending_event=pending_event,
        response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
    assert runner._run_agent.await_count == (0 if internal else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("place", ["slot", "overflow"])
@pytest.mark.parametrize("kind", ["gate retry", "continuation", "resume"])
async def test_a_person_message_merged_into_a_goal_turn_outlives_the_goal(hermes_home, kind, place):
    """The queued goal turn is the message's only copy: clearing the goal dropped both."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.queue_mgmt import mark_inflight
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from gateway.run_goals import goal_round_key
    from hermes_cli.goals import GoalManager
    from hermes_cli.goals.manager import CONTINUATION_PROMPT_TEMPLATE, GOAL_GATE_FAILED_PREFIX

    runner, adapter, entry, src = _runner()
    mgr = await asyncio.to_thread(_set_goal, entry.session_id)
    text = GOAL_GATE_FAILED_PREFIX + " land the queue" if kind == "gate retry" else (
        CONTINUATION_PROMPT_TEMPLATE.format(goal="land the queue"))
    goal, untouched = (runner._synthetic_prompt_event(src, text, internal=kind != "resume") for _ in range(2))
    if kind != "resume":                                 # as _queue_goal_continuation marks its own
        goal._goal_round = untouched._goal_round = goal_round_key(mgr.state)
    slot = {"k": goal}
    merge_pending_message_event(slot, "k", MessageEvent(
        text="please also deploy to staging", message_type=MessageType.TEXT, source=src), merge_text=True)
    assert slot["k"] is goal and "deploy to staging" in goal.text

    key, queue = entry.session_key, runner._session_state(entry.session_key).conversation
    adapter._pending_messages[key], queue.queued_events = (
        (goal, [untouched]) if place == "slot" else (untouched, [goal]))
    await asyncio.to_thread(lambda: GoalManager(entry.session_id).clear())
    assert runner._clear_goal_pending_continuations(key, adapter) == 1      # the plain one still goes
    assert [*adapter._pending_messages.values(), *queue.queued_events] == [goal]
    assert await runner._goal_continuation_is_current(goal, entry)          # nor dropped as it starts
    assert goal.text == "please also deploy to staging"                     # without the cleared goal's prompt

    GatewayRunner, chain, turn_ctx, _ = _chain_runner_and_ctx({"final_response": "ok", "messages": []})
    del chain._is_goal_continuation_event                                   # the real classifier
    turn_ctx.channel_prompt, turn_ctx.session_id = None, entry.session_id
    mark_inflight(chain, turn_ctx.session_key, goal)
    await GatewayRunner._run_agent_queued_followup(
        chain, turn_ctx, adapter=None, pending=goal.text, pending_event=goal,
        response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
    assert chain._run_agent.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("seam", ["drained", "started"])
@pytest.mark.parametrize("goal_is", ["active", "paused", "replaced"])
async def test_a_merged_goal_turn_runs_without_the_prompt_of_a_goal_that_ended(hermes_home, goal_is, seam):
    """The goal can end with no /goal verb clearing the queue: each check before the run sheds the prompt."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.queue_mgmt import mark_inflight
    from gateway.run_goals import goal_round_key
    from tests.gateway.test_queued_final_ledger import _chain_runner_and_ctx
    from hermes_cli.goals import GoalManager

    runner, _adapter, entry, src = _runner()
    mgr = await asyncio.to_thread(_set_goal, entry.session_id)
    prompt = await asyncio.to_thread(lambda: GoalManager(entry.session_id).next_continuation_prompt())
    goal = runner._synthetic_prompt_event(src, prompt, internal=True)
    goal._goal_round = goal_round_key(mgr.state)
    merge_pending_message_event({"k": goal}, "k", MessageEvent(
        text="please also deploy to staging", message_type=MessageType.TEXT, source=src), merge_text=True)
    if goal_is == "paused":
        await asyncio.to_thread(lambda: GoalManager(entry.session_id).pause("user-paused"))
    elif goal_is == "replaced":
        await asyncio.to_thread(lambda: GoalManager(entry.session_id).set("something else"))

    if seam == "started":
        assert await runner._goal_continuation_is_current(goal, entry)
    else:
        GatewayRunner, chain, turn_ctx, _ = _chain_runner_and_ctx({"final_response": "ok", "messages": []})
        del chain._is_goal_continuation_event
        chain._goal_still_active_for_session = runner._goal_still_active_for_session
        turn_ctx.channel_prompt, turn_ctx.session_id = None, entry.session_id
        mark_inflight(chain, turn_ctx.session_key, goal)
        await GatewayRunner._run_agent_queued_followup(
            chain, turn_ctx, adapter=None, pending=goal.text, pending_event=goal,
            response="resp", result={"interrupted": True, "messages": []}, stream_task=None)
        assert chain._run_agent.await_count == 1
    assert goal.text.startswith(prompt) is (goal_is == "active")
    assert goal.text.endswith("please also deploy to staging")
    assert goal_is == "active" or goal.text == "please also deploy to staging"


@pytest.mark.parametrize("internal", [True, False])      # a queued continuation; a /goal resume
def test_queue_edit_cannot_rewrite_a_merged_goal_turn(hermes_home, internal):
    """So the text a goal turn sheds its prompt from always still starts with that prompt."""
    from gateway import queue_mgmt
    from gateway.platforms.base import merge_pending_message_event

    runner, adapter, entry, src = _runner()
    prompt = "[Continuing toward your standing goal]\nGoal: x"
    goal = runner._synthetic_prompt_event(src, prompt, internal=internal)
    adapter._pending_messages[entry.session_key] = goal
    merge_pending_message_event(adapter._pending_messages, entry.session_key,
                                _event("also this", internal=False), merge_text=True)
    edit = queue_mgmt.QueueOp("edit", index=1, text=prompt + "ylophone\nalso this")
    reply = queue_mgmt.apply_management(runner, edit, entry.session_key, adapter)
    assert reply == queue_mgmt.t("gateway.queue.refused_system", index=1)
    assert goal.text == prompt + "\nalso this"


def test_a_notification_merged_before_the_person_outlives_the_goal():
    """The goal's prompt ends where the first merge began, whoever sent it."""
    from gateway.goal_chain import shed_goal_prompt
    from gateway.platforms.base import merge_pending_message_event

    goal = _event("[Continuing toward your standing goal]\nGoal: x")
    for text, internal in (("Job finished: artifact ready", True), ("Show me the artifact", False)):
        merge_pending_message_event({"k": goal}, "k", _event(text, internal=internal), merge_text=True)
    shed_goal_prompt(goal)
    assert goal.text == "Job finished: artifact ready\nShow me the artifact"


def test_a_merged_goal_turn_can_still_shed_its_prompt_after_a_restart():
    from gateway.fork_ext.restart_followups import event_fields, event_kwargs, restore_carried_flags
    from gateway.goal_chain import shed_goal_prompt
    from gateway.platforms.base import merge_pending_message_event

    goal = _event("[Continuing toward your standing goal]\nGoal: x")
    for text in ("also this", "and that"):
        merge_pending_message_event({"k": goal}, "k", _event(text, internal=False), merge_text=True)
    fields, refused = event_fields(goal)
    assert refused is None
    back = MessageEvent(text=goal.text, source=goal.source, **event_kwargs(fields))
    restore_carried_flags(back, fields)
    shed_goal_prompt(back)
    assert back.text == "also this\nand that" and back._absorbed_person_input


@pytest.mark.asyncio
@pytest.mark.parametrize("opened_by", ["person", "check-in", "report"])
@pytest.mark.parametrize("joined, quiet", [(None, True), (-5, True), (5, False)])
async def test_a_message_steered_into_the_running_turn_after_the_quiet_ends_it(hermes_home, opened_by, joined, quiet):
    """The turn began before quiet_reports(); a message that joined it afterwards is a newer event."""
    from gateway.run_turn import GatewayTurnMixin
    from hermes_cli.goals import manager as goals

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id, report_minutes=60)
    await asyncio.to_thread(lambda: goals.GoalManager(entry.session_id).quiet_reports())
    opener = _event({
        "person": "what is out?", "report": goals.GOAL_REPORT_PROMPT_TEMPLATE.format(goal="land the queue"),
        "check-in": goals.GOAL_CHECKIN_PROMPT_TEMPLATE.format(n=1, max=3, idle_min=31, goal="land the queue"),
    }[opened_by], internal=opened_by != "person", src=src)
    now = time.time()
    opener._goal_event_started_at, opener._notification_reply_muted = now - 30, True
    result = {"final_response": "ok", "messages": [], **({"input_joined_at": now + joined} if joined else {})}
    await GatewayTurnMixin()._hmwa_deliver_turn_response(opener, src, None, "k", 1, result, [], "ok", "", False)
    await _turn(runner, adapter, entry, src, _ran(opener))
    assert (await asyncio.to_thread(goals.load_goal, entry.session_id)).report_quiet is quiet


@pytest.mark.asyncio
@pytest.mark.parametrize("queued", [None, "[Continuing toward your standing goal]\nGoal: x", "a person's follow-up"])
async def test_the_gateway_turn_result_keeps_when_a_message_joined(monkeypatch, tmp_path, queued):
    """From the agent's result through the runner's projection and a turn drained behind it."""
    import gateway.run as gateway_run
    import sys
    import types

    from gateway.run import GatewayRunner
    from tests.gateway.test_queued_final_ledger import _telegram_adapter

    calls = []

    class Agent:
        def __init__(self, **_kw):
            self.tools = []

        def run_conversation(self, message, **_kw):
            calls.append(message)
            joined = {"input_joined_at": 123.0} if len(calls) == 1 else {}
            reply = "⊙ goal status\n- done: x" if len(calls) == 1 else "done-2"
            return {"final_response": reply, "messages": [], "api_calls": 1, **joined}

    fake = types.ModuleType("run_agent")
    fake.AIAgent = Agent
    monkeypatch.setitem(sys.modules, "run_agent", fake)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    adapter = _telegram_adapter()
    runner._delivery_adapter_for = lambda _source: adapter
    runner._goal_still_active_for_session = lambda *_: True
    src = SessionSource(platform=Platform.TELEGRAM, user_id="u1", chat_id="c1", user_name="t", chat_type="dm")
    key = build_session_key(src)
    if queued:
        adapter._pending_messages[key] = runner._synthetic_prompt_event(src, queued, internal=queued.startswith("["))
    result = await runner._run_agent(message="first", context_prompt="", history=[], source=src,
                                     session_id="s", session_key=key)
    assert len(calls) == (2 if queued else 1)
    assert result["input_joined_at"] == 123.0
    assert bool(result.get("goal_chain_status_sent")) is bool(queued)  # the first reply's goal status is not lost behind it


@pytest.mark.asyncio
async def test_a_status_sent_before_a_drained_turn_moves_the_floor(hermes_home):
    """The hook reads the chain's last reply only; the owner already has the status the first one carried."""
    from gateway.run_turn import GatewayTurnMixin
    from hermes_cli.goals import manager as goals

    runner, adapter, entry, src = _runner()
    await asyncio.to_thread(_set_goal, entry.session_id, report_minutes=60)
    opener = _event("what is out?", internal=False, src=src)
    opener._notification_reply_muted = True
    result = {"final_response": "ok", "messages": [], "goal_chain_status_sent": True}
    await GatewayTurnMixin()._hmwa_deliver_turn_response(opener, src, None, "k", 1, result, [], "ok", "", False)
    await _turn(runner, adapter, entry, src, _ran(opener))
    assert (await asyncio.to_thread(goals.load_goal, entry.session_id)).last_status_at > time.time() - 60


@pytest.mark.parametrize("result, counts", [
    ({"already_sent": True}, True), ({}, False), ({"already_sent": True, "send_uncertain": True}, False)])
def test_a_chained_first_reply_counts_as_a_status_only_when_it_was_sent(result, counts):
    from gateway.goal_chain import mark_goal_chain
    runner, _adapter, _entry, src = _runner()
    first = {"final_response": "⊙ goal status\n- done: x", **result}
    merged = mark_goal_chain(runner, {"final_response": "ok"}, first, _event("next", internal=False, src=src), 1.0)
    assert bool(merged.get("goal_chain_status_sent")) is counts
