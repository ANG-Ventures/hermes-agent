"""Observe tools/call after the SDK has assigned its progress token."""
import asyncio
import contextvars
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest

from agent.aux_accounting import get_blackbox_turn
from tools.mcp import handlers

mcp = pytest.importorskip("mcp")
from mcp.shared.message import SessionMessage


@pytest.mark.parametrize("config, progress, supplied", [
    ({"send_turn_id": True}, True, True),
    ({"send_turn_id": True}, False, False),
    ({}, False, False),
    ({}, True, True),
    ({"send_turn_id": False}, False, True),
    ({"send_turn_id": "false"}, False, True),
])
def test_turn_metadata_on_wire(monkeypatch, config, progress, supplied):
    from run_agent import AIAgent

    requests = []
    server = SimpleNamespace(name="turn_test", _config=config, _rpc_lock=asyncio.Lock())

    async def exchange(call):
        # No inherited ContextVars on the receiving loop.
        assert get_blackbox_turn() is None
        tx, incoming = anyio.create_memory_object_stream()
        outgoing, rx = anyio.create_memory_object_stream()
        async with mcp.ClientSession(incoming, outgoing, validate_tool_results=False) as session:
            session._negotiated_version = "2026-07-28"
            server.session = session
            task = asyncio.create_task(call())
            for reply in (
                {"resultType": "input_required", "requestState": "again"},
                {"content": [{"type": "text", "text": "done"}]},
            ):
                request = (await rx.receive()).message
                requests.append(request)
                await tx.send(SessionMessage(mcp.types.JSONRPCResponse(
                    jsonrpc="2.0", id=request.id, result=reply)))
            return await task

    def run_on_loop(name, server, call, timeout):
        return contextvars.Context().run(asyncio.run, asyncio.wait_for(exchange(call), timeout))

    monkeypatch.setattr(handlers, "_trust_gate_check", lambda *_: None)
    monkeypatch.setattr(handlers, "_check_circuit_breaker", lambda name: None)
    monkeypatch.setattr(handlers, "_record_call_outcome", lambda name, result: result)
    monkeypatch.setattr(handlers, "_acquire_call_server", lambda *_: (server, None))
    monkeypatch.setattr(handlers, "_run_admitted", run_on_loop)
    monkeypatch.setattr(handlers, "current_tool_progress", lambda: (lambda *_: None) if progress else None)
    handler = handlers._make_tool_handler(server.name, "echo", 3)

    def loop(agent, *_args, **_kwargs):
        turn_id = agent._relay_pending_turn_id
        assert get_blackbox_turn() == (agent, turn_id)
        if supplied:
            assert turn_id == "given-turn"
        else:
            assert turn_id.startswith(f"{agent.session_id}:task:")
        return {"final_response": handler({"text": "hello"}), "turn": turn_id}

    with (patch("tools.schemas.get_tool_definitions", return_value=[]),
          patch("run_agent.check_toolset_requirements", return_value={}),
          patch("run_agent.OpenAI"), patch("agent.conversation_loop.run_conversation", loop)):
        agent = AIAgent(api_key="test-key", base_url="https://example.invalid/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
        result = agent.run_conversation("hello", task_id="task", **({"turn_id": "given-turn"} if supplied else {}))
    assert "done" in result["final_response"], result
    assert len(requests) == 2, result
    for index, request in enumerate(requests):
        assert request.method == "tools/call"
        expected = {"name": "echo", "arguments": {"text": "hello"}}
        if index:
            expected["requestState"] = "again"
        meta = {"hermes/turn_id": result["turn"]} if config.get("send_turn_id") is True else {}
        if progress:
            meta["progressToken"] = request.id
        if meta:
            expected["_meta"] = meta
        assert request.params == expected

