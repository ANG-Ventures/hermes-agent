"""The session_model tool's preview and a typed /model start from the same channel route, endpoint included."""
import asyncio
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run
import hermes_yaml as yaml
from gateway.config import ChannelOverride, GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

SOURCE = SessionSource(platform=Platform.DISCORD, chat_id="lab", chat_type="group", user_id="u1")


@pytest.mark.asyncio
async def test_preview_and_typed_model_read_the_channels_full_route(tmp_path, monkeypatch):
    from hermes_cli.model_switch import ModelSwitchResult

    (tmp_path / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": "global-model", "provider": "openrouter"}}), encoding="utf-8")
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", lambda provider, target_model=None: {
        "provider": provider, "base_url": "http://127.0.0.1:9/v1", "api_key": "channel-key"})
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, channel_overrides={
        "lab": ChannelOverride(model="lab-model", provider="nous")})})
    runner.adapters, runner._voice_mode, runner._session_model_overrides = {}, {}, {}
    key = runner._session_key_for_source(SOURCE)
    runner.session_store = SimpleNamespace(entry_for=lambda k: SimpleNamespace(origin=SOURCE) if k == key else None)
    calls = []

    def refuse(**kwargs):
        calls.append(kwargs)
        return ModelSwitchResult(success=False, error_message="stop")

    monkeypatch.setattr("hermes_cli.model_switch.switch_model", refuse)
    await runner._handle_model_command(
        MessageEvent(text="/model some-model --session", message_type=MessageType.TEXT, source=SOURCE))
    await asyncio.to_thread(runner._preview_agent_model_switch, key, "some-model --session")

    typed, preview = calls
    assert preview == typed
    assert {k: typed[k] for k in ("current_provider", "current_model", "current_base_url", "current_api_key")} == {
        "current_provider": "nous", "current_model": "lab-model",
        "current_base_url": "http://127.0.0.1:9/v1", "current_api_key": "channel-key"}
