"""``platforms.discord.connection: holder``: which connection the loader leaves on, and who still finds Discord."""
import asyncio
import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import hermes_yaml as yaml

from agent.secret_scope import reset_secret_scope, set_secret_scope
from cron.scheduler_delivery import _resolve_target_transport
from fabric.connector.__main__ import hold
from gateway import config_loader, relay, run_platform_reconcile
from gateway.authz_mixin import GatewayAuthorizationMixin
from gateway.config import Platform, load_gateway_config
from gateway.config_loader import read_yaml_layers
from gateway.kanban_watchers import GatewayKanbanWatchersMixin
from gateway.kanban_watchers_notifier import _adapter_for_subscription, live_platform_names
from gateway.outbound import send
from gateway.outbound.send import _resolve_platform_config
from gateway.profile_routing import parse_profile_routes
from gateway.relay import holder_switch
from gateway.relay.holder_switch import Holder, connects_elsewhere, discord_holder, send_only
from gateway.relay.ws_transport import WebSocketRelayTransport, _ws_dial_url
from gateway.session_ingress_context import claim_when_linked
from hermes_cli import config_backend
from persistence.core.errors import AuthorityRefusal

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


@pytest.mark.asyncio
async def test_with_connection_local_a_refused_claim_makes_no_call_of_the_holders(load, monkeypatch):
    """No relay, so no relay link to wait for: a claim that is refused is refused at once, with no second claim, no
    wait and no read of the store, and no pager is started."""
    config = load({"connection": "local", "holder": HOLDER})
    assert discord_holder() is None and Platform.RELAY not in config.get_connected_platforms()
    claims = []

    async def refused(*args):
        claims.append(args)
        raise AuthorityRefusal("permission_denied")

    async def called(*args, **_kwargs):
        raise AssertionError(f"called: {args}")
    monkeypatch.setattr(WebSocketRelayTransport, "wait_platform_ready", called)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", called)
    with pytest.raises(AuthorityRefusal, match="permission_denied"):   # its only attribute: any other read raises
        await claim_when_linked(SimpleNamespace(_claim_next=refused), "ref", "live")
    assert claims == [("ref", "live")]


@pytest.mark.parametrize("discord, secret", [
    ({}, "s"),
    ({"connection": "local", "holder": HOLDER}, "s"),
    ({"connection": "Holder", "holder": HOLDER}, "s"),
], ids=["absent", "local", "mistyped"])
def test_anything_else_leaves_discord_to_this_gateway(load, monkeypatch, discord, secret):
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", secret)
    config = load(discord)
    assert config.platforms[Platform.DISCORD].enabled
    assert Platform.RELAY not in config.platforms or not config.platforms[Platform.RELAY].enabled
    assert relay.relay_url() is None


@pytest.mark.parametrize("holder, secret, others", [
    (None, "s", {}),
    ({**HOLDER, "url": "http://10.0.0.5:18840"}, "s", {}),
    ({**HOLDER, "bot_id": "aegis"}, "s", {}),
    ({**HOLDER, "forwarded": "yes"}, "s", {}),
    ({**HOLDER, "forwarded": ""}, "s", {}),
    (HOLDER, "", {}),
    (HOLDER, "s", {"relay": {"enabled": False}}),
], ids=["no-holder", "plain-http", "bot-name", "forwarded-word", "forwarded-empty", "no-secret", "relay-off"])
def test_a_holder_that_cannot_be_used_leaves_the_bot_with_no_second_connection(
        load, monkeypatch, tmp_path, caplog, holder, secret, others):
    """The reader of PR 2867, F6 and F7: a gateway with no secret connected from the bot's token, beside the holder, and
    a message was answered twice. Its next start, on a config.yaml that cannot be read, connects nowhere either."""
    monkeypatch.setenv("GATEWAY_RELAY_SECRET", secret)
    config = load({"connection": "holder", "holder": holder}, **others)
    assert _connections(config) == (False, False) and relay.relay_url() is None
    assert Platform.DISCORD not in config.get_connected_platforms()
    assert _said(caplog, "opens NO Discord connection") == ["ERROR"]
    assert _said(caplog, "platforms.relay.enabled is false, and that wins") == ["ERROR"] * bool(others)
    assert asyncio.run(hold()) == 2                              # nor is it a holder: a bad config
    _runner(monkeypatch, config)
    holder_switch._answers.clear()
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        assert _connections(load_gateway_config()) == (False, False)
    assert _connections(load({"connection": "local"})) == (True, False)


def test_a_status_read_shows_no_connection_of_a_home_whose_holder_cannot_be_used(load, monkeypatch):
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.config_env import _apply_env_overrides

    monkeypatch.delenv("GATEWAY_RELAY_SECRET")
    load({"connection": "holder", "holder": HOLDER})
    config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(
        enabled=True, token="test-token", extra={"connection": "holder", "holder": HOLDER})})
    _apply_env_overrides(config)                                 # no load built it: it asks the home
    assert _connections(config) == (False, False)


@pytest.mark.parametrize("url, dialled", [
    ("http://localhost:18840", "ws://127.0.0.1:18840/relay"), ("ws://LocalHost:18840/relay", "ws://127.0.0.1:18840/relay"),
    ("http://localhost", "ws://127.0.0.1/relay"), ("http://[::1]:18840", "ws://[::1]:18840/relay"),
    ("https://localhost:18840", "wss://localhost:18840/relay")])
def test_the_name_localhost_is_dialled_at_the_address_a_holder_listens_on(load, no_relay_registered, url, dialled):
    """The reader of PR 2867, F8: a program that listened on ``[::1]`` answered for the files of the link. Prism
    525e9a28530d: so does every request that shows the bearer; the turns already queued stay bound to the URL as it was
    configured."""
    import hashlib
    import hmac
    from types import SimpleNamespace

    from gateway.platform_registry import platform_registry
    from gateway.relay.link import _bearer_and_base
    from gateway.relay.media import client_of
    from gateway.relay.ws_transport import _ws_dial_url
    from gateway.session_ingress_context import _relay_connector

    config = load({"connection": "holder", "holder": {**HOLDER, "url": url}})
    assert relay.register_relay_adapter()
    made = platform_registry.create_adapter("relay", config.platforms[Platform.RELAY])
    made._transport.is_platform_ready = lambda _platform: True
    assert made._transport._url == dialled
    base = dialled.replace("ws", "http", 1).removesuffix("/relay")
    assert client_of(made._transport)._base_url == _bearer_and_base()[1] == base
    secret = os.environ["GATEWAY_RELAY_SECRET"].encode()
    before = json.dumps([_ws_dial_url(url), "aegis", [["discord", "999"]]], sort_keys=True, separators=(",", ":"))
    assert _relay_connector(made, SimpleNamespace(platform=Platform.DISCORD))[1] == hmac.new(
        secret, before.encode(), hashlib.sha256).hexdigest()


@pytest.mark.parametrize("forwarded", [None, False, True])
def test_the_link_to_a_holder_is_proven_by_both_sides_and_bound_to_its_connection_unless_forwarded(
        load, tmp_path, forwarded):
    """What the setting does to the link is tests/fabric/test_connector_link_seal.py's."""
    from gateway.platform_registry import platform_registry
    from gateway.relay.holder_switch import LAST_ANSWER_FILE, remember

    (tmp_path / ".env").write_text("GATEWAY_RELAY_SECRET=x\n")
    (tmp_path / ".env").chmod(0o644)
    config = load({"connection": "holder", "holder": HOLDER if forwarded is None else {**HOLDER, "forwarded": forwarded}})
    assert relay.register_relay_adapter()
    transport = platform_registry.create_adapter("relay", config.platforms[Platform.RELAY])._transport
    assert (transport._to_holder, transport._forwarded) == (True, bool(forwarded))
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600  # it has the key of the link
    remember(tmp_path, config.discord_holder)
    kept = json.loads((tmp_path / LAST_ANSWER_FILE).read_text())
    assert Holder(**kept) == config.discord_holder[0] and ("forwarded" in kept) is bool(forwarded)


def test_a_blank_secret_in_config_yaml_is_no_secret(load, monkeypatch):
    monkeypatch.delenv("GATEWAY_RELAY_SECRET")
    assert _connections(load({"connection": "holder", "holder": HOLDER})) == (False, False)
    path = Path(os.environ["HERMES_HOME"]) / "config.yaml"
    path.write_text(path.read_text() + 'gateway:\n  relay_secret: " "\n')
    assert _connections(load_gateway_config()) == (False, False) and discord_holder() is None
    path.write_text(path.read_text().replace('" "', '"s"'))
    assert _connections(load_gateway_config()) == (False, True) and discord_holder() is not None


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
    assert config.platforms[Platform.RELAY].enabled and not config.platforms[Platform.DISCORD].enabled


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
    assert [record.getMessage() for record in caplog.records if "cannot work" in record.getMessage()] == [
        "platforms.discord.connection is holder and cannot work, so this gateway opens NO Discord connection (a holder "
        "may have it): GATEWAY_RELAY_SECRET is not set. Mend that, or set connection: local"]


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

def _connections(config):
    """``(this gateway connects to Discord itself, it dials the holder)`` in a loaded *config*."""
    discord, through = config.platforms.get(Platform.DISCORD), config.platforms.get(Platform.RELAY)
    return bool(discord and discord.enabled), bool(through and through.enabled and through.extra["relay_url"] == URL)


def _too_many_open_files(*_args, **_kwargs):
    raise OSError(errno.EMFILE, "Too many open files")


def test_a_load_and_its_holder_come_from_one_read(load, monkeypatch):
    """The reader's P1-b: the loader's read works, the next read of config.yaml fails. The load asked the holder
    check, which read again, got nothing, and a strict load came back with Discord connecting from here."""
    load({"connection": "holder", "holder": HOLDER})
    reads = []

    def one_read(*args, **kwargs):
        if reads:
            _too_many_open_files()
        reads.append(args)
        return read_yaml_layers(*args, **kwargs)
    monkeypatch.setattr(config_loader, "read_yaml_layers", one_read)
    holder_switch._answers.clear()                               # nothing kept answers this load
    assert _connections(load_gateway_config(strict=True)) == (False, True)


def test_a_relay_switched_off_is_read_from_the_same_read_as_the_holder(load, monkeypatch):
    """Prism 864290ee2fb7: the veto of ``platforms.relay.enabled: false`` came from a read of its own. When only
    that one failed, the holder was kept as the answer and Discord stayed off with the relay off too."""
    load({"connection": "holder", "holder": HOLDER}, relay={"enabled": False})
    reads = []

    def one_read(*args, **kwargs):
        if reads:
            _too_many_open_files()
        reads.append(args)
        return read_yaml_layers(*args, **kwargs)
    monkeypatch.setenv("HOLDER_TEST_OTHER", "1")                 # the answer is read again
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", one_read)
        assert discord_holder() is None
    assert _connections(load_gateway_config()) == (False, False)


def test_the_dials_to_a_holder_stay_seconds_apart_and_a_relays_keep_their_ladder(load, monkeypatch, no_relay_registered):
    """The sixth reader's g, and the run of 12-29: after a holder restart the gateway dialled again at +0.8, +2,
    +6.2 and +18.5 s on the relay's ladder (windows doubling to 60 s), and a gateway started before its holder
    linked 111 s after the holder was up, on the watcher's 30, 60, 120 s. A holder has one gateway: both stay
    within ``HOLDER_REDIAL_MAX_S``. A relay's connector keeps both ladders."""
    from gateway.config import PlatformConfig
    from gateway.platform_registry import platform_registry
    from gateway.run import GatewayRunner

    def waits(config):
        assert relay.register_relay_adapter()
        redial = platform_registry.get("relay").adapter_factory(PlatformConfig(enabled=True))._transport._redial
        runner = GatewayRunner(config)
        start = runner._startup_retry_entry(Platform.RELAY, None, PlatformConfig(enabled=True))
        watcher = [runner._bump_reconnect_backoff(Platform.RELAY, {}, attempt, None, "refused") for attempt in range(1, 8)]
        other = runner._bump_reconnect_backoff(Platform.TELEGRAM, {}, 7, None, "refused")
        platform_registry.unregister("relay")
        return max(redial.next_delay() for _ in range(200)), redial.window(), max(watcher), other, start
    monkeypatch.setattr(GatewayRunner, "_update_platform_runtime_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(GatewayRunner, "_adapter_credential_claim", lambda *args: None)
    monkeypatch.setattr(GatewayRunner, "_adapter_listener_claim", lambda *args: None)
    import time
    longest, window, watcher, other, start = waits(load({"connection": "holder", "holder": HOLDER}))
    assert longest <= window == watcher == holder_switch.HOLDER_REDIAL_MAX_S <= 5.0 and other == 300
    assert start["next_retry"] - time.monotonic() <= holder_switch.HOLDER_REDIAL_MAX_S
    monkeypatch.setenv("GATEWAY_RELAY_URL", "wss://connector.example")
    monkeypatch.setenv("GATEWAY_RELAY_ID", "aegis")
    _longest, window, watcher, other, start = waits(load({"connection": "local"}))
    assert (window, watcher, other) == (60.0, 300, 300) and start["next_retry"] - time.monotonic() > 25


def _runner(monkeypatch, config):
    """A gateway on *config* as its start leaves it, with its adapter starts and stops recorded, not run:
    ``(runner, retired, started)``; *started* holds each platform and the relay URL registered for it by then."""
    from gateway.platform_registry import platform_registry
    from gateway.run import GatewayRunner

    runner, retired, started = GatewayRunner(config), [], []
    runner._running = True
    asyncio.run(runner._note_boot_platform_signature())

    async def retire(platform, *, replaced=False):
        retired.append(platform)

    async def hot_start(items, **_predecessors):
        entry = platform_registry.loaded_entry_any_scope("relay")
        started.extend((platform, entry and entry.adapter_factory(platform_config)._transport._url)
                       for platform, platform_config, _print in items)
    monkeypatch.setattr(runner, "_retire_primary_platform", retire)
    monkeypatch.setattr(runner, "_hot_start_primary_platforms", hot_start)
    monkeypatch.setattr(runner, "_recover_primary_plugins", lambda _home: [])
    return runner, retired, started


@pytest.fixture
def no_relay_registered():
    from gateway.platform_registry import platform_registry
    platform_registry.unregister("relay")
    yield
    platform_registry.unregister("relay")


def test_a_gateway_started_while_config_cannot_be_read_does_not_connect_and_asks_again(
        load, monkeypatch, tmp_path, no_relay_registered):
    """The reader's P1-a, with the real loader and watcher tick. A gateway behind a holder starts while config.yaml
    cannot be read: the home remembers the holder, so the bot's token does not connect it from here. A home with
    nothing to remember does connect, and the next tick re-decides with no edit to config.yaml: the relay it then
    starts is registered for the holder (Prism 27badcf27fd2: the start registered none)."""
    kept = tmp_path / holder_switch.LAST_ANSWER_FILE
    config = load({"connection": "holder", "holder": HOLDER})
    assert not kept.exists()                                     # a load writes nothing: the gateway does, off its loop
    _runner(monkeypatch, config)
    assert json.loads(kept.read_text()) == HOLDER
    holder_switch._answers.clear()                               # the next process
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        started = load_gateway_config()
    assert (started.yaml_unreadable, _connections(started)) == (True, (False, True))

    holder_switch._answers.clear()
    kept.unlink()                                                # a home that never had a good read
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        runner, retired, started = _runner(monkeypatch, load_gateway_config())
    assert _connections(runner.config) == (True, False)
    discord = runner.config.platforms[Platform.DISCORD]
    runner.adapters[Platform.DISCORD] = SimpleNamespace(config=discord)
    runner._primary_build_prints = {Platform.DISCORD: runner._primary_build_print(Platform.DISCORD, discord)}
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        asyncio.run(runner._reconcile_primary_platforms_if_changed())
    assert (retired, started) == ([], [])                        # still unreadable: nothing changes, asked again
    asyncio.run(runner._reconcile_primary_platforms_if_changed())
    assert (retired, started) == ([Platform.DISCORD], [(Platform.RELAY, _ws_dial_url(URL))])
    assert json.loads(kept.read_text()) == HOLDER
    del retired[:], started[:]
    runner.adapters.pop(Platform.DISCORD)
    asyncio.run(runner._reconcile_primary_platforms_if_changed())
    assert (retired, started) == ([], [])                        # a good read: no more asking


def test_a_start_that_can_read_neither_the_config_nor_the_kept_answer_connects_nowhere(load, monkeypatch, tmp_path):
    """Prism b70800f11a25: too many open files takes the read of ``discord_holder.json`` with the one of
    config.yaml. Nobody knows then who has the connection, and the bot's token must not answer that."""
    load({"connection": "holder", "holder": HOLDER})
    holder_switch._answers.clear()                               # the next process
    (tmp_path / holder_switch.LAST_ANSWER_FILE).mkdir()          # there, and not to be read
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        started = load_gateway_config()
        assert (_connections(started), started.discord_holder[1], discord_holder()) == ((False, False), False, None)
    assert _connections(load_gateway_config()) == (False, True)


def test_a_home_that_never_named_a_holder_connects_from_its_token_whatever_cannot_be_opened(
        load, monkeypatch, tmp_path):
    """The reader's OFF-1, first case: too many open files at a gateway's first load takes config.yaml, and the
    open of a ``discord_holder.json`` that is not there fails the same way. Such a home never named a holder: as
    before there was a switch, Discord connects from the token in ``.env``."""
    load({"require_mention": True})
    holder_switch._answers.clear()                               # the next process
    read_bytes = Path.read_bytes

    def no_descriptor(path, *args, **kwargs):
        if path.name == holder_switch.LAST_ANSWER_FILE:
            _too_many_open_files()
        return read_bytes(path, *args, **kwargs)
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        failing.setattr(Path, "read_bytes", no_descriptor)
        started = load_gateway_config()
    assert (started.yaml_unreadable, _connections(started)) == (True, (True, False))


def _ticks(runner, monkeypatch, count):
    """How many times *count* watcher ticks of *runner* load its config."""
    loads, load_strict = [], run_platform_reconcile.load_platform_config_strict

    def counted():
        loads.append(1)
        return load_strict()
    with monkeypatch.context() as counting:
        counting.setattr(run_platform_reconcile, "load_platform_config_strict", counted)
        for _tick in range(count):
            asyncio.run(runner._reconcile_primary_platforms_if_changed())
    return len(loads)


def _said(caplog, text):
    return [record.levelname for record in caplog.records if text in record.getMessage()]


def test_a_read_that_failed_is_tried_again_and_one_that_stays_broken_ever_less_often(
        load, monkeypatch, tmp_path, caplog):
    """Prism a54dabb63f42: a running gateway reads an edit while config.yaml cannot be opened. The edit's
    signature was noted as unreadable and no later tick read it: the old adapters stayed until another edit.
    The reader's OFF-1, second case: a gateway started on a config.yaml that stays broken loaded it on every
    tick. Both are read again with no edit to wait for, on the 1st, 2nd, 4th, 8th ... tick, and said once."""
    runner, _retired, _started = _runner(monkeypatch, load({"require_mention": True}))
    assert _ticks(runner, monkeypatch, 3) == 0                   # a good read: nothing to ask
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {"require_mention": False}}}))
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        assert _ticks(runner, monkeypatch, 10) == 5              # the edit's tick, then the 1st, 2nd, 4th, 8th after
    assert _said(caplog, "config.yaml cannot be read") == ["WARNING"]
    assert runner._unreadable_platform_configs
    assert _ticks(runner, monkeypatch, 8) == 1                   # the next retry reads it; then nothing to ask
    assert not runner._unreadable_platform_configs

    (tmp_path / "config.yaml").write_text("platforms: [")        # and one that is broken at the start, and stays so
    holder_switch._answers.clear()
    caplog.clear()
    runner, _retired, _started = _runner(monkeypatch, load_gateway_config())
    assert runner.config.yaml_unreadable
    assert _ticks(runner, monkeypatch, 10) == 4
    assert _said(caplog, "config.yaml cannot be read") == ["WARNING"]


@pytest.mark.parametrize("text", ["", "# nothing set yet\n"])
def test_an_empty_config_counts_as_read_and_is_not_read_again(load, monkeypatch, tmp_path, text):
    """An empty config.yaml is a read that worked and named no holder. Taken for one that failed, the watcher
    would read it again on the 1st, 2nd, 4th ... tick for as long as the gateway runs."""
    (tmp_path / "config.yaml").write_text(text)
    holder_switch._answers.clear()
    config = load_gateway_config()
    assert config.discord_holder == (None, True)
    runner, _retired, _started = _runner(monkeypatch, config)
    assert _ticks(runner, monkeypatch, 10) == 0


def test_a_config_no_load_built_names_no_holder_and_is_not_one_a_failed_read_left(monkeypatch):
    """A config made in code or from ``gateway --config <file>`` was read from no home: it says nothing of a
    holder, its Discord connects as its token says, and the watcher does not take it for a failed read."""
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.config_env import _apply_env_overrides

    config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="test-token")})
    _apply_env_overrides(config)
    assert (config.discord_holder, _connections(config)) == (None, (True, False))
    runner = SimpleNamespace(config=config)
    assert not run_platform_reconcile.GatewayPlatformReconcileMixin._primary_config_was_not_read(runner)


def test_a_config_that_stays_broken_is_read_again_every_quarter_of_an_hour(load, monkeypatch, tmp_path):
    """The gaps between two reads of a config that stays unreadable stop growing at ``_UNREAD_RETRY_MAX_TICKS``:
    a gateway behind a holder that connected by itself must not wait hours for the read that takes it back."""
    (tmp_path / "config.yaml").write_text("platforms: [")
    holder_switch._answers.clear()
    runner, _retired, _started = _runner(monkeypatch, load_gateway_config())
    most = run_platform_reconcile._UNREAD_RETRY_MAX_TICKS
    _ticks(runner, monkeypatch, 4 * most)                        # the gaps have grown as far as they do
    assert [_ticks(runner, monkeypatch, most) for _window in range(4)] == [1, 1, 1, 1]


def test_a_start_with_no_discord_settings_at_all_still_goes_through_the_holder(load, monkeypatch, tmp_path):
    """A gateway behind a holder starts while config.yaml cannot be read, and nothing else names Discord (no token
    in this ``.env``: the holder has it). The config then has no Discord block at all; the relay to the holder the
    home remembers is on all the same."""
    monkeypatch.delenv("DISCORD_BOT_TOKEN")
    _runner(monkeypatch, load({"connection": "holder", "holder": HOLDER}))  # the home remembers the holder
    holder_switch._answers.clear()                               # the next process
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        started = load_gateway_config()
    assert Platform.DISCORD not in started.platforms
    relay_config = started.platforms[Platform.RELAY]
    assert (relay_config.enabled, relay_config.extra["relay_url"]) == (True, URL)


def test_a_managed_config_that_stays_unreadable_is_said_once(load, monkeypatch, tmp_path, caplog):
    """The reader's OFF-1, second case: each of those loads logged the managed layer's failure with its traceback,
    about 2,900 times a day."""
    from hermes_cli import managed_scope

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {"require_mention": False}}}))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()
    load_managed_config = managed_scope.load_managed_config

    def unreadable(*, strict=False):
        if strict:
            raise OSError(errno.EMFILE, "Too many open files")
        return {}
    monkeypatch.setattr(managed_scope, "load_managed_config", unreadable)
    getattr(config_loader, "_managed_failure", []).clear()       # the next process
    runner, _retired, _started = _runner(monkeypatch, load({"require_mention": True}))
    assert runner.config.discord_holder == (None, False)
    assert _ticks(runner, monkeypatch, 10) == 4
    assert _said(caplog, "managed scope: failed to apply config overlay") == ["WARNING"]
    monkeypatch.setattr(managed_scope, "load_managed_config", load_managed_config)
    assert _ticks(runner, monkeypatch, 8) == 1                   # read whole at the next retry, and no more asking


def test_discord_switched_off_is_no_half_written_config(load, monkeypatch, tmp_path):
    """Prism f7b6d27cf5d2: a holder named only in the managed config.yaml, no config.yaml in the home. The
    administrator switches Discord off there, and the home having no settings of its own does not make that a
    write that has not finished."""
    from hermes_cli import managed_scope

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    for enabled, connections in ((True, (False, True)), (False, (False, False))):
        (managed / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
            "enabled": enabled, "connection": "holder", "holder": HOLDER}}}))
        managed_scope.invalidate_managed_cache()
        assert (_connections(load_gateway_config()), bool(discord_holder())) == (connections, enabled)


def test_a_managed_config_left_out_of_a_load_is_not_read_as_saying_nothing(load, monkeypatch, tmp_path):
    """Prism a1cc31054cac: the loader leaves out, with a warning, a managed config.yaml it cannot read. The holder
    named there was then decided from that load's YAML, in which it was not: Discord connected from here. Such a
    load applies the YAML of that one read (Prism 869693954844: it applied a second read's, holder block and all,
    and did not believe it)."""
    from hermes_cli import managed_scope

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
        "connection": "holder", "holder": HOLDER}}}))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()
    assert _connections(load({"require_mention": True})) == (False, True)
    load_managed_config, failures = managed_scope.load_managed_config, [OSError(errno.EMFILE, "Too many open files")]

    def unreadable_once(*, strict=False):
        if failures:
            failure = failures.pop()
            if strict:
                raise failure
            return {}
        return load_managed_config(strict=strict)
    monkeypatch.setattr(managed_scope, "load_managed_config", unreadable_once)
    monkeypatch.setenv("HOLDER_TEST_OTHER", "1")                 # nothing kept answers this load
    loaded = load_gateway_config()
    assert (_connections(loaded), loaded.discord_holder[1], failures) == ((False, True), False, [])

    holder_switch._answers.clear()                               # a home that keeps no answer: local until the next tick
    failures.append(OSError(errno.EMFILE, "Too many open files"))
    first = load_gateway_config()
    assert (_connections(first), first.discord_holder) == ((True, False), (None, False))
    assert "connection" not in first.platforms[Platform.DISCORD].extra


def test_a_load_decides_from_the_config_it_read(load, monkeypatch, tmp_path):
    """Prism 8ded9543c269: config.yaml is replaced after the load looked at what it had kept and before it reads.
    The kept answer matched the file as it was, and the load took it over the YAML in its hands."""
    load({"connection": "local", "holder": HOLDER})
    asked = holder_switch.asked

    def replaced_after(home):
        before = asked(home)
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
            "connection": "holder", "holder": HOLDER}}}))
        return before
    monkeypatch.setattr(holder_switch, "asked", replaced_after)
    assert _connections(load_gateway_config()) == (False, True)


def test_a_config_that_is_empty_or_whose_managed_part_cannot_be_read_is_no_answer(load, monkeypatch, tmp_path):
    """The reader's P2-b and the half-written file: neither says ``local``, and neither is kept as an answer."""
    from hermes_cli import managed_scope

    load({"connection": "holder", "holder": HOLDER})
    for half_written in ("", "# written by the dashboard\n"):
        (tmp_path / "config.yaml").write_text(half_written)
        assert discord_holder() == Holder(URL, "999", "aegis")
        assert _connections(load_gateway_config()) == (False, True)
    (tmp_path / "config.yaml").unlink()
    assert discord_holder() == Holder(URL, "999", "aegis")
    assert load({"connection": "local", "holder": HOLDER}).platforms[Platform.DISCORD].enabled
    assert (discord_holder(), (tmp_path / holder_switch.LAST_ANSWER_FILE).exists()) == (None, False)
    (tmp_path / "config.yaml").write_text("")                    # and an empty file after ``local`` is local
    assert discord_holder() is None

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(yaml.safe_dump({"platforms": {"discord": {
        "connection": "holder", "holder": HOLDER}}}))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()
    assert discord_holder() == Holder(URL, "999", "aegis")

    def unreadable(*, strict=False):
        if strict:
            raise OSError(errno.EMFILE, "Too many open files")
        return {}
    with monkeypatch.context() as failing:
        failing.setattr(managed_scope, "load_managed_config", unreadable)
        failing.setenv("HOLDER_TEST_OTHER", "1")                 # the answer is read again, and cannot be
        assert discord_holder() == Holder(URL, "999", "aegis")
        assert _connections(load_gateway_config()) == (False, True)
    monkeypatch.setenv("HOLDER_TEST_OTHER", "1")                 # as it was when the read failed
    assert discord_holder() == Holder(URL, "999", "aegis")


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


def test_discord_switched_off_with_a_holder_named_does_not_connect_from_the_token_at_an_unreadable_start(
        load, monkeypatch, tmp_path):
    """Prism 8e444f9384ac, the sixth reader's b: start 1 behind the holder, start 2 with ``enabled: false`` and
    the holder still named deleted the kept answer, start 3 on a config.yaml that cannot be read connected to
    Discord from the token in ``.env``, beside a holder that may still run. ``connection: local`` still does."""
    kept = tmp_path / holder_switch.LAST_ANSWER_FILE
    _runner(monkeypatch, load({"connection": "holder", "holder": HOLDER}))
    assert json.loads(kept.read_text()) == HOLDER
    off = load({"enabled": False, "connection": "holder", "holder": HOLDER})
    assert (_connections(off), discord_holder()) == ((False, False), None)
    _runner(monkeypatch, off)
    assert kept.exists()
    for _start in range(2):                                      # the next process, and the one after it
        holder_switch._answers.clear()
        with monkeypatch.context() as failing:
            failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
            started = load_gateway_config()
            assert (started.yaml_unreadable, _connections(started), discord_holder()) == (True, (False, False), None)
            _runner(monkeypatch, started)
    holder_switch._answers.clear()
    _runner(monkeypatch, load({"connection": "local", "holder": HOLDER}))
    assert not kept.exists()
    holder_switch._answers.clear()
    with monkeypatch.context() as failing:
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        assert _connections(load_gateway_config()) == (True, False)


def test_a_read_that_fails_under_a_secret_scope_before_the_answer_is_kept_stays_on_the_holder(load, monkeypatch, tmp_path):
    """Prism a8bb3091f75a, the sixth reader's b: a gateway's first load names the holder; the file that keeps it
    is written later, off the loop. A second read of the same home under a profile's secret scope, config.yaml
    half-written, found no answer for that asker and no file: "no holder", and Discord connected from here."""
    load({"connection": "holder", "holder": HOLDER})
    assert not (tmp_path / holder_switch.LAST_ANSWER_FILE).exists()
    token = set_secret_scope({"SOME_PROFILE_SECRET": "x"})
    try:
        with monkeypatch.context() as failing:
            failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
            assert discord_holder() == Holder(URL, "999", "aegis")
            assert _connections(load_gateway_config()) == (False, True)
    finally:
        reset_secret_scope(token)


@pytest.mark.parametrize("damage", ["", '{"url": "http://127.0.0.1:18840", "bot_', "not json", '{"holder": 1}', "[1, 2]",
                                    '{"url": 1, "bot_id": 2, "gateway_id": 3}', b"\x80\x81\xfe garbage"],
                         ids=["empty", "cut-short", "not-json", "other-keys", "a-list", "not-text", "not-utf-8"])
def test_a_damaged_kept_answer_is_said_and_connects_nowhere_until_a_read_writes_it_anew(
        load, monkeypatch, tmp_path, caplog, damage):
    """The sixth reader's d: read as "no holder was ever named", with no log line; with config.yaml unreadable
    too the gateway connected to Discord itself, beside the holder."""
    kept = tmp_path / holder_switch.LAST_ANSWER_FILE
    _runner(monkeypatch, load({"connection": "holder", "holder": HOLDER}))
    kept.write_bytes(damage if isinstance(damage, bytes) else damage.encode())
    holder_switch._answers.clear()
    with monkeypatch.context() as failing, caplog.at_level("ERROR", logger="gateway.relay"):
        failing.setattr(config_loader, "read_yaml_layers", _too_many_open_files)
        assert _connections(load_gateway_config()) == (False, False)
    assert [record for record in caplog.records if "is damaged" in record.getMessage() and str(kept) in record.getMessage()]
    holder_switch._answers.clear()
    _runner(monkeypatch, load({"connection": "holder", "holder": HOLDER}))
    assert json.loads(kept.read_text()) == HOLDER


@pytest.mark.parametrize("discord", [{"require_mention": True}, {"connection": "local", "holder": HOLDER}],
                         ids=["no-switch", "local"])
def test_a_gateway_with_its_own_connection_never_opens_the_kept_answer(load, monkeypatch, tmp_path, discord):
    """The reader of PR 2381, B3: a kept answer of bytes that are not UTF-8, left in a home that once named a
    holder, stopped the gateway from starting (``UnicodeDecodeError``), also with ``connection: local``: on the
    way back. A config.yaml that names no holder is the whole answer; the file is not read, and is removed."""
    kept = tmp_path / holder_switch.LAST_ANSWER_FILE
    kept.write_bytes(b"\x80\x81\xfe garbage")
    def not_read(read):
        def reads(path, *args, **kwargs):
            assert path.name != holder_switch.LAST_ANSWER_FILE, "the kept answer was opened"
            return read(path, *args, **kwargs)
        return reads
    monkeypatch.setattr(Path, "read_bytes", not_read(Path.read_bytes))
    monkeypatch.setattr(Path, "read_text", not_read(Path.read_text))
    config = load(discord)
    assert _connections(config) == (True, False) and discord_holder() is None
    _runner(monkeypatch, config)
    assert not kept.exists()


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


@pytest.mark.asyncio
async def test_a_long_reply_that_finds_no_link_is_sent_whole_when_the_link_is_back(load):
    """The reader of PR 2381, B1: a reply of 5,500 characters came due with the holder away. "not connected" was
    no error the keyed send knew, so the base sender made its plain-text fallback, the link came back while that
    waited, and the chat got "(Response formatting failed, plain text:)" and the first 3,500 characters, for
    good (3 of 4). Nothing was written by a try that found no link: it is made again, whole."""
    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter, SendResult
    from gateway.relay.holder_link import SendOnce

    load({"connection": "holder", "holder": HOLDER})
    assert discord_holder() is not None
    sent, link = [], asyncio.Event()

    class Adapter(SendOnce, BasePlatformAdapter):
        async def connect(self, *, is_reconnect=False):
            return True

        async def disconnect(self):
            pass

        async def get_chat_info(self, chat_id):
            return {}

        async def send(self, chat_id, content, reply_to=None, metadata=None):
            if not link.is_set():
                link.set()  # back while the gateway still works on this reply, as in the reader's case
                return SendResult(success=False, error="relay transport not connected")
            sent.append(content)
            return SendResult(success=True, message_id="1")

    async def wait_platform_ready(_platform, _wait_s):
        await link.wait()
    adapter = Adapter(PlatformConfig(enabled=True, typing_indicator=False), Platform.RELAY)
    adapter._transport = SimpleNamespace(wait_platform_ready=wait_platform_ready, is_platform_ready=lambda _p: link.is_set())
    reply = "word " * 1100
    result = await adapter._send_with_retry("13", reply)
    assert result.success and sent == [reply]
