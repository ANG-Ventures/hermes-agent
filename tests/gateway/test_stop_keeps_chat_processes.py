"""Messaging ``/stop`` ends the turn and leaves the chat's background processes running (ruling R3-5).

Replaces upstream's ``test_stop_kills_chat_processes.py``: the fork does not take dccbdaf9263's sweep.
Real ``GatewayRunner``, real process registry, real ``sleep``.
"""
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import _AGENT_PENDING_SENTINEL, GatewayRunner
from gateway.session import SessionSource, build_session_key
from terminal_backends.process_registry import process_registry

pytestmark = pytest.mark.platforms("posix")


@pytest.mark.asyncio
@pytest.mark.parametrize("session_state", ["idle", "busy", "pending_setup"])
async def test_stop_keeps_the_chats_background_process(monkeypatch, session_state):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    adapter = MagicMock(_pending_messages={}, interrupt_session_activity=AsyncMock(), send=AsyncMock())
    runner.adapters = {Platform.TELEGRAM: adapter}
    source = SessionSource(platform=Platform.TELEGRAM, chat_id=f"mine-{session_state}", chat_type="dm", user_id="u1",
                           user_name="tester")
    event = MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source)
    key = build_session_key(source)
    job = process_registry.spawn_local("sleep 300", session_key=key)
    kill, killed = process_registry.kill_process, []
    monkeypatch.setattr(process_registry, "kill_process", lambda pid, **_kw: killed.append(pid) or {"status": "killed"})
    try:
        if session_state == "busy":
            reply = await runner._busy_stop_command(event, key, source)
        elif session_state == "idle":
            reply = await runner._handle_stop_command(event)
        else:
            runner._session_state(key).turn.agent = _AGENT_PENDING_SENTINEL
            reply = await runner._handle_message(event)
            assert runner._session_state(key).turn.agent is not _AGENT_PENDING_SENTINEL
        assert reply and "background process" not in str(reply)
        assert killed == []
        assert process_registry.poll(job.id)["status"] == "running"
    finally:
        kill(job.id)
