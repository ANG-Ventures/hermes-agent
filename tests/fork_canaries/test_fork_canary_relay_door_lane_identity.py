"""Fork canary: only a POOLED lane's door failure takes the pooled lanes out of the walk (A29).

Surface: ``agent/chat_completion_helpers.py::_mark_door_down`` -> ``agent/relay_lanes.py::is_relay_pooled``.

The loss of each call site is already caught by ``tests/run_agent/test_relay_door_503.py`` and
``tests/run_agent/test_same_pool_fallback.py`` (listed in the lane manifest). What stayed green is the lane
identity itself: the credit lane (claude-elr) is its own relay, so its door failure says nothing about the pool.
"""

from __future__ import annotations

import pytest

from tests.run_agent.test_relay_door_503 import _Clock, _make_agent, _mock_response, _run, door_error

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def test_a_credit_lane_door_failure_leaves_the_pooled_lanes_usable():
    """RED-PROVABLE: in ``_mark_door_down`` replace
    ``if host and is_relay_pooled(getattr(agent, "provider", ""))`` with ``if host``."""
    agent = _make_agent()
    agent.provider = "claude-elr"
    agent._primary_runtime["provider"] = "claude-elr"
    # Same door host, the pool's own port.
    agent._fallback_chain = [
        {"provider": "claude-alr", "model": "claude-fable-5-2", "base_url": "http://127.0.0.1:18791/v1"}]
    calls = []

    def wire(_api_kwargs):
        calls.append(agent.provider)
        if agent.provider == "claude-elr":
            raise door_error()
        return _mock_response("served by the pool")

    result, _activate, _statuses = _run(agent, wire, _Clock(), door_wait_s=0.0)
    assert calls == ["claude-elr", "claude-alr"]
    assert result["final_response"] == "served by the pool"
