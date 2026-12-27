"""``platforms.discord.connection: holder``: which connection the loader leaves on, and who still finds Discord."""
import asyncio
import errno
import json
import os
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

from agent.secret_scope import reset_secret_scope, set_secret_scope
from cron.scheduler_delivery import _resolve_target_transport
from fabric.connector.__main__ import hold
from gateway import config_loader, relay
from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import Platform, load_gateway_config
from gateway.config_loader import read_yaml_layers
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from gateway.kanban_watchers_notifier import _adapter_for_subscription, live_platform_names
from gateway.outbound import send
from gateway.outbound.send import _resolve_platform_config
from gateway.profile_routing import parse_profile_routes
from gateway.relay.holder_switch import Holder, connects_elsewhere, discord_holder, send_only
from hermes_cli import config_backend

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


def test_the_holder_is_read_once_and_again_when_what_it_was_read_from_changes(load, monkeypatch, tmp_path, caplog):
    reads = []
    monkeypatch.setattr(config_loader, "read_yaml_layers",
                        lambda *args, **kwargs: reads.append(args) or read_yaml_layers(*args, **kwargs))

    def asked():
        """What four askers in a row are told, and whether any of them had config.yaml read."""
        reads.clear()
        told = {discord_holder() for _ in range(4)}
        assert len(told) == 1
        return told.pop(), bool(reads)

    load({"connection": "holder", "holder": HOLDER})
    assert asked() == (Holder(URL, "999", "aegis"), False)
    load({"connection": "holder", "holder": {**HOLDER, "url": "http://127.0.0.1:18841"}})  # same size, same moment
    assert asked() == (Holder("http://127.0.0.1:18841", "999", "aegis"), False)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
        "connection": "holder", "holder": {**HOLDER, "gateway_id": "${HOLDER_TEST_NAME}"}}}}))
    monkeypatch.setenv("HOLDER_TEST_NAME", "apollo")
    assert asked() == (Holder(URL, "999", "apollo"), True)
    monkeypatch.setenv("HOLDER_TEST_NAME", "hermes")            # the file is as it was
    assert asked() == (Holder(URL, "999", "hermes"), True)
    scoped = set_secret_scope({"HOLDER_TEST_NAME": "aegis"}, profile_home=str(tmp_path))  # Prism 43eb8ad70b0b
    try:
        assert asked() == (Holder(URL, "999", "aegis"), True)
    finally:
        reset_secret_scope(scoped)
    assert asked()[0] == Holder(URL, "999", "hermes")
    monkeypatch.setenv("GATEWAY_RELAY_URL", "wss://connector.example")
    assert asked() == (None, True)
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))
    monkeypatch.delenv("GATEWAY_RELAY_URL")
    assert asked()[0] is None                                    # another home has its own answer
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert asked()[0] == Holder(URL, "999", "hermes")

    monkeypatch.delenv("GATEWAY_RELAY_SECRET")
    caplog.clear()
    for _ in range(3):
        load_gateway_config()
    assert [record.getMessage() for record in caplog.records if "has no effect" in record.getMessage()] == [
        "platforms.discord.connection has no effect, this gateway connects to Discord itself: "
        "GATEWAY_RELAY_SECRET is not set"]


def test_a_config_that_cannot_be_read_just_now_keeps_the_last_answer(load, monkeypatch, tmp_path):
    """One failed read of config.yaml must not make a gateway behind a holder connect to Discord itself: the bot
    would be online twice. Its answer is not kept either, so the next ask reads again."""
    def too_many_open_files(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    load({"connection": "holder", "holder": HOLDER})
    assert discord_holder() == Holder(URL, "999", "aegis")
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", too_many_open_files)
        failing.setenv("HOLDER_TEST_OTHER", "1")                 # the answer is read again, and cannot be
        assert discord_holder() == Holder(URL, "999", "aegis")
    monkeypatch.setenv("HOLDER_TEST_OTHER", "1")                 # as it was when the read failed
    discord = load_gateway_config().platforms[Platform.DISCORD]
    assert (discord.enabled, connects_elsewhere(discord), relay.relay_url()) == (False, True, URL)
    load({"connection": "local", "holder": HOLDER})
    assert discord_holder() is None                              # what the settings say still wins

    # A process's first read: no answer of the settings to keep. As for a config.yaml the loader drops, which
    # enables no relay either: this gateway connects itself, and asks again next time.
    first = tmp_path / "first"
    first.mkdir()
    (first / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
        "connection": "holder", "holder": HOLDER}}}))
    monkeypatch.setenv("HERMES_HOME", str(first))
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", too_many_open_files)
        assert discord_holder() is None
    assert discord_holder() == Holder(URL, "999", "aegis")


def test_the_relay_veto_comes_from_the_read_that_named_the_holder(load, monkeypatch):
    """The reader's H5: ``platforms.relay.enabled: false`` forbids the holder. Asked in a read of its own, a read
    that failed just then said "no veto", and the holder was named and kept after reads worked again."""
    load({"connection": "holder", "holder": HOLDER}, relay={"enabled": False})
    assert discord_holder() is None
    working, reads = config_loader.read_yaml_layers, []

    def only_the_first_two_work(*args, **kwargs):
        reads.append(args)
        if len(reads) > 2:
            raise OSError(errno.EMFILE, "Too many open files")
        return working(*args, **kwargs)

    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", only_the_first_two_work)
        failing.setenv("HOLDER_TEST_OTHER", "1")                 # the answer is read again
        assert discord_holder() is None
        assert reads
    monkeypatch.setenv("HOLDER_TEST_OTHER", "1")                 # as it was then: the kept answer is given
    assert discord_holder() is None


def test_a_variable_that_goes_while_the_environment_is_copied_does_not_fail_the_ask(load, monkeypatch):
    """Another thread's ``del os.environ[name]`` (a .env reload) during the copy raises KeyError out of
    ``os.environ.items()``. The ask is then answered from the settings, without the kept answer."""
    class Environment(dict):
        gone = 0

        def items(self):
            if self.gone:
                self.gone -= 1
                raise KeyError("HOLDER_TEST_GONE")
            return super().items()

    load({"connection": "holder", "holder": HOLDER})
    environment = Environment(os.environ)
    monkeypatch.setattr(os, "environ", environment)
    environment.gone = 1
    assert discord_holder() == Holder(URL, "999", "aegis")
    assert (environment.gone, discord_holder()) == (0, Holder(URL, "999", "aegis"))

    # The config backend copies the environment at its first use in a process, which can be this ask.
    first_use = [KeyError("HOLDER_TEST_GONE")]

    def backend(real=config_backend.get_config_backend):
        if first_use:
            raise first_use.pop()
        return real()
    monkeypatch.setattr(config_backend, "get_config_backend", backend)
    assert (discord_holder(), first_use, discord_holder()) == (Holder(URL, "999", "aegis"), [], Holder(URL, "999", "aegis"))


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
