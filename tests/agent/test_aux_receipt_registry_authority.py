"""t_0f6922db: aux route receipts on claude-alr, and direct pinned-face correlation.

* claude-alr aux calls were never offered the harness id (``_AUX_ROUTE_PROVIDER_RE``), so
  ``_AuxRoute.id_for`` dropped the relay's OWN ``x-pool-route-id`` (4692 rows, route NULL).
  Fix: a relay-minted id wins for a provider we did not offer to, but only when the request
  went to the relay origin that provider's REGISTRY entry dials (never by name). The outgoing
  request is unchanged: claude-alr still gets no harness header.
* A lane-grammar pinned face (alx / alxf / dtlx / dslx / btpx) that dials its box DIRECTLY
  (registry origin is no fleet relay's) gets a harness route id like claude-[ab]px-N. A pinned
  face that dials a relay keeps the relay's id and gets no harness id.
All endpoints are isolated loopback servers on ephemeral ports; the registry is patched.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest

from agent import auxiliary_client as ac
from agent import chat_completion_helpers as cch
from agent.fork_ext import relay_headers as rh

RELAY_RID = "0123456789abcdef0123456789abcdef"
FORGED_RID = "fedcba9876543210fedcba9876543210"
MSG = [{"role": "user", "content": "x"}]


def _server(route_id=None, served_by=None):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            seen.append(dict(self.headers))
            body = json.dumps({
                "id": "c1", "object": "chat.completion", "created": 0, "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            if route_id:
                self.send_header("x-pool-route-id", route_id)
            if served_by:
                self.send_header("x-pool-served-by", served_by)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}", seen


@pytest.fixture
def env(monkeypatch):
    """Two isolated endpoints: the registry's relay, and an untrusted look-alike."""
    for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    relay, relay_url, relay_seen = _server(RELAY_RID, "sub-vps-7")
    rogue, rogue_url, rogue_seen = _server(FORGED_RID, "sub-vps-9")
    box, box_url, box_seen = _server()   # a direct seat box: no relay headers
    registry = {name: relay_url + "/anthropic" for name in
                rh._POOL_AFFINITY_PROVIDERS | rh._POOL_CAPABILITY_PROVIDERS | rh._POOL_LANE_PROVIDERS}
    registry.update({
        "claude-alx-3": relay_url + "/anthropic",     # relay pin (x-hermes-pin-sub)
        "claude-dtlx-4": relay_url + "/v1",
        "claude-alx-26": box_url + "/anthropic",      # dials box 26 direct
        "claude-alxf-26": box_url + "/anthropic",
        "claude-dslx-26": box_url + "/v1",
        "claude-btpx-26": box_url + "/v1",
        "claude-dtlx-26": box_url + "/v1",
        "openrouter": rogue_url + "/v1",
    })
    monkeypatch.setattr(rh, "_provider_base_url", lambda name: registry.get(name))
    rh.reset_affinity_relay_origins()
    yield SimpleNamespace(relay=relay_url, rogue=rogue_url, box=box_url, registry=registry,
                          relay_seen=relay_seen, rogue_seen=rogue_seen, box_seen=box_seen)
    rh.reset_affinity_relay_origins()
    for s in (relay, rogue, box):
        s.shutdown()


def _aux_call(provider, base_url):
    client = ac._create_openai_client(api_key="k", base_url=base_url + "/v1")
    with rh.aux_route_scope() as route:
        kw = ac._build_call_kwargs(provider, "m", MSG, task="vision", base_url=base_url + "/v1")
        client.chat.completions.create(**kw)
    return route, kw


# ---- aux: claude-alr ---------------------------------------------------------

def test_alr_aux_records_relay_id_from_registry_relay(env):
    route, kw = _aux_call("claude-alr", env.relay)
    assert route.id_for("claude-alr") == RELAY_RID
    assert rh.route_id_origin(route.id_for("claude-alr")) == "relay"
    assert route.pool_headers("claude-alr") == {"x-pool-served-by": "sub-vps-7"}


def test_alr_aux_outgoing_request_is_unchanged(env):
    """No new header to the relay: still no harness route id on claude-alr."""
    _route, kw = _aux_call("claude-alr", env.relay)
    assert rh.ROUTE_ID_HEADER not in (kw.get("extra_headers") or {})
    assert rh.ROUTE_ID_HEADER.lower() not in {k.lower() for k in env.relay_seen[-1]}


def test_alr_aux_from_untrusted_origin_is_not_a_receipt(env):
    """claude-alr pointed (misconfig / redirect) at a non-registry origin that sends the header."""
    route, _ = _aux_call("claude-alr", env.rogue)
    assert route.pool_headers("claude-alr") == {}
    assert route.id_for("claude-alr") is None


def test_third_party_with_forged_header_is_not_a_receipt(env):
    route, _ = _aux_call("openrouter", env.rogue)
    assert route.id_for("openrouter") is None


def test_name_alone_is_not_authority(env, monkeypatch):
    """A relay-sounding name with NO registry entry gets no receipt, even from the relay origin."""
    route, _ = _aux_call("claude-zzr", env.relay)
    assert route.id_for("claude-zzr") is None
    env.registry.pop("claude-alr")
    rh.reset_affinity_relay_origins()
    route, _ = _aux_call("claude-alr", env.relay)
    assert route.id_for("claude-alr") is None


def test_missing_relay_header_records_null(env):
    route, _ = _aux_call("claude-alr", env.box)   # box answers with no x-pool-* headers
    assert route.id_for("claude-alr") is None


def test_invalid_relay_header_records_null(env):
    with rh.aux_route_scope() as route:
        rh.aux_route_headers("claude-alr")
        req = httpx.Request("POST", env.relay + "/anthropic/v1/messages")
        rh.note_aux_http_response(httpx.Response(200, request=req, headers={"x-pool-route-id": "h" + "0" * 32}))
    assert route.id_for("claude-alr") is None


def test_fallback_to_untrusted_drops_the_relay_receipt(env):
    """alr served first, then a fallback attempt to a forging third party: last response wins."""
    with rh.aux_route_scope() as route:
        rh.aux_route_headers("claude-alr")
        rh.note_aux_http_response(httpx.Response(
            200, request=httpx.Request("POST", env.relay + "/x"), headers={"x-pool-route-id": RELAY_RID}))
        assert route.id_for("claude-alr") == RELAY_RID
        rh.aux_route_headers("openrouter")   # fallback attempt build clears the evidence
        assert route.id_for("claude-alr") is None
        rh.note_aux_http_response(httpx.Response(
            200, request=httpx.Request("POST", env.rogue + "/x"), headers={"x-pool-route-id": FORGED_RID}))
    assert route.id_for("openrouter") is None and route.id_for("claude-alr") is None


def test_fallback_with_no_response_inherits_nothing(env):
    with rh.aux_route_scope() as route:
        rh.aux_route_headers("claude-alr")
        rh.note_aux_http_response(httpx.Response(
            200, request=httpx.Request("POST", env.relay + "/x"), headers={"x-pool-route-id": RELAY_RID}))
        rh.aux_route_headers("claude-alr")   # retry whose client never reported a response
    assert route.id_for("claude-alr") is None


@pytest.mark.parametrize("provider", ["claude-apr", "claude-bpr"])
def test_offered_pooled_lanes_unchanged(env, provider):
    route, kw = _aux_call(provider, env.relay)
    assert kw["extra_headers"][rh.ROUTE_ID_HEADER] == route.route_id
    assert route.id_for(provider) == RELAY_RID


def test_aux_row_lands_with_relay_route_and_seat(env, monkeypatch):
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    route, _ = _aux_call("claude-alr", env.relay)
    cch._emit_aux_api_call_record(SimpleNamespace(_current_turn_id="t"), "t", task="vision",
                                  provider="claude-alr", model="m", usage=None,
                                  api_mode="chat_completions", route_id=route.id_for("claude-alr"),
                                  pool_headers=route.pool_headers("claude-alr"))
    assert rows[0]["route_id"] == RELAY_RID and rows[0]["sub_key"] == "sub-vps-7"


# ---- direct pinned faces -------------------------------------------------------

def _agent(provider, base_url):
    return SimpleNamespace(_current_turn_id="turn-1", provider=provider, model="claude-opus-4-8",
                           api_mode="chat_completions", platform="discord", _delegate_depth=0,
                           base_url=base_url)


def _direct(monkeypatch, pool_headers=None):
    sent = []

    def call(_agent, kwargs):
        sent.append(dict(kwargs.get("extra_headers") or {}))
        return SimpleNamespace(usage=None, pool_headers=dict(pool_headers or {}))

    monkeypatch.setattr(cch, "should_use_direct_api_call", lambda _agent: True)
    monkeypatch.setattr(cch, "direct_api_call", call)
    return sent


@pytest.mark.parametrize("provider", ["claude-alx-26", "claude-alxf-26", "claude-dtlx-26",
                                      "claude-dslx-26", "claude-btpx-26"])
def test_direct_pinned_face_gets_harness_id(env, monkeypatch, provider):
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    sent = _direct(monkeypatch)
    cch.interruptible_api_call(_agent(provider, env.registry[provider]), {"model": "m"})
    rid = sent[0].get(rh.ROUTE_ID_HEADER)
    assert rid and rh.route_id_origin(rid) == "harness"
    assert rows[0]["route_id"] == rid


@pytest.mark.parametrize("provider", ["claude-alx-3", "claude-dtlx-4"])
def test_relay_pinned_face_keeps_relay_id_no_harness_id(env, monkeypatch, provider):
    rows = []
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: rows.append(row))
    sent = _direct(monkeypatch, pool_headers={"x-pool-route-id": RELAY_RID})
    stale = {rh.ROUTE_ID_HEADER: "h" + "a" * 32}
    cch.interruptible_api_call(_agent(provider, env.registry[provider]), {"model": "m", "extra_headers": stale})
    assert rh.ROUTE_ID_HEADER not in sent[0]
    assert rows[0]["route_id"] == RELAY_RID


def test_pinned_face_off_registry_url_gets_nothing(env, monkeypatch):
    """Dialing a URL that is not the face's registry entry: no mint (no name trust)."""
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: None)
    sent = _direct(monkeypatch)
    cch.interruptible_api_call(_agent("claude-alx-26", env.rogue + "/anthropic"), {"model": "m"})
    assert rh.ROUTE_ID_HEADER not in sent[0]


def test_unregistered_pinned_face_gets_nothing(env, monkeypatch):
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: None)
    sent = _direct(monkeypatch)
    cch.interruptible_api_call(_agent("claude-alx-99", env.box + "/anthropic"), {"model": "m"})
    assert rh.ROUTE_ID_HEADER not in sent[0]


@pytest.mark.parametrize("provider", ["claude-apx-7", "claude-bpx-21"])
def test_existing_box_pins_unchanged_without_registry(env, monkeypatch, provider):
    monkeypatch.setattr("plugins.blackbox.record_api_call", lambda **row: None)
    sent = _direct(monkeypatch)
    cch.interruptible_api_call(_agent(provider, None), {"model": "m"})
    assert rh.route_id_origin(sent[0][rh.ROUTE_ID_HEADER]) == "harness"


def test_direct_pinned_face_aux_offered_and_recorded_from_wire(env):
    route, kw = _aux_call("claude-alx-26", env.box)
    assert kw["extra_headers"][rh.ROUTE_ID_HEADER] == route.route_id
    assert env.box_seen[-1].get(rh.ROUTE_ID_HEADER) == route.route_id
    assert route.id_for("claude-alx-26") == route.route_id


def test_relay_pinned_face_aux_not_offered(env):
    route, kw = _aux_call("claude-alx-3", env.relay)
    assert rh.ROUTE_ID_HEADER not in (kw.get("extra_headers") or {})
    assert route.id_for("claude-alx-3") == RELAY_RID   # relay's own id via registry authority
