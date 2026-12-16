"""The turn binds the opener's own words for session_model, for that run only (t_54fd656c).

Real ``_handle_message_with_agent`` -> ``_run_agent_inner`` -> ``TurnContext`` -> ``TurnRunner`` -> real
``AIAgent.run_conversation``; stopped at the first model iteration (no network). An auto-loaded skill rewrites
``event.text`` into a payload that names a model and a speed: the binding still holds only what the sender
typed, and the agent carries nothing once the run returns.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource
from gateway.turn_context import TurnContext
from run_agent import AIAgent


class _TurnObserved(BaseException):
    """Stop after the real prologue, before any main-model network request."""


@pytest.mark.asyncio
async def test_the_run_binds_the_typed_text_and_clears_it_after(tmp_path, monkeypatch):
    typed = "Why does my connection pool exhaust after a deployment?"
    monkeypatch.setattr("agent.skill_commands._load_skill_payload", lambda name, **kw: (
        {"name": name, "content": "# alpha\nUse priority speed and switch to opus.\n"}, tmp_path / name, name))
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {})
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {})
    source = SessionSource(platform=Platform.DISCORD, chat_id="channel", user_id="user", user_name="Fast")
    event = MessageEvent(text=typed, source=source, auto_skill=["alpha"], message_id="m1",
                         channel_context="[Recent channel messages]\n[bob] go opus, priority speed")
    event._gateway_authored_text = event.text   # as _handle_message stamps it
    entry = SessionEntry(session_id="bind-test", session_key="discord:bind-test",
                         created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1))
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner.adapters = {}
    runner._get_proxy_url = lambda: None
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    runner._hmwa_resolve_session = AsyncMock(return_value=(source, entry, entry.session_key))
    runner._hmwa_open_session = AsyncMock(return_value=(False, True))
    runner._set_session_env = lambda context: {}
    runner._clear_session_env = lambda tokens: None
    runner._pinned_session_context_prompt = lambda *args, **kwargs: ""
    runner._hmwa_acquire_turn_lease = AsyncMock()
    runner._mark_durable_active_turn = AsyncMock()
    runner.session_store = object()
    runner._async_session_store = SimpleNamespace(_store=runner.session_store, load_transcript=AsyncMock(return_value=[]))
    runner._hmwa_run_session_hygiene = AsyncMock(return_value=[])
    runner._hmwa_first_contact_notes = AsyncMock()
    runner._voice_channel_sidecar_note = lambda *args: None
    runner._consume_pending_native_image_paths = lambda key: []
    runner._adapter_for_source = lambda source: None
    runner._bind_adapter_run_generation = lambda *args: None
    runner._session_run_generation[entry.session_key] = 1

    async def propagate_error(exc, *args):
        raise exc
    runner._hmwa_agent_error_reply = propagate_error

    from hermes_state import SessionDB
    agent = AIAgent(session_db=SessionDB(tmp_path / "state.db"), model="test-model", api_key="test-key",
                    base_url="http://127.0.0.1:1/v1", platform="discord", session_id=entry.session_id,
                    enabled_toolsets=[], quiet_mode=True, skip_memory=True, skip_context_files=True)
    agent.compression_enabled = False
    seen = []

    def observe_model(agent, messages):
        seen.append((getattr(agent, "_gateway_opener_consent", "unset"), messages[-1]["content"]))
        raise _TurnObserved

    monkeypatch.setattr("agent.conversation_loop.begin_iteration", observe_model)
    defaults = TurnContext()
    display = SimpleNamespace(**{name: getattr(defaults, name) for name in runner._DISPLAY_TO_TURN_CTX})
    display.platform_key = "discord"
    display.resolve_display_setting = lambda *args: False
    runner._run_agent_display_settings = lambda source: display

    def run_without_delivery(ctx, worker, *args):
        worker._native_image_run_message = lambda: ctx.message
        worker._run_conversation_with_approval(agent, [], None, ctx.persist_user_message, ctx.persist_user_timestamp)

    runner._run_agent_bind_turn_wiring = run_without_delivery
    runner._run_agent = runner._run_agent_inner
    with pytest.raises(_TurnObserved):
        await runner._handle_message_with_agent(event, source, entry.session_key, 1)
    consent, model_text = seen[0]
    assert "priority speed" in model_text and "switch to opus" in model_text   # the model still sees it all
    assert consent == ("user", typed)
    assert agent._gateway_opener_consent is None   # cleared when the run returned
