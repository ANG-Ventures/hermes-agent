"""``platforms.discord.connection: holder``: which connection the loader leaves on, and who still finds Discord."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

from cron.scheduler_delivery import _resolve_target_transport
from fabric.connector.__main__ import hold
from gateway import relay
from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import Platform, load_gateway_config
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from gateway.kanban_watchers_notifier import _adapter_for_subscription, live_platform_names
from gateway.outbound import send
from gateway.outbound.send import _resolve_platform_config
from gateway.profile_routing import parse_profile_routes
from gateway.relay.holder_switch import connects_elsewhere, send_only

URL = "http://127.0.0.1:18840"
HOLDER = {"url": URL, "bot_id": "999", "gateway_id": "aegis"}


@pytest.fixture
def load(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key in [key for key in os.environ if key.startswith(("GATEWAY_RELAY_", "DISCORD_"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", "s" * 64)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-token")

    def write_and_load(discord, **others):
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": discord, **others}}))
        return load_gateway_config()
    return write_and_load


def test_holder_turns_the_native_connection_off_and_the_relay_on(load):
    config = load({"connection": "holder", "holder": HOLDER, "group_sessions_per_user": False})
    discord, through = config.platforms[Platform.DISCORD], config.platforms[Platform.RELAY]
    assert (discord.enabled, discord.disabled_by_relay, through.enabled) == (False, True, True)
    assert through.extra["group_sessions_per_user"] is False   # the same chat keeps its session
    assert relay.relay_url() == URL
    assert relay.relay_platform_identities() == [("discord", "999")]
    assert relay.relay_connection_auth()[0] == "aegis"


@pytest.mark.parametrize("discord, secret", [
    ({}, "s"),
    ({"connection": "local", "holder": HOLDER}, "s"),
    ({"connection": "Holder", "holder": HOLDER}, "s"),
    ({"connection": "holder"}, "s"),
    ({"connection": "holder", "holder": {**HOLDER, "url": "http://10.0.0.5:18840"}}, "s"),
    ({"connection": "holder", "holder": {**HOLDER, "bot_id": "aegis"}}, "s"),
    ({"connection": "holder", "holder": HOLDER}, ""),
], ids=["absent", "local", "mistyped", "no-holder", "plain-http", "bot-name", "no-secret"])
def test_anything_else_leaves_discord_to_this_gateway(load, monkeypatch, discord, secret):
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", secret)
    config = load(discord)
    assert config.platforms[Platform.DISCORD].enabled
    assert Platform.RELAY not in config.platforms or not config.platforms[Platform.RELAY].enabled
    assert relay.relay_url() is None


def test_a_relay_in_use_stays_the_relay(load, monkeypatch):
    monkeypatch.setenv("GATEWAY_RELAY_URL", "wss://connector.example")
    monkeypatch.setenv("GATEWAY_RELAY_PLATFORMS", "discord")
    config = load({"connection": "holder", "holder": HOLDER})
    assert relay.relay_url() == "wss://connector.example"
    # Its connector fronts Discord, not a holder: no send goes round it with the bot's token.
    discord = config.platforms[Platform.DISCORD]
    assert (discord.disabled_by_relay, connects_elsewhere(discord), send_only(discord)) == (True, False, None)


def test_a_relay_named_in_the_platforms_block_stays_the_relay(load):
    config = load({"connection": "holder", "holder": HOLDER},
                  relay={"enabled": True, "extra": {"relay_url": "wss://connector.example"}})
    assert config.platforms[Platform.RELAY].extra["relay_url"] == "wss://connector.example"
    assert config.platforms[Platform.DISCORD].enabled


def test_a_switched_off_discord_stays_off(load):
    config = load({"enabled": False, "connection": "holder", "holder": HOLDER})
    assert not config.platforms[Platform.DISCORD].enabled
    assert relay.relay_url() is None
    assert asyncio.run(hold()) == 0   # and the holder process has nothing to do, which is no error


def test_a_script_and_a_cron_job_send_with_the_token_as_before(load):
    config = load({"connection": "holder", "holder": HOLDER})
    _platform, pconfig, _entry, error = _resolve_platform_config("discord", config)
    assert (error, pconfig.enabled, pconfig.token) == (None, True, "test-token")
    resolved, error = _resolve_target_transport({"id": "job"}, Platform.DISCORD, "discord", {"chat_id": "13"}, {}, config)
    assert error is None
    assert (resolved[1].enabled, resolved[1].token) == (True, "test-token")


def test_a_send_reaches_a_channel_this_gateway_never_talked_in(load, monkeypatch):
    sent = []

    async def deliver(_platform, pconfig, chat_id, message, **_kwargs):
        sent.append((pconfig.token, chat_id, message))
        return {"success": True}
    monkeypatch.setattr(send, "_send_pinned_to_platform", deliver)
    load({"connection": "holder", "holder": HOLDER})
    result = json.loads(send._handle_send({"target": "discord:123456789012345678", "message": "hi"}))
    assert result.get("success"), result
    assert sent == [("test-token", "123456789012345678", "hi")]


def test_a_chat_routed_to_one_profile_gets_no_kanban_line_of_another_through_the_relay(load, monkeypatch):
    monkeypatch.setattr("gateway.run._multiplex_profile_homes", lambda _config: [("default", None), ("ops", None)])

    class Runner(GatewayAuthorizationMixin):
        config = load({"connection": "holder", "holder": HOLDER})
        config.multiplex_profiles = True
        config.profile_routes = parse_profile_routes([{"platform": "discord", "chat_id": "13", "profile": "ops"}])
        through = SimpleNamespace(fronts_platform=lambda platform: platform is Platform.DISCORD,
                                  _transport=SimpleNamespace(_identities=[("discord", "999")]))
        adapters, _profile_adapters, _primary_profile_name = {Platform.RELAY: through}, {"ops": {}}, "default"

    def adapter(chat_id, profile):
        return _adapter_for_subscription(Runner(), Platform.DISCORD, {"chat_id": chat_id}, profile)
    assert (adapter("13", "default"), adapter("14", "ops")) == (None, None)
    assert (adapter("13", "ops"), adapter("14", "default")) == (Runner.through, Runner.through)


def test_the_kanban_notifier_finds_discord_behind_the_relay(load):
    class Runner(GatewayAuthorizationMixin):
        config = load({"connection": "holder", "holder": HOLDER})
        through = SimpleNamespace(fronts_platform=lambda platform: platform is Platform.DISCORD,
                                  _transport=SimpleNamespace(_identities=[("discord", "999")]))
        adapters, _profile_adapters, _primary_profile_name = {Platform.RELAY: through}, {}, "aegis"

    runner = Runner()
    assert "discord" in live_platform_names(runner)
    assert _adapter_for_subscription(runner, Platform.DISCORD, {"chat_id": "13"}, "aegis") is Runner.through
    assert _adapter_for_subscription(runner, Platform.DISCORD, {"chat_id": "13"}, "another") is None


def test_while_the_holder_is_away_the_kanban_notifier_has_no_discord(load):
    """An event is then left unclaimed. A claimed one fails to send, and enough failures drop its subscription."""
    up = [False]

    class Runner(GatewayKanbanWatchersMixin, GatewayAuthorizationMixin):
        config = load({"connection": "holder", "holder": HOLDER})
        through = SimpleNamespace(fronts_platform=lambda platform: platform is Platform.DISCORD,
                                  _transport=SimpleNamespace(_identities=[("discord", "999")],
                                                             is_platform_ready=lambda _platform: up[0]))
        adapters, _profile_adapters, _primary_profile_name = {Platform.RELAY: through}, {}, "aegis"

    runner = Runner()

    def found():
        return ("discord" in live_platform_names(runner),
                _adapter_for_subscription(runner, Platform.DISCORD, {"chat_id": "13"}, "aegis"),
                runner._kanban_route_adapter("discord", None))
    assert found() == (False, None, None)
    up[0] = True
    assert found() == (True, Runner.through, Runner.through)
