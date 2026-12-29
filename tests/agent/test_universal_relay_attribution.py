"""Fleet relay serving-seat receipts (t_10506713).

``x-pool-served-by`` (opaque seat token) and ``x-pool-route-id`` (S7 attempt id,
32 lowercase hex, optional h/c prefix) are RECEIPTS only from a fleet relay the
registry names (relay_headers.receipt_relay_class):

* ``seat``: the claude-pool relays -- the value is a canonical sub key (unchanged).
* ``opaque``: a fleet proxy lane (cpa) on its registered profile's own endpoint --
  the value is the proxy's 16-lowercase-hex credential token, which has no safe
  sub-key mapping: ``sub_key`` stays NULL and the raw value is kept in
  ``served_by_receipt`` (``none`` = no attempt served, distinct from NULL = no receipt).
* gemini-bridge (``seat``): on its registered loopback endpoint only, and only a Google seat (t_a744ad4d).
* anything else (external API, cpa name pointed elsewhere): the headers are ignored.

A present-but-conflicting/invalid receipt records NULL, never a harness id as wire.
Driven through the REAL OpenAI SDK + httpx transport (non-streaming and SSE streaming).
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import chat_completion_helpers as cch
from agent.fork_ext import relay_headers as rh

CPA_URL = "http://127.0.0.1:8317/v1"
APR_URL = "http://127.0.0.1:18810"
GEMINI_REGISTERED = "http://127.0.0.1:18813"
GEMINI_URL = GEMINI_REGISTERED + "/v1"
IDX_A, IDX_B = "0123456789abcdef", "fedcba9876543210"
RID_A, RID_B = "a" * 32, "b" * 32
HARNESS_RID = "h" + "c" * 32


def _completion_body(prompt: int, completion: int) -> dict:
    return {
        "id": "chatcmpl-x", "object": "chat.completion", "created": 0, "model": "gpt-x",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": prompt + completion},
    }


def _sse_body() -> bytes:
    chunks = [
        {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-x",
         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
        {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "gpt-x",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10}},
    ]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


def _sdk_client(responses, base_url=CPA_URL):
    """A REAL OpenAI SDK client whose transport replays ``responses`` in order."""
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        status, headers, body = queue.pop(0)
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        hdrs = list(headers.items()) if isinstance(headers, dict) else list(headers)
        if isinstance(body, bytes):
            hdrs.append(("content-type", "text/event-stream"))
        return httpx.Response(status, headers=hdrs, content=content)

    return openai.OpenAI(
        api_key="test-not-a-secret", base_url=base_url, max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _agent(provider="cpa", base_url=CPA_URL):
    return SimpleNamespace(
        _current_turn_id="turn-1", provider=provider, model="gpt-x",
        api_mode="chat_completions", base_url=base_url,
    )


@pytest.fixture(autouse=True)
def cpa_profile(monkeypatch):
    """The registered cpa and gemini-bridge provider profiles (user plugins in production)."""
    import providers

    real, plugins = providers.get_provider_profile, {"cpa": CPA_URL, "gemini-bridge": GEMINI_REGISTERED}
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: SimpleNamespace(base_url=plugins[n]) if n in plugins else real(n))
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


@pytest.fixture
def recorded(monkeypatch):
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    monkeypatch.setattr("plugins.blackbox.fork_floor.observe_call", lambda *a, **k: None)
    return rows


def _kwargs(harness_rid=None):
    kw = {"model": "gpt-x", "messages": [{"role": "user", "content": "hi"}]}
    if harness_rid:
        kw["extra_headers"] = {rh.ROUTE_ID_HEADER: harness_rid}
    return kw


def _nonstream(agent, client, harness_rid=None):
    kw = _kwargs(harness_rid)
    resp = cch._dispatch_nonstreaming_api_request(agent, kw, make_client=lambda *_a, **_k: client)
    cch._record_successful_api_call(agent, resp, kw)
    return resp


def _row(r):
    return (r["provider"], r["sub_key"], r["attribution"], r["route_id"], r.get("served_by_receipt"))


# ---- cpa (opaque receipt) ------------------------------------------------------------------------

def test_cpa_nonstream_two_attempts_raw_receipt_never_sub_key(recorded):
    agent = _agent()
    client = _sdk_client([
        (200, {"x-pool-served-by": IDX_A, "x-pool-route-id": RID_A}, _completion_body(1000, 5)),
        (200, {"x-pool-served-by": IDX_B, "x-pool-route-id": "c" + RID_B}, _completion_body(30, 7)),
    ])
    _nonstream(agent, client)
    _nonstream(agent, client)
    assert [_row(r) + (r["usage"].prompt_tokens,) for r in recorded] == [
        ("cpa", None, "wire", RID_A, IDX_A, 1000),
        ("cpa", None, "wire", "c" + RID_B, IDX_B, 30),
    ]


def test_cpa_streaming_receipt_from_real_sdk_stream(recorded, monkeypatch):
    """SSE through the real SDK: the opened stream's response carries the attempt receipt."""
    monkeypatch.setattr(cch, "claim_stream_writer", lambda _agent: None)
    agent = _agent()
    for name in ("_capture_rate_limits", "_capture_credits", "_capture_nous_model_switch",
                 "_stream_diag_capture_response", "_check_openrouter_cache_status"):
        setattr(agent, name, lambda *a, **k: None)
    client = _sdk_client([
        (200, {"x-pool-served-by": IDX_A, "x-pool-route-id": RID_A}, _sse_body()),
        (200, {"x-pool-served-by": IDX_B, "x-pool-route-id": RID_B}, _sse_body()),
    ])
    for _ in range(2):
        stream = client.chat.completions.create(stream=True, **_kwargs())
        call = cch._StreamingCall.__new__(cch._StreamingCall)
        call.agent, call.clients, call._attempt_pool_headers = agent, SimpleNamespace(diag=None), {}
        call._reabort_if_cancelled = lambda _r: None
        call._chat_stream_created(stream)
        usage = None
        for chunk in stream:
            usage = chunk.usage or usage
        cch._record_successful_api_call(
            agent, cch._stamp_pool_headers(SimpleNamespace(usage=usage), call._attempt_pool_headers))
    assert [_row(r) for r in recorded] == [
        ("cpa", None, "wire", RID_A, IDX_A), ("cpa", None, "wire", RID_B, IDX_B)]
    assert recorded[0]["usage"].prompt_tokens == 9


def test_cpa_predispatch_none_is_distinct_from_no_receipt(recorded):
    agent = _agent()
    client = _sdk_client([(503, {"x-pool-served-by": "none"}, {"error": {"message": "auth_unavailable"}}),
                          (200, {}, _completion_body(10, 1))])
    with pytest.raises(openai.APIStatusError) as exc:
        cch._dispatch_nonstreaming_api_request(agent, _kwargs(), make_client=lambda *_a, **_k: client)
    cch._record_failed_api_call(agent, exc.value)
    _nonstream(agent, client)   # committed before any confirm: no receipt at all
    assert [(r["http_status"],) + _row(r) for r in recorded] == [
        (503, "cpa", None, "wire", None, "none"),
        (200, "cpa", None, "wire", None, None),
    ]
    assert getattr(agent, "_api_call_recording_failures", 0) == 0


@pytest.mark.parametrize("served", ["sub-vps-3", "0123456789ABCDEF", "0123456789abcde", "user@example.com"])
def test_cpa_non_token_served_by_is_null_and_counted(recorded, served):
    agent = _agent()
    _nonstream(agent, _sdk_client([(200, {"x-pool-served-by": served, "x-pool-route-id": RID_A},
                                    _completion_body(10, 1))]))
    assert _row(recorded[0]) == ("cpa", None, "wire", RID_A, None)
    assert agent._api_call_recording_failures == 1


@pytest.mark.parametrize("hdrs", [
    [("x-pool-served-by", IDX_A), ("x-pool-served-by", IDX_B),
     ("x-pool-route-id", RID_A), ("x-pool-route-id", RID_B)],
    [("x-pool-served-by", f"{IDX_A}, {IDX_B}"), ("x-pool-route-id", f"{RID_A},{RID_B}")],
])
def test_conflicting_receipt_null_never_harness_route(recorded, hdrs):
    agent = _agent()
    _nonstream(agent, _sdk_client([(200, hdrs, _completion_body(10, 1))]), harness_rid=HARNESS_RID)
    assert _row(recorded[0]) == ("cpa", None, "wire", None, None)
    assert agent._api_call_recording_failures >= 1


@pytest.mark.parametrize("rid", ["A" * 32, "x" + "a" * 32, "a" * 31, "11111111-2222-3333-4444-555555555555"])
def test_invalid_route_id_receipt_null_never_harness_route(recorded, rid):
    agent = _agent()
    _nonstream(agent, _sdk_client([(200, {"x-pool-served-by": IDX_A, "x-pool-route-id": rid},
                                    _completion_body(10, 1))]), harness_rid=HARNESS_RID)
    assert _row(recorded[0]) == ("cpa", None, "wire", None, IDX_A)
    assert agent._api_call_recording_failures == 1


def test_duplicate_identical_receipt_is_one_receipt(recorded):
    agent = _agent()
    hdrs = [("x-pool-served-by", IDX_A), ("x-pool-served-by", IDX_A),
            ("x-pool-route-id", RID_A), ("x-pool-route-id", RID_A)]
    _nonstream(agent, _sdk_client([(200, hdrs, _completion_body(10, 1))]))
    assert _row(recorded[0]) == ("cpa", None, "wire", RID_A, IDX_A)


# ---- forged / untrusted origins --------------------------------------------------------------------

@pytest.mark.parametrize("provider,base_url", [
    ("openrouter", "https://openrouter.ai/api/v1"),     # external API
    ("cpa", "https://evil.example/v1"),                 # cpa NAME pointed off its registered endpoint
    ("custom:foo", "http://127.0.0.1:9999/v1"),         # unregistered local endpoint
])
def test_forged_external_receipt_ignored(recorded, provider, base_url):
    agent = _agent(provider, base_url)
    _nonstream(agent, _sdk_client([(200, {"x-pool-served-by": "sub-vps-3", "x-pool-route-id": RID_A},
                                    _completion_body(10, 1))], base_url=base_url), harness_rid=HARNESS_RID)
    r = recorded[0]
    assert (r["sub_key"], r["served_by_receipt"]) == (
        ("openrouter" if provider == "openrouter" else None), None)
    assert r["route_id"] == HARNESS_RID   # the harness id this attempt carried, not the forged one
    assert getattr(agent, "_api_call_recording_failures", 0) == 0


# ---- wire fingerprint: only registry-named relays take the raw-response path -------------------------

def _wire_client(base_url, headers=None):
    """A REAL SDK client that records each request's headers as sent on the wire."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, headers=dict(headers or {}), json=_completion_body(10, 1))

    client = openai.OpenAI(api_key="test-not-a-secret", base_url=base_url, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return client, sent


@pytest.mark.parametrize("provider,base_url", [
    ("openrouter", "https://openrouter.ai/api/v1"),     # third-party API
    ("cpa", "https://evil.example/v1"),                 # cpa NAME pointed off its registered endpoint
    ("custom:foo", "http://127.0.0.1:9999/v1"),         # unregistered local endpoint
])
def test_third_party_lane_takes_plain_create_path(recorded, provider, base_url):
    """Main's exact request: plain ``.create(...)``, no SDK raw-response marker on the wire."""
    client, sent = _wire_client(base_url, {"x-pool-served-by": IDX_A, "x-pool-route-id": RID_A})
    _nonstream(_agent(provider, base_url), client)
    assert len(sent) == 1 and "x-stainless-raw-response" not in sent[0]
    assert "with_raw_response" not in vars(client.chat.completions)   # cached_property never built
    assert recorded[0]["served_by_receipt"] is None


def test_registered_relay_takes_raw_path_and_records_receipt(recorded):
    """cpa on its registered endpoint: the raw path (whose marker header the SDK adds) and the receipt."""
    client, sent = _wire_client(CPA_URL, {"x-pool-served-by": IDX_A, "x-pool-route-id": RID_A})
    resp = _nonstream(_agent("cpa", CPA_URL), client)
    assert sent[0].get("x-stainless-raw-response") == "true"
    assert resp.choices[0].message.content == "ok"
    assert _row(recorded[0]) == ("cpa", None, "wire", RID_A, IDX_A)


# ---- fallback + Claude unchanged ---------------------------------------------------------------------

def test_cpa_failure_then_claude_fallback_each_attempt_own_receipt(recorded):
    agent = _agent()
    client = _sdk_client([(503, {"x-pool-served-by": IDX_A, "x-pool-route-id": RID_A},
                           {"error": {"message": "busy"}})])
    with pytest.raises(openai.APIStatusError) as exc:
        cch._dispatch_nonstreaming_api_request(agent, _kwargs(), make_client=lambda *_a, **_k: client)
    cch._record_failed_api_call(agent, exc.value)
    fb = _agent("claude-apr", APR_URL)
    fb._api_call_seq_by_turn = agent._api_call_seq_by_turn
    fb._api_call_seq_lock = agent._api_call_seq_lock
    _nonstream(fb, _sdk_client([(200, {"x-pool-served-by": "sub-vps-7", "x-pool-route-id": RID_B},
                                 _completion_body(40, 2))], base_url=APR_URL))
    assert [(r["seq"], r["http_status"]) + _row(r) for r in recorded] == [
        (0, 503, "cpa", None, "wire", RID_A, IDX_A),
        (1, 200, "claude-apr", "sub-vps-7", "wire", RID_B, None),
    ]


def test_claude_lanes_unchanged():
    assert cch._route_identity("claude-apx-7", {}) == ("claude-apx-7", "pinned")
    assert cch._route_identity("claude-apr", {"x-pool-served-by": "sub-vps-3"}) == ("sub-vps-3", "wire")
    assert cch._route_identity("claude-apr", {"x-pool-served-by": "none"}) == ("none", "wire")
    assert cch._route_identity("claude-elr", {"x-pool-served-by": "credit:local"}) == ("credit:local", "wire")
    # Pinned claude lanes keep today's contract: a wire seat still wins.
    assert cch._route_identity("claude-bpx-2", {"x-pool-served-by": "sub-vps-2"}) == ("sub-vps-2", "wire")
    assert cch._route_identity("cpa", {}) == (None, "wire")
    assert rh.receipt_relay_class("claude-bpr") == rh.RECEIPT_SEAT
    assert rh.receipt_relay_class("cpa", CPA_URL) == rh.RECEIPT_OPAQUE
    assert rh.receipt_relay_class("cpa") == ""   # no endpoint known: not a receipt


# ---- claude-duet: the Duet shim (claude-pool duet_provider.py, loopback :18824) -----------------------
# t_71ff9a79: since claude-pool #938 the shim answers with the relay wire contract (seat in
# x-pool-served-by, a 32-hex attempt id in x-pool-route-id). It is a seat receipt by the same rule that
# already scopes its session headers (relay_headers.duet_shim_dial): the name AND a loopback dial.

DUET_URL = "http://127.0.0.1:18824/v1"
DUET_DOLLARS = {"x-duet-spent-usd": "0.0812", "x-duet-seat": "sub-vps-4",
                "x-duet-channel": "ch1", "x-duet-message": "m1"}


def test_duet_nonstream_receipt_is_seat_and_route_id(recorded):
    """Both receipt headers land as sub_key + route_id, and the dollar receipt is still stamped."""
    client, sent = _wire_client(DUET_URL, {"x-pool-served-by": "sub-vps-4", "x-pool-route-id": RID_A,
                                           **DUET_DOLLARS})
    resp = _nonstream(_agent("claude-duet", DUET_URL), client, harness_rid=HARNESS_RID)
    assert _row(recorded[0]) == ("claude-duet", "sub-vps-4", "wire", RID_A, None)
    assert resp.duet_headers == DUET_DOLLARS            # t_2fd76742's receipt survives the seat path
    assert resp.choices[0].message.content == "ok"
    assert len(sent) == 1


def test_duet_streaming_receipt_is_seat_and_route_id(recorded, monkeypatch):
    monkeypatch.setattr(cch, "claim_stream_writer", lambda _agent: None)
    agent = _agent("claude-duet", DUET_URL)
    for name in ("_capture_rate_limits", "_capture_credits", "_capture_nous_model_switch",
                 "_stream_diag_capture_response", "_check_openrouter_cache_status"):
        setattr(agent, name, lambda *a, **k: None)
    client = _sdk_client([(200, {"x-pool-served-by": "sub-vps-4", "x-pool-route-id": RID_B}, _sse_body())],
                         base_url=DUET_URL)
    stream = client.chat.completions.create(stream=True, **_kwargs())
    call = cch._StreamingCall.__new__(cch._StreamingCall)
    call.agent, call.clients, call._attempt_pool_headers = agent, SimpleNamespace(diag=None), {}
    call._reabort_if_cancelled = lambda _r: None
    call._chat_stream_created(stream)
    usage = None
    for chunk in stream:
        usage = chunk.usage or usage
    cch._record_successful_api_call(
        agent, cch._stamp_pool_headers(SimpleNamespace(usage=usage), call._attempt_pool_headers))
    assert _row(recorded[0]) == ("claude-duet", "sub-vps-4", "wire", RID_B, None)


@pytest.mark.parametrize("provider,base_url", [
    ("claude-duet", "https://duet.example/v1"),          # the duet NAME dialing off-host
    ("claude-duet", "http://192.168.1.20:18824/v1"),     # the duet port on a LAN host is not the shim
    ("claude-duet", None),                               # no dial known: not a receipt
    ("claude-duetx", DUET_URL),                          # an unknown name on the shim's own port
    ("openrouter", DUET_URL),
])
def test_duet_receipt_refused_off_loopback_or_by_another_name(recorded, provider, base_url):
    assert rh.receipt_relay_class(provider, base_url) == ""
    hdrs = {"x-pool-served-by": "sub-vps-4", "x-pool-route-id": RID_A}
    assert cch._route_identity(provider, hdrs, base_url=base_url)[0] in (None, "openrouter")
    assert cch._receipt_route_id(hdrs, rh.receipt_relay_class(provider, base_url)) is None


def test_duet_trust_and_session_headers_share_one_rule():
    """One predicate decides both: a dial that gets the duet session headers is the one whose receipt counts."""
    for url in (DUET_URL, "http://localhost:18824/v1", "http://[::1]:18824/v1",
                "https://duet.example/v1", "http://10.0.0.2:18824/v1", None):
        agent = SimpleNamespace(provider="claude-duet", base_url=url, api_mode="chat_completions")
        assert rh._on_duet_shim(agent) == (rh.receipt_relay_class("claude-duet", url) == rh.RECEIPT_SEAT)
    assert rh.DUET_PROVIDER == __import__("agent.duet_receipt", fromlist=["PROVIDER"]).PROVIDER


# ---- gemini-bridge: the Google seat receipt (gemini-bridge #113, lane door :18813) --------------------
# t_a744ad4d: the bridge names its seat, the call's route id and the upstream attempt id on every answer.
# Trusted only on the endpoint the lane's provider profile registers, on this machine.

GEMINI_RECEIPT = {"x-pool-served-by": "gemini", "x-pool-route-id": RID_A, "x-pool-attempt-id": RID_B}


def _streamed(agent, client, monkeypatch):
    monkeypatch.setattr(cch, "claim_stream_writer", lambda _agent: None)
    for name in ("_capture_rate_limits", "_capture_credits", "_capture_nous_model_switch",
                 "_stream_diag_capture_response", "_check_openrouter_cache_status"):
        setattr(agent, name, lambda *a, **k: None)
    stream = client.chat.completions.create(stream=True, **_kwargs())
    call = cch._StreamingCall.__new__(cch._StreamingCall)
    call.agent, call.clients, call._attempt_pool_headers = agent, SimpleNamespace(diag=None), {}
    call._reabort_if_cancelled = lambda _r: None
    call._chat_stream_created(stream)
    usage = None
    for chunk in stream:
        usage = chunk.usage or usage
    cch._record_successful_api_call(
        agent, cch._stamp_pool_headers(SimpleNamespace(usage=usage), call._attempt_pool_headers))


@pytest.mark.parametrize("streaming", [False, True])
def test_gemini_bridge_receipt_is_seat_and_route_id(recorded, monkeypatch, streaming):
    agent = _agent("gemini-bridge", GEMINI_URL)
    client = _sdk_client([(200, GEMINI_RECEIPT, _sse_body() if streaming else _completion_body(420, 2))],
                         base_url=GEMINI_URL)
    if streaming:
        _streamed(agent, client, monkeypatch)
    else:
        _nonstream(agent, client)
    assert _row(recorded[0]) == ("gemini-bridge", "gemini", "wire", RID_A, None)
    assert rh.route_id_origin(recorded[0]["route_id"]) == "relay"


def test_gemini_bridge_answer_without_a_seat_keeps_the_pinned_key(recorded):
    """An unbound bridge omits the seat on a served 200; the route id is still its own."""
    _nonstream(_agent("gemini-bridge", GEMINI_URL),
               _sdk_client([(200, {"x-pool-route-id": RID_A}, _completion_body(10, 1))], base_url=GEMINI_URL))
    assert _row(recorded[0]) == ("gemini-bridge", "gemini", "pinned", RID_A, None)


@pytest.mark.parametrize("seat", ["sub-vps-3", "geminix", "openai-credit:x", "gemini, sub-vps-3"])
def test_gemini_bridge_receipt_naming_no_google_seat_is_null_and_counted(recorded, seat):
    """Never the lane-name guess: the answer itself named something else."""
    agent = _agent("gemini-bridge", GEMINI_URL)
    _nonstream(agent, _sdk_client([(200, {**GEMINI_RECEIPT, "x-pool-served-by": seat}, _completion_body(10, 1))],
                                  base_url=GEMINI_URL))
    assert _row(recorded[0]) == ("gemini-bridge", None, "wire", RID_A, None)
    assert agent._api_call_recording_failures == 1


@pytest.mark.parametrize("provider,base_url", [
    ("gemini-bridge", "http://127.0.0.1:9999/v1"),       # this machine, another port
    ("gemini-bridge", "http://192.168.1.20:18813/v1"),   # the door's port on another host
    ("gemini-bridge", "https://gemini.example/v1"),
    ("gemini-bridge", None),                             # no dial known: not a receipt
    ("custom:foo", GEMINI_URL),                          # another name on the bridge's own port
])
def test_gemini_bridge_receipt_refused_off_its_registered_endpoint(provider, base_url):
    receipt_class = rh.receipt_relay_class(provider, base_url)
    assert receipt_class == ""
    assert cch._route_identity(provider, GEMINI_RECEIPT, base_url=base_url)[1] == (
        "pinned" if provider == "gemini-bridge" else "wire")
    assert cch._receipt_route_id(GEMINI_RECEIPT, receipt_class) is None


def test_gemini_bridge_registered_off_this_machine_is_not_trusted(monkeypatch):
    """GEMINI_BRIDGE_BASE_URL moves the registered endpoint, so matching it is not enough."""
    import providers

    url = "https://gemini.example/v1"
    monkeypatch.setattr(providers, "get_provider_profile", lambda _n: SimpleNamespace(base_url=url))
    assert rh.receipt_relay_class("gemini-bridge", url) == ""


@pytest.mark.parametrize("url,seat,route_id", [
    (GEMINI_URL, "gemini", RID_A),
    ("http://127.0.0.1:9999/v1", None, None),   # a forged receipt: neither its seat nor its id
])
def test_gemini_bridge_aux_receipt_only_from_its_registered_endpoint(url, seat, route_id):
    with rh.aux_route_scope() as route:
        sent = rh.aux_route_headers("gemini-bridge", url)
        rh.note_aux_http_response(httpx.Response(
            200, headers=GEMINI_RECEIPT, request=httpx.Request("POST", url + "/chat/completions", headers=sent)))
    assert route.pool_headers("gemini-bridge").get("x-pool-served-by") == seat
    assert route.id_for("gemini-bridge") == (route_id or route.route_id)


@pytest.mark.parametrize("provider,base_url,expected", [
    ("claude-apr", APR_URL, "seat"), ("claude-alr", APR_URL, "seat"),
    ("claude-bpr", "http://127.0.0.1:18811/v1", "seat"),
    ("claude-apx-0", "http://10.0.0.5:8080", "seat"), ("claude-bpx-3", "http://10.0.0.6:8080/v1", "seat"),
    ("claude-elr", None, "credit"),
    ("openai-codex", "https://chatgpt.com/backend-api/codex", ""),   # identity from the OAuth token
    ("xai-oauth", "https://api.x.ai/v1", ""),                          # identity from the OAuth token
    ("claude-duet", DUET_URL, "seat"),
])
def test_sibling_lane_receipt_classes(provider, base_url, expected):
    assert rh.receipt_relay_class(provider, base_url) == expected


def test_store_persists_served_by_receipt_column(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from agent.usage_pricing import CanonicalUsage
    from plugins.blackbox import store

    store._connect().close()
    store.insert_api_call("t", 0, ts=1.0, provider="cpa", model="gpt-x", usage=CanonicalUsage(1, 1, 0, 0, 0),
                          sub_key=None, attribution="wire", route_id=RID_A, served_by_receipt=IDX_A)
    store.insert_api_call("t", 1, ts=2.0, provider="cpa", model="gpt-x", usage=CanonicalUsage(0, 0, 0, 0, 0),
                          sub_key=None, attribution="wire", http_status=503, served_by_receipt="none")
    rows = sqlite3.connect(str(store._db_path())).execute(
        "SELECT seq, sub_key, route_id, route_id_origin, served_by_receipt FROM turn_api_calls ORDER BY seq"
    ).fetchall()
    assert rows == [(0, None, RID_A, "relay", IDX_A), (1, None, None, None, "none")]
