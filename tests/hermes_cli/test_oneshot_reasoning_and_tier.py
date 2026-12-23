"""Provider-prefixed ``-m`` ids keep their fast tier (t_bffecae7). ``-z`` runs through the gateway."""

import pytest

from hermes_cli.fast_mode_contracts import normalize_fast_model_id, ultrafast_contract_accepts
from hermes_cli.models import model_supports_ultrafast, service_tier_request_overrides


@pytest.mark.parametrize("prefix", ["openai-codex/", "openai-api/", "openai/", "OpenAI-Codex/"])
def test_provider_prefix_does_not_change_ultrafast_contract(prefix):
    assert normalize_fast_model_id(prefix + "gpt-6-astra") == "gpt-6-astra"
    assert ultrafast_contract_accepts(prefix + "gpt-6-astra") is ultrafast_contract_accepts("gpt-6-astra")
    assert model_supports_ultrafast(prefix + "gpt-6-astra") is model_supports_ultrafast("gpt-6-astra")


def test_prefixed_model_gets_same_tier_overrides_as_bare(caplog):
    bare = service_tier_request_overrides(
        model="gpt-6-astra", provider="openai-codex", api_mode="codex_responses", tier="ultrafast"
    )
    with caplog.at_level("WARNING"):
        prefixed = service_tier_request_overrides(
            model="openai-codex/gpt-6-astra",
            provider="openai-codex",
            api_mode="codex_responses",
            tier="ultrafast",
        )
    assert bare == {"service_tier": "ultrafast"}
    assert prefixed == bare
    assert "openai-codex/openai-codex/" not in caplog.text


def test_provider_prefix_does_not_unlock_non_native_route():
    # The prefix is only stripped for the model lookup; route gating still decides.
    assert service_tier_request_overrides(
        model="openai-codex/gpt-6-astra", provider="openrouter", api_mode="chat_completions", tier="ultrafast"
    ) == {}
