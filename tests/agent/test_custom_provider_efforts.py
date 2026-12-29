"""t_58a4be06: a custom endpoint with a closed reasoning-effort set (Refuseless Kimi K3.1 accepts only
low/high/max) got the session effort verbatim, 400'd, and the turn fell back to another provider.
``providers.<name>.reasoning_efforts`` now clamps the wire effort."""
from types import SimpleNamespace

import pytest

from agent.chat_completion_helpers import _reasoning_config_for_wire
from agent.custom_provider_efforts import clamp_custom_reasoning_config, custom_effort_policy
from agent.reasoning_effort import KIMI_K3_OVERRIDES, effort_display_label
from hermes_cli.config_providers import providers_dict_to_custom_providers

URL = "https://api.refuseless.com/v1"
KIMI = "kimi-k3.1-pro-abliterated"


def _entries(**entry):
    return providers_dict_to_custom_providers({"refuseless": {"base_url": URL, **entry}})


def _agent(effort, model=KIMI, provider="custom", custom_providers=None, enabled=True):
    return SimpleNamespace(
        reasoning_config={"enabled": enabled, "effort": effort}, provider=provider, model=model,
        base_url=URL, api_mode="chat_completions", _custom_providers=custom_providers or [],
    )


def test_config_normalization_keeps_declared_efforts():
    (entry,) = _entries(reasoning_efforts=["Low", "high", "max"], models={"m": {}})
    assert entry["reasoning_efforts"] == ["low", "high", "max"]


@pytest.mark.parametrize("effort,wire", [
    ("medium", "high"), ("xhigh", "max"), ("high", "high"), ("max", "max"), ("low", "low"), ("ultra", "max"),
])
def test_kimi_k3_on_custom_endpoint_clamps_with_vendor_mapping(effort, wire):
    """Live refuseless shape plus the declaration: K3 set + K3 mapping (medium->high, xhigh->max)."""
    cps = _entries(api_mode="chat_completions", reasoning_efforts=["low", "high", "max"],
                   models={KIMI: {"context_length": 1048576}})
    assert _reasoning_config_for_wire(_agent(effort, custom_providers=cps))["effort"] == wire


@pytest.mark.parametrize("provider", ["refuseless", "Refuseless", "custom:refuseless"])
def test_a_session_on_the_named_entry_is_clamped(provider):
    """The live 400s (t_5edf6ade): the route's provider is the entry's own name, not ``custom``."""
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={KIMI: {}})
    assert _reasoning_config_for_wire(_agent("medium", provider=provider, custom_providers=cps))["effort"] == "high"


def test_a_fallback_onto_the_named_entry_is_clamped_and_the_way_back_is_not():
    """The effort is checked against the route each request leaves on, so a swap needs no second 400."""
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={KIMI: {}})
    agent = _agent("medium", model="fable", provider="claude-alr", custom_providers=cps)
    agent.base_url = "http://127.0.0.1:18818/anthropic"
    assert _reasoning_config_for_wire(agent)["effort"] == "medium"
    agent.provider, agent.model, agent.base_url = "refuseless", KIMI, URL
    assert _reasoning_config_for_wire(agent)["effort"] == "high"
    agent.provider, agent.model, agent.base_url = "claude-alr", "fable", "http://127.0.0.1:18818/anthropic"
    assert _reasoning_config_for_wire(agent)["effort"] == "medium"


def test_unset_effort_default_is_clamped_too():
    """The bug's default case: no /reasoning set -> custom default medium -> must go out as high."""
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={KIMI: {}})
    agent = _agent("medium", custom_providers=cps)
    agent.reasoning_config = None
    assert _reasoning_config_for_wire(agent)["effort"] == "high"


def test_declared_set_on_non_kimi_model_clamps_to_nearest_weaker():
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={"other-model": {}})
    assert custom_effort_policy("custom", "other-model", URL, cps) == (("low", "high", "max"), None)
    assert _reasoning_config_for_wire(_agent("xhigh", "other-model", custom_providers=cps))["effort"] == "high"
    assert _reasoning_config_for_wire(_agent("medium", "other-model", custom_providers=cps))["effort"] == "low"


def test_per_model_declaration_wins_over_entry():
    cps = _entries(reasoning_efforts=["low", "medium", "high"], models={"a": {"reasoning_efforts": ["high", "max"]}, "b": {}})
    assert custom_effort_policy("custom", "a", URL, cps)[0] == ("high", "max")
    assert custom_effort_policy("custom", "b", URL, cps)[0] == ("low", "medium", "high")


def test_declared_kimi_set_uses_k3_mapping():
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={KIMI: {}})
    assert custom_effort_policy("custom", KIMI, URL, cps) == (("low", "high", "max"), KIMI_K3_OVERRIDES)


def test_unrelated_routes_are_untouched():
    cps = _entries(reasoning_efforts=["low", "high", "max"], models={"m": {}})
    # undeclared non-Kimi model, another base_url, a non-custom provider, another provider key
    assert custom_effort_policy("custom", "gpt-oss-120b", "https://elsewhere/v1", cps) is None
    assert custom_effort_policy("custom", "m", "https://elsewhere/v1", cps) is None
    assert custom_effort_policy("openrouter", KIMI, URL, cps) is None
    assert custom_effort_policy("custom:other", "m", URL, cps) is None
    assert custom_effort_policy("custom:refuseless", "m", URL, cps)[0] == ("low", "high", "max")
    # without a base_url (label paths) only an entry that lists the model by name matches
    assert custom_effort_policy("custom", "m", None, cps)[0] == ("low", "high", "max")
    assert custom_effort_policy("custom", "unlisted", None, cps) is None
    # nothing declared -> nothing inferred, even for a Kimi K3 slug (relays accept medium)
    undeclared = _entries(models={KIMI: {}})
    assert custom_effort_policy("custom", KIMI, URL, undeclared) is None
    assert _reasoning_config_for_wire(_agent("medium", custom_providers=undeclared))["effort"] == "medium"
    # a non-list cache (agent stubs) is treated as empty
    assert custom_effort_policy("custom", "m", URL, lambda: None) is None


def test_disabled_and_unset_configs_pass_through():
    off = {"enabled": False, "effort": "none"}
    assert clamp_custom_reasoning_config(off, "custom", KIMI, URL, []) is off
    assert clamp_custom_reasoning_config(None, "custom", KIMI, URL, []) is None
    assert clamp_custom_reasoning_config({"enabled": True}, "custom", KIMI, URL, []) == {"enabled": True}


def test_reasoning_label_says_what_the_route_sends(monkeypatch):
    import hermes_cli.config as config_mod
    monkeypatch.setattr(config_mod, "load_config_readonly", lambda: {
        "providers": {"refuseless": {"base_url": URL, "reasoning_efforts": ["low", "high", "max"], "models": {"m": {}, KIMI: {}}}}})
    assert effort_display_label("xhigh", "custom", "m") == "xhigh (sends high on this route)"
    assert effort_display_label("high", "custom", "m") == "high"
    assert effort_display_label("medium", "custom", KIMI) == "medium (sends high on this route)"
    assert effort_display_label("medium", "refuseless", KIMI) == "medium (sends high on this route)"
    assert effort_display_label("medium", "custom", "unlisted") == "medium"
    assert effort_display_label("xhigh", "openrouter", KIMI) == "xhigh"
