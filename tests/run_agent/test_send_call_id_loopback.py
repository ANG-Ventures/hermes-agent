"""``providers.<name>.send_call_id``: x-hermes-call-id on a custom endpoint (t_50907f82).

Each test runs a real turn, config.yaml -> ``resolve_runtime_provider`` -> ``AIAgent`` -> the OpenAI SDK, against
a loopback server, and compares the header that arrived with the ``turn_api_calls`` row Blackbox wrote.
"""
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import yaml

from agent.fork_ext import relay_headers as rh

MODEL = "deepseek-v4.1-flash"


def _chat_events():
    base = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": MODEL}
    yield {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]}
    yield {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    yield {**base, "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}}


def _responses_events():
    item = {"type": "message", "id": "m", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}]}
    done = {"id": "r", "object": "response", "created_at": 0, "model": MODEL, "status": "completed", "output": [item],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
            "usage": {"input_tokens": 10, "output_tokens": 1, "total_tokens": 11,
                      "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
    yield {"type": "response.created", "sequence_number": 0, "response": {**done, "status": "in_progress", "output": []}}
    yield {"type": "response.output_text.delta", "sequence_number": 1, "item_id": "m", "output_index": 0,
           "content_index": 0, "delta": "ok", "logprobs": []}
    yield {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": item}
    yield {"type": "response.completed", "sequence_number": 3, "response": done}


@pytest.fixture
def gate():
    """A fake gate. ``posts``: (path, headers, body) of each request; ``fail``: how many to answer 503 first."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.posts.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            if len(self.server.posts) <= self.server.fail:
                self.send_error(503)
                return
            events = _responses_events() if self.path.endswith("/responses") else _chat_events()
            data = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode() + b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.posts, server.fail = [], 0
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def turn(tmp_path, monkeypatch, gate):
    """Run one turn on ``name``; returns the call ids Blackbox recorded."""
    import plugins.blackbox as blackbox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(rh, "_call_id_profile", lambda: "apollo")
    monkeypatch.setattr("agent.usage_pricing.fetch_endpoint_model_metadata", lambda *_a, **_k: {})
    monkeypatch.setattr("agent.agent_init_ollama.query_ollama_num_ctx", lambda *_a, **_k: None)
    monkeypatch.setattr("agent.context_compressor.get_model_context_length", lambda *_a, **_k: 256_000)
    hooks = {"on_session_end": blackbox._on_session_end, "on_turn_abandoned": blackbox._on_turn_abandoned}
    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook",
                        lambda name, **kw: [hooks[name](**kw)] if name in hooks else [])

    def run(name="spark-ds41f", api_mode="chat_completions", dispatch=None, **entry):
        from run_agent import AIAgent
        from hermes_cli.runtime_provider import resolve_runtime_provider

        url = f"http://127.0.0.1:{gate.server_port}/v1"
        (tmp_path / "config.yaml").write_text(yaml.safe_dump({
            "blackbox": {"enabled": True, "cost_alert_threshold_usd": 999.0},
            "providers": {name: {"base_url": url, "api_key": "k-gate-1234", "api_mode": api_mode, **entry}},
        }), encoding="utf-8")
        rt = resolve_runtime_provider(requested=name, target_model=MODEL)
        rt["provider"] = dispatch or rt["provider"]
        with patch("tools.schemas.get_tool_definitions", return_value=[]):
            agent = AIAgent(
                model=MODEL, quiet_mode=True, skip_context_files=True, skip_memory=True, session_id="s", platform="cli",
                **{k: rt.get(k) for k in ("api_key", "base_url", "provider", "requested_provider", "api_mode")})
        assert agent.run_conversation("hello")["final_response"] == "ok"
        with sqlite3.connect(tmp_path / "blackbox" / "turns.db") as conn:
            return [row[0] for row in conn.execute("SELECT call_id FROM turn_api_calls ORDER BY seq")]

    return run


@pytest.mark.parametrize("dispatch", [None, "spark-ds41f"], ids=["main", "delegated child"])
@pytest.mark.parametrize("api_mode, path", [("chat_completions", "/v1/chat/completions"), ("codex_responses", "/v1/responses")])
def test_the_id_that_arrives_is_the_id_blackbox_records(gate, turn, api_mode, path, dispatch):
    recorded = turn(api_mode=api_mode, dispatch=dispatch, send_call_id=True)
    ((got_path, headers, body),) = gate.posts
    assert got_path == path
    assert rh.CALL_ID_RE.fullmatch(headers[rh.CALL_ID_HEADER]) and headers[rh.CALL_ID_HEADER].startswith("apollo:")
    assert recorded == [headers[rh.CALL_ID_HEADER]]
    assert rh.CALL_ID_HEADER.encode() not in body and headers[rh.CALL_ID_HEADER].encode() not in body
    assert rh.SESSION_HEADER not in headers  # the gate's admission session key stays what it was


def test_a_retried_attempt_gets_its_own_id(gate, turn):
    gate.fail = 1
    recorded = turn(send_call_id=True)
    sent = [headers[rh.CALL_ID_HEADER] for _path, headers, _body in gate.posts]
    assert len(sent) == 2 and len(set(sent)) == 2
    assert recorded[-1] == sent[-1]


@pytest.mark.parametrize("entry", [{}, {"send_call_id": False}, {"send_call_id": "false"}])
def test_an_endpoint_that_did_not_ask_gets_no_id(gate, turn, entry):
    assert turn(**entry) == [None]
    assert rh.CALL_ID_HEADER not in gate.posts[0][1]


def test_an_unreadable_config_sends_the_request_without_an_id(gate, turn, monkeypatch):
    def unreadable(_base_url):
        raise OSError("config.yaml")

    monkeypatch.setattr("hermes_cli.config_providers.custom_provider_wants_call_id", unreadable)
    assert turn(send_call_id=True) == [None]
    assert rh.CALL_ID_HEADER not in gate.posts[0][1]


def test_the_glm_gate_needs_no_setting_and_keeps_its_session_header(gate, turn):
    recorded = turn(name="spark-glm53")
    headers = gate.posts[0][1]
    assert recorded == [headers[rh.CALL_ID_HEADER]] and headers[rh.SESSION_HEADER] == "s"
