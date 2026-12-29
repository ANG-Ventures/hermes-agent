"""t_a9bb10a6: a caller's own key, another model, a pinned job and the curator beside a saved or default alias."""
import types
from urllib.parse import urlparse

import pytest
import yaml

from tests.hermes_cli.test_saved_alias_route import (  # noqa: F401 - _home is the autouse fixture
    ALIAS_URL, KEYLESS, MANAGED, OTHER_URL, STARTS, VENDOR_KEYS, VENDOR_URL, _alias, _cli, _home, _loaded, _managed, _pick_and_save,
    _session, _tui, _write)
from hermes_cli import model_switch as ms
from hermes_constants import get_hermes_home

HOSTS = {"openrouter": "openrouter.ai", "anthropic": "api.anthropic.com", "deepseek": "api.deepseek.com", "actual": None}
ENTRY = {"custom": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}}


def _old_save(provider="openrouter", url=ALIAS_URL, **row):
    _write({"default": "adhoc-model", "provider": provider, "base_url": url}, {"second": _alias(url, provider, **row)})


def _route(**request):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    runtime = resolve_runtime_provider(**request)
    return runtime["base_url"], runtime["api_key"]


def _job(**job):
    from cron.scheduler import _load_cron_job_config, _resolve_job_runtime
    job = {"id": "j", "name": "j", "prompt": "x", **job}
    runtime, model = _resolve_job_runtime(job, "j", _load_cron_job_config(job, "j", "j"))
    return model, runtime["base_url"], runtime["api_key"]


# 1 ── a key that is not the saved route's


@pytest.mark.parametrize("provider", HOSTS)
@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
@pytest.mark.parametrize("model", [None, "adhoc-model", "side-model"])
def test_a_callers_own_key_goes_to_its_vendor(provider, url, model):
    """The raw call, as ``hermes doctor`` and the account-usage read make it."""
    _old_save(provider, url)
    base_url, key = _route(requested=provider, explicit_api_key="sk-entry", target_model=model)
    assert key == "sk-entry" and base_url != url
    assert HOSTS[provider] in (None, urlparse(base_url).hostname)


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_an_azure_key_is_refused_when_only_an_aliass_host_is_known(monkeypatch, url):
    monkeypatch.setenv("AZURE_FOUNDRY_API_KEY", "sk-azure")
    _old_save("azure-foundry", url)
    with pytest.raises(Exception, match="(?i)azure") as refused:
        _route(requested="azure-foundry", explicit_api_key="sk-entry")
    assert "sk-" not in str(refused.value)
    assert _cli(monkeypatch) == ("adhoc-model", url, "sk-own")
    resource = "https://team.openai.azure.com/openai/v1"  # the user's own resource, whatever alias shares it
    _old_save("azure-foundry", resource)
    assert _cli(monkeypatch)[1:] == (resource, "sk-azure")


def _fallback_entry(entry):
    from hermes_cli.fallback_config import fallback_entry_runtime_kwargs
    return _route(**fallback_entry_runtime_kwargs(entry))


def _curator_slot(_entry):
    from agent.curator import _resolve_review_provider
    runtime = _resolve_review_provider()[0]
    return runtime["base_url"], runtime["api_key"]


def _background_review_slot(_entry):
    from agent.background_review import _resolve_review_runtime
    parent = types.SimpleNamespace(provider="custom", model="adhoc-model", _emit_warning=lambda *_a: None,
                                   _current_main_runtime=lambda: {"api_key": "sk-own", "base_url": ALIAS_URL})
    runtime = _resolve_review_runtime(parent)
    return runtime["base_url"], runtime["api_key"]


def _side_task(_entry):
    from agent.auxiliary_client import get_text_auxiliary_client
    client, _model = get_text_auxiliary_client("compression")
    return str(client.base_url), client.api_key


@pytest.mark.parametrize("caller", [_fallback_entry, _curator_slot, _background_review_slot, _side_task])
@pytest.mark.parametrize("provider", ["openrouter", "actual", "azure-foundry"])
@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_no_entrys_own_key_reaches_the_old_saves_host(caller, provider, url):
    entry = {"provider": provider, "model": "side-model", "api_key": "sk-entry"}
    slots = dict.fromkeys(("curator", "background_review", "compression"), entry)
    _write({"default": "adhoc-model", "provider": provider, "base_url": url}, {"second": _alias(url, provider)},
           auxiliary=slots)
    try:
        base_url, key = caller(entry)
    except (ValueError, KeyError, AttributeError, RuntimeError):  # Azure: no endpoint is known, nothing is sent
        assert provider == "azure-foundry"
        return
    if key == "sk-entry":
        assert not base_url.startswith(url) and provider != "azure-foundry"
    else:
        assert provider == "azure-foundry" and (base_url, key) in ((ALIAS_URL, "sk-own"), ("None", None))


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_the_account_usage_read_sends_its_key_to_openrouter(monkeypatch, url):
    from agent import account_usage
    seen = []

    class Client:
        def __init__(self, **_kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *_exc): return False

        def get(self, target, headers=None, **_kwargs):
            seen.append((urlparse(target).hostname, (headers or {}).get("Authorization")))
            raise RuntimeError("recorded")

    monkeypatch.setattr(account_usage.httpx, "Client", Client)
    _old_save(url=url)
    with pytest.raises(RuntimeError, match="recorded"):
        account_usage._fetch_openrouter_account_usage(None, "sk-entry")
    assert seen == [("openrouter.ai", "Bearer sk-entry")]


# 2 ── ``api_key: ${VAR}`` with a variable that is set nowhere


@STARTS
@pytest.mark.parametrize("shape", ["old save", "saved pick", "default"])
def test_an_alias_whose_variable_is_set_nowhere_is_refused_like_a_blank_one(monkeypatch, start, shape):
    if shape == "old save":
        _old_save()
    else:
        _write({"default": "second", "provider": "openrouter"} if shape == "default" else None)
    if shape == "saved pick":
        _pick_and_save()
    monkeypatch.delenv("T6FDE_KEY")
    with pytest.raises(Exception, match="Alias `second` cannot be used") as refused:
        start(monkeypatch)
    assert "not set" in str(refused.value)


def test_a_pick_of_it_refuses_in_the_same_words(monkeypatch):
    _write()
    monkeypatch.delenv("T6FDE_KEY")
    result = ms.switch_model("second", "openrouter", "openai/gpt-4o", current_base_url=VENDOR_URL,
                             current_api_key="sk-or-vendor", probe_catalog=False)
    assert (result.success, result.error_message) == (False, str(ms.AliasKeyBlank("second")))


def test_a_custom_block_that_is_no_alias_is_not_refused_for_an_unset_variable(tmp_path, monkeypatch):
    """Nor does a managed alias of the same model and URL lend it a key."""
    _managed(tmp_path, monkeypatch, {"model_aliases": {"team-a": MANAGED["model_aliases"]["team-a"]}})
    _write({"default": "m", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_NOWHERE}"})
    assert _cli(monkeypatch)[1:] in ((ALIAS_URL, KEYLESS), (ALIAS_URL, "${T6FDE_NOWHERE}"))


# 3 ── another model, or the entry, under the saved block's provider


def _cli_other(monkeypatch): return _cli(monkeypatch, "x/other")
def _cli_other_typed(monkeypatch): return _cli(monkeypatch, "x/other", provider="openrouter")
def _session_other(monkeypatch): return _session(monkeypatch, model="x/other")
def _session_other_typed(monkeypatch): return _session(monkeypatch, model="x/other", provider="openrouter")
def _cron_other(_monkeypatch): return _job(model="x/other")
def _cron_other_typed(_monkeypatch): return _job(model="x/other", provider="openrouter")


def _chat_other(monkeypatch):
    from gateway import run
    monkeypatch.setattr(run, "_hermes_home", get_hermes_home())
    runtime = run._resolve_runtime_agent_kwargs("x/other")
    return "x/other", runtime["base_url"], runtime["api_key"]


def _channel_other(_monkeypatch):
    from gateway import run
    runtime = run._resolve_runtime_agent_kwargs_for_provider("openrouter", "x/other")
    return "x/other", runtime["base_url"], runtime["api_key"]


def _tui_launch(monkeypatch, model, provider):
    from tui_gateway import server
    monkeypatch.setattr(server, "_load_cfg", _loaded)
    monkeypatch.setenv("HERMES_MODEL", model)
    monkeypatch.setenv("HERMES_TUI_PROVIDER", provider)
    model, runtime = server._resolve_agent_model_runtime(None, None)
    return model, runtime["base_url"], runtime["api_key"]


def _tui_other(monkeypatch): return _tui_launch(monkeypatch, "x/other", "")
def _tui_other_typed(monkeypatch): return _tui_launch(monkeypatch, "x/other", "openrouter")


OTHER_MODEL_STARTS = [_cli_other, _cli_other_typed, _session_other, _session_other_typed, _cron_other, _cron_other_typed,
                      _chat_other, _channel_other, _tui_other, _tui_other_typed]


@pytest.mark.parametrize("start", OTHER_MODEL_STARTS)
@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_another_model_under_an_old_saves_vendor_goes_to_the_vendor(monkeypatch, start, url):
    _old_save(url=url)
    assert start(monkeypatch) == ("x/other", VENDOR_URL, "sk-or-vendor")
    monkeypatch.setenv("T6FDE_KEY", "")  # the pick's blank key does not stop a request that is not the pick
    assert start(monkeypatch) == ("x/other", VENDOR_URL, "sk-or-vendor")


def test_the_readiness_probe_judges_the_model_the_launch_runs(monkeypatch):
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    _old_save()
    monkeypatch.setenv("T6FDE_KEY", "")
    host = types.SimpleNamespace(requested_provider="openrouter", _explicit_api_key=None, _explicit_base_url=None)
    for model, ready in (("x/other", True), ("adhoc-model", False)):
        host.model = model
        assert CLIAgentSetupMixin._probe_runtime_credentials(host)[0] is ready


@pytest.mark.parametrize("start", [_cli, _session])
def test_a_typed_key_for_another_model_goes_to_the_vendor(monkeypatch, start):
    _old_save()
    assert start(monkeypatch, model="x/other", api_key="sk-typed") == ("x/other", VENDOR_URL, "sk-typed")
    assert start(monkeypatch, model="adhoc-model", api_key="sk-typed") == ("adhoc-model", ALIAS_URL, "sk-typed")


@pytest.mark.parametrize("start", OTHER_MODEL_STARTS)
def test_another_model_on_a_mirror_stays_on_the_mirror(monkeypatch, start):
    _write({"default": "adhoc-model", "provider": "openrouter", "base_url": OTHER_URL})
    assert start(monkeypatch) == ("x/other", OTHER_URL, "sk-or-vendor")


def test_a_typed_provider_custom_is_the_entry_for_a_typed_model_too(monkeypatch):
    _write({"default": "adhoc-model", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"},
           providers=ENTRY)
    for model in ("adhoc-model", "x/other"):
        assert _cli(monkeypatch, model, provider="custom") == (model, OTHER_URL, "sk-other")
        assert _session(monkeypatch, model=model, provider="custom") == (model, OTHER_URL, "sk-other")
        assert _tui_launch(monkeypatch, model, "custom") == (model, OTHER_URL, "sk-other")
    assert _cli(monkeypatch, "second", provider="custom") == ("adhoc-model", ALIAS_URL, "sk-own")


@pytest.mark.parametrize("model", [None, "adhoc-model"])
def test_the_entrys_key_does_not_go_to_a_typed_url(monkeypatch, model):
    _write({"default": "adhoc-model", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"},
           providers=ENTRY)
    url, key = _cli(monkeypatch, model, provider="custom", base_url="https://typed.example/v1")[1:]
    assert (url, key) == ("https://typed.example/v1", KEYLESS)


# 4 ── a pinned job, and the curator, on the main model


def _pinned(_monkeypatch):
    from cron.jobs_model_pin import _main_model_pin
    provider, model = _main_model_pin()
    return _job(provider=provider, model=model)


def _curator(_monkeypatch):
    from agent.curator import _resolve_review_provider
    runtime, model, _provider, _overrides = _resolve_review_provider()
    return model, runtime["base_url"], runtime["api_key"]


SIDE = pytest.mark.parametrize("start", [_pinned, _curator])
SHARED = {"account": {"base_url": ALIAS_URL, "api_key": "${T6FDE_OTHER}"}}


@SIDE
@pytest.mark.parametrize("url", [ALIAS_URL, VENDOR_URL])
@pytest.mark.parametrize("providers", [{}, SHARED])
@pytest.mark.parametrize("provider", ["openrouter", "custom"])
def test_a_default_alias_runs_its_own_route(monkeypatch, start, url, providers, provider):
    _write({"default": "second", "provider": provider}, {"second": _alias(url)}, providers=providers)
    assert start(monkeypatch) == ("adhoc-model", url, "sk-own")


@SIDE
@pytest.mark.parametrize("providers", [{}, SHARED])
def test_a_saved_pick_runs_its_own_route(monkeypatch, start, providers):
    _write(providers=providers)
    _pick_and_save()
    assert start(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-own")
    _write({"default": "adhoc-model", "provider": "openrouter", "base_url": ALIAS_URL}, providers=providers)  # an old save
    assert start(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-own")


@SIDE
def test_a_default_alias_without_an_endpoint_sends_its_model_id(monkeypatch, start):
    _write({"default": "short", "provider": "anthropic"}, {"short": {"model": "x/long", "provider": "openrouter"}})
    assert start(monkeypatch) == ("x/long", VENDOR_URL, "sk-or-vendor")


@SIDE
def test_a_default_alias_named_like_its_model_runs_on_its_own_provider(monkeypatch, start):
    _write({"default": "x/long", "provider": "anthropic"}, {"x/long": {"model": "x/long", "provider": "openrouter"}})
    assert start(monkeypatch) == ("x/long", VENDOR_URL, "sk-or-vendor")


@SIDE
@pytest.mark.parametrize("name", ["short", "x/long"])
def test_a_default_alias_that_names_no_provider_stays_on_the_configured_one(monkeypatch, start, name):
    box = {"box": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}}
    _write({"default": name, "provider": "box"}, {name: {"model": "x/long"}}, providers=box)
    assert start(monkeypatch) == ("x/long", OTHER_URL, "sk-other")


@SIDE
@pytest.mark.parametrize("row, route", [({"provider": "custom"}, (OTHER_URL, "sk-other")), ({}, (VENDOR_URL, "sk-or-vendor"))])
def test_a_default_alias_that_names_the_entry_called_custom_runs_on_it(monkeypatch, start, row, route):
    _write({"default": "short", "provider": "openrouter"}, {"short": {"model": "x/long", **row}}, providers=ENTRY)
    assert start(monkeypatch) == ("x/long", *route)


@SIDE
@pytest.mark.parametrize("default", ["mini", "gpt-4o-mini"])
@pytest.mark.parametrize("providers", [{}, ENTRY])
def test_openai_as_the_main_provider_stays_openai(monkeypatch, start, default, providers):
    _write({"default": default, "provider": "openai"}, {"mini": {"model": "gpt-4o-mini", "provider": "openai"}},
           providers=providers)
    expected = ("gpt-4o-mini", "https://api.openai.com/v1", VENDOR_KEYS["OPENAI_API_KEY"])
    assert _cli(monkeypatch) == start(monkeypatch) == expected


def test_a_pin_that_would_run_on_the_entry_named_custom_is_refused():
    from cron.jobs_model_pin import _main_model_pin
    _write({"default": "second", "provider": "openrouter"}, providers=ENTRY)
    with pytest.raises(ValueError, match="`custom`") as refused:
        _main_model_pin()
    assert "sk-" not in str(refused.value)


# 5 ── ``model.saved_alias`` left behind by an older gateway's /model


@STARTS
def test_the_refusal_names_the_field_to_remove(monkeypatch, start):
    block = {"default": "m9", "provider": "custom", "base_url": OTHER_URL}
    _write({**block, "saved_alias": "team-a"})
    with pytest.raises(Exception, match="`model.saved_alias`"):
        start(monkeypatch)
    _write(block)
    assert start(monkeypatch) == ("m9", OTHER_URL, KEYLESS)


# 6 ── what the docs page says about a vendor mirror


def test_a_mirror_shared_by_two_keyed_aliases_is_refused_when_its_model_names_neither(monkeypatch):
    block = {"default": "mirror-model", "provider": "openrouter", "base_url": ALIAS_URL}
    aliases = {"second": _alias(), "third": {**_alias(api_key="${T6FDE_OTHER}"), "model": "m3"}}
    _write(block, aliases)
    with pytest.raises(ValueError, match="`second`, `third`"):
        _cli(monkeypatch)
    _write({**block, "provider": "custom", "key_env": "OPENROUTER_API_KEY"}, aliases)
    assert _cli(monkeypatch) == ("mirror-model", ALIAS_URL, "sk-or-vendor")


def test_an_old_save_of_a_keyless_alias_runs_on_the_vendors_key_until_the_alias_names_one(monkeypatch):
    block = {"default": "adhoc-model", "provider": "openrouter", "base_url": ALIAS_URL}
    _write(block, {"second": _alias(key_env="")})
    assert _cli(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-or-vendor")
    _write(block, {"second": _alias(key_env="T6FDE_KEY")})
    assert _cli(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-own")
    _write({**block, "provider": "custom"}, {"second": _alias(key_env="")})
    assert _cli(monkeypatch) == ("adhoc-model", ALIAS_URL, KEYLESS)
