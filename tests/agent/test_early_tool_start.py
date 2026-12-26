"""A buffering relay's interim head names the tool call that started; the reply itself is untouched (t_587d1453)."""

import json
import socket
import threading
from types import SimpleNamespace

import anthropic
import pytest

from agent import early_tool_start
from run_agent import AIAgent
from tests.waiting import wait_until


def _sse(*events):
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


_START = {"type": "message_start", "message": {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "m", "content": [], "stop_reason": None,
    "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}}


def _reply(block, stop):
    return _sse(_START, {"type": "content_block_start", "index": 0, "content_block": block},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 2}},
                {"type": "message_stop"})


TOOL = _reply({"type": "tool_use", "id": "t1", "name": "terminal", "input": {}}, "tool_use")
TEXT = _reply({"type": "text", "text": "done"}, "end_turn")


def _interim(name):
    return b"HTTP/1.1 103 Early Hints\r\nx-relay-tool-start: " + name + b"\r\n\r\n"


def _final(body, status=b"200 OK", ctype=b"text/event-stream"):
    return (b"HTTP/1.0 " + status + b"\r\ncontent-type: " + ctype + b"\r\ncontent-length: %d\r\n\r\n" % len(body) + body)


class _Relay:
    """Plays one script per request: bytes to write, or a callable to run before the next bytes."""

    def __init__(self, *scripts):
        self.scripts, self.requests = list(scripts), []
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while self.scripts:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                raw = b""
                while b"\r\n\r\n" not in raw:
                    raw += conn.recv(65536)
                head, _, body = raw.partition(b"\r\n\r\n")
                size = next(int(ln.split(b":")[1]) for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length"))
                while len(body) < size:
                    body += conn.recv(65536)
                self.requests.append(head)
                for step in self.scripts.pop(0):
                    conn.sendall(step) if isinstance(step, bytes) else step()

    def close(self):
        self._sock.close()
        self._thread.join(5)


@pytest.fixture(scope="module")
def agent():
    agent = AIAgent(api_key="k", base_url="https://api.anthropic.com", model="claude-test", quiet_mode=True,
                    skip_context_files=True, skip_memory=True)
    agent.api_mode, agent.valid_tool_names = "anthropic_messages", {"terminal", "read_file"}
    return agent


@pytest.fixture
def call(monkeypatch, agent):
    """call(*scripts, on=True) -> (response or exception, every name the surface was told, relay)."""
    relays, seen = [], []
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")

    def run(*scripts, on=True):
        relay = _Relay(*scripts)
        relays.append(relay)
        agent._create_request_anthropic_client = lambda *a, **k: anthropic.Anthropic(
            api_key="k", base_url=relay.url, max_retries=0)
        seen.clear()
        agent.early_tool_callback, agent._early_tool_shown = (seen.append if on else None), False
        try:
            out = agent._interruptible_streaming_api_call({
                "model": "claude-test", "max_tokens": 9, "messages": [{"role": "user", "content": "hi"}],
                "extra_headers": {"x-hermes-accepts": "error-class-v2"}})
        except Exception as exc:
            out = exc
        return out, list(seen), relay

    run.seen = seen
    yield run
    for relay in relays:
        relay.close()


def test_the_name_arrives_while_the_reply_is_held(call):
    """The relay sends its final head only after the surface has the name."""
    out, seen, _ = call([_interim(b"terminal"), lambda: wait_until(lambda: call.seen == ["terminal"]), _final(TOOL)])
    assert [b.name for b in out.content] == ["terminal"] and seen == ["terminal"]


def test_interim_heads_are_read_whatever_way_the_bytes_are_split():
    wire = _interim(b"terminal") + _interim(b"") + _interim(b"read_file") + _final(TOOL)
    for cut in range(1, len(wire)):
        seen = []
        agent = SimpleNamespace(early_tool_callback=seen.append, valid_tool_names={"terminal", "read_file"})
        observer = early_tool_start._HeadObserver(agent)
        observer.feed(wire[:cut])
        observer.feed(wire[cut:])
        assert seen == ["terminal", None, "read_file"], cut


def test_the_relays_retry_withdraws_before_its_own_call(call):
    out, seen, _ = call([_interim(b"terminal"), _interim(b""), _interim(b"read_file"), _final(TEXT)])
    assert out.content[0].text == "done"
    assert seen == ["terminal", None, "read_file"]


def test_a_failed_attempt_is_withdrawn_before_the_retry_answers(call):
    """Both shapes: no final head at all, and a reply that breaks off inside the body."""
    cut_body = b"HTTP/1.0 200 OK\r\ncontent-type: text/event-stream\r\n\r\n" + TOOL[:TOOL.index(b"event: message_delta")]
    for broken in ([_interim(b"terminal")], [_interim(b"terminal"), cut_body]):
        out, seen, relay = call(broken, [_final(TEXT)])
        assert out.content[0].text == "done", out
        assert seen == ["terminal", None]
        assert len(relay.requests) == 2


def test_an_error_status_after_the_notice_is_still_the_error(call):
    body = b'{"error":"upstream connection lost"}'
    out, seen, _ = call([_interim(b"terminal"), _final(body, b"400 Bad Request", b"application/json")])
    assert getattr(out, "status_code", None) == 400
    assert seen == ["terminal", None]


def test_a_name_that_is_no_tool_of_ours_is_not_announced(call):
    assert call([_interim(b"mcp__a"), _final(TOOL)])[1] == []


def test_only_a_listening_surface_asks_and_observes(call, monkeypatch):
    """Off, the request head is the one a build without the feature sends; no relay lane, no question either."""
    def accepts(relay):
        return [ln for ln in relay.requests[0].split(b"\r\n") if ln.lower().startswith(b"x-hermes-accepts")]
    assert accepts(call([_final(TOOL)])[2]) == [b"x-hermes-accepts: error-class-v2, tool-start"]
    listening = SimpleNamespace(early_tool_callback=print)
    assert early_tool_start.ask(listening, {"extra_headers": {"a": "b"}}) == {"extra_headers": {"a": "b"}}
    monkeypatch.setattr(early_tool_start, "_install", lambda client: pytest.fail("observer installed while off"))
    out, seen, relay = call([_final(TOOL)], on=False)
    assert [b.name for b in out.content] == ["terminal"] and seen == []
    assert accepts(relay) == [b"x-hermes-accepts: error-class-v2"]
