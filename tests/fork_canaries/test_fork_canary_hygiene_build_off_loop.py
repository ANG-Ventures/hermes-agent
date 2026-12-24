"""Fork canary: the session-hygiene agent is built off the gateway event loop.

``AIAgent.__init__`` waits on the process-global context-engine load lock (20-60 s measured 2026-09-24),
so a build on the loop freezes every chat on the gateway and drops the Discord websocket. #976
(0883cf4a67) moved it to ``asyncio.to_thread``; the 2026-10-03 parity sync (2d966948b0) took upstream's
inline build back, and the AST contract stayed green because the code had moved to a file it does not read.
This test drives the real ``_handle_message`` with a constructor that blocks until the loop runs.

RED: in ``gateway/run_turn_hygiene.py::_hmwa_hygiene_build_agent`` call ``_build_hyg_agent()`` directly.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import types
from contextvars import ContextVar
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import run as gateway_run
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionEntry, SessionSource

BUILD_BLOCK_S = 5.0  # only a build on the loop waits this long; off the loop it is released at once
CALLER_SCOPE: ContextVar[str] = ContextVar("caller_scope", default="unset")


@pytest.mark.asyncio
async def test_event_loop_keeps_turning_while_the_hygiene_agent_builds(monkeypatch, tmp_path):
    building, loop_turned = threading.Event(), threading.Event()
    builds: list[dict] = []

    class SlowBuildAgent:
        def __init__(self, **kwargs):
            building.set()
            builds.append({
                "loop_turned": loop_turned.wait(BUILD_BLOCK_S),
                "thread": threading.get_ident(),
                "scope": CALLER_SCOPE.get(),
            })
            self.session_id = kwargs["session_id"]
            self.shutdown_memory_provider = MagicMock()
            self.close = MagicMock()

        def _compress_context(self, messages, *_args, **_kwargs):
            return messages, None

    fake_run_agent = types.ModuleType("run_agent")
    fake_run_agent.AIAgent = SlowBuildAgent
    monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lambda *_a, **_k: 100)

    source = SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="private", user_id="12345")
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="fake")})
    runner.adapters = {}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = SessionEntry(
        session_key="agent:main:telegram:private:12345", session_id="sess-1", created_at=datetime.now(),
        updated_at=datetime.now(), platform=Platform.TELEGRAM, chat_type="private",
    )
    runner.session_store.load_transcript.return_value = [
        {"role": "assistant" if i % 2 else "user", "content": "x" * 400} for i in range(12)
    ]
    runner.session_store.get_model_override.return_value = None
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._pending_approvals = {}
    runner._session_db = SimpleNamespace(
        _db=MagicMock(get_compression_failure_cooldown=MagicMock(return_value=None)),
        get_session=AsyncMock(return_value={"system_prompt": "stored prompt"}),
    )
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._run_agent = AsyncMock(return_value={
        "final_response": "ok", "messages": [], "tools": [], "history_offset": 0, "last_prompt_tokens": 0,
    })

    async def _other_chat():
        while not building.is_set():
            await asyncio.sleep(0.005)
        loop_turned.set()

    CALLER_SCOPE.set("turn")
    other_chat = asyncio.create_task(_other_chat())
    try:
        assert await runner._handle_message(MessageEvent(text="hello", source=source, message_id="1")) == "ok"
    finally:
        other_chat.cancel()

    assert len(builds) == 1, f"the hygiene agent was built {len(builds)} times, expected once"
    assert builds[0]["loop_turned"], "the event loop stood still while the hygiene agent was built"
    assert builds[0]["thread"] != threading.get_ident(), "the hygiene agent was built on the event-loop thread"
    # Profile secret scope and HERMES_HOME live in ContextVars: the build thread must see the turn's.
    assert builds[0]["scope"] == "turn"
