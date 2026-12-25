"""The live busy count returns to zero when a turn's owner ends on an uncommon path (t_abcbf018).

``_active_work_count`` counts every held turn slot, and the idle restart window and ``--wait-idle`` wait for
it. Each case ends the slot's owner for real, then runs a reaper sweep dated a day later: a slot still held
after that is held until the process exits, and its chat queues every message behind a turn that is gone.
"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from gateway.platforms.base import MessageEvent, MessageType
from gateway.run import _AGENT_PENDING_SENTINEL
from gateway.turn_context import TurnContext
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

KEY = "agent:main:telegram:dm:123456:u1"


def _claim(runner):
    turn = runner._session_state(KEY).turn
    turn.agent, turn.started_ts = _AGENT_PENDING_SENTINEL, time.time()
    assert runner._active_work_count() == 1


def _sweep_a_day_later(runner):
    runner._reap_dead_running_agents(now=time.time() + 86400)


@pytest.mark.asyncio
async def test_boot_resume_cancelled_while_sending_its_restart_notice_frees_the_slot(tmp_path):
    """The adapter goes away while the resume posts its "gateway restarted" notice, before the turn starts."""
    runner, adapter = make_restart_runner()
    runner._unclean_restart_home = tmp_path
    runner._unclean_restart_sentinel = {
        "phase": "running", "started_at": "2026-09-20T23:04:16+00:00", "prior_phase": "exited",
        "prior_exit_code": 75, "prior_exit_reason": "loop_liveness_watchdog",
        "prior_exited_at": "2026-09-20T23:01:08+00:00"}
    in_flight = asyncio.get_running_loop().create_future()
    sending = asyncio.Event()

    async def send(*_args, **_kwargs):
        sending.set()
        await in_flight

    adapter.send = send
    _claim(runner)
    event = MessageEvent(text="", message_type=MessageType.TEXT, source=make_restart_source(), internal=True)
    handle = runner._get_startup_resume_pool().submit(
        runner._run_startup_resume_event, adapter, event, KEY, "restart_interrupted")
    await asyncio.wait_for(sending.wait(), 10)
    in_flight.cancel()  # the adapter's teardown drops its in-flight request
    await asyncio.wait({handle}, timeout=10)
    assert handle.cancelled()

    _sweep_a_day_later(runner)
    assert runner._active_work_count() == 0
    assert not runner._session_in_startup_resume(KEY)


@pytest.mark.asyncio
async def test_an_agent_built_after_its_turn_was_cancelled_does_not_take_the_slot_back():
    """Adapter replacement cancels the turn, then cancels it again while cleanup waits for streaming speech.
    The executor thread finishes building the agent only after the slot was released."""
    runner, _adapter = make_restart_runner()
    _claim(runner)
    generation = runner._begin_turn_run_generation(KEY)
    ctx = TurnContext(session_key=KEY, session_id="s1", run_generation=generation)
    ctx.agent_holder[0] = None
    waiting, never = asyncio.Event(), asyncio.Event()

    class Speech:
        done = False

        def abort(self, _reason):
            pass

        async def wait_complete(self, timeout):
            waiting.set()
            await never.wait()

    ctx.streaming_tts_consumer_holder[0] = Speech()
    idle = [asyncio.create_task(never.wait()) for _ in range(2)]
    tracker = asyncio.create_task(runner._run_agent_track_agent(ctx))

    async def turn():
        try:
            try:
                await never.wait()  # the worker, still building the agent
            finally:
                await runner._run_agent_cleanup_turn_tasks(
                    ctx, progress_task=None, log_task=None, interrupt_monitor=idle[0], _notify_task=idle[1],
                    tracking_task=tracker, stream_task=None)
        finally:  # _handle_message's own release
            runner._release_running_agent_state(KEY, run_generation=generation)

    task = asyncio.create_task(turn())
    try:
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait_for(waiting.wait(), 10)
        task.cancel()
        await asyncio.wait({task}, timeout=10)
        assert task.cancelled() and runner._active_work_count() == 0

        ctx.agent_holder[0] = object()
        await asyncio.wait({tracker}, timeout=1)
        _sweep_a_day_later(runner)
        assert runner._active_work_count() == 0
    finally:
        tracker.cancel()
        await asyncio.gather(tracker, *idle, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_claim_whose_owner_ended_before_its_agent_existed_is_reaped():
    """An error between the claim and the turn's own ``finally``, or a teardown that raised after it moved
    the run generation on, leaves the pending claim with nobody to release it."""
    runner, _adapter = make_restart_runner()
    alive = asyncio.Event()
    owner = asyncio.create_task(alive.wait())
    _claim(runner)
    runner._running_agent_tasks = {KEY: owner}

    _sweep_a_day_later(runner)
    assert runner._active_work_count() == 1, "setup is still running: never reaped, whatever its age"
    alive.set()
    await owner
    _sweep_a_day_later(runner)
    assert runner._active_work_count() == 0


def test_a_compaction_whose_heartbeat_thread_cannot_start_is_not_counted(monkeypatch):
    """The caller gets no heartbeat to stop, so a count taken before the thread starts is never given back."""
    from agent import conversation_compression as cc
    before = cc.compactions_in_flight()
    monkeypatch.setattr(cc, "_COMPACTIONS_IN_FLIGHT", before)  # a red run must not leak into the next test

    def refuse(_thread):
        raise RuntimeError("can't start new thread")

    heartbeat = cc._CompressionActivityHeartbeat(SimpleNamespace(), persist_activity=False)
    with monkeypatch.context() as patched:
        patched.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RuntimeError, match="new thread"):
            heartbeat.start()
    assert cc.compactions_in_flight() == before
