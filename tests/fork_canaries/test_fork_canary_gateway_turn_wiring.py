"""Fork canary (G21, /goal effect gate, turn lease): what the gateway records about a turn while it runs one.

The shipped tests set these values themselves, so they stay green when the gateway stops recording them.

RED: ``gateway/run_inbound.py`` without ``self._running_agent_tasks[...] = asyncio.current_task()`` (the reaper then
takes a live turn older than its grace period for a leaked one); ``gateway/run_turn.py`` without
``event._goal_turn_effect = turn_effect_for_result(...)``; ``gateway/run.py`` without ``is_generation_invalidated=``.
"""

from __future__ import annotations

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot


@pytest.mark.asyncio
async def test_a_running_turn_is_known_to_the_reaper_by_its_task(monkeypatch, tmp_path):
    boot = GatewayBoot(monkeypatch, tmp_path)
    model_call, seen = boot.runner._run_agent, []

    async def _during_the_turn(message, **kwargs):
        tasks = boot.runner._running_agent_tasks  # looked up by the key the reaper uses
        seen.extend(key in tasks and not tasks[key].done() for key in boot.runner._running_agents)
        return await model_call(message, **kwargs)

    boot.runner._run_agent = _during_the_turn
    await boot.deliver("hello", message_id="m1")
    assert boot.turns and seen == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,effect", [("write_file", "write"), ("read_file", "read")])
async def test_a_finished_turn_says_whether_it_changed_anything(monkeypatch, tmp_path, tool, effect):
    call = {"id": "c1", "type": "function", "function": {"name": tool, "arguments": "{}"}}
    boot = GatewayBoot(monkeypatch, tmp_path, agent_result={"messages": [
        {"role": "user", "content": "hello"}, {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "name": tool, "content": "ok"},
        {"role": "assistant", "content": "answer"}]})
    event = MessageEvent(text="hello", message_type=MessageType.TEXT, message_id="m1", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id=CHAT, chat_type="dm", user_id="u1"))
    await boot.runner._handle_message(event)
    assert boot.turns and event._goal_turn_effect == effect


def test_the_turn_lease_can_ask_the_gateway_whether_a_turn_was_stopped(monkeypatch, tmp_path):
    runner = GatewayBoot(monkeypatch, tmp_path).runner
    generation = runner._begin_session_run_generation("k")
    stopped = runner._turn_leases._is_generation_invalidated
    assert stopped("k", generation) is False
    runner._invalidate_session_run_generation("k", reason="stop_command")
    assert stopped("k", generation) is True
