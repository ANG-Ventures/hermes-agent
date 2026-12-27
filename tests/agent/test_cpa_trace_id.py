"""``X-Cpa-Trace-Id`` is kept on every ledgered model call that returns one (t_7a8dead1).

CLIProxyAPI (CPA) answers with ``X-Cpa-Trace-Id: <UTC time>-<login index>-<request id>``; the request id
is the primary key of the proxy's own usage row. ``turn_api_calls.cpa_trace_id`` holds the raw value and
``turn_api_calls.cpa_request_id`` the parsed id. Driven through the REAL OpenAI SDK over a mock transport,
the real recorder and a real Blackbox store.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import chat_completion_helpers as cch
from agent import codex_runtime
from agent.aux_accounting import record_aux_api_call, reset_blackbox_turn, set_blackbox_turn
from agent.fork_ext import relay_headers as rh
from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import store

CPA_URL = "http://127.0.0.1:18812/v1"
REQUEST_ID = "01a2b42f-424a-7814-915b-5923dfe96ceb"
TRACE = f"20261226210845-ec17fc4449a609c8-{REQUEST_ID}"
MALFORMED = [
    "garbage",
    "20261226210845-ec17fc4449a609c8",              # no request id
    "20261226210845-ec17fc4449a609c8-01a2b42f-424a",  # cut short
    f"20261226210845-{REQUEST_ID}",                 # no login index
    f"{TRACE}, {TRACE[:-1]}c",                      # a repeated header, joined by httpx
]
CASES = [
    ({"X-Cpa-Trace-Id": TRACE}, (TRACE, REQUEST_ID)),
    ({"x-cPA-tRACE-iD": TRACE}, (TRACE, REQUEST_ID)),
    ({}, (None, None)),
    *[({"X-Cpa-Trace-Id": raw}, (raw, None)) for raw in MALFORMED],
]

USAGE = {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}


@pytest.fixture(autouse=True)
def cpa_lane(monkeypatch, tmp_path):
    """The registered cpa profile (a user plugin in production) and an enabled, empty ledger."""
    import providers

    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: SimpleNamespace(base_url=CPA_URL) if n == "cpa" else real(n))
    monkeypatch.setattr("plugins.blackbox._config", lambda: {"enabled": True})
    monkeypatch.setattr(store, "_db_path", lambda: tmp_path / "turns.db")
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


def _ledger():
    with sqlite3.connect(store._db_path()) as conn:
        return conn.execute("SELECT cpa_trace_id, cpa_request_id FROM turn_api_calls ORDER BY seq").fetchall()


def _agent():
    return SimpleNamespace(_current_turn_id="s:t1", session_id="s", provider="cpa", model="gpt-x",
                           api_mode="chat_completions", base_url=CPA_URL)


def _client(status, headers, body):
    def handler(_request):
        if isinstance(body, bytes):
            return httpx.Response(status, headers={**headers, "content-type": "text/event-stream"}, content=body)
        return httpx.Response(status, headers=headers, json=body)

    return openai.OpenAI(api_key="test-not-a-secret", base_url=CPA_URL, max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _request():
    return {"model": "gpt-x", "messages": [{"role": "user", "content": "hi"}]}


def _nonstream(agent, client):
    kwargs = _request()
    response = cch._dispatch_nonstreaming_api_request(agent, kwargs, make_client=lambda *_a, **_k: client)
    cch._record_successful_api_call(agent, response, kwargs)


def _stream(agent, client):
    call = cch._StreamingCall.__new__(cch._StreamingCall)
    call.agent, call.clients, call._attempt_pool_headers = agent, SimpleNamespace(diag=None), {}
    for name in ("_capture_rate_limits", "_capture_credits", "_capture_nous_model_switch",
                 "_check_openrouter_cache_status", "_stream_diag_capture_response"):
        setattr(agent, name, lambda *_a: None)
    call._reabort_if_cancelled = lambda _response: None   # needs the full worker; not under test
    stream = client.chat.completions.create(stream=True, **_request())
    call._chat_stream_created(stream)
    usage = [chunk.usage for chunk in stream if chunk.usage][-1]
    cch._record_successful_api_call(
        agent, cch._stamp_pool_headers(SimpleNamespace(usage=usage), call._attempt_pool_headers))


_COMPLETION = {"id": "c", "object": "chat.completion", "created": 0, "model": "gpt-x", "usage": USAGE,
               "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]}
_SSE = b"data: " + json.dumps({
    "id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-x", "usage": USAGE,
    "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}).encode() + b"\n\ndata: [DONE]\n\n"


@pytest.mark.parametrize("drive,body", [(_nonstream, _COMPLETION), (_stream, _SSE)], ids=["nonstream", "stream"])
@pytest.mark.parametrize("headers,expected", CASES)
def test_main_call_ledgers_the_trace_id(drive, body, headers, expected, caplog):
    caplog.set_level(logging.INFO)
    drive(_agent(), _client(200, headers, body))
    assert _ledger() == [expected]
    assert REQUEST_ID not in caplog.text


@pytest.mark.parametrize("headers,expected", CASES[:3])
def test_failed_call_ledgers_the_trace_id_when_the_proxy_sent_one(headers, expected):
    client = _client(429, headers, {"error": {"message": "busy"}})
    with pytest.raises(openai.RateLimitError) as failed:
        client.chat.completions.create(**_request())
    cch._record_failed_api_call(_agent(), failed.value, _request())
    assert _ledger() == [expected]


def test_responses_stream_receipt_carries_the_trace_id():
    receipt = {}
    response = httpx.Response(200, request=httpx.Request("POST", f"{CPA_URL}/responses"),
                              headers={"X-Cpa-Trace-Id": TRACE})
    codex_runtime._note_codex_attempt_receipt(receipt, None, SimpleNamespace(response=response))
    final = codex_runtime._stamp_codex_receipt(SimpleNamespace(usage=None), receipt["headers"])
    cch._record_successful_api_call(_agent(), final, _request())
    assert _ledger() == [(TRACE, REQUEST_ID)]


def test_auxiliary_call_ledgers_only_the_served_attempts_trace_id():
    agent, request = _agent(), httpx.Request("POST", f"{CPA_URL}/chat/completions")
    response = SimpleNamespace(usage=None, model="gpt-x")

    def record(route):
        record_aux_api_call(response, "title_generation", {"provider": "cpa", "model": "gpt-x"},
                            pool_headers=route.pool_headers("cpa"))

    token = set_blackbox_turn(agent, "s:t1")
    try:
        with rh.aux_route_scope() as route:
            rh.note_aux_http_response(httpx.Response(200, request=request, headers={"X-CPA-TRACE-ID": TRACE}))
            record(route)
            rh.aux_route_headers("openrouter")   # a fallback attempt starts: the old trace must not leak
            record(route)
    finally:
        reset_blackbox_turn(token)
    assert _ledger() == [(TRACE, REQUEST_ID), (None, None)]


def test_composite_children_keep_their_own_trace_id():
    agent = _agent()
    cch._record_successful_api_call(agent, SimpleNamespace(usage=None))
    child = {"model": "gpt-x", "provider": "cpa", "input_tokens": 1, "output_tokens": 1}
    assert cch._emit_composite_api_call_records(
        agent, [{**child, "pool_headers": {rh.CPA_TRACE_HEADER: TRACE}}, child], sub_harness="moa:x") == 2
    assert _ledger() == [(None, None), (TRACE, REQUEST_ID), (None, None)]


def test_existing_ledger_gains_the_columns():
    store._connect().close()
    with sqlite3.connect(store._db_path()) as conn:
        conn.execute("ALTER TABLE turn_api_calls DROP COLUMN cpa_trace_id")
        conn.execute("ALTER TABLE turn_api_calls DROP COLUMN cpa_request_id")
    store.insert_api_call("t", 0, ts=1.0, provider="cpa", model="gpt-x", usage=CanonicalUsage(),
                          sub_key=None, attribution="wire", cpa_trace_id=TRACE, cpa_request_id=REQUEST_ID)
    assert _ledger() == [(TRACE, REQUEST_ID)]
