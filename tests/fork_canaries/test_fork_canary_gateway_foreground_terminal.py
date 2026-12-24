"""One foreground ``terminal`` call in a chat turn runs and its output reaches the model.

Parity slice 3 (lane 45): the fork's foreground cap (``tools/terminal_tool._executor_safe_foreground_timeout``)
imported a name upstream had moved, so EVERY foreground command in a gateway answered with ImportError text. The
unit tests of each half were green.

Real ``GatewayRunner``, real ``AIAgent``, real tool executor and a real local shell; only the model server
(loopback) and the platform's wire are stand-ins.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gateway import run as gateway_run
from tests.fork_canaries._gateway_turn_rig import GatewayBoot


class _Model(BaseHTTPRequestHandler):
    """First answer: one foreground terminal call. Once its result is in the request: the closing text."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        results = [m for m in body.get("messages") or [] if m["role"] == "tool"]
        self.server.results = results or self.server.results
        if results or not body.get("tools"):
            message, finish = {"role": "assistant", "content": "DONE"}, "stop"
        else:
            call = {"index": 0, "id": "call_1", "type": "function", "function": {
                "name": "terminal", "arguments": json.dumps({"command": "echo out-$((40 + 2))"})}}
            message, finish = {"role": "assistant", "content": None, "tool_calls": [call]}, "tool_calls"
        choice = {"index": 0, "finish_reason": finish}
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if body.get("stream"):
            chunks = [{"id": "x", "choices": [{**choice, "delta": message}]}, {"id": "x", "choices": [], "usage": usage}]
            payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            kind = "text/event-stream"
        else:
            payload, kind = json.dumps({"id": "x", "choices": [{**choice, "message": message}], "usage": usage}), "application/json"
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload.encode())))
        self.end_headers()
        self.wfile.write(payload.encode())


@pytest.mark.asyncio
async def test_a_foreground_command_in_a_chat_turn_returns_its_output(tmp_path, monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.results = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({
        "model": {"provider": "custom", "default": "scripted", "base_url": url, "api_key": "loopback-only"},
        "auxiliary": {"title_generation": {"enabled": False}},
        "platform_toolsets": {"telegram": ["terminal"]},
    }))
    try:
        gateway = GatewayBoot(monkeypatch, home)
        del gateway.runner._run_agent  # the real turn, not the rig's stand-in
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
            "api_key": "loopback-only", "base_url": url, "provider": "custom", "api_mode": "chat_completions"})
        await gateway.deliver("run it", message_id="1", timeout=45)
    finally:
        server.shutdown()
        server.server_close()

    assert len(server.results) == 1, (server.results, gateway.replies)
    result = json.loads(server.results[0]["content"])
    assert result["output"].strip() == "out-42" and result["exit_code"] == 0, result
    assert any("DONE" in reply for reply in gateway.replies), gateway.replies
