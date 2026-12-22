"""Fork canary (A17): a session configured with a slot name follows the slot on its next turn.

``agent/turn_context.py::build_turn_context`` calls ``agent.model_slots.refresh_slot_for_turn`` (fork-only) at each
turn start, so a re-rendered ``config/model-slots.json`` moves live sessions with no restart. The shipped tests call
``refresh_slot_for_turn`` directly and stay green without the call.

RED: in ``build_turn_context`` delete ``refresh_slot_for_turn(agent)``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.agent.test_model_slot_resolution import (  # noqa: F401  (home is a fixture)
    NEXT_SOL_ID, SOL_ID, _make_agent, _write_view, home,
)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def test_the_next_turn_is_sent_to_the_slots_new_model(home):  # noqa: F811
    agent = _make_agent("sol")
    sent = []

    def _call(api_kwargs, **_kw):
        sent.append(api_kwargs["model"])
        message = SimpleNamespace(content="done", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               model=api_kwargs["model"], usage=None)

    with (
        patch.object(agent, "_interruptible_api_call", side_effect=_call),
        patch.object(agent, "_interruptible_streaming_api_call", side_effect=_call),
        patch("run_agent.OpenAI"), patch("agent.process_bootstrap.OpenAI"),
    ):
        assert agent.run_conversation("first")["final_response"] == "done"
        _write_view(home, {"sol": NEXT_SOL_ID})
        assert agent.run_conversation("second")["final_response"] == "done"
    assert sent == [SOL_ID, NEXT_SOL_ID]
