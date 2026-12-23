"""Fork canary: an emoji split across two tool-input deltas does not kill the Anthropic stream (A26).

Surface: ``agent/chat_completion_helpers.py::_StreamingCall._call_anthropic`` ->
``agent/anthropic_stream_repair.py::install_tool_json_surrogate_repair``.

2026-08-18: a relay re-encode split one emoji over two ``input_json_delta`` events. The SDK's own accumulator
does ``bytes(partial_json, "utf-8")`` before our loop sees the event, so it raised ``UnicodeEncodeError``, the
stream died and the user saw a false "connection issue" fallback. ``test_anthropic_tooljson_surrogates.py`` tests
the repair module alone and stays green when the stream opener stops installing it. This file runs the real
streaming call on the real Anthropic SDK; only the HTTP transport is fake.
"""

from __future__ import annotations

import json

import anthropic
import httpx
import pytest

from tests.agent.test_anthropic_mid_tool_call_drop import _make_anthropic_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def _sse(events) -> bytes:
    # json.dumps keeps a lone surrogate as its \\udXXX escape: the relay's bytes.
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode("ascii")


def _delta(fragment):
    return {"type": "content_block_delta", "index": 0,
            "delta": {"type": "input_json_delta", "partial_json": fragment}}


EVENTS = [
    {"type": "message_start", "message": {
        "id": "m1", "type": "message", "role": "assistant", "model": "claude-opus-4-7", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0,
     "content_block": {"type": "tool_use", "id": "toolu_1", "name": "write_file", "input": {}}},
    _delta('{"content": "done \ud83d'),
    _delta('\ude00 ok"}'),
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
     "usage": {"output_tokens": 9}},
    {"type": "message_stop"},
]


def test_split_emoji_in_tool_arguments_arrives_whole():
    """RED-PROVABLE: in agent/chat_completion_helpers.py ``_open_anthropic_stream`` delete
    ``install_tool_json_surrogate_repair(opened)``."""
    requests = []

    def relay(request):
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse(EVENTS))

    agent = _make_anthropic_agent()
    agent._create_request_anthropic_client = lambda **_kw: anthropic.Anthropic(
        api_key="test-key", base_url="https://relay.invalid", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(relay)),
    )
    message = agent._interruptible_streaming_api_call(
        {"model": "claude-opus-4-7", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]})

    assert len(requests) == 1, "the stream was retried"
    (tool,) = [b for b in message.content if b.type == "tool_use"]
    assert tool.input == {"content": "done \U0001f600 ok"}
