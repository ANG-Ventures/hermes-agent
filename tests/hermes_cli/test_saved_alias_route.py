"""t_6fde48ab: a saved alias pick, and an alias named as the default, start on the alias's own host with its own key."""
import os
import types

import pytest
import yaml

from hermes_cli import model_switch as ms
from hermes_constants import get_hermes_home

VENDOR_URL, ALIAS_URL, OTHER_URL = "https://openrouter.ai/api/v1", "https://second.example/v1", "https://other.example/v1"
KEYLESS = "no-key-required"
VENDOR_KEYS = {"OPENROUTER_API_KEY": "sk-or-vendor", "ANTHROPIC_API_KEY": "sk-ant-vendor", "OPENAI_API_KEY": "sk-oai-vendor"}


@pytest.fixture(autouse=True)
def _home(monkeypatch):
    monkeypatch.setattr(ms, "DIRECT_ALIASES", {})
    for name, value in {**VENDOR_KEYS, "T6FDE_KEY": "sk-own", "T6FDE_OTHER": "sk-other"}.items():
        monkeypatch.setenv(name, value)


def _alias(url=ALIAS_URL, provider="openrouter", **row):
    return {"model": "adhoc-model", "provider": provider, "base_url": url, **(row or {"api_key": "${T6FDE_KEY}"})}


def _write(model=None, aliases=None, **sections):
    config = {"model": model or {"default": "openai/gpt-4o", "provider": "openrouter"},
              "model_aliases": aliases or {"second": _alias()}, **sections}
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")


def _managed(tmp_path, monkeypatch, config):
    from hermes_cli import managed_scope
    (tmp_path / "managed").mkdir()
    (tmp_path / "managed" / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", os.fspath(tmp_path / "managed"))
    managed_scope.invalidate_managed_cache()


def _saved():
    return yaml.safe_load((get_hermes_home() / "config.yaml").read_text(encoding="utf-8"))["model"]


def _pick_and_save(name="second"):
    result = ms.switch_model(name, "openrouter", "openai/gpt-4o", current_base_url=VENDOR_URL,
                             current_api_key="sk-or-vendor", probe_catalog=False)
    assert result.success, result.error_message
    ms.persist_model_selection(result)
    return result.base_url, result.api_key


def _cli(monkeypatch, model=None, provider=None, api_key=None, base_url=None):
    """``(model, base_url, api_key)`` the classic CLI's first request uses."""
    import cli
    from hermes_cli.cli_init_mixin import CLIInitMixin
    from hermes_cli.config import load_config
    from hermes_cli.cli_agent_setup_mixin import CLIAgentSetupMixin
    from hermes_cli.runtime_provider import resolve_runtime_provider, typed_key_host
    monkeypatch.setattr(cli, "CLI_CONFIG", load_config())
    host = types.SimpleNamespace()
    CLIInitMixin._init_model_and_provider(host, model, provider, api_key, base_url)
    runtime = resolve_runtime_provider(  # raises its reason, which the CLI's own call turns into None
        requested=host.requested_provider, explicit_api_key=host._explicit_api_key, target_model=host.model,
        explicit_base_url=typed_key_host(host.requested_provider, host._explicit_api_key, host._explicit_base_url))
    assert CLIAgentSetupMixin._resolve_primary_runtime_readonly(host)["base_url"] == runtime["base_url"]
    return host.model, runtime["base_url"], runtime["api_key"]


def _session(monkeypatch, **params):
    """The same for a gateway session made by ``session.create``."""
    import json
    from gateway.session_local_route import create_launch_route
    from gateway.session_policy import build_policy
    from gateway.session_worker_construct import route_runtime
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.config import load_config
    from gateway.run import _resolve_gateway_model
    config = load_config()
    try:
        params = create_launch_route({"source": "cli", "cwd": os.fspath(get_hermes_home()), **params}, config)
    except AuthorityRefusal as exc:
        raise ValueError(exc.detail) from exc  # the words a client prints
    private = {}
    policy = build_policy(params, config, private_secrets=private)
    frozen = json.loads(policy.config_json)
    for path, value in private.items():  # the authority gives a turn its secrets back
        if path[0] in frozen:
            block = frozen
            for part in path[:-1]:
                block = block[part]
            block[path[-1]] = value
    model = policy.model or _resolve_gateway_model(config)
    runtime, fallback = route_runtime(policy, frozen, model, params.get("api_key"))
    assert fallback is None
    return model, runtime["base_url"], runtime["api_key"]


def _chat(monkeypatch):
    """The same for a messaging chat on the profile's default."""
    from gateway import run
    monkeypatch.setattr(run, "_hermes_home", get_hermes_home())
    runtime = run._resolve_runtime_agent_kwargs()
    return run._resolve_gateway_model(), runtime["base_url"], runtime["api_key"]


def _tui(monkeypatch):
    """The same for the in-process TUI."""
    from tui_gateway import server
    for name in ("HERMES_MODEL", "HERMES_INFERENCE_MODEL", "HERMES_TUI_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "_load_cfg", _loaded)
    model, runtime = server._resolve_agent_model_runtime(None, None)
    return model, runtime["base_url"], runtime["api_key"]


def _loaded():
    from hermes_cli.config import load_config
    return load_config()


STARTS = pytest.mark.parametrize("start", [_cli, _session, _chat, _tui])


# 1 ── an entry literally named ``custom``


@STARTS
@pytest.mark.parametrize("entry_url", [OTHER_URL, ALIAS_URL])
def test_a_saved_pick_does_not_start_on_the_entry_named_custom(monkeypatch, start, entry_url):
    _write(providers={"custom": {"base_url": entry_url, "api_key": "${T6FDE_OTHER}", "default_model": "other-model"}})
    assert _pick_and_save() == (ALIAS_URL, "sk-own")
    assert start(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-own")
    config = yaml.safe_load((get_hermes_home() / "config.yaml").read_text(encoding="utf-8"))
    from hermes_cli.runtime_provider_custom import main_endpoint_key_for
    assert main_endpoint_key_for(_loaded()["model"], ALIAS_URL) == "sk-own"  # the metadata probes send the same key
    if entry_url == ALIAS_URL:
        return
    _write(config["model"], {"unrelated": "openrouter/x"}, providers=config["providers"])  # the alias is gone: the block decides
    assert start(monkeypatch) == ("adhoc-model", ALIAS_URL, "sk-own")


def test_the_entry_named_custom_is_still_reached_by_name(monkeypatch):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    entry = {"custom": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}", "default_model": "other-model"}}
    _write({"default": "adhoc-model", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"}, providers=entry)
    assert _cli(monkeypatch, provider="custom") == ("other-model", OTHER_URL, "sk-other")
    for name in ("custom", "custom:custom"):  # a cron job's stored provider
        runtime = resolve_runtime_provider(requested=name, target_model="other-model")
        assert (runtime["base_url"], runtime["api_key"]) == (OTHER_URL, "sk-other")
    _write({"default": "adhoc-model", "provider": "custom"}, providers=entry)  # no saved URL: the entry is the route
    assert _cli(monkeypatch)[1:] == (OTHER_URL, "sk-other")


# 2 ── an alias on openrouter.ai with its own key


@STARTS
def test_a_saved_alias_on_the_vendors_host_starts_on_its_own_key(monkeypatch, start):
    _write(aliases={"second": _alias(VENDOR_URL)})
    assert _pick_and_save() == (VENDOR_URL, "sk-own")
    assert start(monkeypatch) == ("adhoc-model", VENDOR_URL, "sk-own")


@pytest.mark.parametrize("url", [VENDOR_URL, ALIAS_URL])
def test_a_saved_key_reference_that_is_gone_is_not_replaced(monkeypatch, url):
    _write(aliases={"second": _alias(url)})
    _pick_and_save()
    monkeypatch.setenv("T6FDE_KEY", "")
    with pytest.raises(ValueError, match="Alias `second` cannot be used"):
        _cli(monkeypatch)
    monkeypatch.delenv("T6FDE_KEY")
    try:
        key = _cli(monkeypatch)[2]
    except Exception as exc:  # openrouter.ai takes no keyless request
        assert url == VENDOR_URL and "without credentials" in str(exc)
    else:
        assert key in (KEYLESS, "${T6FDE_KEY}")  # nobody's key


def test_a_custom_block_that_is_no_alias_keeps_the_documented_precedence(monkeypatch):
    _write({"default": "m", "provider": "custom", "base_url": VENDOR_URL, "api_key": "${T6FDE_OTHER}"},
           {"second": _alias(VENDOR_URL)})
    assert _cli(monkeypatch)[1:] == (VENDOR_URL, "sk-or-vendor")


# 3 ── a managed alias with a literal key


@STARTS
@pytest.mark.parametrize("url", [ALIAS_URL, VENDOR_URL])
def test_a_saved_managed_alias_starts_on_its_key_not_an_entrys(tmp_path, monkeypatch, start, url):
    _managed(tmp_path, monkeypatch, {"model_aliases": {"second": {"base_url": url, "api_key": "sk-managed"}}})
    _write(aliases={"second": {"model": "adhoc-model", "provider": "openrouter"}},
           providers={"account": {"base_url": url, "api_key": "${T6FDE_OTHER}", "default_model": "other-model"}})
    assert _pick_and_save() == (url, "sk-managed")
    assert "sk-managed" not in (get_hermes_home() / "config.yaml").read_text(encoding="utf-8")
    assert start(monkeypatch) == ("adhoc-model", url, "sk-managed")


def test_a_keyless_custom_block_still_takes_its_entrys_key(monkeypatch):
    """Not a saved pick: an alias in the user's file saves its reference, so a block without one is the user's own."""
    _write({"default": "adhoc-model", "provider": "custom", "base_url": ALIAS_URL},
           providers={"account": {"base_url": ALIAS_URL, "api_key": "${T6FDE_OTHER}"}})
    assert _cli(monkeypatch)[1:] == (ALIAS_URL, "sk-other")


# 4 ── session.create that repeats the alias's own URL


@pytest.mark.parametrize("url", [VENDOR_URL, ALIAS_URL])
@pytest.mark.parametrize("default, params", [("second", {}), ("openai/gpt-4o", {"model": "second"})])
def test_session_create_refuses_a_blank_key_alias_at_its_own_url(monkeypatch, url, default, params):
    from gateway.session_local_route import create_launch_route
    from persistence.core.errors import AuthorityRefusal
    from hermes_cli.config import load_config
    _write({"default": default, "provider": "openrouter"}, {"second": _alias(url)})
    monkeypatch.setenv("T6FDE_KEY", "")
    with pytest.raises(AuthorityRefusal) as refused:
        create_launch_route({**params, "base_url": url}, load_config())
    assert refused.value.detail == str(ms.AliasKeyBlank("second"))
    for literal in ({**params, "base_url": OTHER_URL}, {**params, "base_url": url, "api_key": "sk-typed"},
                    {"model": "adhoc-model", "base_url": url}):
        assert create_launch_route(literal, load_config()) is literal


# 5 ── a block saved before #2115: the vendor's name on the alias's host, no key


@STARTS
@pytest.mark.parametrize("provider", ["openrouter", "deepseek", "anthropic"])
@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL + "/anthropic"])
def test_an_old_save_sends_the_aliass_key_not_the_vendors(monkeypatch, start, provider, url):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-deepseek-vendor")
    block = {"default": "adhoc-model", "provider": provider, "base_url": url}
    _write(block, {"second": _alias(url, provider)})
    assert start(monkeypatch) == ("adhoc-model", url, "sk-own")
    monkeypatch.setenv("T6FDE_KEY", "")
    with pytest.raises(Exception, match="Alias `second` cannot be used"):
        start(monkeypatch)
    _write(block, {"second": _alias(url, provider), "third": _alias(url, provider, api_key="sk-third")})
    with pytest.raises(Exception, match="`second`, `third`") as refused:
        start(monkeypatch)
    assert "sk-" not in str(refused.value)


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_session_create_says_why_an_old_save_cannot_start(monkeypatch, url):
    from gateway.session_local_route import create_launch_route
    from persistence.core.errors import AuthorityRefusal
    monkeypatch.setenv("T6FDE_KEY", "")
    block = {"default": "adhoc-model", "provider": "openrouter", "base_url": url}
    _write(block, {"second": _alias(url)})
    with pytest.raises(AuthorityRefusal) as refused:
        create_launch_route({}, _loaded())
    assert refused.value.detail == str(ms.AliasKeyBlank("second"))
    for literal in ({"provider": "anthropic"}, {"base_url": VENDOR_URL}, {"api_key": "sk-typed"}):
        assert create_launch_route(literal, _loaded()) is literal


@pytest.mark.parametrize("url", ["https://proxy.example/anthropic", "https://other.example/anthropic"])
def test_an_old_save_does_not_lend_its_host_to_the_vendors_side_calls(monkeypatch, url):
    from agent import anthropic_adapter, auxiliary_client
    from hermes_cli import runtime_provider as rp
    seen = []
    monkeypatch.setattr(anthropic_adapter, "build_anthropic_client", lambda key, base, **_k: seen.append((key, base)) or object())
    block = {"default": "adhoc-model", "provider": "anthropic", "base_url": url}
    _write(block, {"second": _alias(url, "anthropic")})
    auxiliary_client._try_anthropic()
    assert [base for _key, base in seen] == ["https://api.anthropic.com"]
    assert rp.anthropic_catalog_route(rp._get_model_config()) == {"base_url": None, "api_key": None}
    _write(block, {"elsewhere": _alias(ALIAS_URL)})  # the user's own proxy of the vendor
    assert rp.anthropic_catalog_route(rp._get_model_config())["base_url"] == url


def test_a_mirror_or_the_vendors_own_host_keeps_the_vendors_key(monkeypatch):
    for url, alias in ((OTHER_URL, _alias()), (VENDOR_URL, _alias(VENDOR_URL)), (ALIAS_URL, _alias(key_env=""))):
        _write({"default": "adhoc-model", "provider": "openrouter", "base_url": url}, {"second": alias})
        assert _cli(monkeypatch)[1:] == (url, "sk-or-vendor")


# 6 ── an alias named as ``model.default``


@STARTS
@pytest.mark.parametrize("url", [ALIAS_URL, VENDOR_URL])
def test_a_default_that_names_an_alias_runs_the_alias(monkeypatch, start, url):
    _write({"default": "second", "provider": "anthropic"}, {"second": _alias(url)})
    assert start(monkeypatch) == ("adhoc-model", url, "sk-own")


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_a_typed_model_is_not_the_default_alias(monkeypatch, url):
    _write({"default": "second", "provider": "openrouter"}, {"second": _alias(url)})
    assert _session(monkeypatch, model="adhoc-model")[1:] == (VENDOR_URL, "sk-or-vendor")


def test_a_default_that_names_an_alias_without_an_endpoint_stays_as_written():
    from gateway.run import _resolve_gateway_model
    _write({"default": "short", "provider": "openrouter"}, {"short": {"model": "x/long", "provider": "openrouter"}, "second": _alias()})
    assert _resolve_gateway_model(_loaded()) == "short"


# 7 ── an alias that declares no key


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
@pytest.mark.parametrize("vendor", ["anthropic", "openrouter"])
def test_a_keyless_alias_gets_no_vendor_key_on_a_foreign_host(monkeypatch, url, vendor):
    _write(aliases={"second": _alias(url, vendor, key_env="")})
    assert _cli(monkeypatch, "second", provider=vendor) == ("adhoc-model", url, KEYLESS)
    assert _pick_and_save()[1] not in VENDOR_KEYS.values()
    assert _saved()["provider"] == "custom"
    assert _cli(monkeypatch) == ("adhoc-model", url, KEYLESS)


def test_a_keyless_alias_keeps_the_vendors_key_where_it_belongs(monkeypatch):
    _write(aliases={"second": _alias(VENDOR_URL, key_env="")})
    assert _cli(monkeypatch, "second", provider="openrouter")[1:] == (VENDOR_URL, "sk-or-vendor")
    _write({"default": "m", "provider": "anthropic", "base_url": ALIAS_URL}, {"second": _alias(key_env="")})
    assert _cli(monkeypatch, "second", provider="anthropic")[1:] == (ALIAS_URL, "sk-ant-vendor")  # a configured mirror
    _write(aliases={"second": _alias(key_env="")})
    assert _cli(monkeypatch, "second", provider="anthropic", api_key="sk-typed")[1:] == (ALIAS_URL, "sk-typed")


# 8 ── only the pick itself, and exactly the pick (Prism round 1 on #2136)

MANAGED = {"model_aliases": {"team-a": {"model": "m", "base_url": ALIAS_URL, "api_key": "sk-team-a"},
                             "team-b": {"model": "m", "base_url": ALIAS_URL, "api_key": "sk-team-b"}}}


@STARTS
@pytest.mark.parametrize("name", ["team-a", "team-b"])
def test_a_saved_managed_pick_remembers_which_alias(tmp_path, monkeypatch, start, name):
    _managed(tmp_path, monkeypatch, MANAGED)
    _write()
    assert _pick_and_save(name) == (ALIAS_URL, f"sk-{name}")
    assert "sk-team" not in (get_hermes_home() / "config.yaml").read_text(encoding="utf-8")
    assert start(monkeypatch) == ("m", ALIAS_URL, f"sk-{name}")
    _pick_and_save("second")  # another pick leaves no trace of it
    assert "saved_alias" not in _saved()


def test_a_saved_pick_of_an_alias_that_is_gone_borrows_no_entrys_key(tmp_path, monkeypatch):
    from hermes_cli import managed_scope
    _managed(tmp_path, monkeypatch, MANAGED)
    _write(providers={"account": {"base_url": ALIAS_URL, "api_key": "${T6FDE_OTHER}"}})
    _pick_and_save("team-a")
    (tmp_path / "managed" / "config.yaml").write_text("{}", encoding="utf-8")
    managed_scope.invalidate_managed_cache()
    with pytest.raises(ValueError, match="`team-a`"):
        _cli(monkeypatch)


def test_a_managed_alias_of_another_model_lends_no_key(tmp_path, monkeypatch):
    _managed(tmp_path, monkeypatch, {"model_aliases": {"team-a": MANAGED["model_aliases"]["team-a"]}})
    _write({"default": "model-a", "provider": "custom", "base_url": ALIAS_URL},
           providers={"account": {"base_url": ALIAS_URL, "api_key": "${T6FDE_OTHER}"}})
    assert _cli(monkeypatch)[1:] == (ALIAS_URL, "sk-other")


def test_an_alias_of_another_model_does_not_change_the_openrouter_order(monkeypatch):
    _write({"default": "m2", "provider": "custom", "base_url": VENDOR_URL, "api_key": "${T6FDE_KEY}"},
           {"second": _alias(VENDOR_URL)})
    assert _cli(monkeypatch)[1:] == (VENDOR_URL, "sk-or-vendor")


def test_another_model_of_the_entry_named_custom_is_not_the_saved_pick(tmp_path, monkeypatch):
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _managed(tmp_path, monkeypatch, MANAGED)
    _write(providers={"custom": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}", "default_model": "m2"}})
    _pick_and_save("team-a")
    runtime = resolve_runtime_provider(requested="custom", target_model="m2")
    assert (runtime["base_url"], runtime["api_key"]) == (OTHER_URL, "sk-other")


def test_a_typed_provider_custom_is_the_entry_even_for_the_same_model(monkeypatch):
    _write({"default": "m", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"},
           providers={"custom": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}", "default_model": "m"}})
    assert _cli(monkeypatch, provider="custom") == ("m", OTHER_URL, "sk-other")
    assert _session(monkeypatch, provider="custom:custom") == ("m", OTHER_URL, "sk-other")
    assert _cli(monkeypatch) == ("m", ALIAS_URL, "sk-own")


@pytest.mark.parametrize("url", [ALIAS_URL, VENDOR_URL])
def test_a_typed_provider_is_not_replaced_by_the_default_alias(monkeypatch, url):
    _write({"default": "second", "provider": "openrouter"}, {"second": _alias(url)},
           providers={"lane": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}", "default_model": "adhoc-model"}})
    assert _session(monkeypatch, provider="lane") == ("adhoc-model", OTHER_URL, "sk-other")


@pytest.mark.parametrize("model, provider", [({"default": "adhoc-model", "base_url": ALIAS_URL}, "openrouter"),
                                             ({"default": "second"}, "openrouter"),
                                             ({"default": "adhoc-model", "base_url": ALIAS_URL, "saved_alias": "second"}, "custom")])
def test_a_resumed_session_treats_the_aliass_key_as_its_own(model, provider):
    """Its loss refuses the session; dropped, the next turn would run on another account's key."""
    from gateway.session_policy import build_policy
    from gateway.session_policy_credentials import _route_paths
    _write({**model, "provider": provider}, {"second": _alias(), "third": _alias(OTHER_URL)})
    policy = build_policy({"source": "cli", "cwd": os.fspath(get_hermes_home())}, _loaded(), private_secrets={})
    paths = _route_paths(policy)
    assert ("model_aliases", "second", "api_key") in paths
    assert ("model_aliases", "third", "api_key") not in paths


# 9 ── round 2


def test_a_healthy_alias_starts_beside_a_blank_old_save(monkeypatch):
    _write({"default": "old-model", "provider": "openrouter", "base_url": OTHER_URL},
           {"old": {**_alias(OTHER_URL, api_key="${T6FDE_BLANK}"), "model": "old-model"}, "working": _alias()})
    monkeypatch.setenv("T6FDE_BLANK", "")
    assert _session(monkeypatch, model="working") == ("adhoc-model", ALIAS_URL, "sk-own")
    with pytest.raises(ValueError, match="Alias `old` cannot be used"):
        _session(monkeypatch)


def test_the_entrys_own_url_reaches_the_entry_named_custom():
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _write({"default": "m", "provider": "custom", "base_url": ALIAS_URL, "api_key": "${T6FDE_KEY}"},
           providers={"custom": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}})
    for url, key in ((OTHER_URL, "sk-other"), (ALIAS_URL, "sk-own")):
        runtime = resolve_runtime_provider(requested="custom", target_model="m", explicit_base_url=url)
        assert (runtime["base_url"], runtime["api_key"]) == (url, key)


@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
def test_an_old_save_is_no_mirror_that_lends_a_keyless_alias_the_vendors_key(monkeypatch, url):
    _write({"default": "adhoc-model", "provider": "openrouter", "base_url": url},
           {"second": _alias(url), "keyless": _alias(url, key_env="")})
    assert _cli(monkeypatch, "keyless", provider="openrouter")[1:] == (url, KEYLESS)


@pytest.mark.parametrize("provider", ["openrouter", "deepseek", "anthropic"])
@pytest.mark.parametrize("url", [ALIAS_URL + "/anthropic", OTHER_URL + "/anthropic"])
def test_a_typed_key_stays_on_the_old_saves_host(monkeypatch, provider, url):
    _write({"default": "adhoc-model", "provider": provider, "base_url": url}, {"second": _alias(url, provider)})
    assert _cli(monkeypatch, api_key="sk-typed")[1:] == (url, "sk-typed")
    assert _session(monkeypatch, api_key="sk-typed")[1:] == (url, "sk-typed")


@pytest.mark.parametrize("stored, key", [(VENDOR_URL, "sk-or-vendor"), (ALIAS_URL, "sk-own")])
def test_a_resumed_tui_chat_gets_the_key_of_its_own_host(monkeypatch, stored, key):
    from tui_gateway import server
    monkeypatch.setattr(server, "_load_cfg", _loaded)
    _write({"default": "adhoc-model", "provider": "openrouter", "base_url": ALIAS_URL}, {"second": _alias(key_env="T6FDE_KEY")})
    row = {"model": "adhoc-model", "provider": "openrouter", "base_url": stored}
    _model, runtime = server._resolve_agent_model_runtime(row, None)
    assert (runtime["base_url"], runtime["api_key"]) == (stored, key)


@STARTS
@pytest.mark.parametrize("url", [VENDOR_URL, ALIAS_URL])
@pytest.mark.parametrize("value", ["", None])
def test_a_default_alias_whose_key_env_has_no_value_borrows_no_key(monkeypatch, start, url, value):
    _write({"default": "second", "provider": "openrouter"}, {"second": _alias(url, key_env="T6FDE_KEY")})
    monkeypatch.setenv("T6FDE_KEY", "") if value is not None else monkeypatch.delenv("T6FDE_KEY")
    try:
        key = start(monkeypatch)[2]
    except Exception as exc:
        assert "credential" in str(exc).lower() or "api key" in str(exc).lower()
    else:
        assert key == KEYLESS


def test_a_blank_saved_reference_is_not_replaced_by_a_managed_alias(tmp_path, monkeypatch):
    _managed(tmp_path, monkeypatch, {"model_aliases": {"team-a": {**MANAGED["model_aliases"]["team-a"], "model": "adhoc-model"}}})
    _write()
    _pick_and_save()
    monkeypatch.setenv("T6FDE_KEY", "")
    with pytest.raises(ValueError, match="Alias `second` cannot be used"):
        _cli(monkeypatch)


# 10 ── round 3


@pytest.mark.parametrize("provider, host", [("openrouter", "openrouter.ai"), ("deepseek", "api.deepseek.com"),
                                            ("anthropic", "api.anthropic.com")])
@pytest.mark.parametrize("url", [ALIAS_URL + "/anthropic", OTHER_URL + "/anthropic"])
@pytest.mark.parametrize("model", ["side-model", "adhoc-model"])
def test_an_entrys_own_vendor_key_goes_to_the_vendor_not_the_old_saves_host(provider, host, url, model):
    """The fallback, curator and background-review shape: a key and no URL."""
    from urllib.parse import urlparse
    from hermes_cli.fallback_config import fallback_entry_runtime_kwargs
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _write({"default": "adhoc-model", "provider": provider, "base_url": url}, {"second": _alias(url, provider)})
    runtime = resolve_runtime_provider(**fallback_entry_runtime_kwargs(
        {"provider": provider, "model": model, "api_key": "sk-entry"}))
    assert (urlparse(runtime["base_url"]).hostname, runtime["api_key"]) == (host, "sk-entry")


@STARTS
@pytest.mark.parametrize("change", [{"base_url": OTHER_URL}, {"model": "m2"}])
def test_a_saved_alias_that_changed_is_not_replaced_by_another_account(tmp_path, monkeypatch, start, change):
    from hermes_cli import managed_scope
    _managed(tmp_path, monkeypatch, MANAGED)
    _write()
    _pick_and_save("team-a")
    rows = MANAGED["model_aliases"]
    (tmp_path / "managed" / "config.yaml").write_text(
        yaml.safe_dump({"model_aliases": {**rows, "team-a": {**rows["team-a"], **change}}}), encoding="utf-8")
    managed_scope.invalidate_managed_cache()
    with pytest.raises(Exception, match="`team-a`") as refused:
        start(monkeypatch)
    assert "sk-" not in str(refused.value)


@STARTS
@pytest.mark.parametrize("url", [ALIAS_URL, OTHER_URL])
@pytest.mark.parametrize("field", ["default", "model"])
def test_an_old_save_finds_its_alias_by_either_model_field(monkeypatch, start, url, field):
    _write({field: "adhoc-model", "provider": "openrouter", "base_url": url},
           {"second": _alias(url), "third": {**_alias(url, api_key="${T6FDE_OTHER}"), "model": "m2"}})
    assert start(monkeypatch) == ("adhoc-model", url, "sk-own")


def test_another_endpoint_chosen_in_setup_forgets_the_saved_alias():
    from hermes_cli.config import clear_model_endpoint_credentials
    assert "saved_alias" not in clear_model_endpoint_credentials({"saved_alias": "team-a", "provider": "custom"})


@pytest.mark.parametrize("url", [ALIAS_URL, VENDOR_URL])
def test_a_scheduled_job_on_a_default_alias_sends_the_aliass_model(url):
    from cron.scheduler import _load_cron_job_config, _resolve_job_runtime

    def run(**job):
        job = {"id": "j", "name": "j", "prompt": "x", **job}
        runtime, model = _resolve_job_runtime(job, "j", _load_cron_job_config(job, "j", "j"))
        return model, runtime["base_url"], runtime["api_key"]

    _write({"default": "second", "provider": "anthropic"}, {"second": _alias(url)},
           providers={"lane": {"base_url": OTHER_URL, "api_key": "${T6FDE_OTHER}"}})
    assert run() == ("adhoc-model", url, "sk-own")
    assert run(model="m2", provider="lane") == ("m2", OTHER_URL, "sk-other")


def test_a_default_aliass_key_is_the_sessions_own_beside_a_model_key():
    from hermes_cli.runtime_provider_custom import alias_key_paths
    for key in ("", "${T6FDE_OTHER}"):
        _write({"default": "second", "provider": "openrouter", "api_key": key}, {"second": _alias(), "third": _alias(OTHER_URL)})
        assert alias_key_paths(_loaded()) == {("model_aliases", "second", "api_key")}
