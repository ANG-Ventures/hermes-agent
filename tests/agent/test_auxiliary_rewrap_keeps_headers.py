"""t_29c22379: ``_maybe_wrap_anthropic`` must keep the headers the OpenAI client was built with.

The aux resolver builds an OpenAI client carrying the provider profile's ``default_headers`` and
then rewraps it as an Anthropic client for a Messages-wire endpoint. ``build_anthropic_client``
never sees those headers, so a relay pin's ``x-hermes-pin-sub`` was dropped and the pinned aux
call reached the relay unpinned (the relay pooled it). Only ``x-hermes-*`` headers survive, and
only to the same scheme/host/port (Prism 9b11058be8d0: a provider's access secret must never reach
an override host). Read off a real local server.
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


@pytest.fixture
def other_port_relay():
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/anthropic"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _no_anthropic_env(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)


def _send(wrapped):
    wrapped._real_client.messages.create(model="m", max_tokens=8,
                                         messages=[{"role": "user", "content": "hi"}])
    (h,) = _Fake.seen
    return h



def test_same_route_pin_arrives_and_credentials_do_not_move(relay):
    from openai import OpenAI

    from agent.auxiliary_client import AnthropicAuxiliaryClient, _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"x-hermes-pin-sub": "sub-vps-7",
                                                                 "Authorization": "Bearer leak"})
    wrapped = _maybe_wrap_anthropic(src, "claude-haiku-5-5", "k", relay, "anthropic_messages")
    assert isinstance(wrapped, AnthropicAuxiliaryClient)
    h = _send(wrapped)
    assert h.get("x-hermes-pin-sub") == "sub-vps-7"
    assert h.get("x-api-key") == "k"
    assert "authorization" not in h          # a credential header never moves across the rewrap


def test_non_hermes_header_on_the_same_route_is_dropped(relay):
    from openai import OpenAI

    from agent.auxiliary_client import _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"x-gw-session": "s",
                                                                 "x-hermes-pin-sub": "local"})
    h = _send(_maybe_wrap_anthropic(src, "m", "k", relay, "anthropic_messages"))
    assert "x-gw-session" not in h
    assert h.get("x-hermes-pin-sub") == "local"


def test_different_port_on_the_same_host_carries_nothing(relay, other_port_relay):
    from openai import OpenAI

    from agent.auxiliary_client import _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"x-hermes-pin-sub": "sub-vps-7"})
    h = _send(_maybe_wrap_anthropic(src, "m", "k", other_port_relay, "anthropic_messages"))
    assert "x-hermes-pin-sub" not in h


def test_private_gateway_secret_never_reaches_an_override_host(relay, tmp_path, monkeypatch):
    """Prism 9b11058be8d0 repro: providers.private-gateway (https://private.example/v1,
    extra_headers CF-Access-Client-Secret, no api_mode) resolved with an explicit other base URL
    and key. The secret must not arrive at the override host."""
    import hermes_yaml as yaml

    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"providers": {"private-gateway": {
        "name": "private-gateway", "base_url": "https://private.example/v1", "api_key": "private-key",
        "default_model": "claude-haiku-5-5",
        "extra_headers": {"CF-Access-Client-Secret": "private-token"}}}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    from agent.auxiliary_client import AnthropicAuxiliaryClient, resolve_provider_client

    client, _ = resolve_provider_client("private-gateway", "claude-haiku-5-5",
                                        explicit_base_url=relay, explicit_api_key="other-key")
    assert isinstance(client, AnthropicAuxiliaryClient)
    h = _send(client)
    assert "cf-access-client-secret" not in h
    assert h.get("x-api-key") == "other-key"


def test_a_header_the_anthropic_builder_set_wins(relay):
    from openai import OpenAI

    from agent.auxiliary_client import _maybe_wrap_anthropic

    src = OpenAI(api_key="k", base_url=relay, default_headers={"anthropic-beta": "from-openai"})
    h = _send(_maybe_wrap_anthropic(src, "m", "k", relay, "anthropic_messages"))
    assert h.get("anthropic-beta") != "from-openai"
