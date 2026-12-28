"""``channel_overrides`` can fix a channel's models: its own ``fallback_providers`` replaces the root chain and
``pin`` refuses ``/model``. A Discord forum post inherits both from its forum."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import gateway.run as gateway_run
from gateway.channel_pin import declares_fallback, fallback_chain_for_source, pick_refusal
from gateway.config import ChannelOverride, Platform, load_gateway_config
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from gateway.session_execution import GatewaySessionAgentMixin
from hermes_cli.auth import AuthError

FORUM, POST = "900", "901"
ROOT_CHAIN = [{"provider": "root-lane", "model": "flagship"}]
OWN_CHAIN = [{"provider": "dead-lane", "model": "opus"}, {"provider": "own-lane", "model": "sol"}]


def _post(chat_id=POST, parent=FORUM):
    return SessionSource(platform=Platform.DISCORD, chat_id=chat_id, thread_id=chat_id, parent_chat_id=parent,
                         chat_type="thread", user_id="u1")


@pytest.fixture
def make_runner(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)

    def make(**override):
        (tmp_path / "config.yaml").write_text(json.dumps({
            "model": {"default": "flagship", "provider": "root-primary"}, "fallback_providers": ROOT_CHAIN,
            "platforms": {"discord": {"enabled": True, "channel_overrides": {FORUM: override}}}}), encoding="utf-8")
        runner = object.__new__(GatewayRunner)
        runner.config = load_gateway_config()
        runner.session_store = SessionStore(tmp_path / "sessions", runner.config)
        runner._fallback_model = None
        return runner
    return make


@pytest.fixture
def lanes(monkeypatch):
    """Only the lanes in ``up`` have a login; every resolution is recorded."""
    state = SimpleNamespace(up={"root-lane", "own-lane"}, asked=[])

    def resolve(requested=None, target_model=None, **_kw):
        name = requested or "root-primary"
        state.asked.append(name)
        if name not in state.up:
            raise AuthError(f"{name} is down", provider=name, code="missing_credentials")
        return {"provider": name, "requested_provider": name, "api_key": "test-login-0123456789", "api_mode": "chat_completions",
                "base_url": f"http://{name}.test/v1"}
    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    return state


@pytest.mark.parametrize("override", [
    {"model": "opus", "provider": "channel-lane"},
    {"model": "opus"},  # the root provider serves it, on the channel's chain
])
def test_failed_primary_uses_only_the_channels_chain(make_runner, lanes, override):
    runner = make_runner(**override, fallback_providers=OWN_CHAIN)
    model, runtime = runner._resolve_session_agent_runtime(source=_post())
    assert (model, runtime["provider"]) == ("sol", "own-lane")
    assert "root-lane" not in lanes.asked
    # The chain the turn's agent carries for a failure mid-turn.
    assert fallback_chain_for_source(runner, _post()) == OWN_CHAIN
    # Another channel keeps the root chain.
    assert fallback_chain_for_source(runner, _post("77", "76")) == ROOT_CHAIN


def test_healthy_primary_runs_whatever_the_root_lanes_do(make_runner, lanes):
    runner = make_runner(model="opus", provider="channel-lane", fallback_providers=OWN_CHAIN)
    lanes.up = {"channel-lane"}
    model, runtime = runner._resolve_session_agent_runtime(source=_post())
    assert (model, runtime["provider"]) == ("opus", "channel-lane")


def test_the_turns_agent_carries_the_channels_chain_fresh_and_reused(make_runner):
    """A cached agent's chain is refreshed on every turn; both paths must take the channel's."""
    runner = make_runner(model="opus", provider="channel-lane", fallback_providers=OWN_CHAIN)
    runner._prefill_messages, runner._stamp_idle_policy = None, lambda *_a: None
    agent = SimpleNamespace(_fallback_activated=False, context_compressor=None)
    built = []
    turn = object.__new__(GatewaySessionAgentMixin)
    turn._runner = runner
    turn._ctx = MagicMock(source=_post(), session_key="k", user_config={},
                          AIAgent=lambda **kw: built.append(kw) or agent)
    turn._skip_context_files = lambda _platform: False
    turn._cached_sid_is_dead = lambda *_a: (None, False)
    turn._current_message_count = lambda: 0
    route = {"model": "opus", "runtime": {}}
    for reused in (False, True):
        turn._lookup_cached_agent = lambda *_a, found=SimpleNamespace(
            agent=agent if reused else None, reused=reused, evicted=None): found
        with patch("gateway.session_execution.turn_abandoned", return_value=False), \
                patch("gateway.session_execution.turn_device", return_value=None):
            turn._resolve_turn_agent(route, "discord", "", 5, None, {})
    assert [kw["fallback_model"] for kw in built] == [OWN_CHAIN]
    assert agent._fallback_chain == OWN_CHAIN


def test_a_config_edit_reaches_the_next_turn_without_a_restart(make_runner, lanes):
    from gateway.run_platform_reconcile import publish_runner_owned_settings
    runner = make_runner(model="old", provider="own-lane")
    live = runner.config
    assert runner._resolve_session_agent_runtime(source=_post())[0] == "old"
    edited = make_runner(model="new", provider="own-lane", fallback_providers=OWN_CHAIN).config
    publish_runner_owned_settings(live.platforms, edited.platforms)  # what the 30 s config watcher runs
    assert runner._resolve_session_agent_runtime(source=_post())[0] == "new"
    assert fallback_chain_for_source(runner, _post()) == OWN_CHAIN


@pytest.mark.parametrize("declared", [[], "root-lane", [{"provider": "own-lane"}]])
def test_a_chain_without_usable_rungs_never_becomes_the_root_chain(make_runner, declared):
    runner = make_runner(model="opus", provider="channel-lane", fallback_providers=declared)
    assert fallback_chain_for_source(runner, _post()) is None


def test_a_mapping_typed_without_its_dash_means_no_fallback():
    override = ChannelOverride.from_dict({"model": "opus", "fallback_providers": OWN_CHAIN[1]})
    assert override.fallback_providers == [] and declares_fallback(override) is True


@pytest.mark.parametrize("pin", [True, None])
def test_pin_ignores_a_stored_pick_and_keeps_it(make_runner, lanes, monkeypatch, pin):
    runner = make_runner(model="opus", provider="channel-lane", pin=pin)
    lanes.up |= {"root-primary", "channel-lane", "picked-lane"}
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials", lambda identity: {
        **identity, "api_key": "k", "base_url": "http://picked-lane.test/v1"}, raising=False)
    key = runner.session_store.get_or_create_session(_post()).session_key
    runner.session_store.set_model_override(key, {"model": "flagship", "provider": "picked-lane"})
    for _ in range(2):  # the second turn finds nothing the first one loaded
        model, runtime = runner._resolve_session_agent_runtime(source=_post(), session_key=key)
        assert (model, runtime["provider"]) == (("opus", "channel-lane") if pin else ("flagship", "picked-lane"))
    assert runner.session_store.get_model_override(key)["model"] == "flagship"


@pytest.mark.parametrize("pin", [True, None])
def test_a_pinned_channels_agent_outlives_its_turn_despite_a_stored_pick(make_runner, monkeypatch, pin):
    """The turn ran the channel's model, not the pick, so the after-turn check must not read it as a fallback."""
    runner = make_runner(model="opus", provider="own-lane", pin=pin)
    key = runner.session_store.get_or_create_session(_post()).session_key
    runner.session_store.set_model_override(key, {"model": "flagship", "provider": "own-lane"})
    evicted = []
    monkeypatch.setattr(runner, "_evict_cached_agent", evicted.append, raising=False)
    ran = "opus" if pin else "flagship"
    for model, expected in ((ran, []), ("sol", [key])):  # the route's own model, then a real fallback
        agent = SimpleNamespace(model=model, provider="own-lane", _primary_runtime={"provider": "own-lane"})
        runner._run_agent_evict_on_fallback(SimpleNamespace(
            session_key=key, source=_post(), agent_holder=[agent], result_holder=[{"failed": False}]))
        assert evicted == expected


def test_a_managed_oauth_route_never_looks_the_channel_up(make_runner, monkeypatch):
    """Loaded or read back after a restart, it outranks the channel: no pin, no channel chain, no lookup."""
    host = "https://chatgpt.com/backend-api/codex"
    login = {"provider": "openai-codex", "api_key": "fresh-login", "base_url": host, "api_mode": "codex_responses",
             "credential_pool": None}
    runner = make_runner(model="opus", provider="channel-lane", pin=True, fallback_providers=OWN_CHAIN)
    monkeypatch.setattr(runner, "_reresolve_model_override_credentials", lambda identity: {**login, **identity}, raising=False)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", lambda *_a, **_k: dict(login))
    key = runner.session_store.get_or_create_session(_post()).session_key
    runner.session_store.set_model_override(key, {"model": "picked", "provider": "openai-codex"})
    # The configured-route reader names the route the turn runs.
    assert runner._resolve_configured_session_route_identity(source=_post())[:2] == ("picked", "openai-codex")
    monkeypatch.setattr(gateway_run, "_get_channel_override", lambda *_a, **_k: pytest.fail("the channel was looked up"))
    for _ in range(2):  # cold, then loaded
        model, runtime = runner._resolve_session_agent_runtime(source=_post(), session_key=key)
        assert (model, runtime["provider"]) == ("picked", "openai-codex")
        assert fallback_chain_for_source(runner, _post(), key) == ROOT_CHAIN


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/model flagship", "/model flagship --once", "/model flagship --global", "/model"])
async def test_model_pick_in_a_pinned_channel_is_refused(make_runner, monkeypatch, text):
    runner = make_runner(model="opus", provider="channel-lane", pin=True)
    monkeypatch.setattr("hermes_cli.model_switch.switch_model", lambda **_kw: pytest.fail("a switch was resolved"))
    reply = await runner._handle_model_command(
        MessageEvent(text=text, message_type=MessageType.COMMAND, source=_post()))
    assert "channel-lane/opus" in reply and "\n" not in reply
    assert not dict(runner._session_model_overrides)


@pytest.mark.asyncio
async def test_other_ways_to_pick_a_model_are_refused_too(make_runner):
    runner = make_runner(model="opus", provider="channel-lane", pin=True)
    event = MessageEvent(text="/moa hi", message_type=MessageType.COMMAND, source=_post())
    handled, reply = await runner._hm_cmd_moa(event, event.source, "k")
    assert handled and "channel-lane/opus" in reply
    result, error = await runner._perform_model_switch(SimpleNamespace(), "flagship", "root-lane", _post())
    assert result is None and "channel-lane/opus" in error
    key = runner.session_store.get_or_create_session(_post()).session_key
    assert "channel-lane/opus" in runner._preview_agent_model_switch(key, "flagship")[1]
    assert pick_refusal(runner, _post("77", "76")) is None


def test_override_fields_round_trip():
    raw = {"model": "opus", "pin": True, "fallback_providers": OWN_CHAIN}
    assert ChannelOverride.from_dict(raw).to_dict() == raw
    assert ChannelOverride.from_dict({"model": "opus", "pin": False}).to_dict() == {"model": "opus"}
