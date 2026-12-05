"""t_29c22379: ``_maybe_wrap_anthropic`` must keep the headers the OpenAI client was built with.

The aux resolver builds an OpenAI client carrying the provider profile's ``default_headers`` and
then rewraps it as an Anthropic client for a Messages-wire endpoint. ``build_anthropic_client``
never sees those headers, so a relay pin's ``x-hermes-pin-sub`` was dropped and the pinned aux
call reached the relay unpinned (the relay pooled it). Read off a real local server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytest.importorskip("anthropic")


class _Fake(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("content-length") or 0))
        _Fake.seen.append({k.lower(): v for k, v in self.headers.items()})
        out = json.dumps({"id": "m", "type": "message", "role": "assistant", "model": "m",
                          "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                          "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture
def relay():
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _Fake.seen = []
    yield f"http://127.0.0.1:{srv.server_port}/anthropic"
    srv.shutdown()


def test_rewrap_carries_the_openai_clients_headers_to_the_wire(relay, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    from openai import OpenAI

    from agent.auxiliary_client import AnthropicAuxiliaryClient, _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"x-hermes-pin-sub": "sub-vps-7",
                                                                 "Authorization": "Bearer leak"})
    wrapped = _maybe_wrap_anthropic(src, "claude-haiku-5-5", "k", relay, "anthropic_messages")
    assert isinstance(wrapped, AnthropicAuxiliaryClient)
    wrapped._real_client.messages.create(model="claude-haiku-5-5", max_tokens=8,
                                         messages=[{"role": "user", "content": "hi"}])
    (h,) = _Fake.seen
    assert h.get("x-hermes-pin-sub") == "sub-vps-7"
    assert h.get("x-api-key") == "k"
    assert "authorization" not in h          # a credential header never moves across the rewrap


def test_a_header_the_anthropic_builder_set_wins(relay):
    from openai import OpenAI

    from agent.auxiliary_client import _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"anthropic-beta": "from-openai"})
    wrapped = _maybe_wrap_anthropic(src, "m", "k", relay, "anthropic_messages")
    wrapped._real_client.messages.create(model="m", max_tokens=8,
                                         messages=[{"role": "user", "content": "hi"}])
    (h,) = _Fake.seen
    assert h.get("anthropic-beta") != "from-openai"
