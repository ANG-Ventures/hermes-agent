"""Fork canary: the request-body byte preflight runs before anything downstream sees the request (A23).

Surface: ``agent/turn_api_request.py::build_api_request`` -> ``agent/turn_body_budget.py::preflight_request_body``.

A request over the provider's byte cap is shrunk (old images resized or evicted) in the request copy, before
the ``pre_api_request`` hook and before dispatch. A second check at the terminal edge
(``terminal_request_body``) hides the loss of the first one: the turn still completes, but the user is told that
"Execution middleware" overflowed when no middleware exists. The other consumer, ``agent/turn_api_error.py``, is
covered by ``tests/agent/test_413_compression.py::TestHTTP413Compression::test_provider_body_413_*``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from agent.request_body_budget import serialized_request_body_size
from tests.agent.test_413_compression import _new_test_agent, _noisy_png_data_url

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

CAP = 300_000


class _Rejected(Exception):
    status_code = 400


def test_oversized_request_is_shrunk_before_hooks_and_the_user_is_told_why(monkeypatch):
    """RED-PROVABLE: in agent/turn_api_request.py replace
    ``api_kwargs, _body_error = preflight_request_body(agent, api_kwargs)`` with
    ``api_kwargs, _body_error = api_kwargs, None``."""
    from providers import get_provider_profile
    from hermes_cli.plugins import get_plugin_manager

    statuses: list[str] = []
    agent = _new_test_agent(status_callback=lambda _kind, message: statuses.append(str(message)))
    agent.provider = "openrouter"
    monkeypatch.setattr(get_provider_profile("openrouter"), "max_request_body_bytes", CAP, raising=False)

    hook_sizes: list[int] = []
    monkeypatch.setitem(
        get_plugin_manager()._hooks, "pre_api_request",
        [lambda **kw: hook_sizes.append(serialized_request_body_size({"messages": kw["request_messages"]}))],
    )
    wire_sizes: list[int] = []

    def provider(**kwargs):
        wire_sizes.append(serialized_request_body_size(kwargs))
        # A refused call: buffered status lines reach the user only when the turn fails.
        raise _Rejected("invalid_request_error: unsupported parameter")

    agent.client.chat.completions.create.side_effect = provider
    history = [
        {"role": "user", "content": [
            {"type": "text", "text": f"Screenshot {i}"},
            {"type": "image_url", "image_url": {"url": _noisy_png_data_url(i)}},
        ]}
        for i in range(3)
    ]
    assert serialized_request_body_size({"messages": history}) > CAP

    with (
        patch("agent.turn_context._degrade_prior_turn_multimodal_messages",
              side_effect=lambda messages: (list(messages), 0)),
        patch.object(agent, "_model_supports_vision", return_value=True),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        agent.run_conversation("continue", conversation_history=history)

    text = "\n".join(statuses)
    assert "Request body exceeded provider byte cap" in text, text
    assert "Execution middleware exceeded" not in text, text
    assert wire_sizes and max(wire_sizes) <= CAP
    assert hook_sizes and max(hook_sizes) <= CAP, "a plugin was handed the request before it was shrunk"
