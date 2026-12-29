"""t_a7770d35: a pinned ``/model`` choice names the alias whose endpoint it runs on, so a restart runs that endpoint or
stops the turn; and an API request that names a chat runs the chat's choice, or fails when it cannot run."""

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
import yaml

import gateway.run as gateway_run
from gateway.chat_model_pins import ChatModelPins
from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter, _ProviderAuthResolutionError
from gateway.platforms.api_server_request_options import resolve_agent_runtime
from gateway.session_api_turn import api_execution, prepare_api_runtime
from tests.gateway.test_model_pin_single_store import CHAT, CHOSEN, KEY, _boot, _pin
from hermes_cli.model_switch import switch_model
from hermes_constants import get_hermes_home

FIRST = {"model": "adhoc-model", "provider": "openrouter", "base_url": "https://first.example/v1", "api_key": "sk-first"}
SECOND = {**FIRST, "base_url": "https://second.example/v1", "api_key": "sk-second"}
DEFAULT = {"provider": "default", "api_key": "k", "base_url": "https://default/v1", "credential_pool": "default-pool"}
LANE = {**CHOSEN, "api_key": "live", "base_url": "https://lane/v1"}


def _config(**aliases):
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(
        {"model": {"default": "openai/gpt-4o", "provider": "openrouter"}, "model_aliases": aliases}))


@pytest.fixture
def aliases(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    _config(first=FIRST, second=SECOND)


def _pick(runner, name):
    """What ``/model <name>`` pins (``_record_model_switch``)."""
    res = switch_model(name, "openrouter", "openai/gpt-4o", probe_catalog=False)
    assert res.success, res.error_message
    runner._set_session_model_override(KEY, {
        "model": res.new_model, "provider": res.target_provider, "api_key": res.api_key, "base_url": res.base_url,
        "api_mode": res.api_mode, "owns_credentials": res.alias_endpoint_applied,
        "alias": res.resolved_via_alias if res.alias_endpoint_applied else "",
        "request_overrides": dict(res.request_overrides or {}), "capabilities": dict(res.runtime_capabilities or {})})


def _route(runner):
    model, runtime = runner._resolve_session_agent_runtime(session_key=KEY)[:2]
    return model, runtime["base_url"], runtime["api_key"]


class TestAliasEndpoint:
    @pytest.mark.parametrize("name, row", [("first", FIRST), ("second", SECOND)])
    def test_a_restart_runs_the_alias_that_was_picked(self, tmp_path, aliases, name, row):
        runner = _boot(tmp_path)
        _pick(runner, name)
        expected = ("adhoc-model", row["base_url"], row["api_key"])
        assert _route(runner) == expected
        assert runner._held_model_override(KEY) is None  # the pin rebuilds it: nothing is kept in memory
        assert _route(_boot(tmp_path)) == expected

    def test_the_pin_holds_the_alias_name_and_no_url_or_key(self, tmp_path, aliases):
        _pick(_boot(tmp_path), "second")
        assert _pin(tmp_path)[1]["alias"] == "second"
        with closing(sqlite3.connect(tmp_path / "chat-model-pins.sqlite3")) as conn:
            stored = conn.execute("SELECT identity FROM chat_model_pins").fetchone()[0]
        assert "example" not in stored and "sk-" not in stored

    @pytest.mark.parametrize("second", [
        None, {**SECOND, "base_url": ""}, {**SECOND, "model": "another-model"}, {**SECOND, "provider": "anthropic"}])
    def test_an_alias_that_no_longer_means_the_pick_stops_the_turn(self, tmp_path, aliases, second):
        _pick(_boot(tmp_path), "second")
        _config(first=FIRST, **({"second": second} if second else {}))
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="currently unavailable.*alias `second`"):
            _route(_boot(tmp_path))
        assert _pin(tmp_path)[1]["model"] == "adhoc-model"

    @pytest.mark.parametrize("held", [True, False])
    def test_a_deleted_alias_named_like_its_model_does_not_run_another_alias(self, tmp_path, aliases, held):
        """``switch_model`` also finds an alias by its model id (Prism 386f7c69104f)."""
        _config(first=FIRST, **{"adhoc-model": SECOND})
        runner = _boot(tmp_path)
        _pick(runner, "adhoc-model")
        assert _route(runner)[1] == SECOND["base_url"]
        if held:
            runner._session_model_overrides[KEY] = {**SECOND, "alias": "adhoc-model"}
        _config(first=FIRST)
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="alias `adhoc-model`"):
            _route(runner)

    @pytest.mark.parametrize("url", [SECOND["base_url"], "https://openrouter.ai/api/v1"])
    @pytest.mark.parametrize("key", [{"key_env": "TA777_KEY"}, {"api_key": "${TA777_KEY}"}])
    def test_an_alias_whose_own_key_is_gone_stops_the_turn(self, tmp_path, aliases, monkeypatch, url, key):
        """No request without the key, nor with the provider's key on a shared host (Prism dd2c99c12bdc)."""
        monkeypatch.setenv("TA777_KEY", "sk-own")
        _config(first=FIRST, second={"model": "adhoc-model", "provider": "openrouter", "base_url": url, **key})
        runner = _boot(tmp_path)
        _pick(runner, "second")
        assert _route(runner) == ("adhoc-model", url, "sk-own")
        monkeypatch.delenv("TA777_KEY")
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="alias `second`.*its key"):
            _route(runner)

    def test_an_alias_that_declares_no_key_runs_without_one(self, tmp_path, aliases):
        _config(second={"model": "adhoc-model", "provider": "openrouter", "base_url": "http://127.0.0.1:9/v1"})
        runner = _boot(tmp_path)
        _pick(runner, "second")
        assert _route(runner) == ("adhoc-model", "http://127.0.0.1:9/v1", "no-key-required")

    def test_another_process_moving_the_chat_to_the_other_alias_reaches_a_held_pick(self, tmp_path, aliases):
        runner = _boot(tmp_path)
        _pick(runner, "first")
        runner._session_model_overrides[KEY] = {**FIRST, "alias": "first"}  # held
        ChatModelPins(tmp_path).set(*CHAT, {**SECOND, "alias": "second"})
        assert _route(runner)[1] == SECOND["base_url"]

    @pytest.mark.parametrize("pinned", [True, False])
    def test_a_held_pick_follows_its_alias(self, tmp_path, aliases, pinned):
        """A pick held for a setting only the live catalog gave (Prism b061fafb303d)."""
        runner = _boot(tmp_path)
        if pinned:
            _pick(runner, "second")
        held = {**SECOND, "alias": "second", "api_mode": "chat_completions", "request_overrides": {"live": 1}}
        runner._session_model_overrides[KEY] = held
        assert _route(runner) == ("adhoc-model", SECOND["base_url"], "sk-second")
        assert runner._session_model_choice(KEY)["request_overrides"] == {"live": 1}  # same endpoint: kept
        _config(first=FIRST, second={**SECOND, "base_url": "https://moved.example/v1", "api_key": "sk-moved"})
        assert _route(runner) == ("adhoc-model", "https://moved.example/v1", "sk-moved")
        choice = runner._session_model_choice(KEY)
        assert (choice["base_url"], choice["request_overrides"]) == ("https://moved.example/v1", {})
        _config(first=FIRST)
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="alias `second`"):
            _route(runner)
        assert runner._session_model_choice(KEY)["base_url"] == ""

    def test_a_pin_without_the_field_rebuilds_as_before(self, tmp_path, aliases):
        ChatModelPins(tmp_path).set(*CHAT, {"model": "adhoc-model", "provider": "openrouter"})
        assert _route(_boot(tmp_path))[1] == FIRST["base_url"]

    def test_the_cli_pin_names_the_alias(self, aliases):
        from hermes_cli.subcommands.model import set_chat_model
        set_chat_model(SimpleNamespace(chat="discord:c1", chat_model="second", clear=False, provider=None))
        assert _pin(get_hermes_home() / "sessions")[1]["alias"] == "second"


@pytest.fixture
def api(tmp_path, monkeypatch):
    """``(adapter, boot(pinned))``: an API server beside a gateway whose chat is pinned as given."""
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda *_: dict(DEFAULT))
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda *_: "global-model")
    monkeypatch.setattr(gateway_run, "_credential_pool_for_provider", lambda *_: None)
    monkeypatch.setattr(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", lambda *_: dict(LANE))

    def boot(pinned="no row"):
        if pinned != "no row":
            ChatModelPins(tmp_path).set(*CHAT, pinned)
        runner = _boot(tmp_path)
        monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
        return runner
    return APIServerAdapter(PlatformConfig(enabled=True)), boot


def _unreadable(tmp_path):
    (tmp_path / "chat-model-pins.sqlite3").write_bytes(b"not a database" * 100)


def _malformed(tmp_path):
    with closing(sqlite3.connect(tmp_path / "chat-model-pins.sqlite3")) as conn, conn:
        conn.execute("UPDATE chat_model_pins SET identity = ?", (json.dumps({"model": "chosen"}),))


@pytest.mark.parametrize("fault", ["unreadable", "malformed", "no credentials"])
def test_an_api_request_on_a_choice_that_cannot_run_is_refused(tmp_path, monkeypatch, api, fault):
    adapter, boot = api
    runner = boot(CHOSEN)
    if fault == "no credentials":
        monkeypatch.setattr(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", lambda *_: None)
    else:
        {"unreadable": _unreadable, "malformed": _malformed}[fault](tmp_path)
    with pytest.raises(gateway_run.SessionRouteUnavailableError):
        runner._resolve_session_agent_runtime(session_key=KEY)  # the chat's own turn
    with pytest.raises(_ProviderAuthResolutionError):
        resolve_agent_runtime(adapter, session_id="api-1", gateway_session_key=KEY, requested_model="asked",
                              requested_provider=None, route=None)
    # The door's route check has no refusal of its own for it: the run reports the provider error.
    assert adapter._request_route_conflict_error(
        session_id="api-1", gateway_session_key=KEY, requested_model="fast", requested_provider="other",
        route={"provider": "mine"}) is None


def _api_turn(adapter, **settings):
    token = api_execution.set({"adapter": adapter, "settings": settings})
    try:
        return prepare_api_runtime("global-model", dict(DEFAULT))
    finally:
        api_execution.reset(token)


@pytest.mark.parametrize("pinned, settings, expected", [
    (CHOSEN, {"gateway_session_key": KEY}, ("chosen", "https://lane/v1", None)),
    (None, {"gateway_session_key": KEY}, ("global-model", "https://default/v1", "default-pool")),
    ("no row", {"gateway_session_key": KEY}, ("global-model", "https://default/v1", "default-pool")),
    (CHOSEN, {}, ("global-model", "https://default/v1", "default-pool")),
])
def test_an_api_turn_that_names_a_chats_key_runs_its_choice(api, monkeypatch, pinned, settings, expected):
    adapter, boot = api
    boot(pinned)
    monkeypatch.setattr(adapter, "_resolve_provider_runtime", lambda *_, **__: None)
    model, runtime = _api_turn(adapter, **settings)
    # The default provider's key pool must not follow the turn to the chat's endpoint.
    assert (model, runtime["base_url"], runtime["credential_pool"]) == expected


def test_an_api_turn_in_a_pinned_channel_does_not_run_the_stored_pick(api, monkeypatch):
    adapter, boot = api
    runner = boot(CHOSEN)
    monkeypatch.setattr("gateway.channel_pin.ignores_pick", lambda r, _source, key: r is runner and key == KEY)
    assert _api_turn(adapter, gateway_session_key=KEY)[0] == "global-model"


def test_an_offline_rename_moves_the_pins_of_a_configured_sessions_dir(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session
    from hermes_cli.profile_identity import _migrate_profile_identity
    home, elsewhere = get_hermes_home(), tmp_path / "elsewhere"
    (home / "gateway.json").write_text(json.dumps({"sessions_dir": str(elsewhere)}))
    db = open_persistence(profile_scope(home=home))
    seed_session(db, "s1", "telegram")
    db.close()
    pins = ChatModelPins(elsewhere)
    pins.set("old", "telegram", "7", CHOSEN)
    assert _migrate_profile_identity("old", "new", False)
    assert pins.get("new", "telegram", "7") == (True, CHOSEN)
