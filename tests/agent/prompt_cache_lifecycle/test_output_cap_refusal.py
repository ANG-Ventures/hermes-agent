"""A route that answers a keep-alive's tiny output cap with an error (a Claude Code bridge) is not warmed again.

The refusal goes through the real SDK clients against a local endpoint, so the body shape is the SDK's own.
"""

import json
import logging
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent.prompt_cache_lifecycle as pcw
from agent import prompt_cache_routes
from tests.agent.prompt_cache_lifecycle.test_warmer import (
    _RESPONSE, _agent, _arm, _cc_request, _fire, _request, priced)  # noqa: F401 -- priced: fixture used by name

_BRIDGE_REFUSAL = {"type": "invalid_request_error", "error_code": "max_output_tokens_exceeded",
                   "message": "API Error: Claude's response exceeded the 1 output token maximum."}


@contextmanager
def _refusing_endpoint(error):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.server.hits.append(self.path)
            data = json.dumps({"type": "error", "error": error}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.hits = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}", srv.hits
    finally:
        srv.shutdown()
        srv.server_close()


def _wire(api_mode, url, session_id):
    if api_mode == "chat_completions":
        from openai import OpenAI

        client = OpenAI(api_key="local-stub", base_url=f"{url}/v1")
        return _agent(api_mode=api_mode, client=client, _anthropic_client=None, session_id=session_id), _cc_request()
    import anthropic

    client = anthropic.Anthropic(api_key="local-stub", base_url=url)
    return _agent(_anthropic_client=client, session_id=session_id), _request()


@pytest.mark.usefixtures("priced")
@pytest.mark.parametrize("api_mode", ["anthropic_messages", "chat_completions"])
def test_a_route_that_refuses_the_output_cap_is_asked_once(caplog, api_mode):
    with _refusing_endpoint(_BRIDGE_REFUSAL) as (url, hits), caplog.at_level(logging.INFO):
        first, request = _wire(api_mode, url, "chat-1")
        assert _arm(first, request) is None
        _fire(pcw.get_prompt_cache_warmer(first))
        assert len(hits) == 1

        # The next message, and another chat on the same route, arm nothing.
        assert _arm(first, request) == "learned: output-cap-refused"
        other, request = _wire(api_mode, url, "chat-2")
        assert _arm(other, request) == "learned: output-cap-refused"
        assert pcw.get_prompt_cache_warmer(other)._run is None and len(hits) == 1
    assert "prompt cache warm failed" not in caplog.text and "Traceback" not in caplog.text
    assert "route refuses the keep-alive's output cap" in caplog.text


@pytest.mark.usefixtures("priced")
def test_another_400_teaches_the_route_nothing(caplog):
    error = {"type": "invalid_request_error", "message": "messages: malformed"}
    with _refusing_endpoint(error) as (url, _hits), caplog.at_level(logging.INFO):
        agent, request = _wire("anthropic_messages", url, "chat-1")
        assert _arm(agent, request) is None
        _fire(pcw.get_prompt_cache_warmer(agent))
        assert "prompt cache warm failed" in caplog.text
        assert _arm(agent, request) is None
        pcw.get_prompt_cache_warmer(agent).cancel("done")


def test_the_refusal_expires_even_while_ordinary_replies_keep_the_entry_fresh():
    route = dict(provider="custom", base_url="http://127.0.0.1:9/v1", model="m", explicit=True)
    day = 24 * 3600
    prompt_cache_routes.note_output_cap_refused(**route, now=0.0)
    for n in range(1, 7):
        prompt_cache_routes.observe(**route, read=100, write=0, gap_s=10.0 * n, tier_s=300, now=n * day)
    assert prompt_cache_routes.rule_for(*route.values(), now=6.9 * day) == "output-cap-refused"
    assert prompt_cache_routes.rule_for(*route.values(), now=7 * day) is None
