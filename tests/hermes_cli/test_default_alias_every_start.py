"""t_4943c90a: ``model.default`` naming an alias without an endpoint asks one provider for one model on every start kind."""
import json
import os
import types

import pytest

from tests.hermes_cli.test_saved_alias_callers import ENTRY, _curator, _fallback_entry, _job, _pinned, _tui_launch
from tests.hermes_cli.test_saved_alias_route import (  # noqa: F401 - _home is the autouse fixture
    ALIAS_URL, OTHER_URL, VENDOR_URL, _chat, _cli, _home, _loaded, _session, _tui, _write)
from hermes_constants import get_hermes_home

DEEPSEEK, ANTHROPIC = "https://api.deepseek.com/v1", "https://api.anthropic.com"
DS = ("deepseek-chat", DEEPSEEK, "sk-deepseek")
CLAUDE = ("claude-sonnet-4", ANTHROPIC, "sk-ant-api-vendor")
BOX = {"box": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-vendor")
    for name in ("ANTHROPIC_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "HERMES_INFERENCE_PROVIDER"):
        monkeypatch.delenv(name, raising=False)


def _cron(_monkeypatch): return _job()


def _subagent(_monkeypatch):
    """A child that runs as another profile."""
    from agent.subagents.routes import _profile_model_request
    from hermes_cli.runtime_provider import resolve_runtime_provider
    request = _profile_model_request(_loaded())
    runtime = resolve_runtime_provider(**request)
    return request["target_model"], runtime["base_url"], runtime["api_key"]


EVERY_START = [_cli, _session, _chat, _tui, _cron, _pinned, _curator, _subagent]
STARTS = pytest.mark.parametrize("start", EVERY_START)


def _route(start, monkeypatch):
    model, url, key = start(monkeypatch)
    return model, url.rstrip("/"), key


@STARTS
@pytest.mark.parametrize("section, row", [
    ("model_aliases", {"model": "deepseek-chat", "provider": "deepseek"}),
    ("model.aliases", {"model": "deepseek-chat", "provider": "deepseek"}),
    ("model.aliases", "deepseek/deepseek-chat")])
@pytest.mark.parametrize("block", [
    {"provider": "openrouter"}, {},
    {"provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}", "api_mode": "anthropic_messages"}])
def test_an_alias_that_names_its_provider_runs_there(monkeypatch, start, section, row, block):
    model = {"default": "ds", **block, **({"aliases": {"ds": row}} if section == "model.aliases" else {})}
    _write(model, {"ds": row} if section == "model_aliases" else {"unrelated": {"model": "x", "provider": "openrouter"}})
    assert _route(start, monkeypatch) == DS


@STARTS
@pytest.mark.parametrize("providers", [{}, ENTRY])
@pytest.mark.parametrize("row", [{"model": "claude-sonnet-4"}, {"model": "claude-sonnet-4", "provider": ""}])
def test_an_alias_that_names_no_provider_stays_on_the_configured_one(monkeypatch, start, providers, row):
    _write({"default": "short", "provider": "anthropic"}, {"short": row}, providers=providers)
    assert _route(start, monkeypatch) == CLAUDE


@STARTS
def test_a_string_alias_without_a_provider_stays_on_the_configured_one(monkeypatch, start):
    _write({"default": "short", "provider": "anthropic", "aliases": {"short": "claude-sonnet-4"}})
    assert _route(start, monkeypatch) == CLAUDE


@STARTS
@pytest.mark.parametrize("providers, route", [({}, CLAUDE), (ENTRY, ("claude-sonnet-4", OTHER_URL, "sk-other"))])
def test_an_alias_on_custom_runs_on_the_entry_of_that_name_or_not_at_all(monkeypatch, start, providers, route):
    _write({"default": "short", "provider": "anthropic"}, {"short": {"model": "claude-sonnet-4", "provider": "custom"}},
           providers=providers)
    assert _route(start, monkeypatch) == route


@STARTS
def test_a_renamed_model_keeps_the_configured_endpoint_and_key(monkeypatch, start):
    _write({"default": "short", "provider": "custom", "base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"},
           {"short": {"model": "long-id"}})
    assert _route(start, monkeypatch) == ("long-id", OTHER_URL, "sk-other")


RENAMES = pytest.mark.parametrize("section, row", [
    ("model_aliases", {"model": "long-id"}), ("model_aliases", {"model": "long-id", "provider": ""}),
    ("model.aliases", {"model": "long-id"}), ("model.aliases", "long-id")])


def _write_default(section, row, block, **sections):
    """A profile whose default is the alias ``short``."""
    nested = section == "model.aliases"
    _write({"default": "short", **block, **({"aliases": {"short": row}} if nested else {})},
           {"unrelated": {"model": "x", "provider": "openrouter"}} if nested else {"short": row}, **sections)


@STARTS
@RENAMES
def test_a_renamed_model_does_not_start_on_the_entry_named_custom(monkeypatch, start, section, row):
    """The prompt and the key stay with the host the model block names, as they do for the plain model id."""
    block = {"provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}
    _write({**block, "default": "long-id"}, providers=ENTRY)
    assert _route(start, monkeypatch) == ("long-id", ALIAS_URL, "sk-own")
    _write_default(section, row, block, providers=ENTRY)
    assert _route(start, monkeypatch) == ("long-id", ALIAS_URL, "sk-own")


def test_a_fallbacks_own_key_stays_with_the_entry_named_custom(monkeypatch):
    """The entry's extra fields too; a key typed at launch goes to the block's host instead."""
    _write_default("model_aliases", {"model": "long-id"},
                   {"provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}, providers=ENTRY)
    assert _fallback_entry({"provider": "custom", "model": "long-id", "api_key": "sk-entry"}) == (OTHER_URL, "sk-entry")
    assert _cli(monkeypatch, api_key="sk-typed") == ("long-id", ALIAS_URL, "sk-typed")
    assert _session(monkeypatch, api_key="sk-typed")[1:] == (ALIAS_URL, "sk-typed")


@STARTS
@pytest.mark.parametrize("default", ["short", "slot-a"])
def test_a_slot_does_not_start_on_the_entry_named_custom(monkeypatch, start, default):
    from hermes_cli import model_registry
    monkeypatch.setattr(model_registry, "slot_view", lambda: {"slot-a": "long-id"})
    _write({"default": default, "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"},
           {"short": {"model": "slot-a"}}, providers=ENTRY)
    assert _route(start, monkeypatch)[1:] == (ALIAS_URL, "sk-own")


def _agent(**route):
    from run_agent import AIAgent
    return AIAgent(quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], **route)


@pytest.mark.parametrize("start", [_chat, _tui, _cron])
@RENAMES
def test_a_renamed_model_keeps_the_profiles_window(monkeypatch, start, section, row):
    _write_default(section, row, {"provider": "box", "context_length": 128000}, providers=BOX)
    model, url, key = _route(start, monkeypatch)
    agent = _agent(model=model, provider="custom", base_url=url, api_key=key)
    assert (agent.model, agent.context_compressor.context_length) == ("long-id", 128000)


def test_the_profiles_window_does_not_follow_an_alias_to_another_provider():
    boxes = {**BOX, "boxb": {"base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}}
    _write({"default": "short", "provider": "box", "context_length": 128000},
           {"short": {"model": "long-id", "provider": "boxb"}}, providers=boxes)
    agent = _agent(model="long-id", provider="custom", base_url=ALIAS_URL, api_key="sk-own")
    assert agent.context_compressor.context_length != 128000
    assert _agent(model="x/other", provider="custom", base_url=OTHER_URL, api_key="sk-other"
                  ).context_compressor.context_length != 128000


@pytest.mark.parametrize("reader", ["status", "hygiene", "references"])
@pytest.mark.parametrize("default", ["short", "long-id"])
@pytest.mark.parametrize("block, providers", [
    ({"provider": "custom", "base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}, {}), ({"provider": "box"}, BOX)])
def test_the_gateways_own_budgets_keep_the_profiles_window(monkeypatch, reader, default, block, providers):
    import asyncio
    from gateway import run
    monkeypatch.setattr(run, "_hermes_home", get_hermes_home())
    _write({"default": default, **block, "context_length": 128000}, {"short": {"model": "long-id"}}, providers=providers)
    runner = object.__new__(run.GatewayRunner)
    runtime = {"provider": "custom", "base_url": OTHER_URL, "api_key": "sk-other"}
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_kw: ("long-id", runtime), raising=False)
    if reader == "status":
        context = run._resolve_gateway_model_context()
        assert (context.context_length, context.context_source) == (128000, "config")
    elif reader == "hygiene":
        assert asyncio.run(runner._hmwa_hygiene_settings(None, "s")).config_context_length == 128000
    else:
        assert asyncio.run(runner._inbound_model_context_length(None, "s")) == 128000


@STARTS
def test_the_fleets_string_alias_asks_for_what_it_asked_before(monkeypatch, start):
    """``fable: claude-alr/fable`` under ``provider: claude-alr``: the alias's name is its model id."""
    _write({"default": "fable", "provider": "box", "aliases": {"fable": "box/fable"}}, providers=BOX)
    assert _route(start, monkeypatch) == ("fable", OTHER_URL, "sk-other")


def test_a_block_whose_default_keeps_its_name_and_provider_is_left_as_written():
    from hermes_cli.runtime_provider_custom import default_model_block
    for default in ("fable", "box/fable", "plain-model"):
        _write({"default": default, "provider": "box", "context_length": 9, "aliases": {"fable": "box/fable"}}, providers=BOX)
        config = _loaded()
        assert default_model_block(config) is config["model"]


def _cli_typed(monkeypatch): return _cli(monkeypatch, "short")
def _session_typed(monkeypatch): return _session(monkeypatch, model="short")
def _tui_typed(monkeypatch): return _tui_launch(monkeypatch, "short", "")


@pytest.mark.parametrize("start", [_cli_typed, _session_typed, _tui_typed])
@pytest.mark.parametrize("providers", [{}, ENTRY])
def test_a_typed_alias_that_names_no_provider_stays_on_the_configured_one(monkeypatch, start, providers):
    _write({"default": "claude-opus-4", "provider": "anthropic"}, {"short": {"model": "claude-sonnet-4"}}, providers=providers)
    assert _route(start, monkeypatch) == CLAUDE


@pytest.mark.parametrize("start", [_cli, _subagent, _cli_typed, _session_typed])
@pytest.mark.parametrize("own", [{"key_env": "T6FDE_KEY"}, {"api_key": "${T6FDE_KEY}"}])
@pytest.mark.parametrize("vendor_key", ["sk-deepseek", None])
def test_an_aliass_own_key_goes_to_the_provider_it_names(monkeypatch, start, own, vendor_key):
    if vendor_key is None:
        monkeypatch.delenv("DEEPSEEK_API_KEY")
    default = "openai/gpt-4o" if start in (_cli_typed, _session_typed) else "short"
    _write({"default": default, "provider": "openrouter"},
           {"short": {"model": "deepseek-chat", "provider": "deepseek", **own}})
    assert _route(start, monkeypatch) == ("deepseek-chat", DEEPSEEK, "sk-own")


@pytest.mark.parametrize("start", [_cli, _subagent, _cli_typed, _session_typed])
def test_an_aliass_own_key_does_not_go_to_a_provider_it_does_not_name(monkeypatch, start):
    default = "claude-opus-4" if start in (_cli_typed, _session_typed) else "short"
    _write({"default": default, "provider": "anthropic"}, {"short": {"model": "claude-sonnet-4", "key_env": "T6FDE_KEY"}})
    assert _route(start, monkeypatch) == CLAUDE


def test_a_model_id_that_differs_in_case_is_another_model():
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _write({"default": "short", "provider": "box"}, {"short": {"model": "Model-A", "provider": "boxb"}},
           providers={**BOX, "boxb": {"base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}})
    urls = {asked: resolve_runtime_provider(target_model=asked)["base_url"] for asked in ("Model-A", "SHORT", "model-a")}
    assert urls == {"Model-A": ALIAS_URL, "SHORT": ALIAS_URL, "model-a": OTHER_URL}


def test_a_pick_of_an_alias_that_names_no_provider_stays_on_the_configured_one():
    from hermes_cli import model_switch as ms
    _write({"default": "claude-opus-4", "provider": "anthropic"}, {"short": {"model": "claude-sonnet-4"}})
    result = ms.switch_model("short", "anthropic", "claude-opus-4", current_base_url=ANTHROPIC,
                             current_api_key="sk-ant-api-vendor", probe_catalog=False)
    assert (result.success, result.target_provider, result.new_model) == (True, "anthropic", "claude-sonnet-4")


@pytest.mark.parametrize("start", [
    lambda mp: _cli(mp, "x/other"), lambda mp: _session(mp, model="x/other"),
    lambda _mp: _job(model="x/other"), lambda mp: _tui_launch(mp, "x/other", "")])
def test_another_model_stays_on_the_configured_provider(monkeypatch, start):
    _write({"default": "ds", "provider": "openrouter"}, {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    assert start(monkeypatch) == ("x/other", VENDOR_URL, "sk-or-vendor")


@pytest.mark.parametrize("start", [
    lambda mp: _cli(mp, provider="openrouter"), lambda mp: _session(mp, provider="openrouter"),
    lambda _mp: _job(provider="openrouter")])
def test_a_typed_provider_gets_the_aliass_model_id(monkeypatch, start):
    _write({"default": "ds", "provider": "anthropic"}, {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    assert start(monkeypatch) == ("deepseek-chat", VENDOR_URL, "sk-or-vendor")


def test_the_sessions_policy_and_worker_name_the_aliass_provider():
    """The managed worker builds its agent from the policy, not from the resolved runtime."""
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import worker_route
    _write({"default": "ds", "provider": "openrouter", "base_url": VENDOR_URL, "context_length": 9},
           {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    params = {"source": "cli", "cwd": os.fspath(get_hermes_home())}
    policy = build_policy(params, _loaded(), private_secrets={})
    block = json.loads(policy.config_json)["model"]
    assert (policy.provider, block["default"], policy.base_url) == ("deepseek", "deepseek-chat", None)
    assert "context_length" not in block
    assert worker_route(policy, {"api_key": None})["base_url"].rstrip("/") == DEEPSEEK
    assert build_policy({**params, "model": "x/other"}, _loaded(), private_secrets={}).provider == "openrouter"


def test_a_session_that_follows_its_profile_moves_to_the_aliass_provider(monkeypatch):
    from gateway.session_policy import LocalSessionPolicy, build_policy
    _write({"default": "claude-opus-4", "provider": "anthropic"})
    policy = build_policy({"source": "gui", "cwd": os.fspath(get_hermes_home()), "follow_profile_config": True},
                          _loaded(), private_secrets={})
    _write({"default": "ds", "provider": "openrouter"}, {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    monkeypatch.setattr(LocalSessionPolicy, "read_profile", lambda *_a, **_kw: _loaded())
    config, model = policy.effective(object(), secrets=False)
    assert (model, config["model"]["default"], config["model"]["provider"]) == ("deepseek-chat", "deepseek-chat", "deepseek")


def test_every_reader_of_the_default_names_the_same_route(monkeypatch):
    """What /model reset, /new, the per-turn config sync, a fallback's way back and a side task go to."""
    from agent import auxiliary_client
    from gateway import run
    from gateway.fork_ext.route_identity import configured_route_identity
    from tui_gateway import server
    from hermes_cli.cli_model_switch_mixin import _configured_default_route
    from hermes_cli.runtime_provider import configured_provider, resolve_requested_provider
    _write({"default": "ds", "provider": "openrouter"}, {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    monkeypatch.setattr(server, "_load_cfg", _loaded)
    pair = ("deepseek-chat", "deepseek")
    assert _configured_default_route() == server._config_model_target() == pair
    assert configured_route_identity(_loaded(), lambda _p: "")[:2] == pair
    assert (auxiliary_client._read_main_model(), auxiliary_client._read_main_provider()) == pair
    assert configured_provider() == configured_provider("ds") == resolve_requested_provider() == "deepseek"
    assert configured_provider("x/other") == "openrouter"
    chat = types.SimpleNamespace(_channel_override_for=lambda _s: None)
    from gateway.slash_commands_model import GatewayModelCommandsMixin
    monkeypatch.setattr(run, "_hermes_home", get_hermes_home())
    assert GatewayModelCommandsMixin._channel_default_route(chat, None, get_hermes_home() / "config.yaml") == pair


def test_new_returns_the_classic_cli_to_the_aliass_provider(monkeypatch):
    import cli
    from hermes_cli import model_switch as ms
    from hermes_cli.cli_session_mixin import _reset_model_to_config_default
    _write({"default": "ds", "provider": "openrouter"}, {"ds": {"model": "deepseek-chat", "provider": "deepseek"}})
    monkeypatch.setattr(cli, "CLI_CONFIG", _loaded())
    asked = []
    monkeypatch.setattr(ms, "switch_model", lambda **kw: asked.append((kw["raw_input"], kw["explicit_provider"]))
                        or types.SimpleNamespace(success=False))
    host = types.SimpleNamespace(model="x/other", provider="openrouter", base_url="", api_key="")
    _reset_model_to_config_default(host, True)
    assert asked == [("deepseek-chat", "deepseek")]


LISTED = [{"name": name, "base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"} for name in ("listed", "Local MLX")]


@STARTS
@pytest.mark.parametrize("provider", ["custom", "box", "listed", "Local MLX", "local-mlx"])
@pytest.mark.parametrize("tag", ["nemotron:70b", "solar:10.7b", "qwen:7b"])
def test_a_saved_local_tag_starts_on_its_own_server(monkeypatch, start, provider, tag):
    """``/model nemotron:70b --global`` on the user's own server saves that id; its first word also names a provider."""
    block = {"provider": "custom", "base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"} if provider == "custom" else {
        "provider": provider}
    _write({"default": tag, **block}, providers=BOX, custom_providers=LISTED)
    assert _route(start, monkeypatch) == (tag, OTHER_URL, "sk-other")


def test_only_a_saved_local_tag_is_read_as_a_plain_model_id(monkeypatch):
    _write({"default": "other", "provider": "custom", "base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"})
    monkeypatch.setenv("NVIDIA_API_KEY", "sk-nvidia")
    assert _cli(monkeypatch, model="nemotron:70b")[0] == "70b"  # typed with -m: still provider:model
    _write({"default": "deepseek:deepseek-chat", "provider": "anthropic"})
    assert _route(_cli, monkeypatch) == DS  # the saved provider is not the user's own server


def _card(pair):
    from hermes_cli.kanban_db import _resolve_stored_model_pair
    return _resolve_stored_model_pair(*pair)


def _cron_job(pair):
    from cron.jobs import _resolve_stored_model_pair
    return _resolve_stored_model_pair(*pair)


@pytest.mark.parametrize("store", [_card, _cron_job])
@pytest.mark.parametrize("provider", ["lmstudio", "box", "listed", "Local MLX", "local-mlx"])
def test_a_tag_pinned_to_the_users_own_server_is_stored_and_run_as_written(monkeypatch, store, provider):
    """A worker starts with ``-m <model> --provider <provider>``, a cron job with the stored pair."""
    monkeypatch.setenv("LM_BASE_URL", OTHER_URL)
    _write({"default": "claude-opus-4", "provider": "anthropic"}, providers=BOX, custom_providers=LISTED)
    for tag in ("solar:10.7b", "nemotron:70b", "mistral:7b", "qwen:7b"):
        assert store((tag, provider)) == (tag, provider)
        assert _cli(monkeypatch, tag, provider)[:2] == (tag, OTHER_URL)
        assert _job(model=tag, provider=provider)[:2] == (tag, OTHER_URL)


@pytest.mark.parametrize("model, provider, stored", [
    ("lmstudio:qwen3", "lmstudio", ("qwen3", "lmstudio")),  # the server's own name is not a model's first word
    ("upstage:solar-pro3", "upstage", ("solar-pro3", "upstage")),
    ("solar:10.7b", None, ("10.7b", "upstage")),  # no provider named: still provider:model
    ("solar:10.7b", "deepseek", ("10.7b", "deepseek"))])  # not the user's own server
def test_a_provider_prefix_on_a_pin_is_still_removed(model, provider, stored):
    _write(providers=BOX)
    assert _card((model, provider)) == stored


def test_a_card_keeps_the_tag_when_only_the_assignee_declares_the_server(monkeypatch):
    """The card is written in one profile and its worker starts in another, with the stored pair."""
    from hermes_cli import kanban_db as kb
    _write({"default": "claude-opus-4", "provider": "anthropic"})
    with kb.connect() as conn:
        task = kb.get_task(conn, kb.create_task(
            conn, title="t", assignee="mlx", model_override="solar:10.7b", provider_override="Local MLX"))
        assert (task.model_override, task.provider_override) == ("solar:10.7b", "Local MLX")
    _write({"default": "claude-opus-4", "provider": "anthropic"}, custom_providers=LISTED)
    assert _cli(monkeypatch, task.model_override, task.provider_override)[:2] == ("solar:10.7b", OTHER_URL)


def test_a_provider_before_a_model_family_is_removed_on_an_own_server(monkeypatch):
    _write(providers=BOX)
    assert _card(("xai-oauth:grok-4.6", "box")) == ("grok-4.6", "box")
    assert _cli(monkeypatch, "xai-oauth:grok-4.6", "box")[:2] == ("grok-4.6", OTHER_URL)


def test_a_saved_default_still_names_another_own_server(monkeypatch):
    monkeypatch.setenv("LM_BASE_URL", ALIAS_URL)
    _write({"default": "box/qwen3", "provider": "lmstudio"}, providers=BOX)
    assert _route(_cli, monkeypatch) == ("qwen3", OTHER_URL, "sk-other")


@pytest.mark.parametrize("provider", ["box", "lmstudio"])
def test_an_own_servers_name_typed_before_the_model_is_still_removed(monkeypatch, provider):
    monkeypatch.setenv("LM_BASE_URL", OTHER_URL)
    _write(providers=BOX)
    assert _cli(monkeypatch, "box:qwen3", provider)[:2] == ("qwen3", OTHER_URL)


@pytest.mark.parametrize("providers", [{}, {"google": {"base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}},
                                       {"google": {"timeout": 30}}])
@pytest.mark.parametrize("start", [*EVERY_START, lambda mp: _cli(mp, "google/gemma-3-12b", "lmstudio"),
                                   lambda _mp: _job(model="google/gemma-3-12b", provider="lmstudio")])
def test_a_publishers_name_on_lm_studio_is_not_a_provider(monkeypatch, start, providers):
    for name, value in {"LM_BASE_URL": OTHER_URL, "GOOGLE_API_KEY": "sk-cloud", "GEMINI_API_KEY": "sk-cloud"}.items():
        monkeypatch.setenv(name, value)
    _write({"default": "google/gemma-3-12b", "provider": "lmstudio"}, providers=providers)
    assert _card(("google/gemma-3-12b", "lmstudio")) == ("google/gemma-3-12b", "lmstudio")
    assert _route(start, monkeypatch)[:2] == ("google/gemma-3-12b", OTHER_URL)


def test_a_block_that_only_tunes_a_cloud_provider_is_not_an_own_server(monkeypatch):
    _write({"default": "deepseek:deepseek-chat", "provider": "anthropic"}, providers={"anthropic": {"timeout": 30}})
    assert _route(_cli, monkeypatch) == DS


@pytest.mark.parametrize("provider", ["box", "custom:box"])
def test_an_own_servers_name_before_a_saved_model_is_still_removed(monkeypatch, provider):
    _write({"default": "box/qwen3", "provider": provider}, providers=BOX)
    assert _route(_cli, monkeypatch) == ("qwen3", OTHER_URL, "sk-other")
