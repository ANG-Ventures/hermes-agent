"""Messaging /stop ends the running turn and leaves this chat's background units and processes alone.

Slice 3 ruling R3-5: upstream dccbdaf9263 made /stop end both, also those an earlier turn started.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.subagents import background
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from terminal_backends.process_registry import ProcessSession, process_registry


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True])
async def test_stop_spares_background_units_and_processes_of_this_chat(monkeypatch, busy):
    from gateway.run import GatewayRunner

    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c1", chat_type="dm", user_id="u1")
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    runner.adapters = {}
    key = runner._session_key_for_source(source)
    monkeypatch.setattr(GatewayRunner, "async_session_store", SimpleNamespace(get_or_create_session=AsyncMock(
        return_value=SimpleNamespace(session_key=key, session_id="sid-1"))))
    runner._mark_user_stopped = AsyncMock()
    stopped_turn = runner._interrupt_and_clear_session = AsyncMock()
    if busy:
        runner._running_agents[key] = MagicMock(session_id="sid-1")

    end_unit, kill = MagicMock(), MagicMock(return_value={"status": "killed"})
    monkeypatch.setitem(background._records, "deleg_bg1", {
        "delegation_id": "deleg_bg1", "status": "running", "session_key": key,
        "origin_ui_session_id": "", "parent_session_id": "sid-1", "interrupt_fn": end_unit})
    monkeypatch.setitem(process_registry._running, "proc_1", ProcessSession(
        id="proc_1", command="sleep 600", session_key=key))
    monkeypatch.setattr(process_registry, "kill_process", kill)

    await runner._handle_stop_command(MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source))

    assert stopped_turn.await_count == int(busy)
    end_unit.assert_not_called()
    kill.assert_not_called()
