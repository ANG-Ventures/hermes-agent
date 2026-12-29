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

    @pytest.mark.parametrize("url", [SECOND["base_url"], "https://openrouter.ai/api/v1"])
    @pytest.mark.parametrize("blank", ["", "  "])
    @pytest.mark.parametrize("held", [True, False])
    def test_an_alias_whose_own_key_is_blank_stops_the_turn(self, tmp_path, aliases, monkeypatch, url, blank, held):
        """The loader expands ``${VAR}`` to "", as if the row declared no key (Prism aa9659825588)."""
        monkeypatch.setenv("T1B8F_KEY", "sk-own")
        row = {"model": "adhoc-model", "provider": "openrouter", "base_url": url, "api_key": "${T1B8F_KEY}"}
        _config(first=FIRST, second=row)
        runner = _boot(tmp_path)
        _pick(runner, "second")
        assert _route(runner) == ("adhoc-model", url, "sk-own")
        if held:
            runner._session_model_overrides[KEY] = {**row, "api_key": "sk-own", "alias": "second"}
        monkeypatch.setenv("T1B8F_KEY", blank)
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="currently unavailable.*alias `second`"):
            _route(runner)
        monkeypatch.setenv("T1B8F_KEY", "sk-new")
        assert _route(runner) == ("adhoc-model", url, "sk-new")

    def test_a_blank_own_key_does_not_switch_the_turn_to_key_env(self, tmp_path, aliases, monkeypatch):
        """``api_key`` wins over ``key_env``, so a blank one stops the turn (Prism 7aee40718738)."""
        monkeypatch.setenv("T1B8F_KEY", "sk-own")
        monkeypatch.setenv("T1B8F_ALT", "sk-secondary")
        _config(second={**SECOND, "api_key": "${T1B8F_KEY}", "key_env": "T1B8F_ALT"})
        runner = _boot(tmp_path)
        _pick(runner, "second")
        assert _route(runner) == ("adhoc-model", SECOND["base_url"], "sk-own")
        monkeypatch.setenv("T1B8F_KEY", "")
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="currently unavailable.*alias `second`"):
            _route(runner)

    @pytest.mark.parametrize("top_key, nested_key, stops", [("", "${T1B8F_KEY}", True), ("${T1B8F_KEY}", "", False)])
    def test_the_row_the_turn_uses_says_whether_a_key_was_declared(
            self, tmp_path, aliases, monkeypatch, top_key, nested_key, stops):
        """Its name is in both alias tables, and the other row wins only as written (Prism 7cd0bcb08e4a)."""
        monkeypatch.setenv("T1B8F_KEY", "sk-own")
        monkeypatch.setenv("T1B8F_MODEL", "")
        row = {"model": "adhoc-model", "provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"}
        (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
            "model": {"default": "openai/gpt-4o", "provider": "openrouter",
                      "aliases": {"Second": {**row, "api_key": nested_key}}},
            "model_aliases": {"second": {**row, "model": "${T1B8F_MODEL}", "api_key": top_key}}}))
        runner = _boot(tmp_path)
        _pick(runner, "second")
        own = "sk-own" if stops else "sk-or"  # a row that declares no key runs on the provider's, on its host
        assert _route(runner) == ("adhoc-model", row["base_url"], own)
        monkeypatch.setenv("T1B8F_KEY", "")
        if not stops:
            assert _route(runner) == ("adhoc-model", row["base_url"], own)
            return
        with pytest.raises(gateway_run.SessionRouteUnavailableError, match="currently unavailable.*alias `second`"):
            _route(runner)

    @pytest.mark.parametrize("url", [SECOND["base_url"], "https://openrouter.ai/api/v1"])
    @pytest.mark.parametrize("current", ["openrouter", "anthropic"])
    def test_a_pick_of_an_alias_whose_own_key_is_blank_is_refused(self, aliases, monkeypatch, url, current):
        """Outside a pinned chat too, e.g. a CLI ``/model``: it ran on the provider's key."""
        monkeypatch.setenv("T1B8F_KEY", "")
        monkeypatch.setenv("T1B8F_ALT", "sk-secondary")
        row = {"model": "adhoc-model", "provider": "openrouter", "base_url": url}
        _config(second={**row, "api_key": "${T1B8F_KEY}", "key_env": "T1B8F_ALT"}, keyless=row)

        def pick(name):
            return switch_model(name, current, "openai/gpt-4o", current_base_url="https://openrouter.ai/api/v1",
                                current_api_key="sk-or", probe_catalog=False)
        res = pick("second")
        assert not res.success and "`second`" in res.error_message and not res.api_key
        assert pick("keyless").success  # declares no key: as before
        monkeypatch.setenv("T1B8F_KEY", "sk-own")
        assert pick("second").api_key == "sk-own"

    def test_an_alias_whose_key_field_is_written_blank_declares_none(self, tmp_path, aliases):
        _config(second={**SECOND, "base_url": "http://127.0.0.1:9/v1", "api_key": ""})
        runner = _boot(tmp_path)
        _pick(runner, "second")
        assert _route(runner) == ("adhoc-model", "http://127.0.0.1:9/v1", "no-key-required")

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
    # Each turn reloads the launch home's .env; that home is the one the process had when gateway.run was imported.
    monkeypatch.setattr(gateway_run, "_hermes_home", get_hermes_home())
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


class _Resolved(Exception):
    """The route a turn would build its agent on."""


def _durable_turn(monkeypatch, runner, adapter, **settings):
    """The turn runner's own body for an API admission, up to the agent build: its route, or its failed result."""
    from gateway.config import Platform
    from gateway.run_turn_runner import TurnRunner
    runner._provider_routing = {}
    runner._resolve_session_reasoning_config = lambda **_: None
    runner._resolve_session_service_tier = lambda **_: None

    def built(_message, model, runtime, **_):
        raise _Resolved(model, runtime)
    runner._resolve_turn_agent_config = built
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    source = SimpleNamespace(platform=Platform.API_SERVER, chat_id="api-1", user_id="u", user_id_alt=None, user_name=None,
                             chat_name=None, chat_type="dm", thread_id=None, profile=None)
    turn._ctx = SimpleNamespace(source=source, session_key="agent:main:api_server:dm:api-1", session_id="api-1",
                                user_config={}, message="hi", inbound_message_id=None, enabled_toolsets=[])
    turn._combined_ephemeral_prompt = lambda: None
    turn._session_is_persistent = lambda: False
    turn._setup_stream_consumer = lambda _platform: (None, None, None, False)
    monkeypatch.setattr(adapter, "_resolve_provider_runtime", lambda *_, **__: None)
    token = api_execution.set({"adapter": adapter, "settings": settings})
    try:
        return turn._run_sync_scoped()
    except _Resolved as route:
        return route.args
    finally:
        api_execution.reset(token)


def _broken_default(*_):
    raise RuntimeError("the default login is broken")


@pytest.mark.parametrize("pinned, settings, runs", [
    (CHOSEN, {"gateway_session_key": KEY}, True),
    (CHOSEN, {}, False),  # no chat key
    (None, {"gateway_session_key": KEY}, False),  # cleared
    ("no row", {"gateway_session_key": KEY}, False),
])
def test_a_broken_default_login_stops_only_a_turn_that_needs_it(api, monkeypatch, pinned, settings, runs):
    """Prism 8f3cb51c0e23: the chat's own messaging turn never needed the default's login either."""
    adapter, boot = api
    runner = boot(pinned)

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", _broken_default)
    got = _durable_turn(monkeypatch, runner, adapter, **settings)
    if runs:
        assert (got[0], got[1]["base_url"], got[1]["api_key"]) == ("chosen", "https://lane/v1", "live")
    else:
        assert got["failed"] and got["api_calls"] == 0 and "default login is broken" in got["error"]


def test_a_choice_that_cannot_run_is_reported_ahead_of_a_broken_default(api, monkeypatch):
    adapter, boot = api
    runner = boot(CHOSEN)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", _broken_default)
    monkeypatch.setattr(gateway_run.GatewayRunner, "_reresolve_model_override_credentials", lambda *_: None)
    got = _durable_turn(monkeypatch, runner, adapter, gateway_session_key=KEY)
    assert got["failed"] and "openrouter/chosen` is currently unavailable" in got["final_response"]


BETA_KEY = "agent:beta:discord:c1:c1"


@pytest.mark.parametrize("path", ["direct", "durable"])
@pytest.mark.parametrize("home, multiplex, key, expected", [
    ("alpha", True, BETA_KEY, "refused"),
    ("alpha", True, KEY, "refused"),  # ``agent:main`` is the default profile's
    ("", True, BETA_KEY, "refused"),
    ("beta", True, BETA_KEY, "beta-model"),
    ("", True, KEY, "chosen"),
    ("alpha", True, "my-memory-scope", "global-model"),  # names no profile
    ("alpha", False, KEY, "chosen"),  # one profile served: its keys are ``agent:main`` whatever its name
])
def test_an_api_request_runs_no_other_profiles_choice(api, monkeypatch, path, home, multiplex, key, expected):
    """Prism 8d1b4b0be1e7: one runner holds the picks of every profile a multiplexed gateway serves."""
    from gateway.config import GatewayConfig
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    adapter, boot = api
    runner = boot(CHOSEN)
    runner.config = GatewayConfig(multiplex_profiles=multiplex)
    runner._session_model_overrides[BETA_KEY] = {
        "model": "beta-model", "provider": "openrouter", "api_key": "sk-beta", "base_url": "https://beta.example/v1"}
    monkeypatch.setattr(adapter, "_resolve_provider_runtime", lambda *_, **__: None)
    root = get_hermes_home()
    scope = root / "profiles" / home if home else root
    scope.mkdir(parents=True, exist_ok=True)
    owner = "beta" if key == BETA_KEY else "default"
    if expected == "refused":
        monkeypatch.setattr(runner.session_store, "entry_for", lambda _key: pytest.fail("read another profile's state"))
    token = set_hermes_home_override(scope)

    def run():
        if path == "durable":
            return _api_turn(adapter, gateway_session_key=key)[0]
        built = {}
        monkeypatch.setattr("run_agent.AIAgent", lambda **kw: built.update(kw) or SimpleNamespace())
        monkeypatch.setattr(adapter, "_ensure_store", lambda: None)
        adapter._create_agent(session_id="api-1", gateway_session_key=key)
        return built["model"]
    try:
        if expected != "refused":
            assert run() == expected
            return
        with pytest.raises(_ProviderAuthResolutionError, match=f"chat of profile `{owner}`") as refused:
            run()
        assert isinstance(refused.value.__cause__, gateway_run.SessionRouteUnavailableError)  # sent as written
    finally:
        reset_hermes_home_override(token)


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
