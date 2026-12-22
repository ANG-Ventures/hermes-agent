"""OpenAI ELR receipt capture on the Responses API (``codex_responses``), not chat only (t_9cf2cc83).

The live openai-elr plugin runs ``api_mode: codex_responses``: every main-lane call goes through
``agent.codex_runtime.run_codex_stream`` (``responses.create(stream=True)``), which never stamped the
relay's receipt, so every openai-elr row carried a NULL seat and the harness route id. Here each relay
turn is played by the REAL vendored ``relay_attempts.Turn`` (as in test_elr_receipt_consumption), its
answer goes through the REAL OpenAI SDK + httpx transport and the real Responses runtime, and lands in
the REAL Blackbox SQLite, reconciled against the relay's ``relay_attempt`` log. No network: every
endpoint is an ``httpx.MockTransport``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import chat_completion_helpers as cch
from agent.codex_runtime import run_codex_stream
from agent.fork_ext import relay_headers as rh
from tests.agent.test_elr_receipt_consumption import (  # noqa: F401  (fixtures)
    A, ELR, HARNESS_RID, _Cut, _Relay, bb, registered,
)

LANE = "openai-elr"
ROLE = "openai-credit"


def _ev(kind, **fields):
    return b"event: " + kind.encode() + b"\ndata: " + json.dumps({"type": kind, **fields}).encode() + b"\n\n"


def _resp(status="completed", usage=None, output=None):
    return {"id": "resp_1", "object": "response", "created_at": 0, "model": "m", "status": status,
            "output": output or [], "usage": usage, "parallel_tool_calls": False, "tool_choice": "auto",
            "tools": []}


def _sse(prompt=9):
    item = {"id": "msg_1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}]}
    usage = {"input_tokens": prompt, "output_tokens": 1, "total_tokens": prompt + 1,
             "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}
    return (_ev("response.created", sequence_number=0, response=_resp("in_progress"))
            + _ev("response.output_item.done", sequence_number=1, output_index=0, item=item)
            + _ev("response.completed", sequence_number=2, response=_resp(usage=usage, output=[item])))


FIRST = _ev("response.created", sequence_number=0, response=_resp("in_progress"))


def _client(base_url, replies, seen=None):
    queue = list(replies)

    def handler(request):
        if seen is not None:
            seen.append(request.url.path)
        status, headers, body = queue.pop(0)
        hdrs = list(headers.items())
        if isinstance(body, _Cut):
            return httpx.Response(status, headers=hdrs + [("content-type", "text/event-stream")], stream=body)
        if isinstance(body, bytes):
            return httpx.Response(status, headers=hdrs + [("content-type", "text/event-stream")], content=body)
        return httpx.Response(status, headers=hdrs, json=body)

    return openai.OpenAI(api_key="test-not-a-secret", base_url=base_url, max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _agent(provider=LANE, base_url=None):
    nop = lambda *a, **k: None  # noqa: E731
    return SimpleNamespace(
        _current_turn_id="turn-elr-resp", provider=provider, model="m", api_mode="codex_responses",
        base_url=base_url or ELR[LANE], session_id="", _interrupt_requested=False,
        _current_api_request_id="r", _fallback_index=0, is_subagent=False, show_commentary=False,
        interim_assistant_callback=None, _client_log_context=lambda: "", _buffer_diagnostic_status=nop,
        _touch_activity=nop, _fire_stream_delta=nop, _fire_reasoning_delta=nop,
        _fire_streamed_codex_commentary=nop,
    )


def _kw():
    return {"model": "m", "input": [{"role": "user", "content": "hi"}],
            "extra_headers": {rh.ROUTE_ID_HEADER: HARNESS_RID}}


def _call(agent, client, via="stream"):
    """One harness call exactly as ``interruptible_api_call`` records it: one row per call."""
    kw = _kw()
    agent._run_codex_stream = lambda api_kwargs, client=None, on_first_delta=None: run_codex_stream(
        agent, api_kwargs, client=client, on_first_delta=on_first_delta)
    try:
        if via == "stream":
            resp = run_codex_stream(agent, kw, client=client)
        else:   # the non-streaming dispatcher (cron / delegated / worker path) -> same runtime
            resp = cch._dispatch_nonstreaming_api_request(agent, kw, make_client=lambda *_a, **_k: client)
    except Exception as exc:
        cch._record_failed_api_call(agent, exc, kw)
        return exc
    cch._record_successful_api_call(agent, resp, kw)
    return resp


@pytest.mark.parametrize("trusted", [True, False])
def test_aux_responses_receipt_reaches_store(bb, monkeypatch, trusted):
    from agent import aux_accounting, auxiliary_client as ac
    from agent.fork_ext import relay_headers as rh
    relay = _Relay(ROLE)
    seen = []
    url = ELR[LANE] if trusted else "https://other.invalid/v1"
    client = _client(url, [relay.answer([("serve", "persona-c", _sse(11))])], seen)
    client._client.event_hooks["response"].append(rh.note_aux_http_response)
    def impl(**kw):
        kw["route_info"].update(provider=LANE, model="m", api_mode="codex_responses")
        rh.aux_route_headers(LANE, url)
        stream = client.responses.create(model="m", input="fixture", stream=True)
        return next(e.response for e in stream if e.type == "response.completed")
    monkeypatch.setattr(ac, "_call_llm_impl", impl)
    token = aux_accounting.set_blackbox_turn(_agent(), "turn-elr-resp")
    try:
        ac.call_llm("title_generation", messages=[{"role": "user", "content": "fixture"}])
    finally:
        aux_accounting.reset_blackbox_turn(token)
        client.close()
    assert seen == ["/v1/responses"]
    row, = bb()
    assert row[1] == LANE
    assert (row[2], row[5]) == ((f"{ROLE}:persona-c", _finals(relay)[0]["route_id"]) if trusted else (None, None))


def _finals(relay):
    return [json.loads(ln) for ln in relay.log if json.loads(ln)["final"]]


@pytest.mark.parametrize("via", ["stream", "dispatch"])
def test_responses_served_rows_carry_relay_receipt(bb, via):
    relay = _Relay(ROLE)
    replies = [relay.answer([("serve", "persona-a", _sse(11))]),
               relay.answer([("retry", "persona-a", 429, "rate_limited"), ("serve", "persona-c", _sse(22))])]
    agent = _agent()
    seen = []
    client = _client(ELR[LANE], replies, seen)
    for _ in replies:
        resp = _call(agent, client, via)
        assert not isinstance(resp, Exception), resp
    rows = bb()
    finals = _finals(relay)
    assert seen == ["/v1/responses", "/v1/responses"]          # Responses API, not chat
    assert [r[5] for r in rows] == [f["route_id"] for f in finals]
    assert [(r[1], r[2], r[3], r[4], r[6], r[8]) for r in rows] == [
        (LANE, f"{ROLE}:persona-a", "wire", 200, "relay", 11),
        (LANE, f"{ROLE}:persona-c", "wire", 200, "relay", 22)]
    for row, final in zip(rows, finals):
        assert A.join(relay.log, row[5]) == [final]
    assert getattr(agent, "_api_call_recording_failures", 0) == 0
    # scheduling seams unchanged: the receipt rides a private attribute, not pool_headers
    assert not hasattr(resp, "pool_headers")


def test_cut_then_retry_one_row_with_serving_attempts_receipt(bb):
    """The runtime's own transport retry: the cut attempt is in the relay log only; the call keeps
    its single row, joined to the attempt that served it (existing call count)."""
    relay = _Relay(ROLE)
    replies = [relay.answer([("cut", "persona-b", FIRST)]), relay.answer([("serve", "persona-a", _sse(5))])]
    agent = _agent()
    _call(agent, _client(ELR[LANE], replies))
    (row,) = bb()
    cut, served = _finals(relay)
    assert cut["outcome"] == "interrupted" and served["outcome"] == "served"
    assert (row[2], row[4], row[5]) == (f"{ROLE}:persona-a", 200, served["route_id"])
    assert cut["route_id"] != row[5]


def test_interrupted_after_commit_records_failed_row_with_its_receipt(bb):
    relay = _Relay(ROLE)
    replies = [relay.answer([("cut", "persona-b", FIRST)]), relay.answer([("cut", "persona-a", FIRST)])]
    agent = _agent()
    exc = _call(agent, _client(ELR[LANE], replies))
    assert isinstance(exc, Exception)
    (row,) = bb()
    last = _finals(relay)[-1]
    assert last["outcome"] == "interrupted"
    assert (row[2], row[4], row[5], row[6]) == (f"{ROLE}:persona-a", None, last["route_id"], "relay")


def test_relay_error_status_reads_receipt_off_the_error_response(bb):
    relay = _Relay(ROLE)
    agent = _agent()
    exc = _call(agent, _client(ELR[LANE], [relay.answer([("error", "persona-a", 503, "credit_upstream_refused")])]))
    assert isinstance(exc, openai.APIStatusError)
    (row,) = bb()
    assert (row[2], row[4], row[5]) == (None, 503, _finals(relay)[0]["route_id"])


def test_watchdog_interrupt_raised_by_waiter_carries_open_attempts_receipt():
    """The non-streaming waiter raises InterruptedError itself (no response): it carries the head the
    worker's Responses stream opened with, via the request-scoped watchdog state."""
    from agent.chat_completion_nonstream import _NonStreamRequest

    req = _NonStreamRequest.__new__(_NonStreamRequest)
    req.codex_watchdog_state = SimpleNamespace(pool_headers={"x-pool-route-id": "a" * 32})

    def _boom():
        raise InterruptedError("Agent interrupted during API call")
    req._run = _boom
    with pytest.raises(InterruptedError) as ei:
        req.run()
    assert ei.value._attempt_pool_headers == {"x-pool-route-id": "a" * 32}


@pytest.mark.parametrize("provider,base_url", [
    (LANE, "https://evil.example/v1"),                # foreign origin on the right lane
    (LANE, ELR["gemini-elr"]),                        # another credit relay's endpoint
    ("openai-codex", ELR[LANE]),                      # not a credit lane at all
])
def test_foreign_or_unregistered_endpoint_records_no_receipt(bb, provider, base_url):
    relay = _Relay(ROLE)
    agent = _agent(provider, base_url)
    _call(agent, _client(base_url, [relay.answer([("serve", "persona-a", _sse())])]))
    (row,) = bb()
    assert row[2] is None and row[5] != _finals(relay)[0]["route_id"]
    assert row[7] is None
    assert getattr(agent, "_api_call_recording_failures", 0) == 0


def test_missing_receipt_records_harness_id_only(bb, registered):
    del registered[LANE]
    relay = _Relay(ROLE)
    agent = _agent()
    _call(agent, _client(ELR[LANE], [relay.answer([("serve", "persona-a", _sse())])]))
    (row,) = bb()
    assert (row[2], row[5], row[6]) == (None, HARNESS_RID, "harness")


def test_no_receipt_headers_on_registered_lane_is_null_seat(bb):
    agent = _agent()
    _call(agent, _client(ELR[LANE], [(200, {}, _sse())]))
    (row,) = bb()
    assert (row[2], row[4], row[5], row[6]) == (None, 200, HARNESS_RID, "harness")
    assert getattr(agent, "_api_call_recording_failures", 0) == 0
