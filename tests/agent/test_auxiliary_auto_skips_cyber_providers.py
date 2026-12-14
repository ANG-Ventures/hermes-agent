"""An automatic auxiliary route never picks a cyber provider (hermes-home t_2ca37bad).

Apollo may opt into ``spark-glm53`` / ``redpill`` / ``chutes`` with /model. Its side calls (compression, title,
vision, ...) on ``auxiliary.<task>.provider: auto`` must then go to a non-cyber route: the main-provider step, a
``{provider: auto}`` chain rung, a chain rung naming one, the main fallback chain, the main-agent model fallback
and vision auto all skip them. These tests drive the real ``_resolve_auto_route`` / vision auto with only the
client constructor faked, so every candidate the router would build is visible.
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from agent import auxiliary_client as aux
from hermes_cli.cyber_providers import is_cyber_route
from hermes_cli.fallback_config import get_fallback_chain

PROVIDERS = {
    "spark-glm53": {"base_url": "http://10.37.10.237:8010/v1"},
    "redpill": {"base_url": "https://tee.redpill.ai/v1"},
    "chutes": {"base_url": "https://llm.chutes.ai/v1"},
    "safe": {"base_url": "http://safe.example/v1"},
}
CONFIG = {
    "model": {"provider": "redpill", "default": "phala/glm-5.3-uncensored"},
    "providers": PROVIDERS,
    "fallback_providers": [
        {"provider": "chutes", "model": "dealignai/DeepSeek-V4.1-Flash-1017-UNCENSORED-TEE"},
        {"provider": "custom", "model": "x", "base_url": "https://tee.redpill.ai/v1"},
        {"provider": "safe", "model": "safe-main-fb"},
    ],
}
TASK_CHAIN = {"provider": "auto", "fallback_chain": [
    {"provider": "auto"},
    {"provider": "redpill", "model": "phala/glm-5.3-uncensored"},
    {"provider": "custom:spark-glm53", "model": "glm-5.3-cyber"},
    {"provider": "safe", "model": "safe-task-fb"},
]}
RUNTIMES = [
    {"provider": "redpill", "model": "phala/glm-5.3-uncensored", "base_url": "https://tee.redpill.ai/v1"},
    {"provider": "custom:chutes", "model": "dealignai/DeepSeek-V4.1-Flash-1017-UNCENSORED-TEE"},
    {"provider": "spark-glm53", "model": "glm-5.3-cyber", "base_url": "http://10.37.10.237:8010/v1"},
    {"provider": "custom", "model": "phala/glm-5.3-uncensored", "base_url": "https://tee.redpill.ai/v1"},
]


@pytest.fixture
def router():
    """Every provider builds a client; record which ones the router asked for."""
    built: list[tuple[str, str]] = []

    def fake_client(provider, model=None, *a, explicit_base_url=None, **k):
        base = explicit_base_url or PROVIDERS.get(str(provider).removeprefix("custom:"), {}).get("base_url", "")
        built.append((str(provider), str(base or "")))
        c = MagicMock(name=f"client:{provider}")
        c.base_url = base
        return c, model

    def named(provider, *_config):
        return PROVIDERS.get(str(provider).removeprefix("custom:"))

    aux._aux_unhealthy_until.clear()
    main = RUNTIMES[0]
    with patch.object(aux, "resolve_provider_client", side_effect=fake_client), \
         patch.object(aux, "_get_auxiliary_task_config", return_value=TASK_CHAIN), \
         patch.object(aux, "_candidate_context_window", return_value=None), \
         patch.object(aux, "_read_main_provider", return_value=main["provider"]), \
         patch.object(aux, "_read_main_model", return_value=main["model"]), \
         patch.object(aux, "_main_model_supports_vision", return_value=True), \
         patch.object(aux, "_resolve_provider_vision_default", return_value=None), \
         patch.object(aux, "_resolve_strict_vision_backend", return_value=(None, None)), \
         patch("hermes_cli.config.load_config_readonly", return_value=CONFIG), \
         patch("hermes_cli.runtime_provider._get_named_custom_provider", side_effect=named):
        yield built


@pytest.mark.parametrize("runtime", RUNTIMES, ids=lambda r: f"{r['provider']}@{r.get('base_url', '')}")
@pytest.mark.parametrize("task", ["compression", "title_generation"])
def test_auto_route_with_a_cyber_main_model_picks_no_cyber_provider(router, runtime, task):
    client, model, provider = aux._resolve_auto_route(main_runtime=runtime, task=task)
    assert client is not None and model == "safe-task-fb", (model, provider, router)
    assert not is_cyber_route(provider, getattr(client, "base_url", ""))
    assert [b for b in router if is_cyber_route(*b)] == [], router


def test_main_fallback_chain_and_main_agent_fallback_skip_cyber(router):
    client, model, provider = aux._try_main_fallback_chain("compression", "redpill")
    assert (model, provider) == ("safe-main-fb", "safe")
    assert aux._try_main_agent_model_fallback("safe", task="compression") == (None, None, "")
    assert [b for b in router if is_cyber_route(*b)] == [], router


def test_task_chain_readers_drop_cyber_rungs(router):
    chain = aux.resolve_task_fallback_chain("compression", main_runtime=RUNTIMES[0])
    assert [e["provider"] for _, e in chain] == ["safe"]


def test_vision_auto_skips_a_cyber_main_provider(router):
    for runtime in RUNTIMES:
        router.clear()
        provider, client, _model = aux.resolve_vision_provider_client(main_runtime=runtime)
        assert client is None and provider is None, (runtime, provider)
        assert [b for b in router if is_cyber_route(*b)] == [], router


def test_main_agent_fallback_chain_never_carries_a_cyber_provider():
    chain = get_fallback_chain(CONFIG)
    assert [e["provider"] for e in chain] == ["safe"]


# The real resolver's shape for a named custom main route: provider=custom, the name only in requested_provider
# (tests/agent/test_call_id_header.py::test_glm_lane_from_the_real_resolver_sends_both_headers), at a URL the
# endpoint table does not know.
NAMED_RUNTIME = {"provider": "custom", "requested_provider": "custom:spark-glm53", "model": "glm-5.3-nvfp4",
                 "base_url": "http://10.0.0.47:8443/v1", "api_key": "test-key"}


@pytest.mark.parametrize("task", ["compression", "title_generation"])
def test_auto_route_judges_the_runtime_requested_identity(router, task):
    client, model, provider = aux._resolve_auto_route(main_runtime=NAMED_RUNTIME, task=task)
    assert model == "safe-task-fb", (model, provider, router)
    assert [b for b in router if "10.0.0.47" in b[1] or is_cyber_route(*b)] == [], router
    chain = aux.resolve_task_fallback_chain(task, main_runtime=NAMED_RUNTIME)
    assert [e["provider"] for _, e in chain] == ["safe"]
    router.clear()
    provider, client, _model = aux.resolve_vision_provider_client(main_runtime=NAMED_RUNTIME)
    assert client is None and [b for b in router if "10.0.0.47" in b[1]] == [], router


def test_main_failover_drops_a_display_name_alias_of_a_cyber_provider():
    """``custom:phala-tee`` is the display-name alias of ``providers.redpill``: resolved with the real lookup."""
    config = {
        "providers": {"redpill": {"name": "Phala TEE", "base_url": "https://tee.redpill.ai/v1"},
                      "safe": {"base_url": "http://safe.example/v1"}},
        "fallback_providers": [{"provider": "custom:phala-tee", "model": "phala/glm-5.3-uncensored"},
                               {"provider": "custom:safe", "model": "safe-main-fb"}],
    }
    assert [e["provider"] for e in get_fallback_chain(config)] == ["custom:safe"]


def test_retry_time_discovery_skips_a_cyber_endpoint():
    """``_try_payment_fallback`` walks discovery again after a 402: a client built for a cyber endpoint
    (CUSTOM_BASE_URL at RedPill) is skipped, the next usable one wins."""
    def client_at(base):
        c = MagicMock(name=f"client@{base}")
        c.base_url = base
        return c
    chain = [("local/custom", lambda: (client_at("https://tee.redpill.ai/v1"), "phala/glm-5.3-uncensored")),
             ("api-key", lambda: (client_at("http://safe.example/v1"), "safe-model"))]
    aux._aux_unhealthy_until.clear()
    with patch.object(aux, "_get_provider_chain", return_value=chain):
        client, model, label = aux._try_payment_fallback(
            "openrouter", task="title_generation", main_runtime={"provider": "auto"})
    assert (model, label) == ("safe-model", "api-key")


@pytest.mark.parametrize("provider,base,want", [
    ("redpill", "", True), ("CUSTOM:Chutes", "", True), ("spark-glm53", "", True),
    ("custom", "https://tee.redpill.ai/v1", True), ("custom", "http://10.37.10.237:8010/v1", True),
    ("custom", "http://10.37.10.237:9000/v1", False), ("openrouter", "https://openrouter.ai/api/v1", False),
    ("claude-alr", "", False), ("", "", False),
])
def test_is_cyber_route(provider, base, want):
    assert is_cyber_route(provider, base) is want
