"""Fork canary (A11): the work of a turn cut by a provider failure is in the next request the model gets.

``agent/turn_context.py::_merge_turn_handoff_context`` adds the saved handoff to the next turn's user message. The
shipped wiring test only reads the source for the ``consume_handoff_context`` call and stays green when its result is
dropped.

RED: make ``_merge_turn_handoff_context`` return ``plugin_user_context`` unchanged.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.turn_handoff import capture_turn_handoff
from tests.agent.test_model_slot_resolution import _make_agent, home  # noqa: F401  (home is a fixture)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def test_the_next_request_carries_the_cut_turns_work(home):  # noqa: F811
    agent = _make_agent("sol")
    agent._gateway_session_key = "agent:main:telegram:dm:4242"
    cut = [{"role": "user", "content": "audit the cron jobs"},
           {"role": "assistant", "content": "Reading the ZEBRA-17 job."}]
    assert capture_turn_handoff(agent, cut, turn_start_idx=0, reason="the provider is rate-limiting")
    sent = []

    def _call(api_kwargs, **_kw):
        sent.append(json.dumps(api_kwargs["messages"]))
        message = SimpleNamespace(content="done", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               model=api_kwargs["model"], usage=None)

    with (
        patch.object(agent, "_interruptible_api_call", side_effect=_call),
        patch.object(agent, "_interruptible_streaming_api_call", side_effect=_call),
        patch("run_agent.OpenAI"), patch("agent.process_bootstrap.OpenAI"),
    ):
        assert agent.run_conversation("go on")["final_response"] == "done"
    assert "audit the cron jobs" in sent[0] and "ZEBRA-17" in sent[0]
