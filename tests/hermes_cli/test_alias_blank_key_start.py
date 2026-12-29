"""t_023953a1: starting on an alias whose own ``api_key`` variable is set but blank is refused as a ``/model`` pick of it
is, and no start sends a key to a host it was not declared for."""
import os
import types

import pytest
import yaml

from hermes_cli import model_switch as ms
from hermes_constants import get_hermes_home

PROVIDER_URL, ALIAS_URL, OTHER_URL = "https://openrouter.ai/api/v1", "https://second.example/v1", "https://other.example/v1"


@pytest.fixture(autouse=True)
def _home(monkeypatch):
    monkeypatch.setattr(ms, "DIRECT_ALIASES", {})
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-vendor")
    monkeypatch.setenv("T0239_KEY", "")


def _config(url, default="openai/gpt-4o", **row):
    row = {"model": "adhoc-model", "provider": "openrouter", "base_url": url, "api_key": "${T0239_KEY}", **row}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(
        {"model": {"default": default, "provider": "openrouter"}, "model_aliases": {"second": row}}), encoding="utf-8")


def _start(monkeypatch, model=None, provider=None, api_key=None, base_url=None, **resumed):
    """``(base_url, api_key)`` the classic CLI's first request uses."""
    import cli
    from hermes_cli.cli_init_mixin import CLIInitMixin
    from hermes_cli.config import load_config
    from hermes_cli.runtime_provider import resolve_runtime_provider

    monkeypatch.setattr(cli, "CLI_CONFIG", load_config())
    host = types.SimpleNamespace()
    CLIInitMixin._init_model_and_provider(host, model, provider, api_key, base_url, **resumed)
    runtime = resolve_runtime_provider(requested=host.requested_provider, explicit_api_key=host._explicit_api_key,
                                       explicit_base_url=host._explicit_base_url, target_model=host.model)
    return runtime["base_url"], runtime["api_key"]


def _refusal_of_a_pick():
    result = ms.switch_model("second", "openrouter", "openai/gpt-4o", current_base_url=PROVIDER_URL,
                             current_api_key="sk-or", probe_catalog=False)
    assert not result.success
    return result.error_message


@pytest.mark.parametrize("url", [PROVIDER_URL, ALIAS_URL])
@pytest.mark.parametrize("launch", [{"model": "second"}, {"model": "second", "provider": "anthropic"}, {}])
def test_a_start_on_an_alias_whose_key_is_blank_is_refused_like_a_pick(monkeypatch, url, launch):
    _config(url, default="openai/gpt-4o" if launch else "second", key_env="OPENROUTER_API_KEY")
    with pytest.raises(ValueError) as refused:
        _start(monkeypatch, **launch)
    assert str(refused.value) == _refusal_of_a_pick()
    monkeypatch.setenv("T0239_KEY", "sk-own")
    assert _start(monkeypatch, **launch) == (url, "sk-own")


def test_a_start_that_does_not_use_the_blank_key_is_not_refused(monkeypatch):
    _config(ALIAS_URL, default="second")
    assert _start(monkeypatch, "second", api_key="sk-typed") == (ALIAS_URL, "sk-typed")
    assert _start(monkeypatch, "second", base_url=OTHER_URL)[0] == OTHER_URL
    assert _start(monkeypatch, resumed=True)[1] != "sk-typed"  # a resumed session has its own route
    _config(PROVIDER_URL, api_key="")  # declares no key: the provider's, on the provider's host
    assert _start(monkeypatch, "second") == (PROVIDER_URL, "sk-or")


def test_an_alias_key_goes_to_its_own_host_only(monkeypatch):
    monkeypatch.setenv("T0239_KEY", "sk-own")
    _config(ALIAS_URL)
    assert _start(monkeypatch, "second") == (ALIAS_URL, "sk-own")
    assert _start(monkeypatch, "second", base_url=ALIAS_URL) == (ALIAS_URL, "sk-own")
    url, key = _start(monkeypatch, "second", base_url=OTHER_URL)
    assert url == OTHER_URL and key not in ("sk-own", "sk-or")
    assert _start(monkeypatch, "second", provider="anthropic") == (ALIAS_URL, "sk-own")  # not the vendor's key


@pytest.mark.parametrize("url", [PROVIDER_URL, ALIAS_URL])
def test_the_other_starts_refuse_it_with_the_same_words(monkeypatch, url):
    from agent.subagents.routes import DelegationRouteError, _profile_route
    from gateway.session_local_route import resolve_launch_route
    from tui_gateway import server
    from hermes_cli import main
    from hermes_cli.config import load_config

    _config(url, default="second")
    message = _refusal_of_a_pick()
    with pytest.raises(ms.AliasKeyBlank) as refused:  # session.create's decoder, on a config snapshot
        resolve_launch_route({"model": "second"}, load_config())
    assert str(refused.value) == message
    with pytest.raises(DelegationRouteError, match="set but empty"):
        _profile_route(get_hermes_home())
    monkeypatch.setenv("HERMES_MODEL", "second")
    monkeypatch.delenv("HERMES_TUI_PROVIDER", raising=False)
    with pytest.raises(ms.AliasKeyBlank):
        server._resolve_startup_runtime()
    assert server._session_default_route({}) == ("second", "")  # a label, not a start
    monkeypatch.setenv("HERMES_TUI_PROVIDER", "anthropic")  # `--tui -m second --provider anthropic`
    with pytest.raises(ms.AliasKeyBlank):
        server._resolve_startup_runtime()
    monkeypatch.setenv("T0239_KEY", "sk-own")
    assert server._resolve_startup_runtime() == ("second", "anthropic")  # the typed provider still wins
    monkeypatch.setenv("T0239_KEY", "")
    main._confirm_startup_expensive_model_override(types.SimpleNamespace(model="second"))  # leaves it to the start


def test_session_create_refuses_it_with_the_same_words(tmp_path, monkeypatch):
    from gateway import run as gateway_run
    from gateway.session_local import stage_local_session
    from persistence.core.errors import AuthorityRefusal

    _config(PROVIDER_URL)
    monkeypatch.setattr(gateway_run, "_hermes_home", get_hermes_home())
    who = types.SimpleNamespace(profile_id="p", capabilities={"session:create"}, subject="s")
    with pytest.raises(AuthorityRefusal) as refused:
        stage_local_session(who, who, {"model": "second", "source": "cli", "cwd": os.fspath(tmp_path)})
    assert (refused.value.reason, refused.value.field) == ("invalid_params", "model")
    assert refused.value.detail == _refusal_of_a_pick()


def test_session_create_judges_the_default_alias_only_when_the_launch_runs_on_it(monkeypatch):
    from gateway.session_local_route import create_launch_route
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.config import load_config

    _config(PROVIDER_URL, default="second")
    lane = {"lane": {"base_url": OTHER_URL, "api_key": "sk-lane", "default_model": "lane-model"}}
    config = {**load_config(), "providers": lane}
    with pytest.raises(AuthorityRefusal) as refused:  # `hermes -z ping`, and a client that names no model
        create_launch_route({"source": "cli"}, config)
    assert refused.value.detail == _refusal_of_a_pick()
    for params in ({"model": "openai/gpt-4o"}, {"provider": "lane"}, {"api_key": "sk-typed"}):
        assert create_launch_route(params, config) is params
    monkeypatch.setenv("T0239_KEY", "sk-own")
    params = {"source": "cli"}
    assert create_launch_route(params, load_config()) is params


@pytest.mark.parametrize("key", ["", "sk-own"])
def test_a_provider_with_its_own_model_does_not_run_on_the_default_alias(monkeypatch, key):
    """`--provider lane`: its key went to the default alias's host, and that alias's blank key refused the start."""
    monkeypatch.setenv("T0239_KEY", key)
    _config(ALIAS_URL, default="second")
    path = get_hermes_home() / "config.yaml"
    lane = {"lane": {"base_url": OTHER_URL, "api_key": "sk-lane", "default_model": "lane-model"}}
    path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text(encoding="utf-8")), "providers": lane}), encoding="utf-8")
    assert _start(monkeypatch, provider="lane") == (OTHER_URL, "sk-lane")


def test_oneshot_prints_the_words_of_the_refusal(monkeypatch, capsys):
    from hermes_cli import gateway_chat, gateway_chat_startup
    from hermes_cli.gateway_client import GatewayRPCError

    async def refused(*_args, **_kwargs):
        raise GatewayRPCError("invalid_params", 4001, {"field": "model", "detail": str(ms.AliasKeyBlank("second"))})
    monkeypatch.setattr(gateway_chat, "run_gateway_chat", refused)
    monkeypatch.setattr(gateway_chat, "_register_terminal_process", lambda: None)
    monkeypatch.setattr(gateway_chat_startup, "ensure_launch_provider", lambda _args: True)
    assert gateway_chat.launch_from_kwargs({"model": "second", "oneshot": "ping"}) == 1
    assert "Alias `second` cannot be used" in capsys.readouterr().err


def test_a_resume_that_types_a_blank_key_alias_gets_the_words_too(monkeypatch):
    from hermes_cli import gateway_chat

    _config(ALIAS_URL)
    frozen = {"info": {"launch_request": {"source": "cli", "model": "adhoc-model"}}}
    with pytest.raises(gateway_chat.GatewayClientError, match="Alias `second` cannot be used"):
        gateway_chat.check_resume_policy(types.SimpleNamespace(resume="s", model="second", query="x"), frozen)


@pytest.mark.parametrize("urls", [(PROVIDER_URL, PROVIDER_URL), (ALIAS_URL, ALIAS_URL), (OTHER_URL, ALIAS_URL)])
@pytest.mark.parametrize("empty", [True, False])
def test_saving_a_pick_stores_the_key_of_the_row_that_won(monkeypatch, urls, empty):
    """Two rows of one name: the top one wins as written, and loses once its ``model`` variable is empty."""
    monkeypatch.setenv("T0239_KEY", "sk-top")
    monkeypatch.setenv("T0239_NESTED", "sk-nested")
    monkeypatch.setenv("T0239_MODEL", "" if empty else "adhoc-model")
    row = {"model": "adhoc-model", "provider": "custom"}
    path = get_hermes_home() / "config.yaml"
    path.write_text(yaml.safe_dump({
        "model": {"default": "openai/gpt-4o", "provider": "openrouter",
                  "aliases": {"Second": {**row, "base_url": urls[1], "api_key": "${T0239_NESTED}"}}},
        "model_aliases": {"second": {**row, "model": "${T0239_MODEL}", "base_url": urls[0], "api_key": "${T0239_KEY}"}}}),
        encoding="utf-8")
    result = ms.switch_model("second", "openrouter", "openai/gpt-4o", current_base_url=PROVIDER_URL,
                             current_api_key="sk-or", probe_catalog=False)
    won = (urls[1], "sk-nested", "${T0239_NESTED}") if empty else (urls[0], "sk-top", "${T0239_KEY}")
    assert (result.base_url, result.api_key) == won[:2], result.error_message
    ms.persist_model_selection(result)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))["model"]
    assert (saved["base_url"], saved.get("api_key")) == (won[0], won[2])


@pytest.mark.parametrize("managed, saved_key", [
    ({"api_key": "sk-managed"}, {}), ({"api_key": "${T0239_KEY}"}, {"api_key": "${T0239_KEY}"}),
    ({"key_env": "T0239_KEY"}, {"api_key": "sk-user"}), ({}, {"api_key": "sk-user"})])
def test_saving_a_pick_does_not_copy_a_key_out_of_the_managed_file(tmp_path, monkeypatch, managed, saved_key):
    """The administrator's literal stays in the managed file; a reference, or the user's own key, is saved."""
    from hermes_cli import managed_scope

    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "config.yaml").write_text(
        yaml.safe_dump({"model_aliases": {"second": {"base_url": ALIAS_URL, **managed}}}), encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", os.fspath(tmp_path / "managed"))
    managed_scope.invalidate_managed_cache()
    monkeypatch.setenv("T0239_KEY", "sk-own")
    _config(OTHER_URL, api_key="sk-user", key_env="OPENROUTER_API_KEY")
    result = ms.switch_model("second", "openrouter", "openai/gpt-4o", current_base_url=PROVIDER_URL,
                             current_api_key="sk-or", probe_catalog=False)
    assert (result.success, result.base_url) == (True, ALIAS_URL), result.error_message
    ms.persist_model_selection(result)
    text = (get_hermes_home() / "config.yaml").read_text(encoding="utf-8")
    model = yaml.safe_load(text)["model"]
    assert "sk-managed" not in text
    assert {k: model[k] for k in ("api_key", "key_env") if k in model} == saved_key
    url, key = _start(monkeypatch)
    assert url == ALIAS_URL and key == (result.api_key if saved_key else "no-key-required")  # never the provider's


@pytest.mark.parametrize("provider", ["openrouter", "anthropic"])
def test_a_saved_alias_starts_on_its_own_host_and_key_not_its_vendors(monkeypatch, provider):
    monkeypatch.setenv("T0239_KEY", "sk-own")
    _config(ALIAS_URL, provider=provider)
    result = ms.switch_model("second", "openrouter", "openai/gpt-4o", current_base_url=PROVIDER_URL,
                             current_api_key="sk-or", probe_catalog=False)
    assert (result.base_url, result.api_key) == (ALIAS_URL, "sk-own"), result.error_message
    ms.persist_model_selection(result)
    assert "sk-own" not in (get_hermes_home() / "config.yaml").read_text(encoding="utf-8")
    assert _start(monkeypatch) == (ALIAS_URL, "sk-own")
