"""t_14b87c5d: naming a local pre-send refusal changes the banner, not the routing.

Today (measured on fork/main fee4e0d6be before the change): a ``PinHeaderMissing``
raised by the request build classes ``FailoverReason.unknown`` (retryable), the
primary is tried 3 times with ``_api_max_retries = 3``, and the turn is then served
by the first fallback-chain entry. These pins hold that exactly.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from tests.run_agent.test_local_relay_restart_wait import _make_agent, _mock_response

BASE = "https://relay.example.test/v1"
FB_CHAIN = [{"provider": "openrouter", "model": "fallback-model",
             "base_url": "https://openrouter.ai/api/v1"}]


class PinHeaderMissing(RuntimeError):
    """Same name and base as the hermes-home model-providers plugin's class."""


def _run(agent, fake_api_call):
    fb = MagicMock()
    fb.api_key = "k-abcdef123456"
    fb.base_url = "https://openrouter.ai/api/v1"
    fb._custom_headers = None
    fb.default_headers = None
    activate = MagicMock(wraps=agent._try_activate_fallback)
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_try_activate_fallback", activate),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("run_agent.OpenAI", return_value=MagicMock()),
        patch("agent.retry_utils.jittered_backoff", return_value=0.0),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb, "fallback-model")),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, activate


def test_pin_header_missing_retries_then_falls_back_as_before():
    agent = _make_agent(BASE, "custom", "claude-opus-5-5", FB_CHAIN)
    agent._api_max_retries = 3
    calls = []

    def fake_api_call(api_kwargs):
        calls.append((agent.provider, agent.model))
        if agent.model == "claude-opus-5-5":
            raise PinHeaderMissing("custom: request built without x-hermes-pin-sub: s3 (got None); "
                                   "refusing to send a pin as a pooled call")
        return _mock_response("served by fallback")

    result, activate = _run(agent, fake_api_call)
    assert result["final_response"] == "served by fallback"
    assert calls == [("custom", "claude-opus-5-5")] * 3 + [("openrouter", "fallback-model")], calls
    assert activate.call_count == 1
