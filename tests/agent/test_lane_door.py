"""agent/fork_ext/lane_door.py: what every side path of a relay lane builds its transport with (t_2ec276a6).

Real sockets throughout: a relay, a proxy every proxy variable names, and a third server a redirect points to. The
question is always which of them got the caller key.
"""
from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from agent.fork_ext import lane_door, loopback_transport
from agent.fork_ext import relay_headers as rh

KEY = "caller-key-for-tests-0001"
OWN_KEY = "own-server-key-for-tests-0002"
OFF_HOST = "https://relay.example/v1"
VENDOR = "http://vendor.example/v1"   # plain http: ``net.proxy`` sees the path and the credential
VENDOR_WINDOW = 777_000
LANE = "claude-bpr"
BEARER = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture(autouse=True)
def no_admissions(monkeypatch):
    from agent import model_metadata
    from hermes_cli import models

    monkeypatch.setattr(rh, "_loopback_lane_origins", {})
    monkeypatch.setattr(models, "_probe_neg_cache", {})
    # an endpoint's answer kept from an earlier test would hide a probe this one must see
    for cache in ("_endpoint_model_metadata_cache", "_endpoint_model_metadata_cache_time", "_endpoint_probe_path_cache",
                  "_endpoint_blackhole_cache"):
        monkeypatch.setattr(model_metadata, cache, {})


@pytest.fixture
def net(monkeypatch):
    """``relay`` / ``proxy`` / ``elsewhere``: the ``(path, credential)`` each server was sent. ``redirect``: the relay
    answers 307 to ``elsewhere``."""
    seen = SimpleNamespace(relay=[], proxy=[], elsewhere=[], redirect=False)
    servers = {}

    def serve(name):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _answer(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                getattr(seen, name).append(
                    (self.path, self.headers.get("authorization") or self.headers.get("x-api-key") or ""))
                redirect = name == "relay" and seen.redirect
                body = json.dumps({"data": [{"id": "lane-model", "embedding": [1.0], "context_length": VENDOR_WINDOW}],
                                   "models": [{"name": "lane-model"}]}).encode()
                self.send_response(307 if redirect else 200)
                if redirect:
                    self.send_header("Location", f"http://127.0.0.1:{servers['elsewhere'].server_port}{self.path}")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_CONNECT = _answer

        servers[name] = server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    for name in ("relay", "proxy", "elsewhere"):
        serve(name)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        for spelling in (name, name.lower()):
            monkeypatch.setenv(spelling, f"http://127.0.0.1:{servers['proxy'].server_port}")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    seen.port, seen.proxy_port = servers["relay"].server_port, servers["proxy"].server_port
    seen.url = f"http://127.0.0.1:{seen.port}/v1"
    yield seen
    for server in servers.values():
        server.shutdown()
        server.server_close()


@pytest.fixture
def own_registry(monkeypatch):
    """A test that replaces ``providers.list_providers`` has the auth registry and the picker mirror its stand-ins. The
    mirrored id outlived the test: the registry then hid a row of that name as another home's (t_4d9b1fb6)."""
    from tests.provider_generation import keep_generation
    from hermes_cli import auth_plugin_providers as mirror

    keep_generation(monkeypatch)
    monkeypatch.setattr(mirror, "PLUGIN_MIRRORED_PROVIDERS", set(mirror.PLUGIN_MIRRORED_PROVIDERS))


def _config(**config):
    from hermes_cli.config import save_config

    save_config(config)


# ── One sender per HTTP stack ───────────────────────────────────────────────────────────────────

def _urllib(url, provider=LANE):
    with lane_door.urlopen(urllib.request.Request(url, headers=BEARER), provider, timeout=5) as response:
        return response.status


def _httpx_get(url, provider=LANE):
    return lane_door.get(url, provider, headers=BEARER, timeout=5, follow_redirects=True).status_code


def _httpx_post(url, provider=LANE):
    return lane_door.post(url, provider, headers=BEARER, json={}, timeout=5).status_code


def _httpx_client(url, provider=LANE):
    with lane_door.http_client(url, provider, timeout=5, follow_redirects=True) as client:
        return client.get(url, headers=BEARER).status_code


def _httpx_async(url, provider=LANE):
    async def send():
        async with lane_door.http_client(url, provider, async_mode=True, timeout=5, trust_env=True) as client:
            return (await client.get(url, headers=BEARER)).status_code
    return asyncio.run(send())


def _sdk(url, provider=LANE):
    import openai

    client = lane_door.sdk_client(openai.OpenAI, provider, api_key=KEY, base_url=url.removesuffix("/models"),
                                  max_retries=0, http_client=lane_door.openai_http_client(url, provider))
    return len(client.models.list().data) and 200


every_sender = pytest.mark.parametrize("send", [_urllib, _httpx_get, _httpx_post, _httpx_client, _httpx_async, _sdk])


@every_sender
# the last is loopback to the guard, but not to every Python's urllib proxy bypass (Prism a70650df9e84)
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::ffff:127.0.0.1]"])
def test_a_lanes_request_goes_to_the_relay_and_never_to_the_proxy(send, host, net):
    assert send(f"http://{host}:{net.port}/v1/models") == 200
    assert net.relay == [("/v1/models", f"Bearer {KEY}")] and net.proxy == []


@every_sender
def test_a_lanes_redirect_is_not_followed(send, net):
    net.redirect = True
    try:
        assert send(net.url + "/models") == 307
    except Exception as exc:
        assert getattr(exc, "code", None) == 307 or "307" in str(exc), repr(exc)
    assert len(net.relay) == 1 and net.elsewhere == [] and net.proxy == []


@every_sender
def test_a_lane_off_this_machine_is_refused_before_anything_is_built(send, net):
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        send(OFF_HOST + "/models")
    assert net.proxy == []


@pytest.mark.parametrize("send", [_urllib, _httpx_get])
def test_localhost_is_dialed_not_looked_up(send, net, monkeypatch):
    """A hosts file or a DNS server may answer ``localhost`` with another machine (Prism 7c5747a150e5)."""
    import socket

    real = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        assert host not in ("localhost", b"localhost"), "localhost was looked up"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    assert send(f"http://localhost:{net.port}/v1/models") == 200


def test_an_installed_opener_never_sees_a_lanes_request(net, monkeypatch):
    seen = []

    class Spy(urllib.request.BaseHandler):
        def http_request(self, request):
            seen.append(request.full_url)
            return request

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(Spy()))
    assert _urllib(net.url + "/models") == 200
    assert seen == []


def test_every_other_route_keeps_its_ordinary_client(net, monkeypatch):
    """The proxy and redirect policy of a route that is no lane is not this module's business."""
    assert _httpx_get("http://lan-server.example/v1/models", "lan-relay") == 200
    assert net.proxy == [("http://lan-server.example/v1/models", f"Bearer {KEY}")]
    net.redirect = True
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    assert _httpx_get(net.url + "/models", "lan-relay") == 200 and len(net.elsewhere) == 1
    client = lane_door.http_client(net.url, "lan-relay", timeout=5)
    assert type(client) is httpx.Client and not loopback_transport.is_pinned(client)
    client.close()


def test_an_sdk_client_of_a_lane_without_the_doors_transport_is_refused(net):
    """The run-time half of the lint: an SDK's own default client honours the proxy variables."""
    import openai

    for kwargs in ({}, {"http_client": httpx.Client()}):
        with pytest.raises(RuntimeError, match="not built for the relay"):
            lane_door.sdk_client(openai.OpenAI, LANE, api_key=KEY, base_url=net.url, **kwargs)
    assert lane_door.sdk_client(openai.OpenAI, "lan-relay", api_key=OWN_KEY, base_url=net.url)


@pytest.mark.parametrize("identity", [(LANE,), (None, LANE)])
def test_an_sdk_client_of_a_lane_without_a_url_is_refused(monkeypatch, identity):
    """The SDK would send the key to its variable's address or the vendor's own (Prism c23f85bf919e)."""
    import anthropic
    import openai

    for variable in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"):
        monkeypatch.setenv(variable, OFF_HOST)
    for sdk_class in (openai.OpenAI, openai.AsyncOpenAI, anthropic.Anthropic):
        for url in ({}, {"base_url": None}, {"base_url": ""}):
            with pytest.raises(lane_door.LoopbackLaneRefused):
                lane_door.sdk_client(sdk_class, *identity, api_key=KEY, **url)
    assert lane_door.sdk_client(openai.OpenAI, "openai", api_key=OWN_KEY)


@pytest.mark.parametrize("async_mode", [False, True])
def test_no_argument_or_request_option_lifts_the_doors_policy(async_mode, net):
    """An explicit proxy (Prism 78501591089c) or a per-request redirect (22cf62a780a5) is the caller's, not the lane's."""
    proxy = httpx.HTTPTransport(proxy="http://127.0.0.1:9") if not async_mode else None
    client = lane_door.http_client(net.url, LANE, async_mode=async_mode, timeout=5, transport=proxy,
                                   proxy=f"http://127.0.0.1:{net.proxy_port}", mounts={"http://": proxy})
    net.redirect = True

    async def send():
        async with client:
            await client.post(net.url + "/models", headers=BEARER, json={}, follow_redirects=True)

    with pytest.raises(httpx.TooManyRedirects):
        if async_mode:
            asyncio.run(send())
        else:
            client.post(net.url + "/models", headers=BEARER, json={}, follow_redirects=True)
    assert len(net.relay) == 1 and net.elsewhere == [] and net.proxy == []


@pytest.mark.parametrize("url", [None, ""])
def test_a_route_named_by_its_scope_alone_is_refused_without_a_url(url):
    """The auxiliary client passes no name, only the scope's (Prism 64d618e36e83)."""
    import openai

    with rh.naming_route(LANE, base_url="http://127.0.0.1:8765/v1"):
        with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
            lane_door.sdk_client(openai.OpenAI, api_key=KEY, base_url=url)
        assert rh.require_loopback_lane("https://openrouter.ai/api/v1") == ""   # a public catalog is still not the lane


# ── The side paths, through the code a user runs ────────────────────────────────────────────────

def _probe_models(url):
    from hermes_cli.models import probe_api_models

    with rh.naming_route(LANE, base_url=url):
        return probe_api_models(KEY, url)["models"]


def _profile_listing(url):
    from providers.base import ProviderProfile

    return ProviderProfile(name=LANE, auth_type="api_key", base_url=url).fetch_models(api_key=KEY, base_url=url)


def _anthropic_listing(url):
    import providers

    with rh.naming_route(LANE, base_url=url):
        return providers.get_provider_profile("anthropic").fetch_models(api_key=KEY, base_url=url)


def _azure_detection(url):
    from hermes_cli.azure_detect import _http_get_json

    with rh.naming_route(LANE, base_url=url):
        return _http_get_json(url + "/models", KEY)[1]


def _ollama_probe(url):
    from hermes_cli import models_local

    models_local._OLLAMA_LOCAL_MODELS_CACHE.clear()
    models_local._OLLAMA_LOCAL_PROBE_FAILURE_CACHE.clear()
    with rh.naming_route(LANE, base_url=url):
        return models_local.probe_ollama_local_models(url, headers=BEARER)


every_probe = pytest.mark.parametrize("probe", [
    _probe_models, _profile_listing, _anthropic_listing, _azure_detection, _ollama_probe])


@every_probe
@pytest.mark.parametrize("host", ["127.0.0.1", "[::ffff:127.0.0.1]"])
def test_a_probe_of_a_lane_reaches_only_its_relay(probe, host, net):
    assert probe(f"http://{host}:{net.port}/v1")
    assert net.proxy == [] and net.relay and all(KEY in credential for _, credential in net.relay)


@every_probe
def test_a_probe_of_a_lane_does_not_follow_a_redirect(probe, net):
    net.redirect = True
    assert not probe(net.url)
    assert net.relay and net.elsewhere == [] and net.proxy == []


@every_probe
def test_a_probe_of_a_lane_off_this_machine_sends_nothing(probe, net):
    try:
        assert not probe(OFF_HOST)
    except lane_door.LoopbackLaneRefused:
        pass
    assert net.proxy == []


@pytest.mark.parametrize("base,sent", [("http://127.0.0.1:{port}/v1", True), ("http://localhost:{port}/v1", True),
                                       ("https://relay.example/v1", False)])
def test_mem0s_duplicate_check_embeds_at_the_door_directly(base, sent, net, monkeypatch):
    from plugins.memory.mem0.dedup_embed import dedup_embed

    monkeypatch.setenv("OPENAI_ELR_BASE_URL", base.format(port=net.port))
    monkeypatch.setenv("OPENAI_ELR_KEY", KEY)
    assert dedup_embed({}, ["a"]) == ([[1.0]] if sent else None)
    assert net.relay == ([("/c/dedup/v1/embeddings", f"Bearer {KEY}")] if sent else []) and net.proxy == []


@pytest.mark.parametrize("wire", ["chat_completions", "codex_responses", "anthropic_messages"])
@pytest.mark.parametrize("asked", ["My Relay", "custom:my-relay", LANE])
def test_an_auxiliary_client_picked_by_display_name_is_the_lanes(asked, wire, net):
    """Prism f3108b9f8524, on the auxiliary route: the entry that matched decides, not the caller's spelling."""
    from agent.auxiliary_client import resolve_provider_client

    def entry(url):
        _config(providers={LANE: {"name": "My Relay", "base_url": url, "api_key": KEY, "api_mode": wire}})

    entry(OFF_HOST)
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        resolve_provider_client(asked, "m")
    entry(net.url)
    client, _model = resolve_provider_client(asked, "m")
    real = getattr(client, "_real_client", client)
    assert loopback_transport.is_pinned(real._client)
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):   # a task's own base_url under the entry's key
        resolve_provider_client(asked, "m", explicit_base_url="http://192.168.1.20:9000/v1")
    assert net.proxy == []


def test_a_bare_custom_auxiliary_route_with_the_lanes_key_is_the_lanes(net):
    from agent.auxiliary_client import resolve_provider_client

    _config(providers={LANE: {"name": "My Relay", "base_url": net.url, "api_key": KEY}})
    main = {"provider": "custom", "requested_provider": "my relay", "base_url": OFF_HOST, "api_key": KEY, "model": "m"}
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        resolve_provider_client("custom", "m", main_runtime=main)


def test_the_lanes_key_marks_an_unnamed_main_route_and_a_fallbacks_own_key_does_not(net):
    """The agent keeps the name it was first asked for; whose key it holds now tells a fallback from the lane."""
    from agent.agent_runtime_helpers import create_openai_client
    from run_agent import AIAgent

    _config(providers={LANE: {"name": "My Relay", "base_url": net.url, "api_key": KEY}})
    agent = SimpleNamespace(provider="custom", requested_provider="my relay", _client_log_context=lambda: "",
                            _build_keepalive_http_client=AIAgent._build_keepalive_http_client)

    def build(key):
        return create_openai_client(agent, {"api_key": key, "base_url": OFF_HOST}, reason="t", shared=False)

    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        build(KEY)
    assert str(build(OWN_KEY).base_url).startswith(OFF_HOST)


@pytest.mark.parametrize("url,asked", [("http://192.168.1.20:11434/v1", False), ("http://127.0.0.1:11434/v1", True)])
def test_the_acp_pickers_ollama_check_is_guarded_too(url, asked, monkeypatch):
    """On Ollama's port the check itself sends the entry's own headers (Prism 4941aa1dab91)."""
    pytest.importorskip("acp")
    from acp_adapter.model_catalog import _named_custom_provider_catalogs
    from hermes_cli import models_local, urllib_security

    opened = []

    def record(request, **_kwargs):
        opened.append((request.full_url, request.get_header("X-relay-auth")))
        raise OSError("recorded, not sent")

    monkeypatch.setattr(urllib_security, "open_credentialed_url", record)
    monkeypatch.setattr(loopback_transport, "loopback_opener", lambda *_a: SimpleNamespace(open=record))
    monkeypatch.setattr(models_local, "_OLLAMA_LOCAL_PROBE_FAILURE_CACHE", {})
    # the neighbour at the same address is no lane: only the entry's name tells them apart
    _config(providers={LANE: {"base_url": url, "extra_headers": {"X-Relay-Auth": KEY}},
                       "lan-relay": {"base_url": url, "extra_headers": {"X-Relay-Auth": OWN_KEY}}})
    _named_custom_provider_catalogs()
    sent = {credential for _url, credential in opened}
    assert OWN_KEY in sent and (KEY in sent) is asked, opened


def test_the_doctor_knows_a_lane_by_its_display_name(net, monkeypatch, own_registry):
    """Prism ca4752c251f5: a row carries the profile's display name."""
    from providers.base import ProviderProfile
    from hermes_cli import doctor_connectivity as doctor

    monkeypatch.setenv("CLAUDE_BPP_KEY", KEY)
    monkeypatch.setenv("CLAUDE_BPP_BASE_URL", OFF_HOST)
    profile = ProviderProfile(name=LANE, display_name="My Relay", auth_type="api_key", base_url=net.url,
                              env_vars=("CLAUDE_BPP_KEY", "CLAUDE_BPP_BASE_URL"))
    monkeypatch.setattr("providers.list_providers", lambda: [profile])
    (row,) = [r for r in doctor._build_apikey_providers_list() if r[0] == "My Relay"]
    assert LANE in str(doctor._probe_apikey_provider(*row).lines)
    monkeypatch.setenv("CLAUDE_BPP_BASE_URL", net.url)
    doctor._probe_apikey_provider(*row)
    assert net.proxy == [] and net.relay


@pytest.mark.parametrize("lane_first", [True, False])
def test_the_doctor_tells_two_providers_with_one_label_apart(lane_first, net, monkeypatch, own_registry):
    """Prism af41b48afe5e: the first profile with the label named both rows, so a lane's key could leave as another's."""
    from providers.base import ProviderProfile
    from hermes_cli import doctor_connectivity as doctor

    def profile(name, prefix, key):
        monkeypatch.setenv(f"{prefix}_KEY", key)
        monkeypatch.setenv(f"{prefix}_BASE_URL", VENDOR)
        return ProviderProfile(name=name, display_name="Same Label", auth_type="api_key", base_url=net.url,
                               env_vars=(f"{prefix}_KEY", f"{prefix}_BASE_URL"))

    profiles = [profile(LANE, "CLAUDE_BPP", KEY), profile("vendor-z", "VENDOR_Z", OWN_KEY)]
    monkeypatch.setattr("providers.list_providers", lambda: profiles if lane_first else profiles[::-1])
    rows = {r[1][0]: r for r in doctor._build_apikey_providers_list() if r[0] == "Same Label"}
    assert "serves only a relay" in str(doctor._probe_apikey_provider(*rows["CLAUDE_BPP_KEY"]).lines)
    assert net.proxy == []
    assert not doctor._probe_apikey_provider(*rows["VENDOR_Z_KEY"]).issues
    assert net.proxy == [(f"{VENDOR}/models", f"Bearer {OWN_KEY}")]
    refused = doctor._probe_apikey_provider(*rows["VENDOR_Z_KEY"][:5])   # a row without the id: whose key is it?
    assert LANE in str(refused.lines) and "vendor-z" in str(refused.lines) and refused.issues
    assert len(net.proxy) == 1 and net.relay == []


# ── An unnamed fallback still carries the lane it was first asked for (t_4d9b1fb6) ──────────────

def _fallback_runtime(url, key):
    _config(providers={LANE: {"base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}})
    return {"provider": "custom", "requested_provider": LANE, "base_url": url, "api_key": key, "model": "m"}


@pytest.mark.parametrize("asked", ["custom", "auto"])
@pytest.mark.parametrize("async_mode", [False, True])
def test_an_auxiliary_call_at_another_vendor_is_not_the_lanes(asked, async_mode, net):
    from agent.auxiliary_client import resolve_provider_client

    client, _model = resolve_provider_client(asked, "m", async_mode, main_runtime=_fallback_runtime(VENDOR, OWN_KEY))
    sent = client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
    if async_mode:
        async def wait():
            await sent
        asyncio.run(wait())
    assert net.proxy == [(f"{VENDOR}/chat/completions", f"Bearer {OWN_KEY}")] and net.relay == []


def _context_window(url, key):
    from agent.model_metadata import get_model_context_length

    _fallback_runtime(url, key)
    return get_model_context_length("lane-model", base_url=url, api_key=key, provider="custom", requested_provider=LANE)


def test_the_context_window_at_another_vendor_is_asked_there(net):
    assert _context_window(VENDOR, OWN_KEY) == VENDOR_WINDOW
    assert net.proxy and {credential for _, credential in net.proxy} == {f"Bearer {OWN_KEY}"}


def test_the_lanes_key_or_address_still_makes_such_a_route_the_lanes(net):
    from agent.auxiliary_client import resolve_provider_client

    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        resolve_provider_client("custom", "m", main_runtime=_fallback_runtime(VENDOR, KEY))
    _context_window(VENDOR, KEY)
    assert KEY not in str(net.proxy)
    _config(providers={LANE: {"base_url": VENDOR, "api_key": KEY}})
    with rh.naming_route("custom", LANE, VENDOR, api_key=OWN_KEY):
        with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
            rh.require_loopback_lane(VENDOR)


@pytest.mark.parametrize("slot", [LANE, f"custom:{LANE}"])
def test_a_key_only_the_lanes_pool_holds_stays_here(slot, net):
    """Prism 0316757d592b: ``hermes auth add`` keeps the caller key in auth.json, not in config.yaml or a variable."""
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli.auth import write_credential_pool

    pooled = "pooled-key-for-tests-0003"
    write_credential_pool(slot, [{"id": "p1", "label": "p1", "auth_type": "api_key", "priority": 0, "source": "manual",
                                  "access_token": pooled}])
    _context_window(VENDOR, pooled)
    assert net.proxy == []
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        resolve_provider_client("custom", "m", main_runtime=_fallback_runtime(VENDOR, pooled))
    assert net.proxy == []
    assert _context_window(VENDOR, OWN_KEY) == VENDOR_WINDOW   # another key at the same vendor is still not the lane's


def test_the_lanes_entry_key_stays_here_when_an_old_alias_was_asked_for(net, own_registry):
    """Prism 511948be9f46: ``claude-bpp`` is claude-bpr, whose ``providers:`` entry holds the key under its own name."""
    from agent.model_metadata import get_model_context_length
    from providers import register_provider
    from providers.base import ProviderProfile

    alias = "claude-bpp"
    register_provider(ProviderProfile(name=LANE, aliases=(alias,), auth_type="api_key", base_url=net.url))
    assert rh._named_route(alias)[0] == LANE
    _fallback_runtime(VENDOR, KEY)   # writes the entry
    get_model_context_length("lane-model", base_url=VENDOR, api_key=KEY, provider="custom", requested_provider=alias)
    assert net.proxy == []
    with rh.naming_route("custom", alias, VENDOR, api_key=OWN_KEY):
        assert rh.require_loopback_lane(VENDOR) == ""   # another vendor's key is still not the lane's


@pytest.mark.parametrize("config", [
    {"providers": {f"custom:{LANE}": {"base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}}},
    {"providers": {f"custom:{LANE}": {"base_url": "http://127.0.0.1:18811/v1", "key_env": "MY_RELAY_KEY"}}},
    {"providers": {f"custom:{LANE}": {"baseUrl": "http://127.0.0.1:18811/v1", "apiKey": KEY}}},
    {"custom_providers": [{"name": LANE, "base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}]},
    {"model": {"provider": LANE, "base_url": "http://127.0.0.1:18811/v1", "api_key": KEY}},
], ids=["custom-prefix", "key-env", "camel-case", "listed", "model-block"])
def test_the_lanes_key_is_read_from_the_entry_that_names_it(config, net, own_registry, monkeypatch):
    """Prism 4febdf2549f6: the entry's name was found, then its key looked up under a spelling that selects no entry."""
    from agent.model_metadata import get_model_context_length
    from providers import register_provider
    from providers.base import ProviderProfile
    from hermes_cli.auth_plugin_providers import sync_plugin_provider_registry
    from hermes_cli.runtime_provider_custom import _shadowed_by_builtin

    monkeypatch.setenv("MY_RELAY_KEY", KEY)
    register_provider(ProviderProfile(name=LANE, aliases=("claude-bpp",), auth_type="api_key", base_url=net.url,
                                      env_vars=("CLAUDE_BPR_KEY", "CLAUDE_BPR_BASE_URL")))
    sync_plugin_provider_registry()
    assert _shadowed_by_builtin(LANE)   # as on a gateway: the bare name selects only an entry with that exact key
    _config(**config)
    get_model_context_length("lane-model", base_url=VENDOR, api_key=KEY, provider="custom", requested_provider="claude-bpp")
    assert net.proxy == []
    with rh.naming_route("custom", "claude-bpp", VENDOR, api_key=OWN_KEY):
        assert rh.require_loopback_lane(VENDOR) == ""


@pytest.mark.parametrize("lane", [LANE, "gemini-elr"])
@pytest.mark.parametrize("asked", ["custom", "auto"])
def test_an_auxiliary_route_with_a_pooled_key_stays_here_without_a_config_entry(asked, lane, net):
    """Prism 2729d0abf985: with no entry the header lookup answers ``custom``, which hid the lane first asked for."""
    from agent.auxiliary_client import resolve_provider_client
    from hermes_cli.auth import write_credential_pool

    pooled = "pooled-key-for-tests-0003"
    write_credential_pool(lane, [{"id": "p1", "label": "p1", "auth_type": "api_key", "priority": 0, "source": "manual",
                                  "access_token": pooled}])
    runtime = {"provider": "custom", "requested_provider": lane, "base_url": VENDOR, "model": "m"}
    with pytest.raises(lane_door.LoopbackLaneRefused, match=lane):
        resolve_provider_client(asked, "m", main_runtime={**runtime, "api_key": pooled})
    assert net.proxy == []
    assert resolve_provider_client(asked, "m", main_runtime={**runtime, "api_key": OWN_KEY})[0]   # the vendor's own key


# ── The main turn asks the pool too (t_fbab8ff7) ────────────────────────────────────────────────

POOLED = "pooled-key-for-tests-0003"


@pytest.fixture
def main_turn(net, monkeypatch):
    """``build(url, key)``: the client of a main turn on a ``custom`` route that was first asked for the lane, whose key
    only the pool holds. ``reads``: one item per read of the pool."""
    from agent.agent_runtime_helpers import create_openai_client
    from hermes_cli import auth
    from run_agent import AIAgent

    def build(url, key, slot=LANE):
        auth.write_credential_pool(slot, [{"id": "p1", "label": "p1", "auth_type": "api_key", "priority": 0,
                                           "source": "manual", "access_token": POOLED}])
        reads.clear()
        agent = SimpleNamespace(provider="custom", requested_provider=LANE, _client_log_context=lambda: "",
                                _build_keepalive_http_client=AIAgent._build_keepalive_http_client)
        return create_openai_client(agent, {"api_key": key, "base_url": url}, reason="t", shared=False)

    reads, read = [], auth.read_credential_pool
    monkeypatch.setattr(auth, "read_credential_pool", lambda *a: reads.append(a) or read(*a))
    return SimpleNamespace(build=build, reads=reads)


def _say_hi(client):
    client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])


@pytest.mark.parametrize("slot", [LANE, f"custom:{LANE}"])
def test_a_main_turn_never_sends_a_pooled_lane_key_to_another_vendor(slot, net, main_turn):
    from agent.anthropic_adapter import build_anthropic_client

    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        _say_hi(main_turn.build(VENDOR, POOLED, slot))
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):   # the Messages wire's client has the same guard
        build_anthropic_client(POOLED, VENDOR, provider="custom", requested_provider=LANE)
    assert net.proxy == []
    _say_hi(main_turn.build(VENDOR, OWN_KEY, slot))   # a fallback with the vendor's own key still runs
    assert net.proxy == [(f"{VENDOR}/chat/completions", f"Bearer {OWN_KEY}")]


def test_a_main_turn_at_the_lanes_own_address_never_reads_the_pool(net, main_turn):
    _config(model={"provider": LANE, "base_url": net.url})
    client = main_turn.build(net.url, POOLED)
    assert loopback_transport.is_pinned(client._client) and main_turn.reads == []
    _say_hi(client)
    assert net.relay == [("/v1/chat/completions", f"Bearer {POOLED}")] and net.proxy == []


def test_a_pooled_lane_key_at_an_unlisted_local_address_skips_the_proxy(net, main_turn):
    """Nothing names this port as a lane's: only the key does. An ordinary client would hand it to the proxy."""
    _say_hi(main_turn.build(net.url, POOLED))
    assert net.relay == [("/v1/chat/completions", f"Bearer {POOLED}")] and net.proxy == []
    main_turn.build(net.url, POOLED)
    assert main_turn.reads == []   # admitted by the first call


def test_a_pool_that_cannot_be_read_counts_as_the_lanes_on_a_main_turn(net, main_turn, monkeypatch):
    from hermes_cli import auth

    def unreadable(*_a):
        raise OSError("too many open files")

    monkeypatch.setattr(auth, "read_credential_pool", unreadable)
    with pytest.raises(lane_door.LoopbackLaneRefused, match=LANE):
        main_turn.build(VENDOR, OWN_KEY)
    _config(model={"provider": LANE, "base_url": net.url})
    assert main_turn.build(net.url, POOLED)   # the lane's own turn does not depend on the file
