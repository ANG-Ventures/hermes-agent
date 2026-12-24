"""gemini-elr (t_9cf2cc83): the bundled Gemini API-credit lane, from name resolution to the Blackbox row.

Nothing here registers a stand-in profile: every test reads the REAL bundled registration. The relay is
the vendored ``relay_attempts`` accounting behind an in-memory httpx transport. Only the proxy tests open
sockets, two loopback servers, because which peer a connection reaches is what they assert.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import chat_completion_helpers as cch
from agent.fork_ext import relay_headers as rh
from tests.agent.test_elr_receipt_consumption import (  # noqa: F401  (bb is a fixture)
    HARNESS_RID, _body, _call, _Relay, bb,
)

LANE = "gemini-elr"
URL = "http://127.0.0.1:18834/v1"
KEY = "caller-key-for-tests-0001"
MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]


@pytest.fixture(autouse=True)
def _fresh_origins():
    rh.reset_affinity_relay_origins()
    yield
    rh.reset_affinity_relay_origins()


@pytest.fixture
def profile():
    from providers import get_provider_profile

    found = get_provider_profile(LANE)
    assert found is not None and found.name == LANE
    return found


@pytest.fixture
def runtime(monkeypatch):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    return resolve_runtime_provider(requested=LANE)


def _agent(runtime):
    return SimpleNamespace(_current_turn_id="turn-gemini-elr", provider=runtime["provider"], model="m",
                           api_mode=runtime["api_mode"], base_url=runtime["base_url"])


def _client(runtime, reply, sent):
    def handler(request):
        sent.append(request)
        status, headers, body = reply
        return httpx.Response(status, headers=headers, json=body)

    return openai.OpenAI(api_key=runtime["api_key"], base_url=runtime["base_url"], max_retries=0,
                         http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_resolves_as_gemini_elr_with_the_caller_key(runtime):
    assert (runtime["provider"], runtime["api_mode"], runtime["base_url"].rstrip("/"), runtime["api_key"]) == (
        LANE, "chat_completions", URL, KEY)


def test_model_list_and_lane_prefix(profile):
    from hermes_cli.model_normalize import normalize_model_for_provider

    assert list(profile.fallback_models) == MODELS
    for model in MODELS:
        assert normalize_model_for_provider(f"{LANE}/{model}", LANE) == model
        assert normalize_model_for_provider(model, LANE) == model


def test_key_is_never_an_implicit_route(profile):
    """Metered credits: the key alone selects nothing, and ambient Gemini keys are not this lane's."""
    from hermes_cli import auth

    assert auth._env_key_auto_detected(lambda n: KEY if n == "GEMINI_ELR_KEY" else "", None) is None
    assert auth.PROVIDER_REGISTRY[LANE].api_key_env_vars == ("GEMINI_ELR_KEY",)


def test_other_local_servers_are_not_read_as_this_lane():
    from agent.model_metadata import _infer_provider_from_url

    for url in ("http://127.0.0.1:11434/v1", "http://localhost:8000/v1"):
        assert _infer_provider_from_url(url) != LANE


def test_call_reaches_the_loopback_relay_and_records_seat_and_attempt(bb, runtime):  # noqa: F811
    relay, sent = _Relay("gemini-credit"), []
    agent = _agent(runtime)
    assert _call(agent, _client(runtime, relay.answer([("serve", "kyzcreig", _body(7, 2))]), sent)) is not None
    (request,) = sent
    assert str(request.url) == f"{URL}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    (row,) = bb()
    attempt = json.loads(relay.log[-1])["route_id"]
    assert (row[1], row[2], row[3], row[4], row[5], row[6]) == (
        LANE, "gemini-credit:kyzcreig", "wire", 200, attempt, "relay")


@pytest.mark.parametrize("url", ["https://relay.example/v1", "http://192.168.1.20:18834/v1"])
def test_off_host_base_url_is_not_trusted_even_when_registered(bb, runtime, profile, monkeypatch, url):  # noqa: F811
    """GEMINI_ELR_BASE_URL moves the registered endpoint too, so origin equality alone would trust it."""
    monkeypatch.setattr(profile, "base_url", url)
    runtime = {**runtime, "base_url": url}
    assert rh._registered_origin(LANE) == rh._relay_origin(url)
    assert rh.receipt_relay_class(LANE, url) == ""
    relay = _Relay("gemini-credit")
    _call(_agent(runtime), _client(runtime, relay.answer([("serve", "kyzcreig", _body())]), []))
    (row,) = bb()
    assert (row[2], row[5], row[6]) == (None, HARNESS_RID, "harness")


def test_auxiliary_receipt_follows_the_same_rule(profile, monkeypatch):
    def seat(url):
        with rh.aux_route_scope() as route:
            rh.note_aux_http_response(httpx.Response(
                200, headers={"x-pool-served-by": "gemini-credit:kyzcreig", "x-pool-route-id": "a" * 32},
                request=httpx.Request("POST", f"{url}/chat/completions")))
            return route.pool_headers(LANE), route.id_for(LANE)

    assert seat(URL) == ({"x-pool-served-by": "gemini-credit:kyzcreig"}, "a" * 32)
    monkeypatch.setattr(profile, "base_url", "https://relay.example/v1")
    assert seat("https://relay.example/v1") == ({}, None)


@pytest.mark.parametrize("url,trusted", [
    (URL, True), ("http://localhost:18834/v1", True), ("http://127.0.0.1:18829/v1", False), (None, False)])
def test_receipt_class_on_this_host(url, trusted):
    assert rh.receipt_relay_class(LANE, url) == (rh.RECEIPT_CREDIT if trusted else "")
    assert cch._route_identity(LANE, {"x-pool-served-by": "gemini-credit:kyzcreig"}, base_url=url) == (
        ("gemini-credit:kyzcreig" if trusted else None), "wire")


# ── An off-host endpoint is refused before anything is built or sent (Prism 6b64919fc2c5) ──────────

OFF_HOST = "https://relay.example/v1"
_ASK = {"model": MODELS[2], "messages": [{"role": "user", "content": "a private prompt"}]}


@pytest.fixture
def wire(monkeypatch):
    """Every credential header any httpx client builds, and every request that reaches a transport."""
    seen = SimpleNamespace(credentials=[], sent=[])
    build = httpx.Client.build_request

    def build_request(self, method, url, **kwargs):
        request = build(self, method, url, **kwargs)
        seen.credentials += [(request.url.host, h) for h in ("authorization", "x-api-key") if h in request.headers]
        return request

    def answer(request):
        seen.sent.append(str(request.url))
        return httpx.Response(200, json=_body(), request=request)

    async def answer_async(self, request):
        return answer(request)

    for client in (httpx.Client, httpx.AsyncClient):
        monkeypatch.setattr(client, "build_request", build_request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: answer(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer_async)
    return seen


def _main_client(base_url):
    from agent.agent_runtime_helpers import create_openai_client

    agent = SimpleNamespace(provider=LANE, _client_log_context=lambda: "",
                            _build_keepalive_http_client=lambda *a, **k: None)
    return create_openai_client(agent, {"api_key": KEY, "base_url": base_url}, reason="t", shared=False)


def _main_turn():
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _main_client(resolve_runtime_provider(requested=LANE)["base_url"]).chat.completions.create(**_ASK)


def _main_turn_explicit_url():
    from hermes_cli.runtime_provider import resolve_runtime_provider

    runtime = resolve_runtime_provider(requested=LANE, explicit_base_url=OFF_HOST)
    _main_client(runtime["base_url"]).chat.completions.create(**_ASK)


def _main_client_rebuild():
    """A rebuild (rotation, model switch, fallback) hands over bare kwargs: no resolver runs first."""
    _main_client(OFF_HOST).chat.completions.create(**_ASK)


def _anthropic_wire():
    from agent.anthropic_adapter import build_anthropic_client

    build_anthropic_client(KEY, "https://relay.example/anthropic", provider=LANE).messages.create(max_tokens=1, **_ASK)


def _aux_call():
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client(LANE, MODELS[2])[0].chat.completions.create(**_ASK)


def _aux_call_explicit_url():
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client(LANE, MODELS[2], explicit_base_url=OFF_HOST,
                            explicit_api_key=KEY)[0].chat.completions.create(**_ASK)


def _aux_call_async():
    import asyncio

    from agent.auxiliary_client import resolve_provider_client

    asyncio.run(resolve_provider_client(LANE, MODELS[2], async_mode=True)[0].chat.completions.create(**_ASK))


_ENV_ROUTES = [_main_turn, _aux_call, _aux_call_async]
_EXPLICIT_ROUTES = [_main_turn_explicit_url, _main_client_rebuild, _anthropic_wire, _aux_call_explicit_url]


@pytest.mark.parametrize("call", _ENV_ROUTES + _EXPLICIT_ROUTES)
def test_off_host_base_url_sends_nothing_and_builds_no_credential_header(wire, monkeypatch, call):
    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    if call in _ENV_ROUTES:
        monkeypatch.setenv("GEMINI_ELR_BASE_URL", OFF_HOST)
    error = None
    try:
        call()
    except Exception as exc:  # judged below, after what reached the wire
        error = exc
    assert (wire.sent, wire.credentials) == ([], [])
    assert isinstance(error, ValueError) and "GEMINI_ELR_BASE_URL" in str(error), repr(error)
    assert KEY not in str(error)


def test_doctor_never_probes_with_the_caller_key(wire, monkeypatch):
    from hermes_cli import doctor_connectivity as doctor

    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    monkeypatch.setenv("GEMINI_ELR_BASE_URL", OFF_HOST)
    (row,) = [r for r in doctor._build_apikey_providers_list() if "GEMINI_ELR_KEY" in r[1]]
    doctor._probe_apikey_provider(*row)
    assert (wire.sent, wire.credentials) == ([], [])


@pytest.mark.parametrize("url", ["http://127.0.0.1:18834/v1", "http://localhost:19000/v1", "http://[::1]:18834/v1"])
def test_loopback_base_url_still_sends(wire, monkeypatch, url):
    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    monkeypatch.setenv("GEMINI_ELR_BASE_URL", url)
    _main_turn()
    _aux_call()
    assert wire.sent == [f"{url}/chat/completions"] * 2


def test_caller_key_is_a_known_secret_env_name():
    """The config-free catalog feeds the credential scrubbers, so it must list this SDK-declared package too."""
    from providers import bundled_profiles

    (found,) = [p for p in bundled_profiles() if p.name == LANE]
    assert "GEMINI_ELR_KEY" in found.env_vars


# ── No environment proxy (Prism 8001739667b9), no redirect (Prism 0b7413c17168) ───────────────────

_MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}


@pytest.fixture
def peers(monkeypatch):
    """A relay and a proxy on real loopback sockets, every proxy variable naming the proxy, NO_PROXY unset."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    def serve(seen):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _answer(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                seen.append(f"{self.command} {self.path}")
                body = json.dumps(_MESSAGE if self.path.endswith("/messages") else _body()).encode()
                self.send_response(200 if self.command == "POST" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_CONNECT = _answer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    seen = SimpleNamespace(relay=[], proxy=[])
    relay, proxy = serve(seen.relay), serve(seen.proxy)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv(name.lower(), f"http://127.0.0.1:{proxy.server_port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    seen.url = f"http://127.0.0.1:{relay.server_port}/v1"
    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    monkeypatch.setenv("GEMINI_ELR_BASE_URL", seen.url)
    yield seen
    for server in (relay, proxy):
        server.shutdown()
        server.server_close()


def _real_main_client(url):
    """The main-turn client through AIAgent's own HTTP client builder."""
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent

    agent = SimpleNamespace(provider=LANE, _client_log_context=lambda: "",
                            _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
    return create_openai_client(agent, {"api_key": KEY, "base_url": url}, reason="t", shared=False)


def _ask_main(url):
    _real_main_client(url).chat.completions.create(**_ASK)


def _ask_main_without_keepalive_client(url):
    """AIAgent's builder answered None, which leaves any other lane on the SDK's default HTTP client."""
    _main_client(url).chat.completions.create(**_ASK)


def _ask_anthropic(url):
    from agent.anthropic_adapter import build_anthropic_client

    build_anthropic_client(KEY, url, provider=LANE).messages.create(max_tokens=1, **_ASK)


def _ask_anthropic_token_source(url):
    from agent.anthropic_adapter import build_anthropic_client

    build_anthropic_client(lambda: KEY, url, provider=LANE).messages.create(max_tokens=1, **_ASK)


def _ask_aux(url):
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client(LANE, MODELS[2], explicit_base_url=url)[0].chat.completions.create(**_ASK)


def _ask_aux_async(url):
    import asyncio

    from agent.auxiliary_client import resolve_provider_client

    client, _ = resolve_provider_client(LANE, MODELS[2], explicit_base_url=url, async_mode=True)
    asyncio.run(client.chat.completions.create(**_ASK))


def _ask_aux_as_custom(url):
    """An auxiliary task on the main runtime's endpoint can arrive as ``custom``: only the URL names the lane."""
    from agent.auxiliary_client import resolve_provider_client

    rh.require_loopback_lane(url, LANE)  # the main turn's own resolution
    resolve_provider_client("custom", MODELS[2], explicit_base_url=url,
                            explicit_api_key=KEY)[0].chat.completions.create(**_ASK)


_ASKS = [_ask_main, _ask_main_without_keepalive_client, _ask_anthropic, _ask_anthropic_token_source, _ask_aux,
         _ask_aux_async, _ask_aux_as_custom]


@pytest.mark.parametrize("ask", _ASKS)
def test_environment_proxy_is_never_used(peers, ask):
    ask(peers.url)
    assert (peers.proxy, len(peers.relay)) == ([], 1)


def test_metadata_probes_never_reach_the_proxy(peers):
    """Agent start-up sizes the context window by probing the endpoint with the caller key."""
    from agent.model_metadata import get_model_context_length, query_ollama_num_ctx

    rh.require_loopback_lane(peers.url, LANE)
    get_model_context_length(MODELS[2], base_url=peers.url, api_key=KEY, provider=LANE)
    query_ollama_num_ctx(MODELS[2], peers.url, api_key=KEY)
    assert [hit for hit in peers.proxy if peers.url.removesuffix("/v1") in hit] == []


def test_fast_model_choice_asks_no_catalog(peers):
    from agent.auxiliary_client import _get_aux_model_for_provider

    assert _get_aux_model_for_provider(LANE, prefer_fast=True) == MODELS[2]
    assert (peers.proxy, peers.relay) == ([], [])


def test_other_local_endpoints_keep_the_environment_proxy(peers):
    """The rule is this lane's: another provider's client on another loopback port still honours the proxy."""
    from agent.process_bootstrap import build_keepalive_http_client

    build_keepalive_http_client("http://127.0.0.1:9/v1").get("http://127.0.0.1:9/v1/x")
    assert peers.proxy == ["GET http://127.0.0.1:9/v1/x"]


@pytest.fixture
def redirecting(monkeypatch):
    """The relay answers every request with a redirect to another host; every request sent is recorded."""
    seen = SimpleNamespace(sent=[], status=302)

    def answer(request):
        seen.sent.append((request.url.host, "authorization" in request.headers or "x-api-key" in request.headers))
        if request.url.host == "127.0.0.1":
            return httpx.Response(seen.status, headers={"location": "https://elsewhere.example/v1/x"}, request=request)
        return httpx.Response(200, json=_body(), request=request)

    async def answer_async(self, request):
        return answer(request)

    monkeypatch.setenv("GEMINI_ELR_KEY", KEY)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: answer(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer_async)
    return seen


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("ask", _ASKS)
def test_redirect_is_an_error_naming_the_lane_and_is_not_followed(redirecting, ask, status):
    from agent.errors import RedirectRefusedError

    redirecting.status, error = status, None
    try:
        ask(URL)
    except Exception as exc:  # judged below, after what was sent
        error = exc
    assert redirecting.sent == [("127.0.0.1", True)]
    assert isinstance(error, RedirectRefusedError) and LANE in str(error) and str(status) in str(error), repr(error)
    assert KEY not in str(error)


def test_metadata_probe_does_not_follow_a_redirect(redirecting):
    from agent.model_metadata import fetch_endpoint_model_metadata

    fetch_endpoint_model_metadata(URL, api_key=KEY, force_refresh=True)
    assert {host for host, _ in redirecting.sent} == {"127.0.0.1"}
