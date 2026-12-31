"""An auxiliary call on a Codex / xAI sign-in lane records the account it was SENT with (t_ca19ebab).

These lanes have no relay to name the seat, and the aux client may hold another pool account than the agent. Driven
through the real ``call_llm`` / ``async_call_llm`` and OpenAI SDK against a local Responses endpoint.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest

from agent import auxiliary_client as ac
from agent.aux_accounting import (
    capture_aux_accounting, replay_aux_accounting, reset_blackbox_turn, set_blackbox_turn,
)
from agent.fork_ext import relay_headers as rh

MSG = [{"role": "user", "content": "hi"}]


def _jwt(account="", sub=""):
    claims = {"sub": sub, "https://api.openai.com/auth": {"chatgpt_account_id": account}}
    return "h." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".s"


AUX, AGENT = _jwt("97ff9716-aux", "aaaaaaaa-aux"), _jwt("50031da6-agent", "bbbbbbbb-agent")


@pytest.fixture
def codex(monkeypatch):
    """A local Codex backend, the aux credential, and the rows Blackbox was handed."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            item = {"type": "message", "id": "m", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Title", "annotations": []}]}
            done = {"id": "r", "object": "response", "created_at": 0, "model": "gpt-5.5", "status": "completed",
                    "output": [item], "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
                    "usage": {"input_tokens": 9, "output_tokens": 1, "total_tokens": 10,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}
            events = [{"type": "response.output_item.done", "output_index": 0, "sequence_number": 0, "item": item},
                      {"type": "response.completed", "sequence_number": 1, "response": done}]
            body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state = SimpleNamespace(token=AUX, rows=[])
    monkeypatch.setattr(ac, "_resolve_codex_credential_and_base",
                        lambda model=None: (state.token, f"http://127.0.0.1:{server.server_port}"))
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: state.rows.append(row))
    ac._client_cache.clear()
    turn = set_blackbox_turn(SimpleNamespace(session_id="s", provider="openai-codex", api_key=AGENT), "s:t1")
    yield state
    reset_blackbox_turn(turn)
    ac._client_cache.clear()
    server.shutdown()
    server.server_close()


def _call():
    return ac.call_llm(task="title_generation", provider="openai-codex", model="gpt-5.5", messages=MSG)


def test_sync_and_async_calls_record_the_account_that_was_sent(codex):
    assert _call().choices[0].message.content == "Title"
    asyncio.run(ac.async_call_llm(task="title_generation", provider="openai-codex", model="gpt-5.5", messages=MSG))
    assert [(r["provider"], r["attribution"], r["sub_key"]) for r in codex.rows] == [
        ("openai-codex", "aux:title_generation", "codex:97ff9716")] * 2


@pytest.mark.parametrize("configured", ["codex", "openai_codex"])
def test_a_provider_alias_records_the_account_and_keeps_its_label(codex, configured):
    ac.call_llm(task="title_generation", provider=configured, model="gpt-5.5", messages=MSG)
    assert [(r["provider"], r["sub_key"]) for r in codex.rows] == [(configured, "codex:97ff9716")]


def test_the_main_provider_is_the_one_the_call_ran_on_not_the_saved_one(codex, monkeypatch, tmp_path):
    """``main`` resolves inside the call's own runtime; that runtime is gone when the row is written."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("model:\n  provider: xai-oauth\n  default: grok-4\n")
    main = {"provider": "main", "model": "gpt-5.5", "main_runtime": {"provider": "openai-codex"}, "messages": MSG}
    ac.call_llm(task="title_generation", **main)
    asyncio.run(ac.async_call_llm(task="title_generation", **main))
    assert [(r["provider"], r["sub_key"]) for r in codex.rows] == [("main", "codex:97ff9716")] * 2


def test_a_token_without_an_account_records_null_not_the_agents_account(codex):
    codex.token = "opaque"
    _call()
    assert [r["sub_key"] for r in codex.rows] == [None]


def test_a_child_processs_call_replayed_in_the_parent_keeps_its_account_and_no_token(codex):
    with capture_aux_accounting() as events:
        _call()
    assert codex.rows == []
    wire = json.dumps(events)
    assert AUX not in wire
    replay_aux_accounting(json.loads(wire))
    assert [r["sub_key"] for r in codex.rows] == ["codex:97ff9716"]


def test_only_the_served_attempts_account_counts():
    def account(route):
        return route.served_route({"provider": "label"})["wire_sub_key"]

    def served(token):
        request = httpx.Request("POST", "https://x.test/v1/responses", headers={"Authorization": f"Bearer {token}"})
        rh.note_aux_http_response(httpx.Response(200, request=request))

    with rh.aux_route_scope() as route:
        rh.aux_route_headers("openai-codex")
        served(AGENT)
        served(AUX)                             # a rotated credential answered
        assert account(route) == "codex:97ff9716"
        rh.aux_route_headers("openai-codex")    # a new attempt that never got an answer
        assert account(route) is None
        rh.aux_route_headers("xai-oauth")       # a fallback to the other sign-in lane
        served(AUX)
        assert account(route) == "aaaaaaaa"
        rh.aux_route_headers("openrouter")      # no sign-in lane: a bearer names no account
        served(AUX)
        assert account(route) is None
