"""A fallback entry that names a ``providers.<name>`` block by its bare name sends that block's ``extra_body``
(t_8522422a): the output cap and the zero-data-retention setting live there. Real HTTP, two local endpoints."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from agent.agent_init import _custom_provider_extra_body_for_agent
from run_agent import AIAgent

EXTRA = {"max_tokens": 32000, "provider": {"zdr": True}}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        lane = self.server
        if not self.path.endswith("/chat/completions"):  # a local-server probe of the metadata resolver
            status, kind, payload = 404, "application/json", "{}"
        else:
            lane.bodies.append(body)
            status, kind = lane.status, "text/event-stream"
            base = {"id": "c1", "created": 1, "model": body["model"], "object": "chat.completion.chunk"}
            chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
                      {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}]
            payload = "".join(f"data: {line}\n\n" for line in [json.dumps({**base, **c}) for c in chunks] + ["[DONE]"])
            if status != 200:
                kind, payload = "application/json", json.dumps({"error": {"type": "rate_limit_error", "message": "rate limit exceeded"}})
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload.encode())


@pytest.fixture
def lanes(tmp_path, monkeypatch):
    servers = {}
    for name in ("primary", "capped"):
        servers[name] = lane = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        lane.status, lane.bodies = 200, []
        threading.Thread(target=lane.serve_forever, daemon=True).start()
    blocks = {name: {"base_url": f"http://127.0.0.1:{lane.server_address[1]}/v1", "api_key": "test-key",
                     "api_mode": "chat_completions", "models": {"m": {"context_length": 200000}}}
              for name, lane in servers.items()}
    blocks["capped"]["extra_body"] = EXTRA
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"model": {"provider": "primary", "default": "m"}, "providers": blocks}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield servers, blocks
    for lane in servers.values():
        lane.shutdown()
        lane.server_close()


@pytest.mark.parametrize("named", ["capped", "custom:capped"])
def test_a_fallback_entry_sends_its_providers_extra_body(lanes, named):
    servers, blocks = lanes
    servers["primary"].status = 429
    agent = AIAgent(api_key="test-key", base_url=blocks["primary"]["base_url"], provider="primary", model="m",
                    api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=[], fallback_model=[{"provider": named, "model": "m"}])
    assert agent.run_conversation("hello")["final_response"] == "ok"
    sent = servers["capped"].bodies[-1]
    assert {key: sent.get(key) for key in EXTRA} == EXTRA

    # Back on the primary, none of it follows.
    servers["primary"].status, agent._rate_limited_until = 200, 0
    assert agent.run_conversation("again")["final_response"] == "ok"
    assert not EXTRA.keys() & servers["primary"].bodies[-1].keys()


@pytest.mark.parametrize("name, key, sends", [("nous", "portal-batch", False), ("Nous", "", False),
                                               ("Portal", "nous", True), ("my-relay", "portal-batch", True)])
def test_a_display_name_never_claims_a_built_in_provider(name, key, sends):
    # The resolver routes bare ``nous`` to the built-in unless a ``providers.nous`` KEY owns it, so a custom entry
    # merely named ``nous`` must not replace the built-in's retention settings (Prism 32b3017000b8).
    url = "https://inference-api.nousresearch.com/v1"
    entry = {"name": name, "provider_key": key, "base_url": url, "extra_body": {"provider": {"data_collection": "deny"}}}
    asked = "nous" if "nous" in (name.lower(), key) else name

    def body(provider):
        return _custom_provider_extra_body_for_agent(provider=provider, model="m", base_url=url, custom_providers=[entry])

    assert body(asked) == (entry["extra_body"] if sends else None)
    assert body(f"custom:{key or name}") == entry["extra_body"], "custom:<name> always means the saved entry"
