"""An API-key provider's key goes to one host: the model list asks the endpoint a turn would call with that key."""

from types import SimpleNamespace

import pytest

KIMI, MOONSHOT, RELAY = "https://api.kimi.com/coding", "https://api.moonshot.ai/v1", "https://relay.example/v1"
CODE_KEY, PLATFORM_KEY = "sk-kimi-" + "t" * 24, "test-platform-key"


@pytest.fixture
def hosts(monkeypatch):
    """``hosts(saved, ...)`` -> (urls the model list sent the key to, url the turn sends it to)."""
    from hermes_cli import models
    from hermes_cli.auth import PROVIDER_REGISTRY
    from hermes_cli.auth_commands import auth_add_command
    from hermes_cli.config import atomic_config_write
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_constants import get_hermes_home
    from providers import get_provider_profile

    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *_a, **_k: {})
    monkeypatch.setattr("hermes_cli.auth.detect_zai_endpoint", lambda key, timeout=8.0: {
        "id": "coding-global", "base_url": "https://api.z.ai/api/coding/paas/v4", "model": "m", "label": "l"})

    def run(saved, provider, key, *, env_url="", base_url="", pooled=True, extra=None):
        row = PROVIDER_REGISTRY[provider]
        for var in (*row.api_key_env_vars, row.base_url_env_var):
            if var:
                monkeypatch.delenv(var, raising=False)
        model = {"provider": saved, "default": "some-model", **({"base_url": base_url} if base_url else {})}
        atomic_config_write(get_hermes_home() / "config.yaml", {"model": model, **(extra or {})})
        if pooled:
            auth_add_command(SimpleNamespace(provider=provider, auth_type="api-key", api_key=key, label="t"))
        else:
            monkeypatch.setenv(row.api_key_env_vars[0], key)
        if env_url:
            monkeypatch.setenv(row.base_url_env_var, env_url)
        sent = []
        monkeypatch.setattr(type(get_provider_profile(provider)), "fetch_models",
                            lambda self, *, api_key=None, base_url=None, **_: sent.append((api_key, base_url)) or ["some-model"])
        monkeypatch.setattr(models, "fetch_api_models", lambda k, url, *_a, **_k: sent.append((k, url)) or ["some-model"])
        models.provider_model_ids(saved, force_refresh=True)
        turn = resolve_runtime_provider(requested=saved)
        assert {k for k, _url in sent} == {turn["api_key"]}
        return {url for _k, url in sent}, turn["base_url"]
    return run


@pytest.mark.parametrize("saved", ["kimi-coding", "kimi-for-coding"])
@pytest.mark.parametrize("base_url", ["", MOONSHOT])  # ``/model`` saves the registry default; it names no relay
@pytest.mark.parametrize("env_url, key, host", [
    ("", PLATFORM_KEY, MOONSHOT), ("", CODE_KEY, KIMI), (RELAY, PLATFORM_KEY, RELAY), (RELAY, CODE_KEY, RELAY)])
def test_a_pooled_kimi_key_is_listed_and_used_at_one_host(hosts, saved, base_url, env_url, key, host):
    assert hosts(saved, "kimi-coding", key, env_url=env_url, base_url=base_url) == ({host}, host)


@pytest.mark.parametrize("provider", ["alibaba", "deepseek", "gmi", "minimax", "nvidia", "xai", "zai"])
def test_a_pooled_key_follows_the_providers_base_url_variable(hosts, provider):
    assert hosts(provider, provider, PLATFORM_KEY, env_url=RELAY) == ({RELAY}, RELAY)


def test_a_pooled_zai_key_is_used_at_its_detected_plan_endpoint(hosts):
    from hermes_cli.auth_zai_kimi import detect_cached_zai_base_url
    plan, general = "https://api.z.ai/api/coding/paas/v4", "https://api.z.ai/api/paas/v4"
    assert hosts("zai", "zai", PLATFORM_KEY) == ({general}, general)  # no probe for a pooled key
    assert detect_cached_zai_base_url(PLATFORM_KEY, general) == plan
    from hermes_cli import models
    from hermes_cli.runtime_provider import resolve_runtime_provider
    assert models._api_key_credentials("zai")[1] == resolve_runtime_provider(requested="zai")["base_url"] == plan


@pytest.mark.parametrize("pooled", [True, False])
@pytest.mark.parametrize("alias, provider", [("glm", "zai"), ("grok", "xai"), ("dashscope", "alibaba"), ("kimi", "kimi-coding")])
def test_model_base_url_under_an_alias_gets_no_key(hosts, alias, provider, pooled):
    """A turn ignores ``model.base_url`` there, so the model list must not send the vendor's key to it."""
    listed, turn = hosts(alias, provider, PLATFORM_KEY, base_url=RELAY, pooled=pooled)
    assert listed == {turn} and turn != RELAY


def test_model_base_url_does_not_get_a_key_bound_to_another_url(hosts):
    env_url = "https://env.example/v1"
    assert hosts("deepseek", "deepseek", PLATFORM_KEY, env_url=env_url, base_url=RELAY, pooled=False) == ({env_url}, env_url)
    # The control: with nothing binding the key, both use model.base_url.
    assert hosts("gmi", "gmi", PLATFORM_KEY, base_url=RELAY) == ({RELAY}, RELAY)


def test_a_relay_with_its_own_key_never_gets_the_vendors(hosts):
    entry = {"providers": {"my-relay": {"base_url": RELAY, "api_key": "test-relay-key"}}}
    assert hosts("deepseek", "deepseek", PLATFORM_KEY, base_url=RELAY, extra=entry) == ({RELAY}, RELAY)


def test_a_rotated_key_goes_where_the_first_pick_went(monkeypatch):
    from agent.credential_pool import load_pool
    from hermes_cli.auth_commands import auth_add_command
    monkeypatch.delenv("KIMI_BASE_URL", raising=False)
    for key in (PLATFORM_KEY, CODE_KEY):
        auth_add_command(SimpleNamespace(provider="kimi-coding", auth_type="api-key", api_key=key, label=key))
    assert {e.access_token: e.runtime_base_url for e in load_pool("kimi-coding").entries()} == {PLATFORM_KEY: MOONSHOT, CODE_KEY: KIMI}
    monkeypatch.setenv("KIMI_BASE_URL", RELAY)
    assert {e.runtime_base_url for e in load_pool("kimi-coding").entries()} == {RELAY}


@pytest.mark.parametrize("provider", ["deepseek", "ollama-cloud"])
def test_a_rotated_key_stays_on_the_configured_relay(provider):
    from agent.credential_pool import load_pool
    from hermes_cli.auth_commands import auth_add_command
    from hermes_cli.config import atomic_config_write
    from hermes_constants import get_hermes_home
    atomic_config_write(get_hermes_home() / "config.yaml", {"model": {"provider": provider, "base_url": RELAY}})
    for key in ("test-key-one", "test-key-two"):
        auth_add_command(SimpleNamespace(provider=provider, auth_type="api-key", api_key=key, label=key))
    assert [e.runtime_base_url for e in load_pool(provider).entries()] == [RELAY, RELAY]


@pytest.mark.parametrize("provider, key_var, url_var, own", [
    ("openai-api", "OPENAI_API_KEY", "OPENAI_BASE_URL", "https://api.openai.com/v1"),
    ("ollama-cloud", "OLLAMA_API_KEY", "OLLAMA_BASE_URL", "https://ollama.com/v1")])
def test_a_variable_that_names_other_servers_does_not_move_a_pooled_key(monkeypatch, provider, key_var, url_var, own):
    from agent.credential_pool import load_pool
    from hermes_cli.auth_commands import auth_add_command
    monkeypatch.delenv(key_var, raising=False)
    auth_add_command(SimpleNamespace(provider=provider, auth_type="api-key", api_key=PLATFORM_KEY, label="t"))
    monkeypatch.setenv(url_var, RELAY)
    assert [e.runtime_base_url for e in load_pool(provider).entries()] == [own]


def _setup(config, provider, *keys):
    from hermes_cli.auth_commands import auth_add_command
    from hermes_cli.config import atomic_config_write
    from hermes_constants import get_hermes_home
    atomic_config_write(get_hermes_home() / "config.yaml", config)
    for key in keys:
        auth_add_command(SimpleNamespace(provider=provider, auth_type="api-key", api_key=key, label=key))


def test_a_rotated_key_does_not_go_to_a_relay_with_its_own_key():
    from agent.credential_pool import load_pool
    _setup({"model": {"provider": "deepseek", "base_url": RELAY},
            "providers": {"my-relay": {"base_url": RELAY, "api_key": "test-relay-key"}}}, "deepseek", "test-key-one", "test-key-two")
    assert RELAY not in {e.runtime_base_url for e in load_pool("deepseek").entries()}


def test_a_kimi_code_key_beside_a_relay_with_its_own_key(monkeypatch):
    """The turn calls the relay with the relay's key; the pooled key itself never belongs at Moonshot."""
    from agent.credential_pool import load_pool
    from hermes_cli.runtime_provider import resolve_runtime_provider
    monkeypatch.delenv("KIMI_BASE_URL", raising=False)
    _setup({"model": {"provider": "kimi-coding", "default": "m", "base_url": RELAY},
            "providers": {"my-relay": {"base_url": RELAY, "api_key": "test-relay-key"}}}, "kimi-coding", CODE_KEY)
    turn = resolve_runtime_provider(requested="kimi-coding")
    assert (turn["api_key"], turn["base_url"]) == ("test-relay-key", RELAY)
    assert [e.runtime_base_url for e in load_pool("kimi-coding").entries()] == [KIMI]


def test_an_unpooled_kimi_key_follows_kimi_base_url(monkeypatch):
    from hermes_cli import models
    from hermes_cli.runtime_provider import resolve_runtime_provider
    for var in ("KIMI_API_KEY", "KIMI_CODING_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DIRECT_KIMI_KEY", CODE_KEY)
    monkeypatch.setenv("KIMI_BASE_URL", RELAY)
    _setup({"model": {"provider": "kimi-coding", "default": "m", "base_url": MOONSHOT, "key_env": "DIRECT_KIMI_KEY"}}, "kimi-coding")
    turn = resolve_runtime_provider(requested="kimi-coding")
    assert models._api_key_credentials("kimi-coding") == (turn["api_key"], turn["base_url"]) == (CODE_KEY, RELAY)


def test_the_list_follows_the_least_used_strategy(monkeypatch):
    from hermes_cli import models
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _setup({"model": {"provider": "deepseek", "default": "m"}, "credential_pool_strategies": {"deepseek": "least_used"}},
           "deepseek", "test-key-one", "test-key-two")
    resolve_runtime_provider(requested="deepseek")
    listed = models._api_key_credentials("deepseek")[0]
    assert listed == models._api_key_credentials("deepseek")[0] == resolve_runtime_provider(requested="deepseek")["api_key"]


def test_the_ollama_cloud_list_uses_the_pooled_key_at_its_host(monkeypatch):
    from hermes_cli import models
    _setup({"model": {"provider": "ollama-cloud", "default": "m"}}, "ollama-cloud", PLATFORM_KEY)
    monkeypatch.setenv("OLLAMA_API_KEY", PLATFORM_KEY)
    monkeypatch.setenv("OLLAMA_BASE_URL", RELAY)
    sent = []
    monkeypatch.setattr(models, "fetch_api_models", lambda k, url, *_a, **_k: sent.append((k, url)) or ["m"])
    models.provider_model_ids("ollama-cloud", force_refresh=True)
    assert sent == [(PLATFORM_KEY, "https://ollama.com/v1")]


def test_the_list_uses_the_key_a_turn_picks(monkeypatch):
    """The pool's first row, not the key in ``.env``, when each has its own endpoint."""
    from hermes_cli import models
    from hermes_cli.runtime_provider import resolve_runtime_provider
    _setup({"model": {"provider": "deepseek", "default": "m", "base_url": RELAY}}, "deepseek", "test-pool-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-env-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://env.example/v1")
    turn = resolve_runtime_provider(requested="deepseek")
    assert models._api_key_credentials("deepseek") == (turn["api_key"], turn["base_url"]) == ("test-pool-key", RELAY)


def test_a_key_named_by_the_model_block_stays_on_the_url_beside_it(monkeypatch):
    from hermes_cli import models
    from hermes_cli.runtime_provider import resolve_runtime_provider
    vendor = "https://api.deepseek.com/v1"
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DIRECT_DEEPSEEK_KEY", "test-direct-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", RELAY)
    _setup({"model": {"provider": "deepseek", "default": "m", "base_url": vendor, "key_env": "DIRECT_DEEPSEEK_KEY"}}, "deepseek")
    turn = resolve_runtime_provider(requested="deepseek")
    assert models._api_key_credentials("deepseek") == (turn["api_key"], turn["base_url"]) == ("test-direct-key", vendor)


def test_neither_a_cache_check_nor_a_list_probes_for_a_key_on_a_relay(monkeypatch):
    from hermes_cli import models
    for var in ("GLM_API_KEY", "ZAI_API_KEY", "Z_AI_API_KEY", "GLM_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    _setup({"model": {"provider": "zai", "default": "m", "base_url": RELAY}}, "zai", PLATFORM_KEY)
    probes = []
    monkeypatch.setattr("hermes_cli.auth.detect_zai_endpoint", lambda key, timeout=8.0: probes.append(key))
    models._credential_fingerprint("zai")
    assert models._api_key_credentials("zai") == (PLATFORM_KEY, RELAY)
    assert probes == []


def test_neither_a_cache_check_nor_a_list_downloads_the_models_dev_catalog(monkeypatch):
    from agent import models_dev
    from hermes_cli import models
    _setup({"model": {"provider": "deepseek", "default": "m"}}, "deepseek", PLATFORM_KEY)
    downloads = []
    monkeypatch.setattr(models_dev, "_models_dev_cache", {})
    monkeypatch.setattr(models_dev, "_models_dev_retry_after", 0)
    monkeypatch.setattr(models_dev, "_load_disk_cache", dict)
    monkeypatch.setattr(models_dev, "_disk_cache_age_seconds", lambda: None)
    monkeypatch.setattr(models_dev, "_fetch_models_dev_from_network", lambda *_a, **_k: downloads.append(1) or {})
    models._credential_fingerprint("deepseek")
    assert models._api_key_credentials("deepseek")[0] == PLATFORM_KEY
    assert downloads == []


def test_a_new_relay_is_not_served_the_old_relays_models():
    from hermes_cli import models
    from hermes_cli.config import atomic_config_write
    from hermes_constants import get_hermes_home
    config = {"model": {"provider": "gmi", "default": "m", "base_url": RELAY}}
    _setup(config, "gmi", PLATFORM_KEY)
    before = models._credential_fingerprint("gmi")
    config["model"]["base_url"] = "https://other-relay.example/v1"
    atomic_config_write(get_hermes_home() / "config.yaml", config)
    assert models._credential_fingerprint("gmi") != before
