"""A rejected leaf must reach the configured larger-window compression seat."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent import auxiliary_client as aux
from agent import auxiliary_error_policy as aux_errors
from plugins.context_engine.lcm import escalation


class PromptTooLong(Exception):
    status_code = 500


def test_leaf_prompt_too_long_uses_configured_chain_at_level_one(monkeypatch):
    # Captured bpr error text; no live provider traffic or credentials.
    source = "conversation detail and decisions. " * 40000
    rejected = PromptTooLong("500 Claude Code returned an error result: Prompt is too long")
    primary = MagicMock()
    primary.base_url = "https://bpr.invalid/v1"
    fallback = MagicMock()
    fallback.base_url = "https://luna.invalid/v1"
    served = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Decisions retained."), finish_reason="stop")]
    )
    seen = []

    def primary_route(provider, model=None, **kwargs):
        return primary, "claude-sonnet-5-5"

    def fallback_route(entry):
        assert entry["model"] == "gpt-6-luna-900k"
        return fallback, entry["model"]

    def capture_primary(**kwargs):
        seen.append(("primary", kwargs["messages"][0]["content"]))
        raise rejected

    def capture_fallback(**kwargs):
        seen.append(("fallback", kwargs["messages"][0]["content"]))
        return served

    primary.chat.completions.create.side_effect = capture_primary
    fallback.chat.completions.create.side_effect = capture_fallback
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("claude-bpr", "claude-sonnet-5-5", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", primary_route)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: {
        "provider": "claude-bpr", "model": "claude-sonnet-5-5",
        "fallback_chain": [{"provider": "openai-codex", "model": "gpt-6-luna-900k"}],
    })
    monkeypatch.setattr(aux, "_resolve_fallback_entry", fallback_route)
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 2)
    monkeypatch.setattr(aux, "_TRANSIENT_RETRY_BACKOFF_BASE", 0)
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    result, level = escalation.summarize_with_escalation(
        source, source_tokens=300000, token_budget=2000,
    )
    assert (result, level) == ("Decisions retained.", 1)
    assert [name for name, _ in seen] == ["primary", "fallback"]
    assert seen[0][1] == seen[1][1]
    assert source in seen[1][1]


def test_second_configured_slot_serves_after_first_slot_context_rejection(monkeypatch):
    rejected = PromptTooLong("500 Claude Code returned an error result: Prompt is too long")
    primary, small, large = (MagicMock() for _ in range(3))
    for client, name in ((primary, "bpr"), (small, "gemini"), (large, "luna")):
        client.base_url = f"https://{name}.invalid/v1"
    primary.chat.completions.create.side_effect = rejected
    small.chat.completions.create.side_effect = rejected
    served = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="Full summary"), finish_reason="stop")])
    large.chat.completions.create.return_value = served
    config = {"provider": "claude-bpr", "model": "claude-sonnet-5-5", "fallback_chain": [
        {"provider": "gemini-bridge", "model": "gemini-small"},
        {"provider": "openai-codex", "model": "gpt-6-luna-900k"},
    ]}
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("claude-bpr", "claude-sonnet-5-5", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (primary, "claude-sonnet-5-5"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: config)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda entry: (
        (small if entry["provider"] == "gemini-bridge" else large), entry["model"]))
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 0)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    response = aux.call_llm(task="compression", messages=[{"role": "user", "content": "long request"}])
    assert response is served
    assert primary.chat.completions.create.call_count == 1
    assert small.chat.completions.create.call_count == 1
    assert large.chat.completions.create.call_count == 1


def test_main_model_safety_net_after_all_configured_context_rejections(monkeypatch):
    rejected = PromptTooLong("500 Claude Code returned an error result: Prompt is too long")
    primary, small, main = (MagicMock() for _ in range(3))
    for client, name in ((primary, "bpr"), (small, "gemini"), (main, "main")):
        client.base_url = f"https://{name}.invalid/v1"
    primary.chat.completions.create.side_effect = rejected
    small.chat.completions.create.side_effect = rejected
    served = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="Main model summary"), finish_reason="stop")])
    main.chat.completions.create.return_value = served
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("claude-bpr", "claude-sonnet-5-5", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (primary, "claude-sonnet-5-5"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: {
        "provider": "claude-bpr", "model": "claude-sonnet-5-5",
        "fallback_chain": [{"provider": "gemini-bridge", "model": "gemini-small"}],
    })
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda entry: (small, entry["model"]))
    monkeypatch.setattr(aux, "_try_main_agent_model_fallback", lambda *a, **k: (main, "main-large", "main-agent(openai-codex)"))
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 0)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    response = aux.call_llm(task="compression", messages=[{"role": "user", "content": "long request"}])
    assert response is served
    assert small.chat.completions.create.call_count == 1
    assert main.chat.completions.create.call_count == 1


@pytest.mark.asyncio
async def test_async_configured_chain_continues_after_context_rejection(monkeypatch):
    rejected = PromptTooLong("500 Claude Code returned an error result: Prompt is too long")
    primary, small, large = (MagicMock() for _ in range(3))
    for client, name in ((primary, "bpr"), (small, "gemini"), (large, "luna")):
        client.base_url = f"https://{name}.invalid/v1"
    primary.chat.completions.create = AsyncMock(side_effect=rejected)
    small.chat.completions.create = AsyncMock(side_effect=rejected)
    served = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="Async summary"), finish_reason="stop")])
    large.chat.completions.create = AsyncMock(return_value=served)
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("claude-bpr", "claude-sonnet-5-5", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (primary, "claude-sonnet-5-5"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: {
        "provider": "claude-bpr", "model": "claude-sonnet-5-5", "fallback_chain": [
            {"provider": "gemini-bridge", "model": "gemini-small"},
            {"provider": "openai-codex", "model": "gpt-6-luna-900k"},
        ]})
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda entry: (
        (small if entry["provider"] == "gemini-bridge" else large), entry["model"]))
    monkeypatch.setattr(aux, "_to_async_client", lambda client, model, **k: (client, model))
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 0)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    response = await aux.async_call_llm(task="compression", messages=[{"role": "user", "content": "long request"}])
    assert response is served
    assert primary.chat.completions.create.await_count == 1
    assert small.chat.completions.create.await_count == 1
    assert large.chat.completions.create.await_count == 1


def test_context_error_mentioning_max_tokens_skips_parameter_retry(monkeypatch):
    rejected = PromptTooLong("prompt is too long: 250000 tokens > 200000 max_tokens window")
    primary, fallback = MagicMock(), MagicMock()
    primary.base_url = "https://bpr.invalid/v1"
    fallback.base_url = "https://luna.invalid/v1"
    primary.chat.completions.create.side_effect = rejected
    served = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="Summary"), finish_reason="stop")])
    fallback.chat.completions.create.return_value = served
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("claude-bpr", "claude-sonnet-5-5", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (primary, "claude-sonnet-5-5"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: {
        "provider": "claude-bpr", "model": "claude-sonnet-5-5", "fallback_chain": [
            {"provider": "openai-codex", "model": "gpt-6-luna-900k"}]})
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda entry: (fallback, entry["model"]))
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 0)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    response = aux.call_llm(task="compression", messages=[{"role": "user", "content": "long request"}], max_tokens=4000)
    assert response is served
    assert primary.chat.completions.create.call_count == 1
    assert fallback.chat.completions.create.call_count == 1


def test_auto_main_fallback_chain_continues_after_first_context_rejection(monkeypatch):
    rejected = PromptTooLong("500 Claude Code returned an error result: Prompt is too long")
    primary, configured, small, large = (MagicMock() for _ in range(4))
    for client, name in ((primary, "primary"), (configured, "configured"),
                         (small, "small"), (large, "large")):
        client.base_url = f"https://{name}.invalid/v1"
    for client in (primary, configured, small):
        client.chat.completions.create.side_effect = rejected
    served = SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="900K summary"), finish_reason="stop")])
    large.chat.completions.create.return_value = served
    task_config = {"provider": "auto", "fallback_chain": [
        {"provider": "gemini-bridge", "model": "configured-small"}]}
    main_chain = [
        {"provider": "small-bridge", "model": "main-128k"},
        {"provider": "openai-codex", "model": "gpt-6-luna-900k"},
    ]
    monkeypatch.setattr(aux, "_resolve_task_provider_model", lambda *a, **k: ("auto", "primary", None, None, None))
    monkeypatch.setattr(aux, "_get_cached_client", lambda *a, **k: (primary, "primary"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda task: task_config)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda entry: ({
        "configured-small": configured, "main-128k": small, "gpt-6-luna-900k": large,
    }[entry["model"]], entry["model"]))
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: {})
    monkeypatch.setattr("hermes_cli.fallback_config.get_fallback_chain", lambda config: main_chain)
    monkeypatch.setattr(aux, "_read_main_provider", lambda: "primary")
    monkeypatch.setattr(aux, "_task_minimum_context_length", lambda task: None)
    monkeypatch.setattr(aux, "_try_payment_fallback", lambda *a, **k: (None, None, ""))
    monkeypatch.setattr(aux, "_transient_retry_count", lambda: 0)
    monkeypatch.setattr(aux, "_record_aux_call_cost", lambda *a, **k: None)
    monkeypatch.setattr("agent.aux_accounting.record_aux_api_call", lambda *a, **k: None)
    response = aux.call_llm(task="compression", messages=[{"role": "user", "content": "long request"}])
    assert response is served
    assert configured.chat.completions.create.call_count == 1
    assert small.chat.completions.create.call_count == 1
    assert large.chat.completions.create.call_count == 1


def test_non_context_failure_does_not_fall_back_as_a_window_miss():
    for status, text in ((500, "upstream timeout"), (413, "request too large"),
                         (200, "Prompt is too long")):
        exc = PromptTooLong(text)
        exc.status_code = status
        assert not aux_errors.is_context_length_error(exc)


@pytest.mark.parametrize("message", ["Prompt is too long", "context_length_exceeded"])
def test_context_rejection_is_not_retried_as_transient(message):
    exc = PromptTooLong(message)
    assert aux_errors.is_context_length_error(exc)
    failure = aux_errors.Failure(exc, aux_errors.classify_attempt(exc, "primary"))
    assert not aux._should_retry_same_provider("compression", failure, "")
