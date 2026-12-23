"""Fork canary: the service-tier words and route gate hold on the TUI and the API server (A40).

Surfaces: ``tui_gateway/methods_config.py::_cfg_get_fast`` and
``gateway/platforms/api_server.py::APIServerAdapter._create_agent``, both on
``hermes_cli/fast_mode_contracts.py``.

* TUI: a session on Ultrafast must read back ``ultrafast``. A two-way "fast or normal" readback reports a tier
  billed at a different price; only the ``priority`` word is covered by ``test_fast_session_scope.py``.
* API server: ``agent.service_tier`` alone never reaches the wire. The request's tier must arrive in the JSON
  body, translated to the wire word, and only on a route that accepts it.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from tests.gateway.test_api_server import _create_app, _make_adapter
from tests.gateway.test_pre_agent_rung_tier import (  # noqa: F401  (_env is an autouse fixture)
    RUNG_RUNTIME, _env, _real_agent, _wire_body,
)

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


@pytest.mark.parametrize("tier,word", [("ultrafast", "ultrafast"), ("priority", "fast"), ("", "normal")])
def test_tui_reads_back_the_word_for_the_live_tier(tier, word):
    """RED-PROVABLE: in ``_cfg_get_fast`` replace ``service_tier_word(tier)`` with
    ``"fast" if tier else "normal"`` (ultrafast row) or with ``tier or "normal"`` (priority row)."""
    import tui_gateway.server as server

    session = {"session_key": "k", "agent": SimpleNamespace(service_tier=tier)}
    with patch.dict(server._sessions, {"canary": session}):
        reply = server._methods["config.get"]("r1", {"key": "fast", "session_id": "canary"})
    assert reply["result"]["value"] == word


async def _post(runtime, model, tier) -> dict:
    """One real POST /v1/chat/completions; returns the JSON body the agent's client would send."""
    seen: dict = {}

    def build(**kwargs):
        agent = _real_agent(**kwargs)

        def run_conversation(*_a, **_kw):
            seen.update(agent._build_api_kwargs([{"role": "user", "content": "hi"}]))
            if runtime["provider"] == "cpa":
                seen["wire"] = _wire_body(agent)["body"]
            return {"final_response": "ok", "messages": [], "api_calls": 1}

        agent.run_conversation = run_conversation
        return agent

    with (
        # bound at import to the launch home, whose .env the real-home guard refuses to read
        patch("gateway.run._hermes_home", Path(os.environ["HERMES_HOME"])),
        patch("gateway.run._resolve_runtime_agent_kwargs", side_effect=lambda *a, **k: dict(runtime)),
        patch("gateway.run._resolve_gateway_model", return_value=model),
        patch("run_agent.AIAgent", side_effect=build),
    ):
        async with TestClient(TestServer(_create_app(_make_adapter()))) as cli:
            resp = await cli.post("/v1/chat/completions", json={
                "messages": [{"role": "user", "content": "hi"}], "model_options": {"service_tier": tier}})
            assert resp.status == 200, await resp.text()
    assert seen, "the request never built an agent"
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("asked,sent", [("fast", "priority"), ("on", "priority"), ("ultrafast", "ultrafast")])
async def test_api_request_tier_reaches_the_wire(asked, sent):
    """RED-PROVABLE: in ``_create_agent`` turn ``if tier_overrides:`` into ``if False:``, or pass
    ``tier=request_service_tier`` instead of ``tier=parse_service_tier(request_service_tier)`` (``on`` row)."""
    seen = await _post(RUNG_RUNTIME, "gpt-6.2-sol", asked)
    assert seen["wire"].get("service_tier") == sent


@pytest.mark.asyncio
async def test_api_request_tier_is_dropped_on_a_route_that_does_not_sell_it():
    """RED-PROVABLE: in ``_create_agent`` set ``tier_overrides`` from the parsed word without
    ``service_tier_request_overrides`` (the route gate)."""
    runtime = {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1",
               "api_mode": "chat_completions", "api_key": "test-key-1234567890"}
    seen = await _post(runtime, "moonshotai/kimi-k3", "fast")
    assert "service_tier" not in seen and "service_tier" not in (seen.get("extra_body") or {})
