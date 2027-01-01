"""``display.progress_notes``: a real gateway turn against a Messages server that answers as the API does.

Measured through the claude-alr relay on 2027-01-01 (t_c32be04e): ``thinking.display: "summarized"`` fills
the reasoning block and the progress note alike; ``"updates"`` with its beta fills only the note;
``"updates"`` without the beta is a 400.
"""

import importlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import yaml

from agent.anthropic_adapter import build_anthropic_kwargs
from agent.progress_notes import PROGRESS_NOTES_BETA, notes_in
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.session import SessionSource

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

MODEL = "claude-opus-5-6"
REASONING = "PRIVATE REASONING: the clock skew theory looks weak."
NOTE = "The token check skips refresh after 3570 seconds. Reading session.py next to confirm it."
CHAT = "1480000000000000002"


class _Adapter(BasePlatformAdapter):
    def __init__(self, platform=Platform.DISCORD):
        super().__init__(PlatformConfig(enabled=True, token="***"), platform)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(content)
        return SendResult(success=True, message_id=str(len(self.sent)))

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


def _frames(body, asked_for_notes):
    """The reply's SSE events: one tool round (reasoning, note, tool_use), then the final answer."""
    answered = any(isinstance(m["content"], list) and any(b.get("type") == "tool_result" for b in m["content"])
                   for m in body["messages"])
    if answered or not body.get("tools"):
        blocks, stop = [({"type": "text", "text": ""}, "text_delta", "text", "All done.")], "end_turn"
    else:
        blocks = [({"type": "thinking", "thinking": "", "signature": ""}, "thinking_delta", "thinking", text)
                  for text in ("" if asked_for_notes else REASONING, NOTE)]
        blocks.append(({"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {}},
                       "input_json_delta", "partial_json", '{"path": "/nonexistent/session.py"}'))
        stop = "tool_use"
    yield {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": [], "stop_reason": None,
        "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}
    for i, (block, kind, field, text) in enumerate(blocks):
        yield {"type": "content_block_start", "index": i, "content_block": block}
        yield {"type": "content_block_delta", "index": i, "delta": {"type": kind, field: text}}
        if block["type"] == "thinking":
            yield {"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": f"s{i}"}}
        yield {"type": "content_block_stop", "index": i}
    yield {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 2}}
    yield {"type": "message_stop"}


@pytest.fixture
def messages_api():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
            updates = (body.get("thinking") or {}).get("display") == "updates"
            seen.append(body)
            if updates and PROGRESS_NOTES_BETA not in self.headers.get("anthropic-beta", ""):
                self.send_error(400, "thinking.adaptive.display: Input should be 'summarized', 'omitted'")
                return
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for frame in _frames(body, updates):
                self.wfile.write(f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n".encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}/anthropic", seen=seen)
    server.shutdown()
    server.server_close()


async def run_turn(monkeypatch, home, url, display, *, chat_id=CHAT, message="Why do logins fail?", api_key="k-test"):
    """One ``GatewayRunner._run_agent`` turn with the real agent; returns what the chat received."""
    (home / "config.yaml").write_text(yaml.safe_dump({
        "model": {"default": MODEL, "provider": "claude-alr"},
        "providers": {"claude-alr": {"base_url": url, "api_mode": "anthropic_messages", "preserve_thinking": True}},
        "display": {"tool_progress": "off", **display},
        "agent": {"reasoning_effort": "high"}, "compression": {"enabled": False},
    }))
    gateway_run = importlib.import_module("gateway.run")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(gateway_run, "_hermes_home", home)
    runtime = {"api_key": api_key, "base_url": url, "provider": "claude-alr", "api_mode": "anthropic_messages"}
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda *a, **k: dict(runtime))
    adapter = _Adapter()
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.adapters = {adapter.platform: adapter}
    runner._voice_mode, runner._prefill_messages, runner._ephemeral_system_prompt = {}, [], ""
    runner._reasoning_config, runner._provider_routing, runner._fallback_model = None, {}, None
    runner._session_db, runner._running_agents = None, {}
    runner.session_store = SimpleNamespace(_entries={}, _save=lambda: None)
    runner.hooks = SimpleNamespace(loaded_hooks=False)
    runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False, stt_enabled=False)
    source = SessionSource(platform=Platform.DISCORD, chat_id=chat_id, chat_type="group", thread_id=None)
    result = await runner._run_agent(
        message=message, context_prompt="", history=[], source=source, session_id="sess-notes",
        session_key=f"agent:main:discord:group:{chat_id}")
    return adapter.sent, result


def _displays(api):
    return [body["thinking"]["display"] for body in api.seen if body.get("tools")]


@pytest.mark.asyncio
async def test_note_is_posted_and_reasoning_is_not_in_the_one_chat_switched_on(monkeypatch, tmp_path, messages_api):
    display = {"channels": {"discord": {CHAT: {"progress_notes": True}}}}

    sent, result = await run_turn(monkeypatch, tmp_path, messages_api.url, display)

    assert result["final_response"] == "All done."
    assert sent == [NOTE]
    assert _displays(messages_api) == ["updates", "updates"]

    messages_api.seen.clear()
    sent, _ = await run_turn(monkeypatch, tmp_path, messages_api.url, display, chat_id="another-chat")
    assert sent == []
    assert _displays(messages_api) == ["summarized", "summarized"]


@pytest.mark.asyncio
@pytest.mark.parametrize("display", [
    {},
    {"progress_notes": True, "interim_assistant_messages": False},
    {"progress_notes": True, "show_reasoning": True},
], ids=["default-off", "interim-off", "chat-shows-reasoning"])
async def test_nothing_is_asked_for_or_posted(monkeypatch, tmp_path, messages_api, display):
    sent, _ = await run_turn(monkeypatch, tmp_path, messages_api.url, display)

    assert not any(NOTE in text or REASONING in text for text in sent)
    assert _displays(messages_api) == ["summarized", "summarized"]


def test_reasoning_of_a_request_that_did_not_ask_for_notes_is_never_a_note():
    message = SimpleNamespace(reasoning_details=[{"type": "thinking", "thinking": REASONING}])
    assert notes_in({"thinking": {"type": "adaptive", "display": "summarized"}}, message) == []
    assert notes_in({"model": "gpt", "input": []}, message) == []


@pytest.mark.parametrize(("model", "base_url", "preserve", "display"), [
    (MODEL, None, False, "updates"),
    (MODEL, "https://compatible.example/anthropic", False, "summarized"),  # may ignore the field: reasoning
    ("claude-opus-4-8", None, False, "summarized"),  # writes its notes as text
    ("kimi-k3", "http://127.0.0.1:1/anthropic", True, "summarized"),
])
def test_only_an_anthropic_route_and_a_note_writing_model_are_asked(model, base_url, preserve, display):
    kwargs = build_anthropic_kwargs(
        model, [{"role": "user", "content": "hi"}], None, 1000, {"effort": "high"}, base_url=base_url,
        preserve_thinking=preserve, progress_notes=True)
    assert kwargs["thinking"]["display"] == display
    assert (PROGRESS_NOTES_BETA in (kwargs.get("extra_headers") or {}).get("anthropic-beta", "")) == (display == "updates")
