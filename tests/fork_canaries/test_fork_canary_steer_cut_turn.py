"""Fork canary: what happens to a steer nobody read when its turn is cut (parity slice 3, lane 35).

A new message, a restart or a timeout is not the person's Stop: the steer comes back on the turn's result and runs
exactly once as the next turn (or is spooled once for the next boot), never beside a queued copy. The person's own
Stop drops it in the agent and logs ``steer_wiped_on_abort``. The real ``AIAgent`` steer / interrupt / abort code and
the real gateway drain run here; only the agent's transcript write is skipped.
"""
import logging
from unittest.mock import AsyncMock

import pytest

from agent.turn_interrupt_exit import abort_turn_on_interrupt
from gateway import queue_mgmt as qm
from gateway.run import (
    _INTERRUPT_REASON_GATEWAY_RESTART, _INTERRUPT_REASON_STOP, _INTERRUPT_REASON_TIMEOUT,
    _INTERRUPT_TOOL_REASON_GATEWAY_SHUTDOWN, _INTERRUPT_TOOL_REASON_TIMEOUT,
)
from run_agent import AIAgent
from tests.gateway.test_person_first_pick_paths import _run
from tests.gateway.test_steer_order_behind_queue import SK, _source, _text, rig  # noqa: F401  (rig is a fixture)

STEER = "also check the invoice folder"
MARKER = "steer_wiped_on_abort"


@pytest.fixture
def live_agent(monkeypatch):
    monkeypatch.setattr("agent.provider_outage_budget.close_on_user_stop", lambda agent: None)
    agent = AIAgent(model="test-model", provider="custom", base_url="http://127.0.0.1:9/v1", api_key="test-key",
                    enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent._persist_session = lambda messages, history: None
    agent._open_steer()
    return agent


def _cut(agent, interrupt):
    assert agent.steer(STEER) is True
    interrupt(agent)
    return abort_turn_on_interrupt(agent, [], None, 1, abort_message="cut", interrupt_text="[interrupted]")


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [
    pytest.param(lambda a: a.interrupt("a newer message"), id="new-message"),
    pytest.param(lambda a: a.hard_interrupt(_INTERRUPT_REASON_TIMEOUT, tool_reason=_INTERRUPT_TOOL_REASON_TIMEOUT),
                 id="timeout"),
])
@pytest.mark.parametrize("queued", [[], ["a newer message"]], ids=["nothing-queued", "message-queued"])
async def test_a_steer_in_a_cut_turn_runs_exactly_once_as_the_next_turn(rig, live_agent, caplog, interrupt, queued):  # noqa: F811
    runner, adapter, *_ = rig
    for text in queued:
        runner._queue_or_replace_pending_event(SK, _text(text, text))
    with caplog.at_level(logging.WARNING):
        result = _cut(live_agent, interrupt)
    assert result["pending_steer"] == STEER and MARKER not in caplog.text
    assert not live_agent._drain_pending_steer()  # handed back, not also left in the agent
    order = await _run(runner, adapter, result)
    assert sorted(order) == sorted([STEER, *queued])
    assert qm.active_items(runner, SK, adapter) == [] and qm.held_list(runner, SK) == []


@pytest.mark.asyncio
async def test_a_steer_in_a_turn_cut_by_a_restart_is_spooled_exactly_once(rig, live_agent, caplog):  # noqa: F811
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    runner._draining = True
    runner._preserve_followup_across_restart = AsyncMock()
    with caplog.at_level(logging.WARNING):
        result = _cut(live_agent, lambda a: a.hard_interrupt(
            _INTERRUPT_REASON_GATEWAY_RESTART, tool_reason=_INTERRUPT_TOOL_REASON_GATEWAY_SHUTDOWN))
    assert result["pending_steer"] == STEER and MARKER not in caplog.text
    assert await runner._run_agent_drain_pending(result, adapter, _source(), SK) == (None, None)
    spooled = runner._preserve_followup_across_restart.await_args_list
    assert len(spooled) == 1 and STEER in [getattr(a, "text", a) for a in (*spooled[0].args, *spooled[0].kwargs.values())]
    assert qm.active_items(runner, SK, adapter) == [] and qm.held_list(runner, SK) == []


def test_the_persons_stop_drops_the_agents_unread_steer_and_logs_it(live_agent, caplog):
    with caplog.at_level(logging.WARNING):
        result = _cut(live_agent, lambda a: a.hard_interrupt(_INTERRUPT_REASON_STOP))
    assert "pending_steer" not in result and not live_agent._drain_pending_steer()
    lines = [r.getMessage() for r in caplog.records if MARKER in r.getMessage()]
    assert len(lines) == 1 and STEER not in lines[0]
