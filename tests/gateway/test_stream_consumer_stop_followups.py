"""What a proxied or withdrawn stream leaves on screen (t_e1782710).

A proxied reply that ended with ``[DONE]`` is finished, not stopped. A withdrawn turn publishes nothing more.
Every number here is made up.
"""

import json
from unittest.mock import patch

import pytest

from gateway.config import StreamingConfig
from tests.gateway.test_proxy_mode import (
    _FakeSession, _FakeSSEResponse, _make_runner, _make_source, _patch_aiohttp)
from tests.gateway.test_stream_consumer_card_before_scrub import _GROUPED, _VISA
from tests.gateway.test_stream_consumer_held_card_exits import (
    _TRANSPORTS, _cancel, _cancel_nothing_acked, _consumer, _feed, _loop_error, _turn_reset)
from tests.gateway.test_stream_consumer_value_before_card import _screen


# ── A proxied reply that is finished ────────────────────────────────────────
def _sse(content=None, finish_reason=None) -> str:
    delta = {} if content is None else {"content": content}
    return f"data: {json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish_reason}]})}\n\n"


async def _proxied(monkeypatch, reply: str, end: list, transport: str = "edit"):
    """One turn through the real proxy path, on the real stream consumer; what the reader is left with."""
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    monkeypatch.delenv("GATEWAY_PROXY_KEY", raising=False)
    consumer = _consumer([], transport)
    screen = _screen(consumer)
    runner = _make_runner()
    runner.config.streaming = StreamingConfig(enabled=True, transport="auto", edit_interval=0.001,
                                              buffer_threshold=1, cursor="")
    source = _make_source()
    source.chat_type = "dm"
    runner.adapters = {source.platform: consumer.adapter}
    chunks = [_sse(reply[i:i + 7]) for i in range(0, len(reply), 7)]
    session = _FakeSession(_FakeSSEResponse(sse_chunks=[*chunks, *end]))
    with patch("gateway.run._load_gateway_config", return_value={}), _patch_aiohttp(session):
        result = await runner._run_agent_via_proxy(
            message="hi", context_prompt="", history=[], source=source, session_id="s")
    assert result["final_response"] == reply
    assert result["response_previewed"] is True  # it did stream
    return "".join(screen["messages"].values()) or screen["live"]


_FINISHED = {
    "order": "Your CVC: 123 is on the back of the card. Order 4500123456",
    "confirmation": "I found it. The security code is 9912 for the gate.\nYour confirmation number is 5512345678",
    "phone": "The licence is valid thru 08/29.\nCall the office on 51234567",
    "reference": "Your subscription expires 08/29. Reference: 4556 7375 86",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("reply", _FINISHED.values(), ids=_FINISHED)
@pytest.mark.parametrize("end", [[_sse(finish_reason="stop"), "data: [DONE]\n\n"], ["data: [DONE]"]],
                         ids=["stop_and_done", "done_only"])
async def test_a_finished_proxied_reply_with_no_card_is_shown_whole(monkeypatch, end, reply, transport):
    assert await _proxied(monkeypatch, reply, end, transport) == reply


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [
    [], [_sse(finish_reason="error"), "data: [DONE]\n\n"], [_sse(finish_reason="length"), "data: [DONE]\n\n"],
    [_sse(finish_reason="cancelled"), "data: [DONE]\n\n"],
    ['data: {"choices":[{"delta":null,"finish_reason":"length"}]}\n\n', "data: [DONE]\n\n"],
], ids=["dropped", "error", "length", "cancelled", "length_null_delta"])
async def test_a_proxied_reply_cut_off_in_a_card_number_still_masks_the_value(monkeypatch, end):
    shown = await _proxied(monkeypatch, f"CVC: 417\nCard: {_GROUPED[:14]}", end)
    assert shown == f"CVC: XXX\nCard: {_GROUPED[:14]}"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
async def test_a_finished_proxied_reply_with_a_card_is_masked(monkeypatch, transport):
    shown = await _proxied(monkeypatch, f"CVC: 417\nExp: 08/29\nCard: {_VISA}", ["data: [DONE]\n\n"], transport)
    assert "CVC: XXX\nExp: XX/XX\nCard: " in shown


@pytest.mark.asyncio
async def test_a_finished_proxied_reply_does_not_bring_back_its_hidden_thinking(monkeypatch):
    shown = await _proxied(monkeypatch, "<think>secret plan</think>hello there", ["data: [DONE]\n\n"])
    assert shown == "hello there"


# ── A withdrawn turn ────────────────────────────────────────────────────────
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", _TRANSPORTS)
@pytest.mark.parametrize("held", ["The CVC: 123 is on the back.\n", "Authorization\n"], ids=["value", "secret_label"])
@pytest.mark.parametrize("leave", [_loop_error, _turn_reset, _cancel, _cancel_nothing_acked],
                         ids=lambda f: f.__name__.strip("_"))
@pytest.mark.parametrize("cursor", ["", " \u2589"], ids=["no_cursor", "cursor"])
async def test_a_withdrawn_turn_publishes_no_held_text_however_it_ends(cursor, leave, held, transport):
    consumer = _consumer(frames := [], transport)
    consumer.cfg.cursor = cursor
    task = await _feed(consumer, ["hello there\n", held])
    before = len(frames)
    # Set without its queue item: the loop dies, or finds the turn replaced, before it sees the withdrawal.
    consumer._withdraw_requested = True
    await leave(consumer, task)
    assert frames[before:] == []
