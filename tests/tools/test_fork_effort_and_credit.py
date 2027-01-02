"""t_60632505: two answers of a fork's first call on a direct lane, over a loopback fake (real HTTP, real turn loop).

* The lane refuses the configured reasoning effort with HTTP 400. The parent learned that in its own turn, so the
  fork's first request already goes out without the refused level: no request of the fork is answered 400.
* The lane answers HTTP 402. The fork ends with its own reason, ``out_of_credits``, not ``pin_refused``.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from agent.subagents import spawn as dt
from run_agent import AIAgent
from hermes_constants import get_hermes_home

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

_HOST = "refuseless.test"   # a loopback address is not a direct lane (direct_api_lane), so the fake needs a name
_MODEL = "kimi-k3.1-pro-abliterated"


class _Lane:
    """``answer(body)`` -> ``(status, error payload)``; every chat request is kept as ``(status, body)``."""

    def __init__(self):
        self.answer, self.seen = (lambda body: (200, None)), []
        lane = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, kind, payload):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):  # noqa: N802
                self._send(404, "application/json", b"{}")

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                if not self.path.endswith("/chat/completions"):
                    return self._send(404, "application/json", b"{}")
                status, error = lane.answer(body)
                lane.seen.append((status, body))
                if status != 200:
                    return self._send(status, "application/json", json.dumps({"error": error}).encode())
                usage = {"prompt_tokens": 4000, "completion_tokens": 2, "total_tokens": 4002,
                         "prompt_tokens_details": {"cached_tokens": 3000}}
                base = {"id": "c1", "created": 1, "model": body["model"]}
                if not body.get("stream"):
                    return self._send(200, "application/json", json.dumps({
                        **base, "object": "chat.completion", "usage": usage, "choices": [
                            {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                    }).encode())
                chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
                          {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}]
                self._send(200, "text/event-stream", ("".join(
                    f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', **c})}\n\n" for c in chunks)
                    + "data: [DONE]\n\n").encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://{_HOST}:{self.server.server_address[1]}/v1"


@pytest.fixture
def lane(monkeypatch):
    real = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: real(
        "127.0.0.1" if host in (_HOST, _HOST.encode()) else host, *a, **k))
    monkeypatch.setattr("tools.schemas.get_tool_definitions", lambda *a, **k: [])
    monkeypatch.setattr("tools.schemas.check_toolset_requirements", lambda *a, **k: {})
    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {})
    fake = _Lane()
    # A named endpoint that does not list its effort levels: the configured level goes out as it is.
    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({"providers": {"refuseless": {
        "base_url": fake.url, "api_key": "test-key", "api_mode": "chat_completions",
        "models": {_MODEL: {"context_length": 1048576}}}}}), encoding="utf-8")
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def _fork_after_a_parent_turn(lane, after_parent=None):
    """A real parent turn, then a real fork of it; returns ``(fork result, requests the fork sent)``."""
    parent = AIAgent(api_key="test-key", base_url=lane.url, provider="refuseless", model=_MODEL,
                     api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
                     reasoning_config={"enabled": True, "effort": "medium"},
                     fallback_model=[{"provider": "custom", "model": "other", "base_url": lane.url, "api_key": "k2"}])
    try:
        assert parent.run_conversation("parent turn")["final_response"] == "ok"
        sent = len(lane.seen)
        lane.answer = after_parent or lane.answer
        out = json.loads(dt.delegate_task(goal="verify", inherit_mode="fork", parent_agent=parent, background=False))
    finally:
        parent.close()
    return out["results"][0], lane.seen[sent:]


@pytest.mark.parametrize("words,sends", [
    ("This model does not offer reasoning effort medium. Use low, high, or max.", None),
    ("reasoning_effort \"medium\" is not supported by the chat template, supported levels: low, high", "low"),
], ids=["no-level-learned", "levels-learned"])
def test_a_fork_starts_from_the_effort_refusal_its_parent_learned(lane, words, sends):
    def refuses_medium(body):
        refused = body.get("reasoning_effort") == "medium"
        return (400, {"message": words, "type": "invalid_request_error", "param": "reasoning_effort"}) if refused else (200, None)

    lane.answer = refuses_medium
    result, requests = _fork_after_a_parent_turn(lane)
    assert [status for status, _ in lane.seen].count(400) == 1   # the parent's own lesson, paid once
    assert result["status"] == "completed", result
    assert [(status, body.get("reasoning_effort")) for status, body in requests] == [(200, sends)]


def test_a_402_on_the_first_call_ends_the_fork_as_out_of_credits(lane, caplog):
    broke = (402, {"message": "Balance too low for this request. Top up to continue.", "type": "api_error"})
    with caplog.at_level(logging.INFO):
        result, requests = _fork_after_a_parent_turn(lane, after_parent=lambda body: broke)
    assert result["error"] == (
        "fork refused: the parent's lane is out of credits (HTTP 402), so the fork's first call was not served; drop "
        "the override to fork, or report this line; a brief-only child only when the person asked for one by name "
        "[lane=refuseless reason=out_of_credits]")
    assert [(status, body["model"]) for status, body in requests] == [(402, _MODEL)]   # nothing went to the fallback
    assert "boomerang.fork_ineligible reason=out_of_credits " in caplog.text


def test_a_spent_usage_window_402_is_not_out_of_credits(lane):
    """The plan's window is used up; the account may still hold credits."""
    spent = (402, {"message": "Usage window exhausted.", "code": "usage_window_and_credits_exhausted"})
    result, _ = _fork_after_a_parent_turn(lane, after_parent=lambda body: spent)
    assert result["error"].endswith("[lane=refuseless reason=pin_refused]"), result
