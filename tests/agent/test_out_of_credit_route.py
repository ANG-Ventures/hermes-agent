"""A route whose account answers 402 is passed over for the rest of the turn's fallback walk (t_5edf6ade).
Real HTTP: each lane is a server that serves, is out of credit (402) or is rate limited (429)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from run_agent import AIAgent

ERRORS = {402: {"code": "insufficient_credits_for_hold", "type": "api_error",
                "message": "Balance too low for this request. Top up to continue."},
          429: {"type": "rate_limit_error", "message": "rate limit exceeded"}}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, kind, payload):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload.encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        lane = self.server
        if not self.path.endswith("/chat/completions"):  # a local-server probe of the metadata resolver
            return self._send(404, "application/json", "{}")
        key = self.headers["Authorization"].removeprefix("Bearer ")
        lane.asked.append(key)
        if (status := lane.answers.get(key, lane.status)) != 200:
            return self._send(status, "application/json", json.dumps({"error": ERRORS[status]}))
        base = {"id": "c1", "created": 1, "model": body["model"], "object": "chat.completion.chunk"}
        chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": f"from {lane.name}"}, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}]
        lines = [json.dumps({**base, **chunk}) for chunk in chunks] + ["[DONE]"]
        return self._send(200, "text/event-stream", "".join(f"data: {line}\n\n" for line in lines))


@pytest.fixture
def lanes(tmp_path, monkeypatch):
    servers = {}
    for name in "abcd":
        servers[name] = lane = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        lane.name, lane.status, lane.answers, lane.asked = name, 200, {}, []
        threading.Thread(target=lane.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump({"model": {"provider": "a", "default": "m"}, "providers": {
        name: {"base_url": _url(lane), "api_key": "test-key", "api_mode": "chat_completions",
               "models": {"m": {"context_length": 200000}}} for name, lane in servers.items()}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    yield servers
    for lane in servers.values():
        lane.shutdown()
        lane.server_close()


def _url(lane):
    return f"http://127.0.0.1:{lane.server_address[1]}/v1"


def _agent(lanes, *chain):
    return AIAgent(api_key="test-key", base_url=_url(lanes["a"]), provider="a", model="m", api_mode="chat_completions",
                   quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[],
                   fallback_model=[{"provider": rung, "model": "m"} if isinstance(rung, str) else rung for rung in chain])


@pytest.mark.parametrize("statuses, chain, served_by", [
    ({"a": 429, "b": 402}, "bc", "c"),
    ({"a": 429, "b": 402, "c": 429}, "bcbd", "d"),  # rung 1, listed again
    ({"a": 402, "b": 429}, "bac", "c"),  # the selected model, also in the chain
])
def test_an_out_of_credit_route_is_asked_once_in_a_turn(lanes, statuses, chain, served_by):
    for name, status in statuses.items():
        lanes[name].status = status
    assert _agent(lanes, *chain).run_conversation("hello")["final_response"] == f"from {served_by}"
    empty = next(name for name, status in statuses.items() if status == 402)
    assert len(lanes[empty].asked) == 1


def test_the_next_turn_asks_the_route_again(lanes):
    lanes["a"].status, lanes["b"].status = 429, 402
    agent = _agent(lanes, "b", "c")
    assert agent.run_conversation("hello")["final_response"] == "from c"
    agent._rate_limited_until = 0  # the primary's own cooldown is over; the walk starts from rung 1
    lanes["b"].status = 200
    assert agent.run_conversation("again")["final_response"] == "from b"


def test_another_accounts_key_on_the_same_endpoint_is_still_tried(lanes):
    lanes["a"].answers, lanes["b"].status = {"test-key": 402}, 429
    funded = {"provider": "a", "model": "m", "base_url": _url(lanes["a"]), "api_key": "second-account"}
    assert _agent(lanes, "b", funded).run_conversation("hello")["final_response"] == "from a"
    assert lanes["a"].asked == ["test-key", "second-account"]
