"""A turn the inactivity watchdog cuts must not end in silence.

The watchdog thread (``_watch_gateway_turn_inactivity``) hard-interrupts the agent. The agent then
returns promptly with ``interrupted=True`` and the loop's "Operation interrupted..." placeholder, so the
poll in ``_run_agent_await_turn_worker`` sees the executor done and prefers that real result over the
synthetic timeout notice. Since hermes-agent#1145 the placeholder shapes to an empty reply, and no
restart resumes the turn: the person got nothing. The fix sends one plain line instead.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.run import GatewayRunner, _watch_gateway_turn_inactivity
from gateway.run_turn import GatewayTurnMixin


class _HungAgent:
    """Stands in for an agent stuck waiting on the provider: idle forever until interrupted."""

    def __init__(self):
        self.interrupted = threading.Event()
        self.reasons = []

    def get_activity_summary(self):
        return {"seconds_since_activity": 10_000.0, "api_call_count": 7, "max_iterations": 90,
                "last_activity_desc": "waiting for model"}

    def hard_interrupt(self, message=None, tool_reason=None):
        self.reasons.append((message, tool_reason))
        self.interrupted.set()


class _Runner(GatewayTurnMixin):
    def __init__(self, draining=False):
        self._draining = draining
        self.async_session_store = SimpleNamespace(clear_resume_pending=self._noop)

    async def _noop(self, *_a, **_k):
        return None

    def _delivery_adapter_for(self, _source):
        return None


_SOURCE = SimpleNamespace(chat_id="c1", platform=SimpleNamespace(value="discord"))


async def _watchdog_cut_turn(runner, *, final_response, agent_timeout=1800.0):
    """Run the real watchdog thread + the real await loop against a hung agent; return the result."""
    agent = _HungAgent()
    worker = GatewayRunner._RunAgentWorker()
    worker.agent_timeout, worker.agent_warning = agent_timeout, None
    worker.task_id, worker.process_baseline = "", frozenset()
    worker.worker_done, worker.timeout_fired = threading.Event(), threading.Event()
    worker.cleanup_lock, worker.is_current = threading.Lock(), (lambda: True)
    agent_holder = [agent]

    def _run_sync():
        try:
            assert agent.interrupted.wait(10), "watchdog never interrupted the agent"
            return {"final_response": final_response, "messages": [], "api_calls": 7,
                    "completed": False, "interrupted": True,
                    "interrupt_message": "Execution timed out (inactivity)"}
        finally:
            worker.worker_done.set()

    worker.executor_task = asyncio.ensure_future(asyncio.to_thread(_run_sync))
    # timeout=0 makes the hung agent's idle clock already past the limit on the first poll.
    threading.Thread(target=_watch_gateway_turn_inactivity, daemon=True, kwargs={
        "agent_holder": agent_holder, "timeout": 0.0, "poll_interval": 0.01,
        **GatewayTurnMixin._reaper_kwargs(worker)}).start()
    turn_ctx = SimpleNamespace(agent_holder=agent_holder, source=_SOURCE, session_key=None,
                               _status_thread_metadata=None, result_holder=[None], tools_holder=[None])
    monitor = asyncio.ensure_future(asyncio.sleep(0))
    result = await runner._run_agent_await_turn_worker(worker, turn_ctx, asyncio.Event(), monitor)
    assert worker.timeout_fired.is_set()
    assert agent.reasons == [("Execution timed out (inactivity)", "gateway inactivity watchdog")]
    return result


async def _shape(runner, agent_result):
    response, _silent, _messages = await runner._hmwa_shape_agent_response(
        agent_result, _SOURCE, history=[], session_entry=SimpleNamespace(session_id="s"), session_key=None,
        _quick_key=None, run_generation=0, _run_start_session_id="s", _platform_name="discord",
        _msg_start_time=0.0,
    )
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", [
    "Operation interrupted: waiting for model response (1800.0s elapsed).",
    "Operation interrupted: retrying API call after error (retry 2/3).",
])
async def test_watchdog_cut_turn_tells_the_person(placeholder):
    runner = _Runner()
    result = await _watchdog_cut_turn(runner, final_response=placeholder, agent_timeout=1800.0)
    response = await _shape(runner, result)
    assert response, "the watchdog cut the turn and the person got no message"
    assert "Operation interrupted" not in response
    assert "stopped after 30 min without progress" in response and "Send your message again" in response


@pytest.mark.asyncio
async def test_watchdog_cut_turn_during_a_drain_still_sends_nothing():
    """The drain case is unchanged: the next boot resumes the turn and owns its reply."""
    runner = _Runner(draining=True)
    result = await _watchdog_cut_turn(runner, final_response="Operation interrupted.")
    assert await _shape(runner, result) == ""


@pytest.mark.asyncio
async def test_watchdog_cut_turn_with_partial_prose_keeps_the_prose():
    runner = _Runner()
    result = await _watchdog_cut_turn(runner, final_response="Here is the first half of the ans")
    assert await _shape(runner, result) == "Here is the first half of the ans"


@pytest.mark.asyncio
async def test_user_interrupted_placeholder_still_sends_nothing():
    """No watchdog: a /stop or steer cut keeps #1145's silence."""
    result = {"final_response": "Operation interrupted.", "messages": [], "api_calls": 7,
              "completed": False, "interrupted": True}
    assert await _shape(_Runner(), result) == ""
