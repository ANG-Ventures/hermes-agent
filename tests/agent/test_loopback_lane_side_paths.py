"""The side paths of the relay lanes' guard: auxiliary tasks, model lists, probes, pickers (t_8a7e6c81).

The main turn is in test_loopback_lane_guard.py.

Each lane's base URL follows an environment variable, and its relay is a loopback door on every host. The lanes are
user plugins (hermes-home), so the registrations here are stand-ins with the same names, variables, wires and
paths. Every route below runs the real resolver and the real SDK clients; only httpx's transports are replaced,
except in the proxy tests, whose point is which peer a real connection reaches.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from agent.fork_ext import relay_headers as rh

KEY = "caller-key-for-tests-0001"
MODEL = "lane-model"
OFF_HOST = "https://relay.example"
ASK = {"model": MODEL, "messages": [{"role": "user", "content": "a private prompt"}]}

# lane: (wire, key variable, base URL variable, door, path)
LANES = {
    "openai-elr": ("codex_responses", "OPENAI_ELR_KEY", "OPENAI_ELR_BASE_URL", "http://127.0.0.1:18829", "/v1"),
    "claude-duet": ("chat_completions", "CLAUDE_DUET_API_KEY", "CLAUDE_DUET_BASE_URL", "http://127.0.0.1:18824", "/v1"),
    "claude-elr": ("anthropic_messages", "CLAUDE_ELR_KEY", "CLAUDE_ELR_BASE_URL",
                   "http://127.0.0.1:18821", "/face/claude-elr/anthropic"),
    "claude-bpr": ("chat_completions", "CLAUDE_BPP_KEY", "CLAUDE_BPP_BASE_URL", "http://127.0.0.1:18811", "/v1"),
}
# Every pooled face of hermes-home's lane-names.json, plus the lanes above.
ALL_LANES = sorted({*LANES, "claude-apr", "claude-alr", "claude-alrf", "claude-bhpr", "claude-btpr", "claude-btprf", "claude-dtlr", "claude-dtlrf",
                    "claude-epr", "gemini-elr"})

_CHAT = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
         "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
_MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}
_EVENTS = [
    {"type": "message_start", "message": {**_MESSAGE, "content": [], "stop_reason": None}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 1}},
    {"type": "message_stop"}]


def _reply(path, sent) -> tuple[str, bytes]:
    """(content type, body) of the relay's 200 to a request for ``path`` with body ``sent``."""
    if not path.endswith("/messages"):
        return "application/json", json.dumps(_CHAT).encode()
    if not json.loads(sent).get("stream"):   # the auxiliary client streams
        return "application/json", json.dumps(_MESSAGE).encode()
    return "text/event-stream", b"".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in _EVENTS)


@pytest.fixture(autouse=True)
def no_admissions(monkeypatch):
    """Each test starts as a new process does: an admitted lane address otherwise lasts until the process ends."""
    monkeypatch.setattr(rh, "_loopback_lane_origins", {})


@pytest.fixture
def lane(request, monkeypatch):
    """The lane under test, registered as its plugin does, with its key set; ``move(base)`` is the variable."""
    import providers
    from providers.base import ProviderProfile
    from hermes_cli import auth, provider_seam

    generation = provider_seam.snapshot()   # the registries are additive: the whole generation goes back
    name = request.param
    wire, key_var, url_var, door, path = LANES[name]
    cfg = auth.ProviderConfig(id=name, name=name, auth_type="api_key", inference_base_url=door + path,
                              api_key_env_vars=(key_var,), base_url_env_var=url_var)
    profile = ProviderProfile(name=name, api_mode=wire, auth_type="api_key", env_vars=(key_var, url_var),
                              base_url=door + path, default_aux_model=MODEL, fallback_models=(MODEL,))
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: profile if n == name else real(n))
    auth.PROVIDER_REGISTRY[name] = cfg
    monkeypatch.setenv(key_var, KEY)
    rh.reset_affinity_relay_origins()

    def move(base):
        monkeypatch.setenv(url_var, base + path)
        cfg.inference_base_url = profile.base_url = base + path   # both follow the variable at plugin import
        rh.reset_affinity_relay_origins()
        return base + path

    yield SimpleNamespace(name=name, wire=wire, url_var=url_var, url=door + path, profile=profile, move=move)
    provider_seam._restore(generation)
    rh.reset_affinity_relay_origins()


every_lane = pytest.mark.parametrize("lane", LANES, indirect=True)


@pytest.fixture
def wire(monkeypatch):
    """Every credential header an httpx client builds, and every request that reaches a transport."""
    seen = SimpleNamespace(credentials=[], values=[], sent=[], status=200)

    def recording(build):
        def build_request(self, method, url, **kwargs):
            request = build(self, method, url, **kwargs)
            for h in ("authorization", "x-api-key"):
                if h in request.headers:
                    seen.credentials.append((request.url.host, h))
                    seen.values.append(request.headers[h].removeprefix("Bearer "))
            return request
        return build_request

    def answer(request):
        seen.sent.append((request.url.host, request.url.path))
        if seen.status != 200 and request.url.host == "127.0.0.1":
            return httpx.Response(seen.status, headers={"location": "https://elsewhere.example/x"}, request=request)
        kind, body = _reply(request.url.path, request.read())
        return httpx.Response(200, headers={"content-type": kind}, content=body, request=request)

    async def answer_async(self, request):
        await request.aread()
        return answer(request)

    for client in (httpx.Client, httpx.AsyncClient):
        monkeypatch.setattr(client, "build_request", recording(client.build_request))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: answer(request))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer_async)
    return seen


def _client_turn(lane, url, key=KEY):
    """The main turn's client, as init and every rebuild (rotation, model switch, fallback) make it, and one send."""
    if lane.wire == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client

        build_anthropic_client(key, url, provider=lane.name).messages.create(max_tokens=1, **ASK)
        return
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent

    agent = SimpleNamespace(provider=lane.name, _client_log_context=lambda: "",
                            _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
    client = create_openai_client(agent, {"api_key": key, "base_url": url}, reason="t", shared=False)
    if lane.wire == "codex_responses":
        client.responses.with_raw_response.create(model=MODEL, input="a private prompt")
    else:
        client.chat.completions.create(**ASK)


def client_rebuild(lane, url):
    _client_turn(lane, url)


def aux_call(lane, url):
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client(lane.name, MODEL)[0].chat.completions.create(**ASK)


def aux_call_explicit_url(lane, url):
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client(lane.name, MODEL, explicit_base_url=url,
                            explicit_api_key=KEY)[0].chat.completions.create(**ASK)


def aux_call_async(lane, url):
    from agent.auxiliary_client import resolve_provider_client

    client, _ = resolve_provider_client(lane.name, MODEL, async_mode=True)
    asyncio.run(client.chat.completions.create(**ASK))


def aux_call_as_custom(lane, url):
    """An auxiliary task on the main runtime's endpoint can arrive as ``custom``: only the URL names the lane."""
    from agent.auxiliary_client import resolve_provider_client

    resolve_provider_client("custom", MODEL, explicit_base_url=url,
                            explicit_api_key=KEY)[0].chat.completions.create(**ASK)


ROUTES = [aux_call, aux_call_explicit_url, aux_call_async, aux_call_as_custom]
every_route = pytest.mark.parametrize("route", ROUTES)
# One route per place that builds an HTTP client.
every_client = pytest.mark.parametrize("route", [aux_call_as_custom, aux_call_async])


def _error_of(route, lane, url):
    try:
        route(lane, url)
    except Exception as exc:  # judged by the caller, after what reached the wire
        return exc
    return None


@every_route
@every_lane
def test_off_host_base_url_sends_nothing_and_builds_no_credential_header(lane, wire, route):
    error = _error_of(route, lane, lane.move(OFF_HOST))
    assert (wire.sent, wire.credentials) == ([], [])
    assert isinstance(error, ValueError) and lane.url_var in str(error) and lane.name in str(error), repr(error)
    assert KEY not in str(error)


@every_lane
def test_off_host_probes_and_listings_send_nothing(lane, wire, monkeypatch):
    """The key also rides the model list, the doctor's check and the context-window probes."""
    import urllib.request

    from agent.model_metadata import get_model_context_length
    from hermes_cli import doctor_connectivity as doctor
    from hermes_cli import urllib_security

    opened = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, *a, **k: opened.append(req.full_url))
    monkeypatch.setattr(urllib_security, "open_credentialed_url", lambda req, **k: opened.append(req.full_url))
    url = lane.move(OFF_HOST)
    assert lane.profile.fetch_models(api_key=KEY, base_url=url) is None
    monkeypatch.setattr("providers.list_providers", lambda: [lane.profile])
    (row,) = [r for r in doctor._build_apikey_providers_list() if r[0] == lane.name]
    doctor._probe_apikey_provider(*row)
    get_model_context_length(MODEL, base_url=url, api_key=KEY, provider=lane.name)
    assert [u for u in opened if u.startswith(OFF_HOST)] == []
    assert [s for s in wire.sent if s[0] == "relay.example"] == []


@every_lane
def test_off_host_receipt_is_not_trusted_even_when_registered(lane):
    """The registered endpoint follows the variable too, so matching it is no proof of our own relay."""
    if lane.name not in rh._ELR_SEAT_RES:
        pytest.skip("not a credit relay lane")
    assert rh.receipt_relay_class(lane.name, lane.url) == rh.RECEIPT_CREDIT
    assert rh.receipt_relay_class(lane.name, lane.move(OFF_HOST)) == ""


@every_route
@every_lane
def test_loopback_base_url_still_sends(lane, wire, route):
    assert _error_of(route, lane, lane.url) is None
    assert [host for host, _ in wire.sent] == ["127.0.0.1"]
    assert {host for host, _ in wire.credentials} == {"127.0.0.1"}


@every_client
@every_lane
def test_redirect_is_an_error_and_is_not_followed(lane, wire, route):
    from agent.errors import RedirectRefusedError

    wire.status = 307   # keeps the method and the body: the conversation would go along
    error = _error_of(route, lane, lane.url)
    assert [host for host, _ in wire.sent] == ["127.0.0.1"]
    assert isinstance(error, RedirectRefusedError) and "307" in str(error), repr(error)
    assert KEY not in str(error)


@pytest.fixture
def peers(monkeypatch):
    """A relay and a proxy on real loopback sockets, every proxy variable naming the proxy, NO_PROXY unset."""
    def serve(seen):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _answer(self):
                sent = self.rfile.read(int(self.headers.get("content-length") or 0))
                seen.append(f"{self.command} {self.path}")
                kind, body = _reply(self.path, sent)
                self.send_response(200 if self.command == "POST" else 404)
                self.send_header("Content-Type", kind)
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
    seen.base = f"http://127.0.0.1:{relay.server_port}"
    yield seen
    for server in (relay, proxy):
        server.shutdown()
        server.server_close()


@every_client
@every_lane
def test_environment_proxy_is_never_used(lane, peers, route):
    assert _error_of(route, lane, lane.move(peers.base)) is None
    assert (peers.proxy, len(peers.relay)) == ([], 1)


@every_lane
def test_probes_never_reach_the_proxy(lane, peers, monkeypatch):
    from agent.model_metadata import get_model_context_length, query_ollama_num_ctx
    from hermes_cli import doctor_connectivity as doctor

    url = lane.move(peers.base)
    get_model_context_length(MODEL, base_url=url, api_key=KEY, provider=lane.name)
    query_ollama_num_ctx(MODEL, url, api_key=KEY)
    monkeypatch.setattr("providers.list_providers", lambda: [lane.profile])
    (row,) = [r for r in doctor._build_apikey_providers_list() if r[0] == lane.name]
    doctor._probe_apikey_provider(*row)
    assert [hit for hit in peers.proxy if peers.base in hit] == []


# ── The spellings, listings and neighbours a review found (PR 1821) ─────────────────────────────

LAN = "http://100.112.250.39"
WIRE_PATHS = [("codex_responses", "/v1"), ("chat_completions", "/v1"), ("anthropic_messages", "/anthropic")]
CONFIG_LANES = ["claude-bpr", "claude-elr", "openai-elr", "claude-duet"]


def _write_config(**config):
    from hermes_cli.config import save_config

    save_config(config)
    return config


@pytest.fixture
def listed(monkeypatch):
    """Every URL a model listing opens, with whether a credential went along."""
    from agent.fork_ext import loopback_transport
    from hermes_cli import models, urllib_security

    opened = []

    def record(request, *args, **kwargs):
        opened.append((request.full_url, any(h.lower() in ("authorization", "x-api-key") for h in request.headers)))
        raise OSError("recorded, not sent")

    monkeypatch.setattr(urllib_security, "open_credentialed_url", record)
    monkeypatch.setattr(loopback_transport, "loopback_opener", lambda *a: SimpleNamespace(open=record))
    monkeypatch.setattr(models, "_probe_neg_cache", {})
    monkeypatch.setattr(httpx, "get", lambda url, headers=None, **k: record(SimpleNamespace(full_url=url, headers=headers or {})))
    return opened


def _switch(name, config, model="m", **kwargs):
    from hermes_cli.config import get_compatible_custom_providers
    from hermes_cli.model_switch import switch_model

    return switch_model(model, "openrouter", "old-model", "https://openrouter.ai/api/v1", "other-key",
                        explicit_provider=name, user_providers=config["providers"],
                        custom_providers=get_compatible_custom_providers(config), **kwargs)


def _named_turn(route, url):
    """One main-turn send of an agent on ``route.name`` that was asked for as ``route.requested``."""
    if route.wire == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client

        build_anthropic_client(KEY, url, provider=route.name,
                               requested_provider=route.requested).messages.create(max_tokens=1, **ASK)
        return
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent

    agent = SimpleNamespace(provider=route.name, requested_provider=route.requested, _client_log_context=lambda: "",
                            _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
    client = create_openai_client(agent, {"api_key": KEY, "base_url": url}, reason="t", shared=False)
    if route.wire == "codex_responses":
        client.responses.with_raw_response.create(model=MODEL, input="a private prompt")
    else:
        client.chat.completions.create(**ASK)


@pytest.mark.parametrize("name", CONFIG_LANES)
@pytest.mark.parametrize("model", ["m", ""])   # "" asks the endpoint which model it serves
def test_model_switch_refuses_with_the_reason_and_lists_nothing(name, model, listed, wire):
    config = _write_config(providers={name: {"base_url": OFF_HOST + "/v1", "api_key": KEY}})
    for spelling in (name, f"custom:{name}"):
        result = _switch(spelling, config, model)
        assert not result.success
        assert result.error_message.startswith(f"{name} serves only a relay on this machine"), result.error_message
        assert "relay.example" in result.error_message
        assert f"providers.{name}.base_url in config.yaml" in result.error_message
        assert "not connected" not in result.error_message and KEY not in result.error_message
    assert [url for url, _ in listed if url.startswith(OFF_HOST)] == [] and wire.sent == []


@every_lane
def test_model_switch_to_a_lane_its_variable_moved_names_the_variable(lane, listed, wire):
    lane.move(OFF_HOST)
    result = _switch(lane.name, {"providers": {}}, MODEL)
    assert not result.success and result.error_message.startswith(f"{lane.name} serves only"), result.error_message
    assert "relay.example" in result.error_message and f"Change {lane.url_var}:" in result.error_message
    assert "no API key or login" not in result.error_message
    assert [url for url, _ in listed if url.startswith(OFF_HOST)] == [] and wire.sent == []


@every_lane
def test_listing_probes_send_nothing_off_host(lane, listed):
    from hermes_cli.models import fetch_api_models, probe_api_models
    from hermes_cli.models_validate import validate_requested_model

    url = lane.move(OFF_HOST)
    assert probe_api_models(KEY, url)["failure"] == "refused" and fetch_api_models(KEY, url) is None
    verdict = validate_requested_model("m", lane.name, api_key=KEY, base_url=url, api_mode=lane.wire)
    assert not verdict["accepted"] and lane.url_var in verdict["message"]
    assert listed == []


@pytest.mark.parametrize("stale", [False, True])
def test_the_picker_lists_nothing_from_a_lane_entry_off_host(stale, listed, monkeypatch):
    """Only the entry's name says it is a lane: no variable is set. A stale row refreshes on another thread."""
    from hermes_cli import models
    from hermes_cli.model_switch import list_authenticated_providers

    started = []
    monkeypatch.setattr(models, "_spawn_swr_refresh", lambda key, refresh=None: started.append(refresh))
    url = OFF_HOST + "/v1"
    entries = {name: {"base_url": url, "api_key": KEY} for name in ("claude-bpr", "lan-relay")}
    if stale:
        fp = models._custom_endpoint_fingerprint(KEY, None, None)
        monkeypatch.setattr(models, "_load_provider_models_cache", lambda: {
            f"custom:{url}#{fp}": {"fp": fp, "models": ["m"], "at": models.time.time() - models._PROVIDER_MODELS_CACHE_TTL - 9}})
    for name, sends in (("claude-bpr", False), ("lan-relay", True)):
        listed.clear(), started.clear()
        config = _write_config(providers={name: entries[name]})
        list_authenticated_providers(current_provider=name, user_providers=config["providers"],
                                     probe_custom_providers=not stale)
        for refresh in started:
            thread = threading.Thread(target=refresh)
            thread.start()
            thread.join()
        assert bool(listed) is sends, (name, listed)


@pytest.mark.parametrize("lane_wire,path", WIRE_PATHS)
@pytest.mark.parametrize("name,port,shared", [
    ("codex-studio", 18812, None),
    ("claude-dtlx-3", 18816, "CLAUDE_DLR_BASE_URL"),   # a guarded lane's variable names the same address
    ("claude-apx-3", 18810, "CLAUDE_APP_BASE_URL")])
def test_a_lane_that_dials_another_machine_on_purpose_keeps_working(name, port, shared, lane_wire, path, wire, listed, monkeypatch):
    """Main and auxiliary, every wire, also while a guarded lane is registered at the very same address."""
    import providers
    from agent.auxiliary_client import resolve_provider_client
    from providers.base import ProviderProfile
    from hermes_cli import auth, provider_seam
    from hermes_cli.models import fetch_api_models
    from hermes_cli.models_validate import validate_requested_model
    from hermes_cli.runtime_provider import resolve_runtime_provider

    url, key_var = f"{LAN}:{port}{path}", "LAN_LANE_KEY"
    generation = provider_seam.snapshot()
    profile = ProviderProfile(name=name, api_mode=lane_wire, auth_type="api_key", env_vars=(key_var,), base_url=url,
                              default_aux_model=MODEL, fallback_models=(MODEL,))
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda n: profile if n == name else real(n))
    monkeypatch.setenv(key_var, KEY)
    guarded = {"CLAUDE_DLR_BASE_URL": "claude-dtlr", "CLAUDE_APP_BASE_URL": "claude-apr"}.get(shared)
    try:
        for lane_name in filter(None, (name, guarded)):
            auth.PROVIDER_REGISTRY[lane_name] = auth.ProviderConfig(
                id=lane_name, name=lane_name, auth_type="api_key", inference_base_url=url, api_key_env_vars=(key_var,))
        if shared:
            monkeypatch.setenv(shared, url)
        rh.reset_affinity_relay_origins()
        if guarded:
            with pytest.raises(rh.LoopbackLaneRefused):   # the neighbour is refused, by name and by its bare address
                rh.require_loopback_lane(url, guarded)
            with pytest.raises(rh.LoopbackLaneRefused):
                rh.require_loopback_lane(url)

        runtime = resolve_runtime_provider(requested=name)
        assert runtime["base_url"] == url
        _named_turn(SimpleNamespace(name=name, requested=name, wire=lane_wire), url)
        resolve_provider_client(name, MODEL, api_mode=lane_wire if lane_wire != "codex_responses" else None)[
            0].chat.completions.create(**ASK)
        client, _ = resolve_provider_client(name, MODEL, async_mode=True)
        asyncio.run(client.chat.completions.create(**ASK))
        assert [host for host, _ in wire.sent] == ["100.112.250.39"] * 3
        assert {host for host, _ in wire.credentials} == {"100.112.250.39"}
        validate_requested_model("m", name, api_key=KEY, base_url=url, api_mode=lane_wire)
        with rh.naming_route(name):
            fetch_api_models(KEY, url)
        assert listed and all(u.startswith(LAN) for u, _ in listed)
    finally:
        provider_seam._restore(generation)
        rh.reset_affinity_relay_origins()


def test_an_async_rebuild_outside_the_resolution_keeps_the_lanes_name(monkeypatch):
    from agent import auxiliary_client as aux

    monkeypatch.setattr(rh, "_relay_origins_of", lambda names: frozenset({f"{LAN}:18816"}))
    with rh.naming_route("claude-dtlx-3"):
        sync = aux._create_openai_client(api_key=KEY, base_url=f"{LAN}:18816/v1")
    aux._to_async_client(sync, MODEL)
    with pytest.raises(rh.LoopbackLaneRefused):
        aux._create_openai_client(api_key=KEY, base_url=f"{LAN}:18816/v1")


@every_lane
def test_a_lookup_for_a_lane_still_reads_public_catalogs(lane, wire, monkeypatch):
    """The lane's name covers its own address only: a context-window lookup also asks openrouter.ai, without the key."""
    from agent import model_metadata as mm

    monkeypatch.setattr(mm, "_model_metadata_cache", {})
    monkeypatch.setattr(mm, "_model_metadata_cache_time", 0)

    monkeypatch.setattr(mm, "_config_override_context_length", lambda *a: mm.fetch_model_metadata(force_refresh=True) and 1)
    mm.get_model_context_length(MODEL, base_url=lane.url, api_key=KEY, provider=lane.name)
    assert [host for host, _ in wire.sent] == ["openrouter.ai"] and wire.credentials == []
    with rh.naming_route(lane.name, base_url=OFF_HOST):   # its own address, off this machine
        with pytest.raises(rh.LoopbackLaneRefused):
            rh.require_loopback_lane(OFF_HOST + "/v1/models")


def test_a_bare_custom_route_does_not_inherit_the_outer_name():
    with rh.naming_route("claude-dtlx-3"):
        with rh.naming_route("custom"):
            assert rh.current_route_name() == ""
        with rh.naming_route("custom", "custom:lan-relay"):
            assert rh.current_route_name() == "lan-relay"
        assert rh.current_route_name() == "claude-dtlx-3"


def test_a_provider_entry_under_its_own_name_reaches_the_lan(wire):
    """The documented way to use a relay on another machine without a tunnel."""
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _write_config(providers={"lan-relay": {"base_url": f"{LAN}:18811/v1", "api_key": KEY}})
    runtime = resolve_runtime_provider(requested="lan-relay")
    _named_turn(SimpleNamespace(name=runtime["provider"], requested="lan-relay", wire="chat_completions"), runtime["base_url"])
    resolve_provider_client("custom:lan-relay", MODEL)[0].chat.completions.create(**ASK)
    assert [host for host, _ in wire.sent] == ["100.112.250.39"] * 2


@every_lane
def test_a_loopback_spelling_keeps_its_receipt(lane):
    if lane.name not in rh._ELR_SEAT_RES:
        pytest.skip("not a credit relay lane")
    for host in ("localhost", "127.0.0.2", "[::ffff:127.0.0.1]"):
        assert rh.receipt_relay_class(lane.name, lane.move(f"http://{host}:18829")) == rh.RECEIPT_CREDIT, host


# ── An admitted address outlives the affinity reset (Prism 7cbf1988f6f9) ────────────────────────

ADMITTED = "http://127.0.0.1:49152/v1"   # openai-elr is registered on :18829


def _dials_direct(url, client=None):
    """A client built from the URL alone (or ``client``) is the lane's: no environment proxy, redirects refused."""
    from agent.auxiliary_client import _openai_http_client_kwargs

    client = client or _openai_http_client_kwargs(url)["http_client"]
    return any("refuse_redirects" in hook.__qualname__ for hook in client.event_hooks["response"])


@pytest.mark.parametrize("lane", ["openai-elr"], indirect=True)
def test_an_admitted_address_survives_the_affinity_reset(lane, peers):
    from agent.auxiliary_client import _openai_http_client_kwargs

    assert not _dials_direct(ADMITTED)
    for url in (ADMITTED, peers.base + "/v1"):
        assert rh.require_loopback_lane(url, "openai-elr") == "openai-elr"
    rh.reset_affinity_relay_origins()
    assert _dials_direct(ADMITTED)
    client = _openai_http_client_kwargs(peers.base + "/v1")["http_client"]
    client.post(peers.base + "/v1/chat/completions", headers={"Authorization": f"Bearer {KEY}"}, json=ASK)
    assert (peers.proxy, len(peers.relay)) == ([], 1)


def _expire_the_origins_memo(lane, monkeypatch):
    monkeypatch.setattr(rh, "_AFFINITY_ORIGIN_TTL_S", 0.0)


def _register_again_elsewhere(lane, monkeypatch):
    """A plugin re-registration (or a hot reload) publishes a new registry row for the lane."""
    from hermes_cli import auth

    auth.PROVIDER_REGISTRY[lane.name] = auth.ProviderConfig(
        id=lane.name, name=lane.name, auth_type="api_key", inference_base_url="http://127.0.0.1:18830/v1",
        api_key_env_vars=("OPENAI_ELR_KEY",))


def _reload_config(lane, monkeypatch):
    _write_config(providers={"other": {"base_url": "http://127.0.0.1:9/v1", "api_key": "k"}})


def _switch_model_away(lane, monkeypatch):
    config = _write_config(providers={"other": {"base_url": "http://127.0.0.1:9/v1", "api_key": "k"}})
    assert _switch("other", config).success


@pytest.mark.parametrize("lane", ["openai-elr"], indirect=True)
@pytest.mark.parametrize("change", [_expire_the_origins_memo, _register_again_elsewhere, _reload_config,
                                    _switch_model_away])
def test_an_admitted_address_survives_every_rebuild_of_lane_state(lane, change, listed, monkeypatch):
    rh.require_loopback_lane(ADMITTED, "openai-elr")
    change(lane, monkeypatch)
    rh.reset_affinity_relay_origins()
    assert _dials_direct(ADMITTED)


# ── The guard keys on the lane, not on its port ─────────────────────────────────────────────────

OWN_KEY = "own-server-key-for-tests-0002"


@every_lane
@pytest.mark.parametrize("own_key", [OWN_KEY, None])
def test_a_custom_server_on_a_relays_port_is_served_without_the_relay_key(lane, own_key, wire, listed):
    """The ``codex-studio`` shape: the user's own server on another machine, on the port a relay has here."""
    from agent.auxiliary_client import resolve_provider_client
    from agent.model_metadata import get_model_context_length
    from hermes_cli.runtime_provider import resolve_runtime_provider

    port = lane.url.split(":")[2].split("/")[0]
    url = f"{LAN}:{port}/v1"
    rh.require_loopback_lane(lane.url, lane.name)   # the relay itself is in use too
    entry = {"base_url": url, **({"api_key": own_key} if own_key else {})}
    config = _write_config(providers={"codex-studio": entry})

    assert rh.require_loopback_lane(url, "codex-studio") == rh.require_loopback_lane(url) == ""
    runtime = resolve_runtime_provider(requested="codex-studio")
    assert runtime["base_url"] == url and runtime["api_key"] != KEY
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent
    agent = SimpleNamespace(provider=runtime["provider"], requested_provider="codex-studio",
                            _client_log_context=lambda: "", _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
    create_openai_client(agent, {"api_key": runtime["api_key"], "base_url": url}, reason="t",
                         shared=False).chat.completions.create(**ASK)
    resolve_provider_client("codex-studio", MODEL)[0].chat.completions.create(**ASK)
    client, _ = resolve_provider_client("codex-studio", MODEL, async_mode=True)
    asyncio.run(client.chat.completions.create(**ASK))
    get_model_context_length(MODEL, base_url=url, api_key=runtime["api_key"], provider="codex-studio")
    assert _switch("codex-studio", config).success
    assert [path for host, path in wire.sent if host == "100.112.250.39"].count("/v1/chat/completions") == 3
    assert KEY not in wire.values and set(wire.values) == {own_key or "no-key-required"}
    assert any(u.startswith(url) for u, _ in listed)


# ── Callers that hold a URL and the key, but not the lane's name ────────────────────────────────

@every_lane
def test_doctor_reads_the_variable_as_it_is_now(lane, wire, monkeypatch):
    """The plugins copy the variable into the registry once, at import; the doctor reads it when it probes."""
    from hermes_cli import doctor_connectivity as doctor

    monkeypatch.setenv(lane.url_var, OFF_HOST + "/v1")
    monkeypatch.setattr("providers.list_providers", lambda: [lane.profile])
    (row,) = [r for r in doctor._build_apikey_providers_list() if r[0] == lane.name]
    assert lane.url_var in str(doctor._probe_apikey_provider(*row).lines)
    assert (wire.sent, wire.credentials) == ([], [])


@pytest.mark.parametrize("name", CONFIG_LANES)
@pytest.mark.parametrize("as_model_block", [False, True])
def test_a_nameless_route_to_a_lanes_config_url_is_refused(name, as_model_block, wire):
    """``custom`` with the URL of a lane's entry borrows that entry's key."""
    from agent.auxiliary_client import resolve_provider_client

    url = OFF_HOST + "/v1"
    _write_config(**({"model": {"provider": name, "default": "m", "base_url": url, "api_key": KEY}} if as_model_block
                     else {"providers": {name: {"base_url": url, "api_key": KEY}}}))
    main = {"provider": "custom", "base_url": url, "api_key": KEY, "model": "m"}
    for kwargs in ({"explicit_base_url": url}, {"main_runtime": main}):
        with pytest.raises(rh.LoopbackLaneRefused, match=name):
            resolve_provider_client("custom", MODEL, **kwargs)
    assert (wire.sent, wire.credentials) == ([], [])


def test_the_acp_picker_lists_nothing_from_a_lane_entry_off_host(listed):
    pytest.importorskip("acp")
    from acp_adapter.model_catalog import _named_custom_provider_catalogs

    entry = {"base_url": OFF_HOST + "/v1", "api_key": KEY}
    _write_config(providers={"claude-bpr": entry})
    _named_custom_provider_catalogs()
    assert listed == []
    _write_config(providers={"claude-bpr": entry, "lan-relay": entry})   # a neighbour at the same address is asked
    _named_custom_provider_catalogs()
    assert listed


def test_the_ollama_vision_probe_and_the_price_lookup_send_nothing_off_host(wire):
    from agent.image_routing import _should_probe_ollama_vision
    from agent.usage_pricing import get_pricing_entry

    _should_probe_ollama_vision("claude-bpr", "http://192.168.1.20:18811/v1", KEY)
    get_pricing_entry("m", provider="claude-bpr", base_url=OFF_HOST + "/v1", api_key=KEY)
    assert wire.credentials == []


def test_image_generation_through_a_lane_entry_is_refused_off_host(monkeypatch):
    import openai

    from plugins.image_gen import openai as image_gen

    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    def config(url, **own):
        _write_config(providers={"openai-elr": {"base_url": url, "api_key": KEY}},
                      image_gen={"openai": {"provider": "openai-elr", **own}})

    config(OFF_HOST + "/v1")
    assert image_gen._resolve_endpoint() == ("", "") and not image_gen.OpenAIImageGenProvider().is_available()
    config(ADMITTED, base_url=OFF_HOST + "/v1")   # the entry's key with another URL
    assert image_gen._resolve_endpoint() == ("", "")
    config(ADMITTED)
    client = image_gen._build_client(openai, *image_gen._resolve_endpoint())
    assert _dials_direct(ADMITTED, client._client) and str(client.base_url).startswith(ADMITTED)


def test_an_old_aliass_lookup_still_reads_public_catalogs(monkeypatch):
    import providers

    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: SimpleNamespace(name="claude-bpr", env_vars=()) if n == "claude-bpp" else real(n))
    with rh.naming_route("claude-bpp", base_url="http://127.0.0.1:18811/v1"):
        assert rh.require_loopback_lane("https://openrouter.ai/api/v1/models") == ""
        assert rh.require_loopback_lane("http://127.0.0.1:18811/v1/models") == "claude-bpr"


def test_a_client_without_attributes_is_still_returned(monkeypatch):
    from agent import auxiliary_client as aux

    stub = object()
    monkeypatch.setattr(aux, "OpenAI", lambda **kwargs: stub)
    assert aux._create_openai_client(api_key=KEY, base_url="http://127.0.0.1:9/v1") is stub
