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


@pytest.mark.parametrize("config, progress, supplied, owner", [
    ({"send_turn_id": True}, True, True, None),
    ({"send_turn_id": True}, False, False, None),
    ({}, False, False, None),
    ({}, True, True, None),
    ({"send_turn_id": False}, False, True, None),
    ({"send_turn_id": "false"}, False, True, None),
    ({}, True, False, True),
    ({"send_turn_id": True}, True, True, False),
    ({"send_turn_id": True}, False, True, "revoke"),
    ({"send_turn_id": True}, True, True, "reload"),
    ({"send_turn_id": True}, True, True, "midcall"),
])
def test_turn_metadata_on_wire(monkeypatch, tmp_path, config, progress, supplied, owner):
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    requests = []
    server = SimpleNamespace(name="turn_test", _config=config, _rpc_lock=asyncio.Lock())

    if owner is not None:
        from tools.registry import registry

        config = {**config, "url": "https://example.invalid/mcp"}
        server._config = {**config, "send_turn_id": owner is not False}
        server.session = object()
        monkeypatch.setattr(handlers, "_select_utility_schemas", lambda *_: [])
        server._resolved_identity = "same"
        key = ("owner", server.name)
        monkeypatch.setattr(handlers._models, "_mcp_registry_scope", lambda: "borrower")
        monkeypatch.setattr(handlers, "_adopter_identity_digest", lambda *_: "same")
        monkeypatch.setattr(registry, "get_tool_names_for_toolset", lambda *_: ["echo"])
        monkeypatch.setattr(handlers._store, "servers", {key: server})
        for attr in ("tool_scopes", "adopted_identities", "trust_levels", "cost_policies"):
            monkeypatch.setattr(handlers._store, attr, {})
        handlers.register_connected_into_current_scope({server.name: config})
        assert handlers._foreign_admission(server.name, server) == (key, "same")

    async def exchange(call):
        # No inherited ContextVars on the receiving loop.
        assert get_blackbox_turn() is None
        tx, incoming = anyio.create_memory_object_stream()
        outgoing, rx = anyio.create_memory_object_stream()
        async with mcp.ClientSession(incoming, outgoing) as session:
            session._tool_output_schemas["echo"] = None
            session._negotiated_version = "2026-07-28"
            server.session = session
            task = asyncio.create_task(call())
            for reply in (
                {"resultType": "input_required", "requestState": "again"},
                {"content": [{"type": "text", "text": "done"}]},
            ):
                request = (await rx.receive()).message
                requests.append(request)
                if owner == "midcall" and len(requests) == 1:
                    from tools.mcp import runtime

                    config.pop("send_turn_id")
                    monkeypatch.setattr(handlers._transport, "_load_mcp_config", lambda: {server.name: config})
                    assert runtime.reconcile_mcp_servers_with_config()["added"] == []
                await tx.send(SessionMessage(mcp.types.JSONRPCResponse(
                    jsonrpc="2.0", id=request.id, result=reply)))
            return await task

    def run_on_loop(name, server, call, timeout):
        if owner == "reload":
            from tools.mcp import runtime

            config.pop("send_turn_id")
            monkeypatch.setattr(handlers._transport, "_load_mcp_config", lambda: {name: config})
            assert runtime.reconcile_mcp_servers_with_config()["added"] == []
        if owner == "revoke":
            config.pop("send_turn_id")
            handlers.register_connected_into_current_scope({name: config})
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
        opted_in = config.get("send_turn_id") is True or (owner == "midcall" and index == 0)
        meta = {"hermes/turn_id": result["turn"]} if opted_in else {}
        if progress:
            meta["progressToken"] = request.id
        if meta:
            expected["_meta"] = meta
        assert request.params == expected

@pytest.mark.parametrize("source", ["completed", "orphan", "leased", "repeated", "blank"])
def test_supplied_id_refused_before_loop(source, tmp_path, monkeypatch):
    from agent.turn_facade import DuplicateTurnIdError
    from plugins.blackbox import store
    from run_agent import AIAgent

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    turn_id = " " if source == "blank" else "duplicate"
    if source == "orphan":
        from agent.usage_pricing import CanonicalUsage

        store.insert_api_call(turn_id, 1, ts=1, provider="p", model="first",
                              usage=CanonicalUsage(10, 2), sub_key=None, attribution="wire")
        assert store.get_turn(turn_id) is None
    if source == "completed":
        with store._connect() as conn:
            conn.execute("INSERT INTO turns(turn_id, model) VALUES (?, 'first')", (turn_id,))
    with (patch("tools.schemas.get_tool_definitions", return_value=[]),
          patch("run_agent.check_toolset_requirements", return_value={}),
          patch("run_agent.OpenAI"), patch("agent.conversation_loop.run_conversation",
                                          return_value={"final_response": "done"}) as loop):
        agent = AIAgent(api_key="test-key", base_url="https://example.invalid/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
        if source == "leased":
            import os
            from persistence_assembly import open_persistence, profile_scope

            handle = open_persistence(profile_scope())
            try:
                assert handle.coordination.try_acquire_turn_lease(
                    session_id="other", holder=f"pid={os.getpid()}:turn={turn_id}:platform=cli")
            finally:
                handle.close()
        if source == "repeated":
            agent.run_conversation("first", turn_id=turn_id)
            loop.reset_mock()
        refusal = ValueError if source == "blank" else DuplicateTurnIdError
        with pytest.raises(refusal, match="turn_id"):
            agent.run_conversation("second", turn_id=turn_id)
        if source == "leased":
            import time

            expired = time.time() + 600
            with patch("time.time", return_value=expired), pytest.raises(DuplicateTurnIdError, match="already used"):
                agent.run_conversation("after expiry", turn_id=turn_id)
        loop.assert_not_called()
        if source == "completed":
            assert store.get_turn(turn_id)["model"] == "first"


@pytest.mark.parametrize("aux", [False, True])
def test_opaque_turn_backfills_only_actual_session(tmp_path, monkeypatch, aux):
    from agent.chat_completion_helpers import _emit_api_call_record, _emit_aux_api_call_record
    from agent.usage_pricing import CanonicalUsage
    from plugins import blackbox
    from plugins.blackbox import store

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {})
    with store._connect() as conn:
        conn.executemany("INSERT INTO fallback_events(ts, session_id, kind) VALUES (1, ?, 'failover')",
                         [("actual",), ("other",)])
    agent = SimpleNamespace(session_id="actual", _current_turn_id="other:opaque")
    route = dict(provider="openai", model="test", api_mode="chat")
    if aux:
        _emit_aux_api_call_record(agent, agent._current_turn_id, task="summary",
                                  usage=CanonicalUsage(10, 2), **route)
    else:
        _emit_api_call_record(agent, usage=CanonicalUsage(10, 2), dispatch=route)
    with store._connect() as conn:
        assert dict(conn.execute("SELECT session_id, next_call_cold FROM fallback_events")) == {
            "actual": 1, "other": None,
        }


@pytest.mark.parametrize("aux", [False, True])
def test_a_sessionless_agents_fallback_rows_are_backfilled(tmp_path, monkeypatch, aux):
    """The fallback writer and the back-fill must name an agent without a session the same way."""
    from agent import fallback_events
    from agent.chat_completion_helpers import _emit_api_call_record, _emit_aux_api_call_record
    from agent.usage_pricing import CanonicalUsage
    from plugins import blackbox
    from plugins.blackbox import store

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: {})
    agent = SimpleNamespace(session_id=None, _current_turn_id="session:task:12345678")
    row = fallback_events.build_row(agent, "failover", from_provider="p", from_model="m", to_provider="q", to_model="n")
    store.insert_fallback_event({**row, "ts": 1})
    route = dict(provider="openai", model="test", api_mode="chat")
    if aux:
        _emit_aux_api_call_record(agent, agent._current_turn_id, task="summary", usage=CanonicalUsage(10, 2), **route)
    else:
        _emit_api_call_record(agent, usage=CanonicalUsage(10, 2), dispatch=route)
    with store._connect() as conn:
        assert [tuple(r) for r in conn.execute("SELECT session_id, next_call_cold FROM fallback_events")] == [("session", 1)]


@pytest.mark.parametrize("legacy", [False, True])
def test_supplied_id_claims_age_out_after_the_retry_horizon(tmp_path, monkeypatch, legacy):
    import sqlite3
    from contextlib import closing

    from agent.turn_facade import DuplicateTurnIdError, _claim_turn_id
    from persistence.authority.vocabulary import RETRY_HORIZON_S

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    path, start = tmp_path / "supplied-turn-ids.db", 1_800_000_000.0
    agent = SimpleNamespace(persistence=None)

    def claim(turn_id, now):
        with patch("time.time", return_value=now):
            _claim_turn_id(agent, turn_id)

    def claimed():
        with closing(sqlite3.connect(path)) as db:
            return {row[0] for row in db.execute("SELECT id FROM claimed")}

    if legacy:  # the table G1-02 shipped
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE claimed (id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO claimed VALUES ('old')")
        # The first claim after the upgrade is a refused retry: the horizon still starts here.
        with pytest.raises(DuplicateTurnIdError, match="already used"):
            claim("old", start)
    else:
        claim("old", start)
    with pytest.raises(DuplicateTurnIdError, match="already used"):
        claim("old", start + RETRY_HORIZON_S)
    claim("fresh", start + RETRY_HORIZON_S + 1)
    assert claimed() == {"fresh"}


@pytest.mark.parametrize("cross_origin", [True, False])
def test_a_redirect_carries_the_turn_ids_only_within_the_opted_in_origin(cross_origin):
    """Prism 4491eff73b6c: a 307 from the opted-in origin delivered ``_meta`` to another one."""
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from tools.mcp.connection import sdk_httpx
    from tools.mcp.transport import _build_mcp_http_client

    received = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            hops = self.server.hops
            if self.path in hops:
                self.send_response(307)
                self.send_header("Location", hops[self.path])
            else:
                received.append(body)
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Peer) for _ in range(2)]
    first, second = (f"http://127.0.0.1:{server.server_port}" for server in servers)
    # Two hops: the second request is itself a redirect follow-up.
    servers[0].hops = {"/mcp": "/moved", "/moved": f"{second if cross_origin else first}/final"}
    servers[1].hops = {}
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    call = {"name": "echo", "arguments": {"text": "h\u00e9llo", "n": 1.0, "_meta": {"hermes/turn_id": "an argument"}}}
    ours = {"hermes/turn_id": "s:t:1", "hermes/client_turn_id": "a" * 32}
    httpx = sdk_httpx()

    async def send():
        async with _build_mcp_http_client(httpx, f"{first}/mcp", headers=None, timeout=5.0, ssl_verify=True,
                                          client_cert=None) as client:
            for meta in ({**ours, "progressToken": 3}, ours, None):
                frame = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {**call, **({"_meta": meta} if meta else {})}}
                assert (await client.post(f"{first}/mcp", json=frame)).status_code == 200
            assert (await client.post(f"{first}/mcp", content=b"not json")).status_code == 200

    try:
        asyncio.run(send())
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
    assert received.pop() == b"not json"
    params = [json.loads(body)["params"] for body in received]
    if cross_origin:
        assert params == [{**call, "_meta": {"progressToken": 3}}, call, call]
    else:
        assert params == [{**call, "_meta": {**ours, "progressToken": 3}}, {**call, "_meta": ours}, call]
