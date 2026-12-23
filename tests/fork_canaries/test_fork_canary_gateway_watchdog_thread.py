"""Fork canary: every gateway turn starts the inactivity watchdog thread (canary round 2, item A1).

``gateway/run_turn.py::_run_agent_start_turn_worker`` starts ``_watch_gateway_turn_inactivity`` on its own daemon
thread. The turn's asyncio poll checks idleness too, so with the thread start gone every other test stays green:
they start the thread themselves. The thread exists for the time the event loop cannot run (memory reclaim,
a blocked callback); then nothing else frees a hung agent.

Here a whole message goes through the adapter and the real ``_run_agent``; only the agent class is a stand-in, and
it hangs. The event loop is held blocked until the agent is cut, so only the thread can do it.

RED: in ``_run_agent_start_turn_worker`` replace the ``threading.Thread(target=_watch_gateway_turn_inactivity,
...).start()`` statement with ``pass``.
"""

import asyncio
import threading

import pytest

from gateway import run as gateway_run
from tests.fork_canaries._gateway_turn_rig import GatewayBoot


class _HungAgent:
    """Silent far past the limit once the event loop is blocked, until interrupted; ``GIVE_UP_S`` only bounds the red case."""

    GIVE_UP_S = 3.0  # below the 5 s asyncio poll, so that poll can never be what cuts the turn
    built: list = []

    def __init__(self, *_args, **kwargs):
        self.model, self.provider = kwargs.get("model"), kwargs.get("provider")
        self.session_id, self.tools = kwargs.get("session_id"), []
        self.running, self.loop_blocked, self.cut = threading.Event(), threading.Event(), threading.Event()
        self.reasons = []
        type(self).built.append(self)

    def get_activity_summary(self):
        return {"seconds_since_activity": 10_000.0 if self.loop_blocked.is_set() else 0.0,
                "api_call_count": 1, "max_iterations": 9, "last_activity_desc": "waiting for model"}

    def hard_interrupt(self, message=None, tool_reason=None):
        self.reasons.append((message, tool_reason))
        self.cut.set()

    interrupt = hard_interrupt

    def run_conversation(self, *_args, **_kwargs):
        self.running.set()
        self.cut.wait(self.GIVE_UP_S)
        return {"final_response": "Operation interrupted: waiting for model response.", "messages": [],
                "api_calls": 1, "completed": False, "interrupted": self.cut.is_set()}


@pytest.mark.asyncio
async def test_a_hung_turn_is_cut_while_the_event_loop_is_blocked(monkeypatch, tmp_path):
    monkeypatch.setattr(_HungAgent, "built", [])
    monkeypatch.setattr("run_agent.AIAgent", _HungAgent)
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "1800")
    real_watch = gateway_run._watch_gateway_turn_inactivity
    monkeypatch.setattr(gateway_run, "_watch_gateway_turn_inactivity",  # the real loop, polling fast
                        lambda **kw: real_watch(**{**kw, "poll_interval": 0.01}))
    boot = GatewayBoot(monkeypatch, tmp_path)
    del boot.runner._run_agent  # the rig's stand-in; this canary needs the real turn worker

    real_worker = boot.runner._run_agent_start_turn_worker
    starving, starved = [], []

    async def starve_the_loop():
        while not (_HungAgent.built and _HungAgent.built[0].running.is_set()):
            await asyncio.sleep(0.005)
        # Blocks the event loop on purpose, until the agent is cut or gives up.
        _HungAgent.built[0].loop_blocked.set()
        starved.append(_HungAgent.built[0].cut.wait(_HungAgent.GIVE_UP_S))

    def start_worker(*args, **kwargs):
        starving.append(asyncio.ensure_future(starve_the_loop()))
        return real_worker(*args, **kwargs)

    monkeypatch.setattr(boot.runner, "_run_agent_start_turn_worker", start_worker)
    await boot.deliver("hi", message_id="1")

    (agent,) = _HungAgent.built
    assert len(starved) == 1, "the event loop was never blocked during the turn; the canary proves nothing"
    assert agent.reasons, "nothing cut the hung agent: the turn starts no inactivity watchdog"
    assert agent.reasons[0] == ("Execution timed out (inactivity)", "gateway inactivity watchdog")
    assert any("stopped after 30 min without progress" in r for r in boot.replies), boot.replies
