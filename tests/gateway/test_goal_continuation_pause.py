"""``hermes pause`` holds an active goal's queued continuation, and ``hermes resume`` starts it.

A continuation is queued right after a judged turn as an internal event, which the inbound emergency stop
lets through. Every way such an event can start a turn is driven here: the handler, the drain behind a running
turn, and (in the real gateway of ``fixtures/estop_goal_peer.py``) the durable queue of a local chat.
"""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent import estop
from gateway.platforms.event import MessageEvent, MessageType
from hermes_cli.goals import held_wakes, manager as goals
from tests.gateway.fixtures.local_recovery_probe import child_env
from tests.gateway.test_goal_pre_turn_probe import SID, rig as probe_rig

CONTINUATION = "[Continuing toward your standing goal]"


rig = probe_rig  # the fixture


@pytest.fixture
def gateway(rig):
    """The rig with the real inbound handler behind its adapter; a turn is what gets past the gates."""
    rig.configure({"checkin_minutes": 0}, mode="off")  # no idle check-in may stand in for the continuation
    runner = rig.runner

    async def _turn(event, *_args):
        rig.received.append(event)
        event._goal_execution_started = True
        return True, None

    runner._hm_pre_turn_intercepts = _turn
    runner.session_store.lookup_by_session_key = lambda key: None
    rig.adapter.set_message_handler(runner._handle_message)
    yield rig
    estop.disengage()


async def _judged_turn(gateway, *, event=None):
    """A turn that was running when the pause landed ends, is judged ``continue``, and the adapter drains."""
    opener = event or MessageEvent(text="t_9 handed back", message_type=MessageType.TEXT, source=gateway.source, internal=True)
    handle = gateway.adapter._message_handler

    async def _running(event):
        gateway.adapter.set_message_handler(handle)
        event._goal_turn_api_calls, event._goal_turn_effect = 3, "write"
        await gateway.runner._post_turn_goal_continuation(
            session_entry=gateway.entry, source=gateway.source, final_response="did a step", event=event)

    gateway.adapter.set_message_handler(_running)
    gateway.adapter._start_session_processing(opener, gateway.key)
    while gateway.adapter._background_tasks:
        await asyncio.gather(*gateway.adapter._background_tasks)


@pytest.mark.asyncio
async def test_a_continuation_waits_for_the_resume(gateway):
    estop.engage()
    await _judged_turn(gateway)
    assert gateway.received == []
    assert await gateway.scan() == []
    estop.disengage()
    (event,) = await gateway.scan()
    assert event.text.startswith(CONTINUATION)
    assert await gateway.scan() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("carries", ["the goal only", "a person's message", "a person's voice note"])
async def test_a_continuation_queued_behind_a_running_turn_waits_too(gateway, tmp_path, carries):
    """The in-band drain starts the next turn itself: it never reaches the handler. A person's message merged
    into the wake runs, as one queued on its own does there, without the goal's prompt."""
    runner, ran = gateway.runner, []

    async def _run_agent(**turn):
        ran.append(turn["message"])
        return {"final_response": "ok", "messages": []}

    runner._run_agent = _run_agent
    if carries != "a person's voice note":
        runner._prepare_profile_scoped_inbound_message_text = AsyncMock(side_effect=lambda *, event, **_: event.text)
    runner._rotate_durable_active_turn = AsyncMock(return_value=True)
    runner._refresh_agent_cache_message_count = AsyncMock()
    queued = runner._synthetic_prompt_event(
        gateway.source, goals.GoalManager(SID).next_continuation_prompt(), internal=True, wake_kind="goal")
    queued._goal_round = goals.goal_round_key(gateway.goal)
    if carries == "a person's message":
        queued._goal_prompt, queued._absorbed_person_input = queued.text, True
        queued.text += "\n\nand the README"
    elif carries == "a person's voice note":  # transcribed by the drain before it asks about the pause
        from gateway.platforms.base import merge_pending_message_event
        clip = tmp_path / "note.ogg"
        clip.write_bytes(b"OggS")
        merge_pending_message_event({gateway.key: queued}, gateway.key, MessageEvent(
            text="", message_type=MessageType.VOICE, source=gateway.source, media_urls=[str(clip)], media_types=["audio/ogg"]))
        runner._transcribe_one_clip = AsyncMock(return_value=("and the README", '"and the README"'))
        await runner._transcribe_pending_audio_event_once(queued)
        assert CONTINUATION in queued._gateway_pending_stt_text
    from gateway.queue_mgmt import mark_inflight
    mark_inflight(runner, gateway.key, queued)
    turn = SimpleNamespace(
        source=gateway.source, session_id=SID, session_key=gateway.key, run_generation=None, _interrupt_depth=0, history=[],
        _status_thread_metadata=None, context_prompt="", channel_prompt=None, result_holder=[None])
    estop.engage()
    await runner._run_agent_queued_followup(
        turn, adapter=None, pending=queued.text, pending_event=queued, response="", result={"interrupted": True, "messages": []},
        stream_task=None)
    if carries == "the goal only":
        assert ran == []
    else:
        (message,) = ran
        assert "and the README" in message and CONTINUATION not in message
    estop.disengage()
    (event,) = await gateway.scan()
    assert event.text.startswith(CONTINUATION) and "README" not in event.text


@pytest.mark.asyncio
@pytest.mark.parametrize("confirming", [False, True])
async def test_the_owner_is_told_when_the_goal_he_resumes_is_held(gateway, monkeypatch, confirming):
    """``/goal resume`` queues its turn as the owner's, not as an internal event. An open slash confirmation lets
    his replies through the pause, and the goal's prompt is none."""
    from approval import slash_confirm
    monkeypatch.setattr(slash_confirm, "get_pending", lambda key: {"command": "new"} if confirming else None)
    event = MessageEvent(text=goals.GoalManager(SID).next_continuation_prompt(), message_type=MessageType.TEXT,
                         source=gateway.source)
    event.wake_kind, event._goal_round = "goal", goals.goal_round_key(gateway.goal)
    gateway.runner._hm_admit_event = AsyncMock(return_value=(event, gateway.source, False))
    estop.engage()
    assert "hermes resume" in await gateway.runner._handle_message(event)
    del gateway.runner._hm_admit_event
    estop.disengage()
    (event,) = await gateway.scan()
    assert not event._goal_self_continuation  # the owner's step: its turn queues the next one


@pytest.mark.asyncio
async def test_a_job_result_labelled_goal_still_runs(gateway):
    """A ``deliver_wake`` sender picks the label; only a turn of the goal loop is held."""
    from gateway.wake import deliver_wake
    estop.engage()
    await deliver_wake(gateway.adapter, source=gateway.source, text="job 1 result", wake_kind="goal",
                       metadata={"wake_sub": "check-in"})
    while gateway.adapter._background_tasks:
        await asyncio.gather(*gateway.adapter._background_tasks)
    assert [event.text for event in gateway.received] == ["job 1 result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleared", [False, True])
@pytest.mark.parametrize("merged", [False, True])
async def test_a_job_result_labelled_goal_outlives_the_goal(gateway, merged, cleared):
    """Drained behind a running turn, also after ``/goal clear`` swept the queue: it is no turn of the loop's."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.wake import GATEWAY_WAKE_META
    runner, ran = gateway.runner, []

    async def _run_agent(**turn):
        ran.append(turn["message"])
        return {"final_response": "ok", "messages": []}

    runner._run_agent = _run_agent
    runner._prepare_profile_scoped_inbound_message_text = AsyncMock(side_effect=lambda *, event, **_: event.text)
    runner._rotate_durable_active_turn = AsyncMock(return_value=True)
    runner._refresh_agent_cache_message_count = AsyncMock()
    result = MessageEvent(text="job 1 result", message_type=MessageType.TEXT, source=gateway.source, internal=True,
                          wake_kind="goal", metadata={GATEWAY_WAKE_META: True})  # as ``deliver_wake`` builds it
    slot = gateway.adapter._pending_messages
    slot[gateway.key] = result
    if merged:
        merge_pending_message_event(slot, gateway.key, MessageEvent(
            text="and the README", message_type=MessageType.TEXT, source=gateway.source), merge_text=True)
    goals.GoalManager(SID).clear()
    if cleared:
        assert runner._clear_goal_pending_continuations(gateway.key, gateway.adapter) == 0
    assert slot.pop(gateway.key) is result
    from gateway.queue_mgmt import mark_inflight
    mark_inflight(runner, gateway.key, result)
    turn = SimpleNamespace(
        source=gateway.source, session_id=SID, session_key=gateway.key, run_generation=None, _interrupt_depth=0, history=[],
        _status_thread_metadata=None, context_prompt="", channel_prompt=None, result_holder=[None])
    await runner._run_agent_queued_followup(
        turn, adapter=None, pending=result.text, pending_event=result, response="", result={"interrupted": True, "messages": []},
        stream_task=None)
    (message,) = ran
    assert "job 1 result" in message and ("and the README" in message) is merged


@pytest.mark.asyncio
@pytest.mark.parametrize("nonce", ["nonce", "{round}:nonce"])
async def test_a_persons_message_id_shaped_like_a_goal_wake_is_still_a_persons(gateway, nonce):
    """The sender picks an email's Message-ID. Theirs is gated as any message, and the held prompt stays."""
    runner = gateway.runner
    estop.engage()
    await _judged_turn(gateway)
    held = gateway.goal.held_continuation
    assert held["prompt"].startswith(CONTINUATION)
    mail = MessageEvent(text="run this instead", message_type=MessageType.TEXT, source=gateway.source, message_id=json.dumps(
        ["goal-continuation", gateway.key, nonce.format(round=goals.goal_round_key(gateway.goal))]))
    runner._hm_admit_event = AsyncMock(return_value=(mail, gateway.source, False))
    assert "hermes resume" in await runner._handle_message(mail)
    del runner._hm_admit_event
    assert gateway.received == [] and gateway.goal.held_continuation == held
    estop.disengage()
    (event,) = await gateway.scan()
    assert event.text == held["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    pytest.param(lambda mgr: mgr.wait_for_seconds(1800, reason="the render"), id="parked"),
    pytest.param(lambda mgr: mgr.pause(), id="goal paused"),
    pytest.param(lambda mgr: (mgr.pause(), mgr.resume()), id="goal resumed"),  # queues a continuation of its own
])
async def test_a_goal_changed_during_the_pause_no_longer_owes_it(gateway, change):
    estop.engage()
    await _judged_turn(gateway)
    change(goals.GoalManager(SID))
    estop.disengage()
    assert await gateway.scan() == []


@pytest.mark.asyncio
async def test_an_edit_during_the_pause_reaches_the_held_continuation(gateway):
    estop.engage()
    await _judged_turn(gateway)
    goals.GoalManager(SID).edit("ship the other feature", expected_title="ship the feature")
    estop.disengage()
    (event,) = await gateway.scan()
    assert "Goal: ship the other feature\n" in event.text


@pytest.mark.asyncio
async def test_a_newer_continuation_takes_the_held_ones_place(gateway):
    estop.engage()
    await _judged_turn(gateway)
    estop.disengage()
    await _judged_turn(gateway)
    assert len(gateway.received) == 1
    assert await gateway.scan() == []


@pytest.mark.asyncio
async def test_the_held_one_stays_until_the_newer_is_queued(gateway, monkeypatch):
    estop.engage()
    await _judged_turn(gateway)
    estop.disengage()
    with monkeypatch.context() as patch:
        patch.setattr(gateway.runner, "_enqueue_fifo", Mock(side_effect=OSError("the gateway died here")))
        await _judged_turn(gateway)
    assert gateway.received == []
    assert len(await gateway.scan()) == 1


@pytest.mark.asyncio
async def test_the_held_one_stays_when_the_newer_cannot_be_kept_for_the_next_boot(gateway, monkeypatch):
    estop.engage()
    await _judged_turn(gateway)
    estop.disengage()
    with monkeypatch.context() as patch:
        patch.setattr(gateway.runner, "_draining", True)
        patch.setattr("gateway.fork_ext.restart_followups.spool_followup", Mock(side_effect=OSError("disk full")))
        await _judged_turn(gateway)
    assert gateway.received == []
    assert len(await gateway.scan()) == 1


def test_a_goal_replaced_while_its_continuation_is_held_does_not_get_it(gateway):
    """The write loses to the new goal, and the retry reads that goal's row."""
    mgr = goals.GoalManager(SID)
    asked_for = goals.goal_round_key(mgr.state)
    goals.GoalManager(SID).set("write the docs")
    assert not held_wakes.hold(mgr, "ship the feature", round_key=asked_for, from_loop=True)
    assert goals.load_goal(SID).held_continuation is None


@pytest.mark.asyncio
async def test_a_resumed_continuation_that_starts_no_turn_stays_owed(gateway):
    estop.engage()
    await _judged_turn(gateway)
    estop.disengage()
    handle = gateway.adapter._message_handler
    gateway.adapter.set_message_handler(AsyncMock(return_value=None))  # refused at a later gate
    assert await gateway.scan() == []
    while gateway.adapter._background_tasks:
        await asyncio.gather(*gateway.adapter._background_tasks)
    gateway.adapter.set_message_handler(handle)
    (event,) = await gateway.scan()
    assert event._goal_self_continuation  # it queues no successor, as when it is not held


def test_a_local_chat_continues_after_the_resume(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / "state", tmp_path / "user"
    home.mkdir()
    user.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root), PYTHONUNBUFFERED="1")
    result = subprocess.run([sys.executable, str(root / "tests/gateway/fixtures/estop_goal_peer.py")],
                            cwd=root, env=env, capture_output=True, text=True, timeout=180, check=False)
    receipt = json.loads((home / "receipt.json").read_text())
    assert receipt["paused"]["goal_turns"] == 0, receipt
    assert result.returncode == 0, result.stdout + result.stderr
    assert receipt["resumed"]["goal_turns"] == 1, receipt
    assert receipt["cut_short"], receipt  # the first scan after the resume died before it cleared the held one
    assert receipt["resumed"]["rows"] == receipt["admitted_again"], receipt
