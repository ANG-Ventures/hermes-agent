"""The model Claude Duet says answered (``served_model`` in the completion, claude-pool 1152) reaches the turn result,
the turn's receipts and the runtime footer. Real agent and SDK against a loopback stand-in for the shim."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent import duet_receipt
from gateway.runtime_footer import build_footer_line

ASKED, OPUS = "fable-t", "claude-opus-5-6"
PLAIN = "claude-duet/fable-t · /srv"
SHOWN = "claude-duet/fable-t → claude-opus-5-6 · /srv"


def _shim(steps):
    """``steps``: one ``(kind, served_model)`` per call, kind ``tool`` | ``answer`` | ``down``."""
    left = list(steps)

    class Shim(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            chat = self.path.endswith("/chat/completions")   # a loopback endpoint is also probed for its context length
            kind, served = left.pop(0) if chat and left else ("down", None)
            if kind == "down":
                return self._send(400, "application/json", json.dumps({"error": {"message": "bad request"}}))
            named = {"served_model": served} if served else {}
            message = {"role": "assistant", "content": "ok."} if kind == "answer" else {
                "role": "assistant", "content": None, "tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                "function": {"name": "search_files", "arguments": json.dumps({"pattern": "x", "path": "."})}}]}
            finish = "stop" if kind == "answer" else "tool_calls"
            base = {"id": "chatcmpl-1", "created": 1, "model": body["model"]}
            usage = {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}
            if not body.get("stream"):
                return self._send(200, "application/json", json.dumps({
                    **base, "object": "chat.completion", "usage": usage, **named,
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}]}))
            base["object"] = "chat.completion.chunk"
            events = [{**base, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
                      {**base, **named, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                      {**base, "choices": [], "usage": usage}]
            self._send(200, "text/event-stream",
                       "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n")

        def _send(self, status, ctype, text):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(text.encode())))
            self.end_headers()
            self.wfile.write(text.encode())

    return Shim


@pytest.fixture
def turns(tmp_path, monkeypatch):
    """``run(steps, stream=, provider=, turns=)`` -> the last turn's result."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    from run_agent import AIAgent

    cleanup = []

    def run(steps, *, stream, provider="claude-duet", turns=1):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _shim(steps))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        agent = AIAgent(api_key="k", base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", provider=provider,
                        api_mode="chat_completions", model=ASKED, session_id="t", platform="cli", quiet_mode=True,
                        skip_context_files=True, skip_memory=True, save_trajectories=False,
                        enabled_toolsets=["file"], max_iterations=4)
        agent._disable_streaming = not stream
        cleanup.append((agent, srv))
        for _ in range(turns):
            result = agent.run_conversation("hi", conversation_history=[])
        return result

    yield run
    for agent, srv in cleanup:
        agent.close()
        srv.shutdown()
        srv.server_close()


def _footer(result, fields=("provider_model", "cwd")):
    return build_footer_line(
        user_config={"display": {"runtime_footer": {"enabled": True, "fields": list(fields)}}}, platform_key=None,
        model=result["model"], provider=result["provider"], context_tokens=0, context_length=None, cwd="/srv",
        requested_model=result["requested_model"], served_model=result["served_model"])


@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
@pytest.mark.parametrize("steps,served,footer", [
    ([("answer", OPUS)], OPUS, SHOWN),
    ([("answer", None)], None, PLAIN),
    ([("tool", None), ("answer", OPUS)], OPUS, SHOWN),
    ([("tool", OPUS), ("answer", None)], None, PLAIN),   # the final answer came from the model asked for
])
def test_the_footer_names_the_model_of_the_call_that_answered(turns, stream, steps, served, footer):
    result = turns(steps, stream=stream)
    assert result["final_response"] == "ok."
    assert (result["requested_model"], result["served_model"]) == (ASKED, served)
    assert _footer(result) == footer


def test_a_turn_no_model_answered_does_not_name_the_last_turns_model(turns):
    result = turns([("answer", OPUS), ("down", None)], stream=True, turns=2)
    assert result.get("final_response") != "ok." and not result.get("served_model")


@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
def test_the_field_is_read_on_no_other_provider(turns, stream):
    result = turns([("answer", OPUS)], stream=stream, provider="custom")
    assert result["final_response"] == "ok." and result["served_model"] is None


def test_the_receipt_of_the_call_records_the_model():
    assert duet_receipt.receipt_for_response(
        SimpleNamespace(served_model=OPUS), "claude-duet", ASKED)["served_model"] == OPUS
    assert "served_model" not in duet_receipt.receipt_for_response(SimpleNamespace(), "claude-duet", ASKED)


@pytest.mark.parametrize("raw", ["", "two words", "a\nb", "x" * 200, 7, {"a": 1}, None])
def test_a_value_that_is_no_model_id_is_never_shown(raw):
    assert duet_receipt.served_model(SimpleNamespace(served_model=raw)) is None
