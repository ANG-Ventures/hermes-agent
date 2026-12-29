"""A lane with no address resolves to ``http://127.0.0.1:1/unrouted-<lane>`` (t_5edf6ade, 2026-12-28). A request on
it was tried three times, waited 20 s for "the local relay" and was retried twice more before the turn fell back,
and the walk then stopped on the next lane without an address. Real sockets: only the healthy endpoint listens."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from agent import auxiliary_client as ac
from agent import retry_utils

DEAD_A = "http://127.0.0.1:1/unrouted-claude-alr"
DEAD_B = "http://127.0.0.1:1/unrouted-claude-dtlr"
PIXEL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


@pytest.fixture
def healthy():
    """A chat-completions endpoint; ``.requests`` holds the bodies it served."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.requests.append(body)
            base = {"id": "c1", "created": 1, "model": body["model"]}
            if body.get("stream"):
                chunks = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "healthy"}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}]
                payload = "".join(
                    f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', **c})}\n\n" for c in chunks) + "data: [DONE]\n\n"
                kind = "text/event-stream"
            else:
                payload, kind = json.dumps({**base, "object": "chat.completion", "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "healthy"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def config(healthy, tmp_path, monkeypatch):
    def entry(url):
        return {"base_url": url, "api_key": "test-key", "api_mode": "chat_completions",
                "models": {"m": {"context_length": 200000, "supports_vision": True}}}

    home = tmp_path / "home"
    home.mkdir()
    good = f"http://127.0.0.1:{healthy.server_address[1]}/v1"
    cfg = {
        "model": {"provider": "lane-a", "default": "m"},
        "providers": {"lane-a": entry(DEAD_A), "lane-b": entry(DEAD_B), "good": entry(good)},
        "fallback_providers": [{"provider": "lane-b", "model": "m"}, {"provider": "good", "model": "m"}],
        "auxiliary": {"vision": {"provider": "lane-a", "model": "m", "fallback_chain": [
            {"provider": "lane-b", "model": "m"}, {"provider": "good", "model": "m"}]}},
    }
    (home / "config.yaml").write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("HERMES_HOME", str(home))
    ac._reset_aux_unhealthy_cache()
    yield cfg
    ac._reset_aux_unhealthy_cache()


@pytest.fixture
def refused(monkeypatch):
    """Every model request that left for a refusal address, on the main path or the auxiliary one."""
    import httpx

    seen = []
    send = httpx.Client.send

    def spy(self, request, **kwargs):
        if "/unrouted-" in str(request.url) and str(request.url).endswith(("/messages", "/chat/completions")):
            seen.append(str(request.url))
        return send(self, request, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", spy)
    return seen


@pytest.mark.parametrize("wire", ["anthropic_messages", "chat_completions"])
def test_a_text_stream_falls_back_on_the_first_refusal(config, healthy, refused, monkeypatch, wire):
    from run_agent import AIAgent

    waits = []
    monkeypatch.setattr("agent.turn_recovery._wait_for_local_relay", lambda *a, **k: waits.append(a) or (False, 0.0))
    agent = AIAgent(api_key="test-key", base_url=DEAD_A, provider="lane-a", model="m", api_mode=wire,
                    quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[],
                    fallback_model=config["fallback_providers"])
    result = agent.run_conversation("hello", stream_callback=lambda text: None)

    assert result["final_response"] == "healthy"
    assert healthy.requests[-1]["stream"] is True
    assert (agent.provider, waits) == ("good", [])
    assert len(refused) == 1, refused
    assert not [url for url in refused if "claude-dtlr" in url], "the walk stopped on a lane with no address"


@pytest.mark.parametrize("chain", [[], ["lane-b"]])
def test_with_no_lane_left_that_has_an_address_the_turn_ends_on_the_first_refusal(config, refused, monkeypatch, chain):
    from agent import agent_runtime_helpers, turn_api_error, turn_recovery_autorecover
    from run_agent import AIAgent

    waits = []
    monkeypatch.setattr(turn_api_error, "interruptible_backoff_sleep", lambda *a, **k: waits.append("backoff"))
    monkeypatch.setattr(agent_runtime_helpers.time, "sleep", lambda s: waits.append("rebuilt client"))
    monkeypatch.setattr("agent.turn_interrupt_exit.interruptible_backoff_sleep", lambda *a, **k: waits.append("outage"))
    monkeypatch.setattr(turn_recovery_autorecover, "auto_recovery_cycles", lambda agent: 1)
    agent = AIAgent(api_key="test-key", base_url=DEAD_A, provider="lane-a", model="m", api_mode="chat_completions",
                    quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[],
                    fallback_model=[{"provider": lane, "model": "m"} for lane in chain])
    result = agent.run_conversation("hello")

    assert result["failed"] and "onnection" in result["error"]
    assert (len(refused), waits) == (1, [])


def test_an_image_request_goes_past_every_lane_without_an_address(config, healthy, refused, monkeypatch):
    sleeps = []
    monkeypatch.setattr(ac.time, "sleep", sleeps.append)
    monkeypatch.setattr(ac, "_transient_retry_count", lambda: 2)
    response = ac.call_llm(task="vision", messages=[{"role": "user", "content": [
        {"type": "text", "text": "what is this"}, {"type": "image_url", "image_url": {"url": PIXEL}}]}])

    assert response.choices[0].message.content == "healthy"
    parts = healthy.requests[-1]["messages"][-1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url"]
    assert sleeps == [], "a lane with no address was retried"
    assert not [url for url in refused if "claude-dtlr" in url]


def test_a_refusal_address_is_not_a_restarting_relay():
    error = ConnectionRefusedError("refused")
    assert not retry_utils.is_local_relay_restart_candidate(error, DEAD_A)
    assert retry_utils.is_local_relay_restart_candidate(error, "http://127.0.0.1:18811/v1")
