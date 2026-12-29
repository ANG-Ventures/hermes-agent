"""/stop must not hold the event loop while the agent commits a compaction (t_c1f62af1).

2026-12-28 08:44:30: the turn liveness watchdog had asked a stalled turn to stop and was waiting out its
compaction commit with the agent's redirect lock held. The /stop that followed took the same lock on the
event loop: no platform message was read or sent for 40 s.
"""

import asyncio
from concurrent.futures import Future
import threading
import time
from types import SimpleNamespace

import pytest

from agent.conversation_compression import CompressionCommitFence
from agent.interrupt_control import InterruptControlMixin
from gateway import run_agent_cache
from gateway.kanban_boomerang_wake import _interrupt_for_shutdown
from gateway.platforms.api_server import APIServerAdapter
from gateway.session_runtime_workers import interrupt_for_stop
from gateway.turn_lease import SessionTurnLeaseRegistry
from tests.gateway.restart_test_helpers import make_restart_runner
from tests.gateway.test_stop_zombie_turn_lease import ROUTING_KEY, STOPPED_GENERATION, _bare_runner, _run, _stop_the_turn


class _CommittingAgent(InterruptControlMixin):
    """The real interrupt path over an agent whose compaction commit is in flight."""

    quiet_mode = True

    def __init__(self) -> None:
        self._pending_redirect_lock = threading.Lock()
        self._active_children_lock = threading.Lock()
        self._active_children: list = []
        self._execution_thread_id = None
        self._hard_interrupt_requested = threading.Event()
        self._interrupt_requested = False
        self._active_compression_commit_fence = CompressionCommitFence()


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in 10 s"
        time.sleep(0.005)


@pytest.mark.parametrize("watchdog_waits_first", [False, True])
@pytest.mark.parametrize("committer", ["agent", "child"])
def test_stop_returns_during_a_commit_and_the_agent_is_interrupted_when_it_ends(
        monkeypatch, watchdog_waits_first, committer):
    monkeypatch.setattr(run_agent_cache, "_STOP_INTERRUPT_WAIT_S", 0.05)
    parent, agent = _CommittingAgent(), _CommittingAgent()
    if committer == "agent":
        parent = agent
    else:
        parent._active_children.append(agent)
    fence = agent._active_compression_commit_fence
    committing, finish, committed = threading.Event(), threading.Event(), threading.Event()

    def _commit() -> None:
        assert fence.begin_commit()
        committing.set()
        finish.wait(20)
        committed.set()
        fence.finish_commit()

    commit = threading.Thread(target=_commit, daemon=True)
    commit.start()
    assert committing.wait(10)
    if watchdog_waits_first:
        threading.Thread(target=agent.hard_interrupt, args=("turn liveness watchdog",), daemon=True).start()
        _wait_for(agent._pending_redirect_lock.locked)

    runner = _bare_runner(SessionTurnLeaseRegistry())
    # Without the bound /stop returns only once the commit ends; this timer ends it so the test cannot hang.
    threading.Timer(5, finish.set).start()
    _run(_stop_the_turn(runner, parent))

    assert not committed.is_set(), "/stop waited for the compaction commit on the event loop"
    assert runner._generations[ROUTING_KEY] == STOPPED_GENERATION + 1  # the turn's late output is dropped
    assert not agent._interrupt_requested  # never published into a running commit
    finish.set()
    commit.join(10)
    _wait_for(lambda: agent._interrupt_requested and agent._hard_interrupt_requested.is_set())


@pytest.mark.asyncio
@pytest.mark.parametrize("returned", [False, True])
async def test_the_authority_stop_before_it_does_not_hold_the_loop_either(tmp_path, monkeypatch, returned):
    """A busy /stop, a web Stop and an API stop reach ``SessionAuthority.interrupt`` first, on the same loop.
    ``returned``: the turn is over and only the child it left behind (a background review) is stopped."""
    from gateway import session_finite
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit

    db, authority = _authority(tmp_path, monkeypatch)
    parent, agent = _CommittingAgent(), _CommittingAgent()
    if returned:
        parent._active_children.append(agent)
    else:
        parent = agent
    running, settle, committed = asyncio.Event(), asyncio.Event(), threading.Event()

    async def execute(authority, ref, row):
        authority.adopted[ref.session_id] = (row["generation"], parent)
        running.set()
        await asyncio.wait_for(settle.wait(), 20)
        return "done"

    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)
    fence = agent._active_compression_commit_fence
    assert fence.begin_commit()

    def _finish() -> None:
        if not committed.is_set():
            committed.set()
            fence.finish_commit()

    with db:
        await _submit(authority, "turn")
        await asyncio.wait_for(running.wait(), 10)
        monkeypatch.setattr(authority, "_execution_returned", lambda ref, generation: returned)
        stopped = []
        # Without the fix the Stop returns only once the commit ends; this timer ends it so the test cannot hang.
        timer = threading.Timer(5, _finish)
        timer.start()
        await authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation, on_stopped=stopped.append)

        assert not committed.is_set(), "the Stop waited for the compaction commit on the event loop"
        assert stopped == [not returned]
        assert not agent._interrupt_requested  # never published into a running commit
        timer.cancel()
        _finish()
        await asyncio.to_thread(_wait_for, lambda: agent._interrupt_requested and agent._hard_interrupt_requested.is_set())
        monkeypatch.undo()
        settle.set()
        await asyncio.wait_for(authority.sessions["s"].task, 10)


def _stop_running(agent):
    runner, _adapter = make_restart_runner()
    runner._running_agents = {"k": agent}
    return lambda: runner._interrupt_running_agents("Gateway shutting down")


def _stop_deferred(agent):
    runner, _adapter = make_restart_runner()
    runner._deferred_agent_workers = {Future(): agent}
    return lambda: runner._interrupt_running_agents("Gateway shutting down")


def _stop_api_run(agent):
    api = SimpleNamespace(_active_run_tasks={}, _active_run_agents={}, _shutdown_interruptible_agents={"r": agent})
    return lambda: APIServerAdapter.interrupt_active_runs(api, "Gateway shutting down")


def _stop_wake_child(agent):
    return lambda: _interrupt_for_shutdown(agent, "Gateway shutting down")


def _stop_authority_agent(agent):
    return lambda: interrupt_for_stop(SimpleNamespace(), agent, "Profile stopping", tool_reason="gateway shutdown")


@pytest.mark.parametrize("stop_of", [
    _stop_running, _stop_deferred, _stop_api_run, _stop_wake_child, _stop_authority_agent])
def test_the_gateway_stop_goes_on_during_a_commit(monkeypatch, stop_of):
    """2026-12-27 09:16:55 (t_332e97ea): it waited here on the event loop until its watchdog ended the process.
    The stop's joins repeat the request every 50 ms: one delivery waits, not one per repeat."""
    monkeypatch.setattr("gateway.platforms.api_server_runs._mark_shutdown_interrupted_runs", lambda *_a: None)
    agent = _CommittingAgent()
    fence = agent._active_compression_commit_fence
    assert fence.begin_commit()
    committed = threading.Event()

    def _finish() -> None:
        if not committed.is_set():
            committed.set()
            fence.finish_commit()

    stop = stop_of(agent)
    before = set(threading.enumerate())
    timer = threading.Timer(5, _finish)  # without the fix the stop returns only once the commit ends
    timer.start()
    try:
        for _ in range(3):
            stop()
        assert not committed.is_set(), "the stop waited for the compaction commit"
        assert not agent._interrupt_requested  # never published into a running commit
        assert len([t for t in threading.enumerate() if t not in before and t is not timer]) == 1
    finally:
        timer.cancel()
        _finish()
    _wait_for(lambda: agent._interrupt_requested and agent._hard_interrupt_requested.is_set())
    assert agent._tool_interrupt_reason == "gateway shutdown"
