"""A summary fallback's key only goes to the endpoint it was resolved with (t_5f4f39ef, 8da399abef62).

Config, route resolution and client construction are real; only the wire is a recorder, so each
assertion is on the address and key a request would have left with.
"""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from agent import auxiliary_client as aux
from agent.context_compressor import (
    _SUMMARY_REFUSALS, ContextCompressor, _compression_refusal_fallback_routes, pin_summary_route,
)
from agent.conversation_compression import resolve_compression_fallback_route
from plugins.context_engine.lcm import escalation
from hermes_constants import get_hermes_home

PROXY_A = "https://proxy-a.example/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
PRIMARY = (PROXY_A, "KEY-A", "primary/model")


@pytest.fixture
def wire(monkeypatch):
    """``wire(chain)`` configures the chain; the returned list records every request sent. The primary refuses."""
    sent = []

    def record(client, kwargs, **_):
        sent.append((str(client.base_url).rstrip("/"), str(client.api_key), kwargs["model"]))
        refused = kwargs["model"] == PRIMARY[2]
        message = SimpleNamespace(content="" if refused else "a summary", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="content_filter" if refused else "stop")],
            usage=None, model=kwargs["model"])

    def configure(*chain, providers=None):
        (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
            "model": {"provider": "custom", "default": "chat-model",
                      "base_url": "https://chat.example/v1", "api_key": "KEY-CHAT"},
            "providers": providers or {},
            "auxiliary": {"compression": {"provider": "openrouter", "model": PRIMARY[2], "base_url": PROXY_A,
                                          "api_key": "KEY-A", "fallback_chain": list(chain)}},
        }), encoding="utf-8")
        return sent

    monkeypatch.setattr(aux, "_relay_sync_completion", record)
    monkeypatch.setenv("OPENROUTER_API_KEY", "KEY-OPENROUTER-ENV")
    monkeypatch.setenv("BACKUP_KEY", "KEY-B")
    for clear in (_SUMMARY_REFUSALS.clear, escalation._SUMMARY_REFUSALS.clear, aux._client_cache.clear):
        clear()
    yield configure
    aux._client_cache.clear()


def _compressor():
    with patch("agent.context_compressor.get_model_context_length", return_value=100_000):
        return ContextCompressor(model="chat-model", provider="custom", base_url="https://chat.example/v1",
                                 api_key="KEY-CHAT", quiet_mode=True)


TURNS = [{"role": "user", "content": "do something"}, {"role": "assistant", "content": "ok"}]


def _lcm_refusal_hop():
    escalation._invoke_summary_llm_chain("summarise this", 1000, segment_key="segment")


def _builtin_stall_retry():
    route = resolve_compression_fallback_route()
    if route is not None:
        with pin_summary_route(route):
            _compressor()._generate_summary(TURNS)


def _builtin_refusal_retry():
    _compressor()._generate_summary(TURNS)


# (path, requests the primary gets before the fallback)
PATHS = [
    pytest.param(_lcm_refusal_hop, [PRIMARY], id="lcm-refusal-hop"),
    pytest.param(_builtin_stall_retry, [], id="builtin-stall-retry"),
    pytest.param(_builtin_refusal_retry, [PRIMARY], id="builtin-refusal-retry"),
]


@pytest.mark.parametrize("key", [{"api_key": "KEY-B"}, {"key_env": "BACKUP_KEY"}], ids=["inline", "key_env"])
@pytest.mark.parametrize("path, before", PATHS)
def test_backup_key_goes_to_the_backups_own_endpoint(wire, path, before, key):
    sent = wire({"provider": "openrouter", "model": "backup/model", **key})
    path()
    assert sent == [*before, (OPENROUTER, "KEY-B", "backup/model")]


@pytest.mark.parametrize("provider, own", [("openrouter", OPENROUTER), ("anthropic", "https://api.anthropic.com")])
@pytest.mark.parametrize("path, before", PATHS)
def test_backup_key_does_not_follow_a_pool_credential_to_its_proxy(wire, monkeypatch, path, before, provider, own):
    """A pool row's URL belongs to the row's key, not to the backup's (Prism 02c9f824f23c)."""
    row = SimpleNamespace(runtime_api_key="KEY-POOL", runtime_base_url="https://proxy-b.example/v1")
    monkeypatch.setattr(aux, "_select_pool_entry", lambda *_a, **_kw: (True, row))
    sent = wire({"provider": provider, "model": "backup-model", "api_key": "KEY-B"})
    path()
    assert sent == [*before, (own, "KEY-B", "backup-model")]


MOONSHOT_KEY, KIMI_CODE_KEY = "sk-made-up-moonshot", "sk-kimi-made-up-code"
KIMI_CODE = "https://api.kimi.com/coding"


@pytest.mark.parametrize("provider, key_var, stored, backup, own", [
    pytest.param("kimi-coding", "KIMI_API_KEY", MOONSHOT_KEY, KIMI_CODE_KEY, KIMI_CODE, id="kimi-code-backup"),
    pytest.param("kimi-coding", "KIMI_API_KEY", KIMI_CODE_KEY, MOONSHOT_KEY, "https://api.moonshot.ai/v1",
                 id="moonshot-backup"),
    pytest.param("moonshot", "KIMI_API_KEY", MOONSHOT_KEY, KIMI_CODE_KEY, KIMI_CODE, id="alias"),
    pytest.param("kimi-coding-cn", "KIMI_CN_API_KEY", KIMI_CODE_KEY, MOONSHOT_KEY, "https://api.moonshot.cn/v1",
                 id="moonshot-cn-backup"),
])
@pytest.mark.parametrize("path, before", PATHS)
def test_backup_key_picks_its_own_endpoint_by_prefix(wire, monkeypatch, path, before, provider, key_var, stored, backup, own):
    """The stored key's prefix chose the endpoint and only the key was swapped (Prism 27be7c9f182f)."""
    for var in ("KIMI_BASE_URL", "KIMI_CODING_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv(key_var, stored)
    sent = wire({"provider": provider, "model": "k3", "api_key": backup})
    path()
    assert sent == [*before, (own, backup, "k3")]


@pytest.mark.parametrize("path, before", PATHS)
def test_configured_kimi_url_still_outranks_the_key_prefix(wire, monkeypatch, path, before):
    monkeypatch.setenv("KIMI_API_KEY", MOONSHOT_KEY)
    monkeypatch.setenv("KIMI_BASE_URL", "https://kimi-gateway.example/v1")
    sent = wire({"provider": "kimi-coding", "model": "k3", "api_key": KIMI_CODE_KEY})
    path()
    assert sent == [*before, ("https://kimi-gateway.example/v1", KIMI_CODE_KEY, "k3")]


@pytest.mark.parametrize("name", ["claude", "anthropic"])
@pytest.mark.parametrize("path, before", PATHS)
def test_key_for_a_named_relay_goes_to_the_relay(wire, path, before, name):
    """A ``providers.anthropic`` relay is found under the alias too, so no public URL replaces it (ee68d411be20)."""
    relay = "https://relay.example/anthropic"
    sent = wire({"provider": name, "model": "backup-model", "api_key": "PROXY-KEY"},
                providers={"anthropic": {"base_url": relay, "transport": "anthropic_messages"}})
    path()
    assert sent == [*before, (relay, "PROXY-KEY", "backup-model")]


def test_refusal_routes_keep_the_entrys_transport(wire):
    wire({"provider": "custom", "model": "m", "base_url": "https://b.example/v1", "api_key": "KEY-B",
          "transport": "anthropic_messages"})
    [lcm], [builtin] = escalation._refusal_fallback_routes(), _compression_refusal_fallback_routes()
    assert lcm["api_mode"] == builtin["api_mode"] == "anthropic_messages"


@pytest.mark.parametrize("name", ["or", "openrouter"])
@pytest.mark.parametrize("path, before", PATHS)
def test_openrouter_key_ignores_a_named_entry_the_router_never_reads(wire, monkeypatch, path, before, name):
    """The router's OpenRouter branch runs before the named lookup, so ``providers.openrouter`` supplies no URL
    and the pool row's would be used (ee68d411be20, second form)."""
    row = SimpleNamespace(runtime_api_key="KEY-POOL", runtime_base_url="https://pool.example/v1")
    monkeypatch.setattr(aux, "_select_pool_entry", lambda *_a, **_kw: (True, row))
    sent = wire({"provider": name, "model": "backup-model", "api_key": "KEY-B"},
                providers={"openrouter": {"base_url": "https://named.example/v1"}})
    path()
    assert sent == [*before, (OPENROUTER, "KEY-B", "backup-model")]


@pytest.mark.parametrize("path, before", PATHS)
def test_url_without_a_key_on_a_builtin_provider_is_skipped(wire, caplog, path, before):
    """The provider's stored key never goes to the entry's URL; the next entry is used instead."""
    sent = wire(
        {"provider": "openrouter", "model": "elsewhere/model", "base_url": "https://other.example/v1"},
        {"provider": "custom", "model": "local", "base_url": "http://localhost:8080/v1"},
    )
    with caplog.at_level(logging.WARNING, logger="agent.auxiliary_chain_entry"):
        path()
    assert sent == [*before, ("http://localhost:8080/v1", "no-key-required", "local")]
    skips = [r.getMessage() for r in caplog.records if r.name == "agent.auxiliary_chain_entry"]
    assert len(skips) == 1 and "fallback_chain[0] (openrouter) skipped" in skips[0]
