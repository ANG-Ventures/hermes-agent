"""Background wake turns and the model fallback notice.

Fork contract: with ``model.announce_route_change`` every model switch is announced when it happens, on a wake turn
too (no user message: a finished process, a plugin's scheduled check). Upstream hides it there (#137738); the fork's ``_emit_fallback_announce`` posts
one line per hop and its growing cooldown keeps an outage from posting one per wake. Driven through real
``run_conversation`` turns against a loopback provider whose primary model answers 402.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import hermes_time
from run_agent import AIAgent

WAKE = "internal_notification"


class _Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("model") == "primary-model":
            data = json.dumps({"error": {"message": "Insufficient credits", "type": "billing_error",
                                         "code": "insufficient_quota"}}).encode()
            self.send_response(402)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
        data = b"".join(b"data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 0,
                                                "model": body.get("model"), **c}).encode() + b"\n\n"
                        for c in chunks) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def agent_and_notices(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: {"model": {"announce_route_change": True}})  # off by default
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    shown = []
    agent = AIAgent(
        model="primary-model", provider="custom", base_url=url, api_key="k", api_mode="chat_completions",
        fallback_model={"provider": "custom", "model": "backup-model", "base_url": url, "api_key": "k",
                        "api_mode": "chat_completions"},
        enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True,
        status_callback=lambda kind, text: shown.append(str(text)),
    )
    agent.compression_enabled = False
    yield agent, shown
    server.shutdown()
    server.server_close()


def _turn(agent, shown, kind=None):
    shown.clear()
    kwargs = {"persist_user_display_kind": kind} if kind else {}
    result = agent.run_conversation("check in", conversation_history=[], **kwargs)
    assert result.get("final_response") == "ok"
    return [line for line in shown if "Model fallback" in line or "Primary model restored" in line]


def test_a_wake_turn_announces_its_switch_once_and_later_turns_do_not_repeat_it(agent_and_notices):
    agent, shown = agent_and_notices
    notices = _turn(agent, shown, WAKE)
    assert len(notices) == 1 and "backup-model" in notices[0] and "Insufficient credits" in notices[0]
    # The quota cooldown keeps the backup serving: neither the next wake nor the user's turn repeats it.
    assert _turn(agent, shown, WAKE) == []
    assert _turn(agent, shown) == []


def test_a_retried_primary_that_fails_the_same_way_posts_one_line_and_backs_off(agent_and_notices):
    agent, shown = agent_and_notices
    assert len(_turn(agent, shown, WAKE)) == 1
    cooldowns = []
    for kind in (WAKE, None):
        agent._rate_limited_until = 0  # cooldown over: the next turn retries the (still failing) primary
        notices = _turn(agent, shown, kind)
        assert len(notices) == 1 and "Model fallback" in notices[0] and "backing off" in notices[0]
        cooldowns.append(agent._rate_limited_until - hermes_time.deadline_clock())
    assert cooldowns[1] > cooldowns[0]  # the retry interval grows, so an outage does not post one line per wake
