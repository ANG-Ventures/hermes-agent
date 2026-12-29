"""Trusted API-credit relay (ELR) receipt consumption (t_9cf2cc83).

The producer is the shared per-attempt accounting of the three credit relays (claude-pool
``relay_attempts.py`` at elr3 22c5b04, vendored byte-for-byte under tests/fixtures/elr_relay_attempt
with its committed claude retry fixture). Every relay turn answer carries ``x-pool-route-id`` (32
lowercase hex, fresh per attempt) joining exactly ONE ``relay_attempt`` log line, the ``final`` one;
a dispatched 200 also carries ``x-pool-served-by: <role>:<key>`` (claude-elr ``credit:``, openai-elr
``openai-credit:``, gemini-elr ``gemini-credit:``; the relays' error replies carry no seat).

Here each relay turn is played by the REAL ``relay_attempts.Turn`` (same call order as the relay
handlers), its response goes through the REAL OpenAI SDK + httpx transport into the harness recorder,
and lands in the REAL Blackbox SQLite. Each test then reconciles the Blackbox rows with the relay's
``relay_attempt`` log EXACTLY: every row joins one final line by route id, the seat equals the line's
``served_by`` (or is NULL where the relay sent none), and every final line has its row.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import chat_completion_helpers as cch
from agent.fork_ext import relay_headers as rh

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "elr_relay_attempt"
_spec = importlib.util.spec_from_file_location("_elr_relay_attempts", FIX / "relay_attempts.py")
A = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(A)

ELR = {   # registered endpoints (credit_roles.CREDIT_ROLES ports; user plugins in production)
    "claude-elr": "http://127.0.0.1:18821/face/claude-elr/anthropic",
    "openai-elr": "http://127.0.0.1:18829/v1",
    "gemini-elr": "http://127.0.0.1:18834/v1",
}
ROLE = {"claude-elr": "credit", "openai-elr": "openai-credit", "gemini-elr": "gemini-credit"}
HARNESS_RID = "h" + "c" * 32


def _body(prompt=4, completion=2):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                      "total_tokens": prompt + completion}}


def _sse(prompt=9):
    chunks = [{"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
               "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
              {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m",
               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": prompt, "completion_tokens": 1, "total_tokens": prompt + 1}}]
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


class _Relay:
    """One credit relay: each request is a turn driven through relay_attempts.Turn like the handlers."""

    def __init__(self, role):
        self.role, self.log, self.turns = role, [], []

    def emit(self, event, **fields):
        self.log.append(json.dumps({"event": event, **fields}, sort_keys=True, default=str))

    def answer(self, plan):
        """``plan``: list of attempt steps then the reply. Steps: ("retry", seat, status, cls),
        ("skip", seat). Reply: ("serve", seat, body) / ("error", seat, status, code) /
        ("no_dispatch", status, code) / ("cut", seat, first_bytes)."""
        t = A.Turn(self.role, self.emit, model="m")
        try:
            *steps, reply = plan
            for step in steps:
                t.start(f"{self.role}:{step[1]}")
                if step[0] == "retry":
                    t.uploading(); t.sent(); t.retry(step[2], step[3])
                else:
                    t.skip("connect_refused")
            kind = reply[0]
            if kind == "no_dispatch":
                return reply[1], dict(t.headers(reply[1], reply[2])), {"error": {"code": reply[2]}}
            t.start(f"{self.role}:{reply[1]}")
            t.uploading(); t.sent()
            if kind == "error":
                t.note(upstream_status=reply[2], cls="refused")
                return reply[2], dict(t.headers(reply[2], reply[3])), {"error": {"code": reply[3]}}
            seat = {"x-pool-served-by": f"{self.role}:{reply[1]}"}
            if kind == "cut":
                t.stream = True
                h = {**seat, **t.headers(200)}
                t.interrupted("upstream_or_caller_io")
                return 200, h, _Cut(reply[2])
            t.note(upstream_status=200)
            h = {**seat, **t.headers(200)}
            if isinstance(reply[2], bytes):
                t.stream = True
                t.note(bytes=len(reply[2]))
            else:
                t.note(usage=A.openai_usage(json.dumps(reply[2]).encode()))
            return 200, h, reply[2]
        finally:
            t.close()


class _Cut(httpx.SyncByteStream):
    """A committed 200 stream that breaks after its first bytes (the relay's ``interrupted``)."""

    def __init__(self, first):
        self.first = first

    def __iter__(self):
        yield self.first
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


def _client(base_url, replies, mutate=None):
    queue = list(replies)

    def handler(request):
        status, headers, body = queue.pop(0)
        hdrs = list((mutate or (lambda h: h))(dict(headers)).items())
        if isinstance(body, _Cut):
            return httpx.Response(status, headers=hdrs + [("content-type", "text/event-stream")], stream=body)
        if isinstance(body, bytes):
            return httpx.Response(status, headers=hdrs + [("content-type", "text/event-stream")], content=body)
        return httpx.Response(status, headers=hdrs, json=body)

    return openai.OpenAI(api_key="test-not-a-secret", base_url=base_url, max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _agent(provider, base_url=None):
    return SimpleNamespace(_current_turn_id="turn-elr", provider=provider, model="m",
                           api_mode="chat_completions", base_url=base_url or ELR[provider])


@pytest.fixture(autouse=True)
def registered(monkeypatch):
    """The registered credit-relay profiles; gemini-elr registered too unless a test removes it."""
    import providers

    real = providers.get_provider_profile
    reg = dict(ELR)
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: SimpleNamespace(base_url=reg[n]) if n in reg else real(n))
    rh.reset_affinity_relay_origins()
    yield reg
    rh.reset_affinity_relay_origins()


@pytest.fixture
def bb(tmp_path, monkeypatch):
    """The real Blackbox SQLite under a throwaway HERMES_HOME (no config file is read)."""
    import plugins.blackbox as blackbox
    from plugins.blackbox import store

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(blackbox, "_config", lambda: dict(blackbox._DEFAULTS, enabled=True))
    monkeypatch.setattr("plugins.blackbox.fork_floor.observe_call", lambda *a, **k: None)
    store._connect().close()

    def rows():
        con = sqlite3.connect(str(store._db_path()))
        try:
            return con.execute(
                "SELECT seq, provider, sub_key, attribution, http_status, route_id, route_id_origin,"
                " served_by_receipt, input_tokens FROM turn_api_calls ORDER BY seq").fetchall()
        finally:
            con.close()
    return rows


def _kw(harness=True):
    kw = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    if harness:
        kw["extra_headers"] = {rh.ROUTE_ID_HEADER: HARNESS_RID}
    return kw


def _call(agent, client):
    kw = _kw()
    try:
        resp = cch._dispatch_nonstreaming_api_request(agent, kw, make_client=lambda *_a, **_k: client)
    except openai.APIStatusError as exc:
        cch._record_failed_api_call(agent, exc, kw)
        return None
    cch._record_successful_api_call(agent, resp, kw)
    return resp


def _stream(agent, client, monkeypatch):
    """One SSE attempt through the real SDK stream + _StreamingCall capture and its failure handler."""
    monkeypatch.setattr(cch, "claim_stream_writer", lambda _agent: None)
    for name in ("_capture_rate_limits", "_capture_credits", "_capture_nous_model_switch",
                 "_stream_diag_capture_response", "_check_openrouter_cache_status"):
        setattr(agent, name, lambda *a, **k: None)
    kw = _kw()
    call = cch._StreamingCall.__new__(cch._StreamingCall)
    call.agent, call.clients, call._attempt_pool_headers = agent, SimpleNamespace(diag=None), {}
    call.api_kwargs, call._dispatch, call.result = kw, None, {}
    call._request_cancelled = {"value": False}
    call._reabort_if_cancelled = lambda _r: None
    stream = client.chat.completions.create(stream=True, **kw)
    call._chat_stream_created(stream)
    usage = None
    try:
        for chunk in stream:
            usage = chunk.usage or usage
    except httpx.TransportError as exc:
        try:
            call._handle_stream_error(exc, 1, 0)   # the real worker's failure path records the attempt
        except Exception:
            pass   # retry/abort classification beyond the record is not under test
        assert call.result.get("failure_recorded") is True
        return
    cch._record_successful_api_call(
        agent, cch._stamp_pool_headers(SimpleNamespace(usage=usage), call._attempt_pool_headers), kw)


def _reconcile(relay, rows, *, seat_on_row):
    """Exact two-way join of Blackbox rows and the relay_attempt log (not a prefix check).

    * every log line is a relay_attempt of this role; ids are fresh 32-hex; one turn_id per turn;
    * exactly one final line per caller-visible answer, and the final lines are EXACTLY the rows'
      route ids (both directions, in order); retried/skipped attempts never surface as rows;
    * per row: sub_key == the final line's served_by where the relay sent the seat, else NULL.
    """
    recs = [json.loads(ln) for ln in relay.log]
    assert recs and all(r["event"] == A.EVENT and r["role"] == relay.role for r in recs)
    ids = [r["route_id"] for r in recs]
    assert len(set(ids)) == len(ids) and all(rh.ELR_ROUTE_ID_RE.fullmatch(i) for i in ids)
    finals = [r for r in recs if r["final"]]
    assert [r[5] for r in rows] == [f["route_id"] for f in finals]
    for row, final in zip(rows, finals):
        (joined,) = A.join(relay.log, row[5])
        assert joined == final and row[6] == "relay"
        group = [r for r in recs if r["turn_id"] == final["turn_id"]]
        assert sum(r["final"] for r in group) == 1 and group[0]["turn_id"] in [g["route_id"] for g in group]
        expect = final.get("served_by") if seat_on_row(final) else None
        assert row[2] == expect, (row, final)
        assert row[7] is None   # credit seats are sub keys, never the opaque-receipt column
    return finals


# ---- fixture: the committed claude retry pair, reconciled exactly ------------------------------------

def test_committed_claude_fixture_reconciles_through_sdk_to_sqlite(bb):
    resp = json.loads((FIX / "claude-retry-response.json").read_text())
    lines = (FIX / "claude-retry-attempts.jsonl").read_text().splitlines()
    agent = _agent("claude-elr", "http://127.0.0.1:18821/face/claude-elr/anthropic")
    # The claude relay speaks Anthropic; its receipt headers are wire-independent, replayed via the SDK seam.
    _call(agent, _client("http://127.0.0.1:18821/v1",
                         [(resp["status"], resp["headers"], _body(**{"prompt": 3, "completion": 2}))]))
    rows = bb()
    relay = SimpleNamespace(role="credit", log=lines)
    finals = _reconcile(relay, rows, seat_on_row=lambda f: True)
    assert [(r[1], r[2], r[3], r[4], r[8]) for r in rows] == [("claude-elr", "credit:sub-vps-2", "wire", 200, 3)]
    assert finals[0]["usage"]["input_tokens"] == rows[0][8]
    retried = [json.loads(ln) for ln in lines if not json.loads(ln)["final"]]
    assert [(r["outcome"], r["served_by"]) for r in retried] == [("retried", "credit:sub-vps-1")]
    assert retried[0]["route_id"] not in {r[5] for r in rows}


# ---- per-lane scenarios ------------------------------------------------------------------------------

@pytest.mark.parametrize("lane", ["openai-elr", "gemini-elr", "claude-elr"])
def test_success_retry_failed_and_no_dispatch_reconcile_exactly(bb, lane):
    relay = _Relay(ROLE[lane])
    k1, k2 = ("sub-vps-1", "sub-vps-2") if lane == "claude-elr" else ("persona-a", "persona-c")
    replies = [
        relay.answer([("serve", k1, _body(11, 1))]),                                    # success
        relay.answer([("retry", k1, 429, "rate_limited"), ("serve", k2, _body(22, 1))]),  # relay-side retry
        relay.answer([("error", k1, 503, "credit_upstream_refused")]),                  # failed attempt
        relay.answer([("no_dispatch", 503, "credit_lane_unavailable")]),                # no dispatch
        relay.answer([("skip", k1), ("skip", k2), ("no_dispatch", 503, "credit_lane_unavailable")]),
    ]
    agent = _agent(lane, ELR[lane] if lane != "claude-elr" else None)
    client = _client("http://127.0.0.1:%s/v1" % ELR[lane].split(":")[2].split("/")[0], replies)
    for _ in replies:
        _call(agent, client)
    rows = bb()
    finals = _reconcile(relay, rows, seat_on_row=lambda f: f.get("status") == 200)
    assert [(f["outcome"], f["dispatch"]) for f in finals] == [
        ("served", "sent"), ("served", "sent"), ("error", "sent"), ("no_dispatch", "none"),
        ("refused_after_attempts", "none")]
    assert [(r[2], r[4], r[8]) for r in rows] == [
        (f"{ROLE[lane]}:{k1}", 200, 11), (f"{ROLE[lane]}:{k2}", 200, 22),
        (None, 503, 0), (None, 503, 0), (None, 503, 0)]
    # the failed attempt's seat is in the relay log only, joined by the recorded route id
    assert A.join(relay.log, rows[2][5])[0]["served_by"] == f"{ROLE[lane]}:{k1}"
    assert getattr(agent, "_api_call_recording_failures", 0) == 0


@pytest.mark.parametrize("lane", ["openai-elr", "gemini-elr"])
def test_streams_served_and_interrupted_after_commit(bb, lane, monkeypatch):
    relay = _Relay(ROLE[lane])
    first = b'data: {"id":"c","object":"chat.completion.chunk","created":0,"model":"m","choices":[]}\n\n'
    replies = [relay.answer([("serve", "persona-a", _sse(9))]),
               relay.answer([("cut", "persona-b", first)])]
    agent = _agent(lane)
    client = _client(ELR[lane], replies)
    _stream(agent, client, monkeypatch)
    _stream(agent, client, monkeypatch)
    rows = bb()
    finals = _reconcile(relay, rows, seat_on_row=lambda f: f.get("status") == 200)
    assert [f["outcome"] for f in finals] == ["served", "interrupted"]
    assert [(r[2], r[4]) for r in rows] == [(f"{ROLE[lane]}:persona-a", 200),
                                            (f"{ROLE[lane]}:persona-b", None)]
    assert rows[1][5] != HARNESS_RID   # the interrupted attempt keeps the relay's id, not the harness one


# ---- rejection: wrong role, forged origin, unregistered lane, bad ids --------------------------------

@pytest.mark.parametrize("lane,seat", [
    ("openai-elr", "gemini-credit:persona-a"), ("openai-elr", "credit:sub-vps-1"),
    ("gemini-elr", "openai-credit:persona-a"), ("claude-elr", "openai-credit:persona-a"),
    ("claude-elr", "sub-vps-3"),                 # a bare pool sub key is no credit seat
    ("openai-elr", "openai-credit:"), ("openai-elr", "openai-credit:Persona-A"), ("openai-elr", "persona-a"),
    ("gemini-elr", "gemini-credit:a b"), ("openai-elr", "none,openai-credit:persona-a"),
])
def test_wrong_role_or_malformed_seat_is_null_and_counted(bb, lane, seat):
    relay = _Relay(ROLE[lane])
    good = relay.answer([("serve", "persona-a" if lane != "claude-elr" else "sub-vps-1", _body())])
    agent = _agent(lane, ELR[lane])
    _call(agent, _client(ELR[lane], [good], mutate=lambda h: {**h, "x-pool-served-by": seat}))
    (row,) = bb()
    assert (row[2], row[3], row[5]) == (None, "wire", json.loads(relay.log[-1])["route_id"])
    assert agent._api_call_recording_failures == 1


@pytest.mark.parametrize("lane", list(ELR))
def test_refusal_before_dispatch_says_none_and_is_no_recording_failure(bb, lane, caplog):
    """``x-pool-served-by: none`` = the relay sent no attempt (claude-pool #974, #1088): no seat, no fault."""
    relay = _Relay(ROLE[lane])
    refused = relay.answer([("no_dispatch", 503, "credit_lane_unavailable")])
    agent = _agent(lane)
    _call(agent, _client(ELR[lane], [refused], mutate=lambda h: {**h, "x-pool-served-by": "none"}))
    rows = bb()
    _reconcile(relay, rows, seat_on_row=lambda _f: False)
    assert [(r[2], r[3], r[4]) for r in rows] == [(None, "wire", 503)]
    assert getattr(agent, "_api_call_recording_failures", 0) == 0
    assert "x-pool-served-by" not in caplog.text


@pytest.mark.parametrize("lane,base_url", [
    ("openai-elr", "https://evil.example/v1"), ("gemini-elr", "http://127.0.0.1:18829/v1"),  # other relay
    ("claude-elr", "http://127.0.0.1:9999/face/claude-elr/anthropic"),
])
def test_forged_origin_receipt_ignored(bb, lane, base_url):
    relay = _Relay(ROLE[lane])
    good = relay.answer([("serve", "persona-a" if lane != "claude-elr" else "sub-vps-1", _body())])
    agent = _agent(lane, base_url)
    _call(agent, _client(base_url if lane != "claude-elr" else "http://127.0.0.1:9999/v1", [good]))
    (row,) = bb()
    assert (row[2], row[5], row[6]) == (None, HARNESS_RID, "harness")
    assert getattr(agent, "_api_call_recording_failures", 0) == 0


def test_unregistered_lane_is_never_trusted(bb, registered, monkeypatch):
    """No registry entry, no guessed endpoint: gemini-elr on the right port is still not a receipt."""
    import providers

    del registered["gemini-elr"]
    # The lane is bundled (plugins/model-providers/gemini-elr), so hide its real registration too.
    lookup = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: None if n == "gemini-elr" else lookup(n))
    monkeypatch.setattr(rh, "_provider_base_url", lambda n: None)
    relay = _Relay("gemini-credit")
    agent = _agent("gemini-elr")
    _call(agent, _client(ELR["gemini-elr"], [relay.answer([("serve", "persona-a", _body())])]))
    (row,) = bb()
    assert (row[2], row[5]) == (None, HARNESS_RID)
    assert rh.receipt_relay_class("custom:openai-elr", ELR["openai-elr"]) == ""   # no alias guessing


@pytest.mark.parametrize("rid", ["h" + "a" * 32, "A" * 32, "a" * 31, "a" * 32 + ",b" + "b" * 31])
def test_credit_route_id_must_be_bare_relay_hex32(bb, rid):
    relay = _Relay("openai-credit")
    good = relay.answer([("serve", "persona-a", _body())])
    agent = _agent("openai-elr")
    _call(agent, _client(ELR["openai-elr"], [good], mutate=lambda h: {**h, "x-pool-route-id": rid}))
    (row,) = bb()
    assert (row[2], row[5]) == ("openai-credit:persona-a", None)   # NULL, never the harness id
    assert agent._api_call_recording_failures == 1


def test_claude_credit_contract_preserved():
    assert cch._route_identity("claude-elr", {"x-pool-served-by": "credit:local"}) == ("credit:local", "wire")
    assert cch._route_identity("claude-elr", {"x-pool-served-by": "credit:sub-vps-5"},
                               base_url=ELR["claude-elr"]) == ("credit:sub-vps-5", "wire")
    assert cch._route_identity("claude-elr", {"x-pool-served-by": "credit:sub-vps-5"},
                               base_url="http://127.0.0.1:18821/pin/sub-vps-5/anthropic") == ("credit:sub-vps-5", "wire")
    assert rh.receipt_relay_class("claude-elr") == rh.RECEIPT_CREDIT
    for other in ("claude-apr", "claude-alr", "anthropic"):
        assert cch._route_identity(other, {"x-pool-served-by": "openai-credit:persona-a"})[0] is None
