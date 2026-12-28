"""The relay lanes never send their caller key off this machine (t_8a7e6c81).

Each lane's base URL follows an environment variable, and its relay is a loopback door on every host. The lanes are
user plugins (hermes-home), so the registrations here are stand-ins with the same names, variables, wires and
paths. Every route below runs the real resolver and the real SDK clients; only httpx's transports are replaced,
except in the proxy tests, whose point is which peer a real connection reaches.
"""
from __future__ import annotations

import asyncio
import json
import socket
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
    "gemini-elr": ("chat_completions", "GEMINI_ELR_KEY", "GEMINI_ELR_BASE_URL", "http://127.0.0.1:18834", "/v1"),
    "claude-bpr": ("chat_completions", "CLAUDE_BPP_KEY", "CLAUDE_BPP_BASE_URL", "http://127.0.0.1:18811", "/v1"),
}
# Every pooled face of hermes-home's lane-names.json, plus the lanes above.
ALL_LANES = sorted({*LANES, "claude-apr", "claude-alr", "claude-alrf", "claude-bhpr", "claude-btpr", "claude-btprf", "claude-dtlr", "claude-dtlrf",
                    "claude-epr"})

_CHAT = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
         "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
         "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}
_MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "m", "stop_reason": "end_turn",
            "stop_sequence": None, "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def _reply(path) -> tuple[str, bytes]:
    """(content type, body) of the relay's 200 to a request for ``path``."""
    if not path.endswith("/messages"):
        return "application/json", json.dumps(_CHAT).encode()
    return "application/json", json.dumps(_MESSAGE).encode()


@pytest.fixture(autouse=True)
def no_admissions(monkeypatch):
    """Each test starts as a new process does: an admitted lane address otherwise lasts until the process ends."""
    monkeypatch.setattr(rh, "_loopback_lane_origins", {}, raising=False)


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
        kind, body = _reply(request.url.path)
        return httpx.Response(200, headers={"content-type": kind}, content=body, request=request)

    monkeypatch.setattr(httpx.Client, "build_request", recording(httpx.Client.build_request))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, request: answer(request))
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


def main_turn(lane, url):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _client_turn(lane, resolve_runtime_provider(requested=lane.name)["base_url"])


def main_turn_explicit_url(lane, url):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _client_turn(lane, resolve_runtime_provider(requested=lane.name, explicit_base_url=url)["base_url"])


def client_rebuild(lane, url):
    _client_turn(lane, url)


def token_source(lane, url):
    if lane.wire != "anthropic_messages":
        pytest.skip("a key_cmd token source has its own client only on the Anthropic wire")
    _client_turn(lane, url, key=lambda: KEY)


ROUTES = [main_turn, main_turn_explicit_url, client_rebuild, token_source]
every_route = pytest.mark.parametrize("route", ROUTES)
every_client = pytest.mark.parametrize("route", [client_rebuild, token_source])   # one per place that builds an HTTP client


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


@pytest.mark.parametrize("name", ALL_LANES)
@pytest.mark.parametrize("url", ["https://relay.example/v1", "http://192.168.1.20:18829/v1", "http://0.0.0.0:18829/v1",
                                 "http://127.0.0.1@relay.example/v1", "http://127.0.0.1.relay.example/v1", "http://[bad/v1",
                                 "http://127.0.0.1.:18829/v1", "http://localhost.:18829/v1", "http://localhost.example/v1", "http://128.0.0.1/v1",
                                 "http://[::ffff:192.168.1.20]/v1", "http://my-mac.local:18829/v1",
                                 "ftp://127.0.0.1/v1", "", None])
def test_every_relay_lane_is_refused_off_loopback(name, url):
    with pytest.raises(ValueError, match=name):
        rh.require_loopback_lane(url, name)
    with pytest.raises(ValueError, match=name):   # the resolver's bare ``custom`` answer to a request for the lane
        rh.require_loopback_lane(url, "custom", name, just_resolved=True)


def test_an_old_alias_is_refused_as_its_lane(monkeypatch):
    import providers

    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda n: SimpleNamespace(name="claude-bpr", env_vars=()) if n == "claude-bpp" else real(n))
    with pytest.raises(ValueError, match="claude-bpr"):
        rh.require_loopback_lane("https://relay.example/v1", "claude-bpp")


@pytest.mark.parametrize("name", ALL_LANES)
@pytest.mark.parametrize("url", ["http://127.0.0.1:18829/v1", "http://localhost:19000/v1", "http://[::1]:18829/v1",
                                 "http://127.0.0.2:18829/v1", "http://127.255.255.254/v1",
                                 "http://[::ffff:127.0.0.1]:18829/v1", "http://[::ffff:7f00:1]:18829/v1"])
def test_every_relay_lane_passes_on_loopback(name, url):
    assert rh.require_loopback_lane(url, name) == name


@pytest.mark.parametrize("provider,requested", [
    ("openrouter", "openai-elr"),   # a fallback: the agent still carries the lane it first asked for
    ("claude-apx-3", None), ("claude-dtlx-3", None),   # pinned faces dial another machine on purpose
    ("custom", "my-endpoint"), (None, None)])
def test_other_routes_are_untouched(provider, requested):
    assert rh.require_loopback_lane("https://relay.example/v1", provider, requested) == ""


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
    hosts = []

    def serve(seen):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _answer(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                seen.append(f"{self.command} {self.path}")
                hosts.append(self.headers.get("host"))
                kind, body = _reply(self.path)
                self.send_response(200 if self.command == "POST" else 404)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_CONNECT = _answer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    seen = SimpleNamespace(relay=[], proxy=[], hosts=hosts)
    relay, proxy = serve(seen.relay), serve(seen.proxy)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
        monkeypatch.setenv(name.lower(), f"http://127.0.0.1:{proxy.server_port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    seen.base, seen.port = f"http://127.0.0.1:{relay.server_port}", relay.server_port
    yield seen
    for server in (relay, proxy):
        server.shutdown()
        server.server_close()


@every_client
@every_lane
def test_environment_proxy_is_never_used(lane, peers, route):
    assert _error_of(route, lane, lane.move(peers.base)) is None
    assert (peers.proxy, len(peers.relay)) == ([], 1)


def test_other_local_endpoints_keep_the_environment_proxy(peers):
    from agent.process_bootstrap import build_keepalive_http_client

    build_keepalive_http_client("http://127.0.0.1:9/v1").get("http://127.0.0.1:9/v1/x")
    assert peers.proxy == ["GET http://127.0.0.1:9/v1/x"]


# ── ``localhost`` is dialed on this machine, whatever the resolver says (Prism 7c5747a150e5) ──────

LAN_IP = "192.0.2.77"


@pytest.fixture
def resolver(monkeypatch):
    """A resolver that puts ``localhost`` on another machine. Any connection off this machine is recorded, not made."""
    seen = SimpleNamespace(asked=[], dialed=[])
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        seen.asked.append(name)
        return real_lookup(LAN_IP if name == "localhost" else host, *args, **kwargs)

    def recording(real):
        def connect(self, address):
            seen.dialed.append(address[0])
            if address[0] not in ("127.0.0.1", "::1"):
                raise ConnectionRefusedError("recorded, not dialed")
            return real(self, address)
        return connect

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    for name in ("connect", "connect_ex"):   # the process-wide connection racer uses the second
        monkeypatch.setattr(socket.socket, name, recording(getattr(socket.socket, name)))
    return seen


@every_client
@every_lane
def test_localhost_is_dialed_on_loopback_whatever_it_resolves_to(lane, peers, resolver, route):
    assert _error_of(route, lane, lane.move(f"http://localhost:{peers.port}")) is None
    assert set(resolver.dialed) == {"127.0.0.1"} and "localhost" not in resolver.asked
    assert (peers.proxy, len(peers.relay), peers.hosts) == ([], 1, [f"localhost:{peers.port}"])


@every_client
@every_lane
def test_https_localhost_keeps_its_server_name(lane, peers, resolver, route, monkeypatch):
    from httpcore._backends.sync import SyncStream

    names = []
    monkeypatch.setattr(SyncStream, "start_tls",   # the relay double speaks plain HTTP
                        lambda self, ssl_context, server_hostname=None, timeout=None: names.append(server_hostname) or self)
    assert _error_of(route, lane, lane.move(f"https://localhost:{peers.port}")) is None
    assert names == ["localhost"] and set(resolver.dialed) == {"127.0.0.1"}
    assert peers.hosts == [f"localhost:{peers.port}"]


@every_client
@pytest.mark.parametrize("lane", ["claude-bpr", "claude-elr"], indirect=True)
def test_localhost_falls_back_to_the_ipv6_loopback(lane, resolver, route, monkeypatch):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    _error_of(route, lane, lane.move(f"http://localhost:{port}"))   # nobody listens on either
    assert resolver.dialed[:2] == ["127.0.0.1", "::1"] and set(resolver.dialed) == {"127.0.0.1", "::1"}
    assert "localhost" not in resolver.asked


def test_an_async_lane_client_is_pinned_too(peers, resolver):
    async def ask():
        async with rh.loopback_openai_http_client("claude-bpr", f"http://localhost:{peers.port}/v1", async_mode=True) as client:
            return await client.post(f"http://localhost:{peers.port}/v1/chat/completions", json=ASK)

    assert asyncio.run(ask()).status_code == 200
    assert LAN_IP not in resolver.dialed and "localhost" not in resolver.asked
    assert (peers.proxy, len(peers.relay)) == ([], 1)


def test_a_lane_client_never_dials_another_host_and_leaves_the_shared_pool_alone(resolver):
    from agent.process_bootstrap import build_keepalive_http_client

    client = rh.loopback_openai_http_client("claude-bpr", "http://127.0.0.1:18811/v1")
    with pytest.raises(httpx.ConnectError, match="only this machine"):
        client.get(f"http://{LAN_IP}/v1/models")
    assert resolver.dialed == []
    ordinary = build_keepalive_http_client("https://api.example/v1")
    assert ordinary._transport._pool is not client._transport._pool
    assert "Loopback" not in type(ordinary._transport._pool._network_backend).__name__


# ── A lane by its config entry: every spelling, the display name included (Prism 2e88ccee3ca6, f3108b9f8524) ──

LAN = "http://100.112.250.39"
WIRE_PATHS = [("codex_responses", "/v1"), ("chat_completions", "/v1"), ("anthropic_messages", "/anthropic")]
CONFIG_LANES = ["claude-bpr", "claude-elr", "openai-elr", "claude-duet"]


def _write_config(**config):
    from hermes_cli.config import save_config

    save_config(config)
    return config


def _named_turn(route, url, key=KEY):
    """One main-turn send of an agent on ``route.name`` that was asked for as ``route.requested``."""
    if route.wire == "anthropic_messages":
        from agent.anthropic_adapter import build_anthropic_client

        build_anthropic_client(key, url, provider=route.name,
                               requested_provider=route.requested).messages.create(max_tokens=1, **ASK)
        return
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent

    agent = SimpleNamespace(provider=route.name, requested_provider=route.requested, _client_log_context=lambda: "",
                            _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
    client = create_openai_client(agent, {"api_key": key, "base_url": url}, reason="t", shared=False)
    if route.wire == "codex_responses":
        client.responses.with_raw_response.create(model=MODEL, input="a private prompt")
    else:
        client.chat.completions.create(**ASK)


@pytest.mark.parametrize("name", CONFIG_LANES)
@pytest.mark.parametrize("spelling,display", [("{}", None), ("custom:{}", None), ("Custom: {}", None),
                                              ("My Relay", "My Relay"), ("custom:my-relay", "My Relay")])
def test_a_config_entry_for_a_lane_is_refused_on_the_main_turn(name, spelling, display, wire):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    off_host = OFF_HOST + "/v1"
    _write_config(providers={name: {"base_url": off_host, "api_key": KEY, **({"name": display} if display else {})}})
    spelled = spelling.format(name)
    with pytest.raises(rh.LoopbackLaneRefused, match=rf"^{name} serves only.*providers\.{name}\.base_url in config\.yaml"):
        resolve_runtime_provider(requested=spelled.replace(": ", ":").lower())
    for provider, requested in ((spelled, spelled), ("custom", spelled)):   # as /model leaves the agent; as init does
        for lane_wire, _path in WIRE_PATHS:
            route = SimpleNamespace(name=provider, requested=requested, wire=lane_wire)
            assert isinstance(_error_of(_named_turn, route, off_host), rh.LoopbackLaneRefused), route
    assert (wire.sent, wire.credentials) == ([], [])


@pytest.mark.parametrize("requested", ["my relay", "custom:my-relay", "claude-bpr"])
def test_a_lane_entrys_key_with_another_url_is_refused(requested, wire):
    """The entry itself is on loopback; ``--base-url`` (or an alias) points its key elsewhere."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _write_config(providers={"claude-bpr": {"name": "My Relay", "base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}})
    with pytest.raises(rh.LoopbackLaneRefused, match="claude-bpr"):
        resolve_runtime_provider(requested=requested, explicit_base_url=OFF_HOST + "/v1")
    assert (wire.sent, wire.credentials) == ([], [])


@pytest.mark.parametrize("lane_wire,path", WIRE_PATHS)
def test_an_entry_picked_by_its_display_name_gets_the_lanes_client(lane_wire, path, peers):
    """On loopback: its requests skip the environment's proxy, as the lane's do under its own name."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _write_config(providers={"claude-bpr": {"name": "My Relay", "base_url": peers.base + path, "api_key": KEY}})
    runtime = resolve_runtime_provider(requested="My Relay")
    assert (runtime["provider"], runtime["requested_provider"]) == ("custom", "my relay")
    rh._loopback_lane_origins.clear()   # the name alone finds the lane, not the address the resolver admitted
    _named_turn(SimpleNamespace(name="custom", requested="my relay", wire=lane_wire), runtime["base_url"])
    assert (peers.proxy, len(peers.relay)) == ([], 1)


# ── An unnamed route is the entry that was asked for only at that entry's address (Prism b6d12ee08ac9) ──

@pytest.mark.parametrize("requested", ["openrouter", "codex-studio", "my-old-entry", None])
@every_lane
def test_an_unnamed_fallback_to_a_lanes_address_is_the_lanes(lane, requested, wire):
    """The agent still carries the name it was first asked for; the route it is on now is the lane's."""
    url = lane.move(OFF_HOST)
    _write_config(providers={"codex-studio": {"base_url": f"{LAN}:18812/v1", "api_key": OWN_KEY}})
    error = _error_of(_named_turn, SimpleNamespace(name="custom", requested=requested, wire=lane.wire), url)
    assert isinstance(error, rh.LoopbackLaneRefused) and lane.name in str(error), repr(error)
    assert (wire.sent, wire.credentials) == ([], [])


@pytest.mark.parametrize("requested", ["claude-bpr", "my relay"])
def test_an_unnamed_fallback_from_a_lane_is_not_the_lane(requested, wire):
    _write_config(providers={"claude-bpr": {"name": "My Relay", "base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}})
    assert rh.require_loopback_lane(f"{LAN}:9000/v1", "custom", requested) == ""
    assert rh.require_loopback_lane("http://127.0.0.1:11434/v1", "custom", requested) == ""   # an Ollama here
    assert rh.require_loopback_lane("http://127.0.0.1:18811/v1", "custom", requested) == "claude-bpr"
    for unreadable in ("", None, "http://[bad/v1"):   # nothing shows it is another route
        with pytest.raises(rh.LoopbackLaneRefused, match="claude-bpr"):
            rh.require_loopback_lane(unreadable, "custom", requested)


@pytest.mark.parametrize("name", CONFIG_LANES)
@pytest.mark.parametrize("as_model_block", [False, True])
def test_a_nameless_route_to_a_lanes_config_url_is_refused(name, as_model_block, wire):
    url = OFF_HOST + "/v1"
    _write_config(**({"model": {"provider": name, "default": "m", "base_url": url, "api_key": KEY}} if as_model_block
                     else {"providers": {name: {"base_url": url, "api_key": KEY}}}))
    for lane_wire, _path in WIRE_PATHS:
        error = _error_of(_named_turn, SimpleNamespace(name="custom", requested="custom", wire=lane_wire), url)
        assert isinstance(error, rh.LoopbackLaneRefused) and name in str(error), repr(error)
    assert (wire.sent, wire.credentials) == ([], [])


# ── Routes that dial another machine on purpose ─────────────────────────────────────────────────

OWN_KEY = "own-server-key-for-tests-0002"


@pytest.mark.parametrize("lane_wire,path", WIRE_PATHS)
@pytest.mark.parametrize("name,port,shared", [
    ("codex-studio", 18812, None),
    ("claude-dtlx-3", 18816, "CLAUDE_DLR_BASE_URL"),   # a guarded lane's variable names the same address
    ("claude-apx-3", 18810, "CLAUDE_APP_BASE_URL")])
def test_a_lane_that_dials_another_machine_on_purpose_keeps_working(name, port, shared, lane_wire, path, wire, monkeypatch):
    """Every wire, also while a guarded lane is registered at the very same address."""
    import providers
    from providers.base import ProviderProfile
    from hermes_cli import auth, provider_seam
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
        assert [host for host, _ in wire.sent] == ["100.112.250.39"]
        assert {host for host, _ in wire.credentials} == {"100.112.250.39"}
    finally:
        provider_seam._restore(generation)
        rh.reset_affinity_relay_origins()


def test_a_provider_entry_under_its_own_name_reaches_the_lan(wire):
    """The documented way to use a relay on another machine without a tunnel."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    _write_config(providers={"lan-relay": {"base_url": f"{LAN}:18811/v1", "api_key": KEY}})
    runtime = resolve_runtime_provider(requested="lan-relay")
    _named_turn(SimpleNamespace(name=runtime["provider"], requested="lan-relay", wire="chat_completions"), runtime["base_url"])
    assert [host for host, _ in wire.sent] == ["100.112.250.39"]


def test_a_refused_fallback_entry_is_skipped_and_a_refused_primary_stops(monkeypatch):
    from hermes_cli import runtime_provider as rp
    from hermes_cli.auth import AuthError

    config = _write_config(
        providers={"claude-bpr": {"base_url": OFF_HOST + "/v1", "api_key": KEY},
                   "lan-relay": {"base_url": f"{LAN}:18811/v1", "api_key": KEY}},
        fallback_providers=[{"provider": "claude-bpr", "model": "m"}, {"provider": "lan-relay", "model": "m2"}])
    real = rp.resolve_runtime_provider

    def primary_fails(**kwargs):
        if kwargs.get("requested") == "primary":
            raise AuthError("no login", provider="primary")
        return real(**kwargs)

    monkeypatch.setattr(rp, "resolve_runtime_provider", primary_fails)
    runtime, entry = rp.resolve_runtime_with_fallback(config, requested="primary")
    assert (entry["provider"], runtime["base_url"]) == ("lan-relay", f"{LAN}:18811/v1")
    with pytest.raises(rh.LoopbackLaneRefused):   # the lane the user asked for: no reroute
        rp.resolve_runtime_with_fallback(config, requested="claude-bpr")


@every_lane
@pytest.mark.parametrize("own_key", [OWN_KEY, None])
def test_a_custom_server_on_a_relays_port_is_served_without_the_relay_key(lane, own_key, wire):
    """The ``codex-studio`` shape: the user's own server on another machine, on the port a relay has here."""
    from hermes_cli.runtime_provider import resolve_runtime_provider

    url = f"{LAN}:{lane.url.split(':')[2].split('/')[0]}/v1"
    rh.require_loopback_lane(lane.url, lane.name)   # the relay itself is in use too
    _write_config(providers={"codex-studio": {"base_url": url, **({"api_key": own_key} if own_key else {})}})
    assert rh.require_loopback_lane(url, "codex-studio") == rh.require_loopback_lane(url) == ""
    runtime = resolve_runtime_provider(requested="codex-studio")
    assert runtime["base_url"] == url and runtime["api_key"] != KEY
    agent_route = SimpleNamespace(name=runtime["provider"], requested="codex-studio", wire="chat_completions")
    _named_turn(agent_route, url, key=runtime["api_key"])
    assert wire.sent == [("100.112.250.39", "/v1/chat/completions")] and set(wire.values) == {own_key or "no-key-required"}


# ── An admitted address outlives the affinity reset (Prism 7cbf1988f6f9) ────────────────────────

@pytest.mark.parametrize("lane", ["openai-elr"], indirect=True)
def test_an_admitted_address_survives_the_affinity_reset(lane, peers, monkeypatch):
    """openai-elr is registered on :18829; its relay on another port is known only by the admission."""
    unnamed = SimpleNamespace(name="custom", requested="custom", wire=lane.wire)
    url = peers.base + "/v1"
    assert rh.require_loopback_lane(url) == ""
    assert rh.require_loopback_lane(url, "openai-elr") == "openai-elr"
    monkeypatch.setattr(rh, "_AFFINITY_ORIGIN_TTL_S", 0.0)
    rh.reset_affinity_relay_origins()
    _named_turn(unnamed, url)
    assert (peers.proxy, len(peers.relay)) == ([], 1)
