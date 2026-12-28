"""Tests for the self-hosted Mem0 direct-REST backend."""

import io
import json
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from email.message import Message
from urllib.parse import parse_qs, urlparse

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider


class _HTTPResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        if self._payload is None:
            return b""
        return json.dumps(self._payload).encode("utf-8")


def _header(request, name):
    name = name.lower()
    for key, value in request.header_items():
        if key.lower() == name:
            return value
    return None


def _json_body(request):
    if not request.data:
        return None
    return json.loads(request.data.decode("utf-8"))


def _install_exploding_memory_client(monkeypatch):
    # Patch MemoryClient ON the real mem0 module rather than replacing sys.modules["mem0"]
    # with a fake ModuleType. Replacing the whole module deletes the real one (and its
    # submodules) on monkeypatch revert when absent, polluting other tests that import mem0
    # (caused order-dependent hindsight failures under pytest-randomly). setattr on the real
    # module is reverted cleanly and leaves the module graph intact.
    # mem0 is an OPTIONAL runtime dependency (the provider imports it lazily;
    # it's not in pyproject/requirements). Skip — don't fail — when it's absent,
    # e.g. on CI runners without the optional package installed.
    _real_mem0 = pytest.importorskip("mem0")

    class ExplodingMemoryClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("MemoryClient must not be constructed for MEM0_HOST")

    monkeypatch.setattr(_real_mem0, "MemoryClient", ExplodingMemoryClient)


def _selfhost_provider(monkeypatch, tmp_path, *, destructive=False):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "daedalus")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    monkeypatch.setenv("MEM0_DESTRUCTIVE_TOOLS", "true" if destructive else "false")
    provider = Mem0MemoryProvider()
    provider.initialize("test-session")
    return provider


def test_selfhost_tools_use_direct_rest_with_api_key_and_response_mapping(monkeypatch, tmp_path):
    _install_exploding_memory_client(monkeypatch)
    calls = []

    def fake_urlopen(request, timeout=0, context=None):
        parsed = urlparse(request.full_url)
        call = {
            "method": request.get_method(),
            "path": parsed.path,
            "query": parse_qs(parsed.query),
            "headers": {k.lower(): v for k, v in request.header_items()},
            "api_key": _header(request, "X-API-Key"),
            "body": _json_body(request),
            "timeout": timeout,
        }
        calls.append(call)
        if call["method"] == "POST" and call["path"] == "/memories":
            return _HTTPResponse({"results": [{"id": "m-add", "memory": "stored fact"}]})
        if call["method"] == "POST" and call["path"] == "/search":
            return _HTTPResponse({"results": [{"id": "m-search", "memory": "matched fact", "score": 0.87}]})
        if call["method"] == "GET" and call["path"] == "/memories":
            return _HTTPResponse({"results": [{"id": "m-profile", "memory": "profile fact"}]})
        raise AssertionError(f"unexpected HTTP call: {call}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = _selfhost_provider(monkeypatch, tmp_path)

    conclude = json.loads(provider.handle_tool_call("memory_conclude", {"conclusion": "store this"}))
    search = json.loads(provider.handle_tool_call("memory_search", {"query": "needle", "top_k": 3}))
    profile = json.loads(provider.handle_tool_call("memory_profile", {}))

    assert conclude == {"result": "Fact stored."}
    assert search == {"results": [{"id": "m-search", "memory": "matched fact", "score": 0.87}], "count": 1}
    assert profile == {"result": "profile fact", "count": 1}

    assert [(c["method"], c["path"]) for c in calls] == [
        ("POST", "/memories"),
        ("POST", "/search"),
        ("GET", "/memories"),
    ]
    assert all(c["api_key"] == "admin-key" for c in calls)

    add_call, search_call, profile_call = calls
    assert add_call["body"]["messages"] == [{"role": "user", "content": "store this"}]
    assert add_call["body"]["user_id"] == "ace"
    assert add_call["body"]["agent_id"] == "daedalus"
    assert search_call["body"]["query"] == "needle"
    assert search_call["body"]["user_id"] == "ace"
    # search is a READ -> user-scoped only, no agent_id
    assert "agent_id" not in search_call["body"]
    # memory_profile -> get_all (READ) -> user-scoped only, no agent_id
    assert profile_call["query"] == {"user_id": ["ace"]}


def test_selfhost_delete_uses_rest_delete_after_read_before_destroy(monkeypatch, tmp_path):
    _install_exploding_memory_client(monkeypatch)
    calls = []

    def fake_urlopen(request, timeout=0, context=None):
        parsed = urlparse(request.full_url)
        call = {
            "method": request.get_method(),
            "path": parsed.path,
            "api_key": _header(request, "X-API-Key"),
            "body": _json_body(request),
        }
        calls.append(call)
        if call["method"] == "GET" and call["path"] == "/memories/m-delete":
            return _HTTPResponse({"id": "m-delete", "memory": "doomed", "metadata": {}})
        if call["method"] == "DELETE" and call["path"] == "/memories/m-delete":
            return _HTTPResponse({"id": "m-delete"})
        raise AssertionError(f"unexpected HTTP call: {call}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = _selfhost_provider(monkeypatch, tmp_path, destructive=True)

    result = json.loads(provider.handle_tool_call("memory_delete", {"memory_id": "m-delete"}))

    assert result["deleted"] == 1
    assert result["results"] == [{"id": "m-delete", "outcome": "deleted", "was": "doomed"}]
    assert [(c["method"], c["path"]) for c in calls] == [
        ("GET", "/memories/m-delete"),
        ("DELETE", "/memories/m-delete"),
    ]
    assert all(c["api_key"] == "admin-key" for c in calls)


@pytest.mark.parametrize("host_value", [None, "", "   "])
def test_unset_or_blank_host_uses_existing_memoryclient_path(monkeypatch, tmp_path, host_value):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_API_KEY", "cloud-key")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    if host_value is None:
        monkeypatch.delenv("MEM0_HOST", raising=False)
    else:
        monkeypatch.setenv("MEM0_HOST", host_value)

    constructed = []
    # mem0 is an OPTIONAL runtime dependency (imported lazily by the provider);
    # skip rather than fail when it isn't installed (e.g. clean CI runners).
    _real_mem0 = pytest.importorskip("mem0")

    class FakeMemoryClient:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

    # setattr on the real module (reverted cleanly) instead of replacing sys.modules["mem0"]
    # — the whole-module swap pollutes other tests under random ordering (see helper above).
    monkeypatch.setattr(_real_mem0, "MemoryClient", FakeMemoryClient)

    # Capture the bounded-client limits the fallback passes, without poking httpx internals.
    captured_limits = {}
    try:
        import httpx
        has_httpx = True
        _RealClient = httpx.Client

        class _CapturingClient(_RealClient):
            def __init__(self, *args, **kw):
                limits = kw.get("limits")
                if limits is not None:
                    captured_limits["max_connections"] = limits.max_connections
                    captured_limits["max_keepalive_connections"] = limits.max_keepalive_connections
                    captured_limits["keepalive_expiry"] = limits.keepalive_expiry
                super().__init__(*args, **kw)

        monkeypatch.setattr(httpx, "Client", _CapturingClient)
    except ImportError:
        has_httpx = False

    provider = Mem0MemoryProvider()
    provider.initialize("test-session")
    provider._get_client()

    # Exactly one MemoryClient constructed, always with the api_key.
    assert len(constructed) == 1
    assert constructed[0].get("api_key") == "cloud-key"
    # When httpx is importable the cloud fallback must hand the SDK a *bounded*
    # client (limits + keepalive_expiry) so idle keepalive sockets don't rot into
    # CLOSE_WAIT and leak fds in a long-lived gateway (HANDOFF-fd-leak-client-pool.md).
    if has_httpx:
        assert "client" in constructed[0], "cloud fallback must pass a bounded httpx.Client"
        assert captured_limits == {
            "max_connections": 10,
            "max_keepalive_connections": 5,
            "keepalive_expiry": 30.0,
        }
    else:
        # No httpx -> graceful degradation to the default (unbounded) client.
        assert "client" not in constructed[0]


def test_mem0_json_overrides_selfhost_env_config(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://env-host")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "env-key")
    monkeypatch.setenv("MEM0_USER_ID", "env-user")
    monkeypatch.setenv("MEM0_AGENT_ID", "env-agent")
    (tmp_path / "mem0.json").write_text(json.dumps({
        "host": "http://file-host/",
        "admin_api_key": "file-key",
        "user_id": "file-user",
        "agent_id": "file-agent",
    }))

    def fake_urlopen(request, timeout=0, context=None):
        parsed = urlparse(request.full_url)
        calls.append({
            "url": request.full_url,
            "netloc": parsed.netloc,
            "api_key": _header(request, "X-API-Key"),
            "body": _json_body(request),
        })
        return _HTTPResponse({"results": [{"id": "m1", "memory": "file scoped", "score": 0.9}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = Mem0MemoryProvider()
    provider.initialize("test-session")

    result = json.loads(provider.handle_tool_call("memory_search", {"query": "scope"}))

    assert result["count"] == 1
    assert calls[0]["netloc"] == "file-host"
    assert calls[0]["api_key"] == "file-key"
    assert calls[0]["body"]["user_id"] == "file-user"
    # search is a READ -> user-scoped only, no agent_id injected
    assert "agent_id" not in calls[0]["body"]


def test_selfhost_401_surfaces_error_and_records_failure_without_fabricated_memory(monkeypatch, tmp_path):
    def fake_urlopen(request, timeout=0, context=None):
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            hdrs=Message(),
            fp=io.BytesIO(b'{"detail":"bad key"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = _selfhost_provider(monkeypatch, tmp_path)

    result = json.loads(provider.handle_tool_call("memory_search", {"query": "needle"}))

    assert "error" in result
    assert "401" in result["error"]
    assert "results" not in result
    assert "No relevant memories found" not in result["error"]
    assert provider._consecutive_failures == 1


def test_search_meta_filtered_coerces_empty_query_to_nonempty():
    """The self-host server rejects an empty/whitespace query with HTTP 400 even when a metadata
    `filters` clause is the real selector (the capture_idem reconcile path). search_meta_filtered
    must send a non-empty placeholder query so a pure metadata-equality lookup works. Regression for
    the live 2026-07-03 auto-capture incident (every drain 400'd on query='')."""
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")
    client = mod._DirectRestMem0Client(host="http://mem0.test", admin_api_key="k", agent_id="apollo", user_id="ace")
    sent = []
    client._request = lambda method, path, *, body=None, params=None: (sent.append(body) or {"results": []})

    for empty in ("", "   ", None):
        client.search_meta_filtered(empty, {"capture_idem": "abc"})
        assert sent[-1]["query"] and sent[-1]["query"].strip(), f"empty query {empty!r} not coerced"
        assert sent[-1]["filters"] == {"capture_idem": "abc"}      # the filter still selects
    # a real query is passed through untouched
    client.search_meta_filtered("real query", {"capture_idem": "abc"})
    assert sent[-1]["query"] == "real query"
    # FAIL-CLOSED: an empty metadata filter is refused (the "." placeholder would broad-search)
    import pytest as _pytest
    for bad in (None, {}):
        with _pytest.raises(ValueError):
            client.search_meta_filtered("", bad)


def test_direct_rest_client_scopes_writes_both_reads_user_only():
    """B3/B4: on a shared multi-agent store, add/search/get_all with NO explicit scope
    must still be constrained to the client's configured user_id AND agent_id —
    never querying or writing globally."""
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")
    client = mod._DirectRestMem0Client(
        host="http://mem0.test", admin_api_key="k", agent_id="daedalus", user_id="ace"
    )
    sent = []

    def _fake_request(method, path, *, body=None, params=None):
        sent.append({"method": method, "path": path, "body": body, "params": params})
        return {"results": []}

    client._request = _fake_request

    # add() (WRITE) with no user_id/agent_id kwargs must inject BOTH (attribution + B4)
    client.add([{"role": "user", "content": "x"}])
    assert sent[-1]["body"]["user_id"] == "ace"
    assert sent[-1]["body"]["agent_id"] == "daedalus"

    # search() (READ) injects user_id ONLY — NOT agent_id. Reads are user-scoped for
    # cross-session recall, and historical memories stored agent-scoped-without-user
    # would be silently dropped by an agent AND-filter (the live-cutover 0-results bug).
    client.search(query="q")
    assert sent[-1]["body"]["user_id"] == "ace"
    assert "agent_id" not in sent[-1]["body"]

    # get_all() (READ) likewise injects user_id ONLY, never agent_id.
    client.get_all()
    assert sent[-1]["params"]["user_id"] == "ace"
    assert "agent_id" not in sent[-1]["params"]

    # an explicit caller READ filter is respected (user override, still no agent injected)
    client.search(query="q", filters={"user_id": "other"})
    assert sent[-1]["body"]["user_id"] == "other"
    assert "agent_id" not in sent[-1]["body"]

    # an explicit agent_id in a READ filter IS honored (caller opted in)
    client.search(query="q", filters={"agent_id": "explicit"})
    assert sent[-1]["body"]["agent_id"] == "explicit"
    assert sent[-1]["body"]["user_id"] == "ace"


def _count_open_fds() -> int:
    """Best-effort open-fd count for THIS process, cross-platform.

    Linux: count /proc/self/fd entries. macOS/BSD: fall back to psutil if present,
    else resource-based proc fd listing via /dev/fd. The soak test asserts a
    *plateau*, so an approximate-but-consistent counter is sufficient.
    """
    import os
    for path in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(path):
            try:
                return len(os.listdir(path))
            except OSError:
                continue
    try:
        import psutil  # type: ignore
        return psutil.Process().num_fds()
    except Exception:
        return -1


def test_direct_rest_client_fd_count_plateaus_under_soak(tmp_path):
    """REAL regression test for HANDOFF-fd-leak-client-pool.md.

    Drive thousands of real add/search calls through the real _DirectRestMem0Client
    (urllib, real sockets) against a real loopback HTTP server in ONE process, and
    assert the open-fd count PLATEAUS rather than growing monotonically. This is the
    end-to-end proof the client doesn't strand sockets — a unit test on pool config
    can't catch a path that leaks fds; only exercising the real socket lifecycle can.

    The direct-REST client uses urllib with a per-call `with urlopen(...)` that closes
    each connection, so it must not accumulate CLOSE_WAIT/idle fds. If a future change
    swaps in a pooled client without bounding it, this test fails.
    """
    import os
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    fd_probe = _count_open_fds()
    if fd_probe < 0:
        pytest.skip("no way to count fds on this platform (no /proc, /dev/fd, or psutil)")

    class _Handler(BaseHTTPRequestHandler):
        def _reply(self):
            body = json.dumps({"results": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            self._reply()

        def do_GET(self):
            self._reply()

        def log_message(self, format, *args):
            pass  # silence

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        from importlib import import_module
        mod = import_module("plugins.memory.mem0")
        client = mod._DirectRestMem0Client(
            host=f"http://127.0.0.1:{port}",
            admin_api_key="k",
            agent_id="daedalus",
            user_id="ace",
        )

        # Warm up so transient import/buffer fds aren't counted as growth.
        for _ in range(50):
            client.add([{"role": "user", "content": "warmup"}])
            client.search(query="warmup")

        baseline = _count_open_fds()

        # Soak: thousands of real round-trips in one long-lived process.
        n = 2000
        for i in range(n):
            client.add([{"role": "user", "content": f"memory {i}"}])
            client.search(query=f"query {i}")

        peak = _count_open_fds()
    finally:
        server.shutdown()
        server.server_close()

    # The fd count must PLATEAU. A leaking client would grow ~1 fd per call
    # (thousands); a non-leaking one stays flat give-or-take a small jitter from
    # GC timing and the server's own worker threads. Allow generous slack but far
    # below the per-call-leak signal.
    growth = peak - baseline
    assert growth < 50, (
        f"fd count grew by {growth} over {n} calls "
        f"(baseline={baseline}, peak={peak}) — client is leaking sockets/fds"
    )


def test_ca_bundle_builds_ssl_context_for_https_private_ca(tmp_path):
    """A private-CA HTTPS endpoint (e.g. mem0.ace, signed by the LAN root CA) must be
    verifiable via an explicit CA bundle, since fleet hosts don't carry the private CA
    in their system trust store. With a bundle + https host, the client builds an SSL
    context; without one (or over http) it stays None (urllib system-trust default).
    Regression for the CERTIFICATE_VERIFY_FAILED that the live cutover surfaced.
    """
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")

    # a real (self-signed) PEM so ssl.create_default_context(cafile=...) accepts it
    import ssl
    import datetime
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
    except ImportError:
        pytest.skip("cryptography not available to mint a test CA PEM")

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Local Root CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.utcnow() - datetime.timedelta(days=1))
        .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    ca_pem = tmp_path / "test-ca.crt"
    ca_pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    # https + bundle -> context built
    c1 = mod._DirectRestMem0Client(
        host="https://mem0.ace", admin_api_key="k", agent_id="a", user_id="u",
        ca_bundle=str(ca_pem),
    )
    assert isinstance(c1._ssl_context, ssl.SSLContext)

    # https + NO bundle -> None (system trust store default)
    c2 = mod._DirectRestMem0Client(
        host="https://mem0.ace", admin_api_key="k", agent_id="a", user_id="u",
    )
    assert c2._ssl_context is None

    # http + bundle -> None (no TLS to verify)
    c3 = mod._DirectRestMem0Client(
        host="http://mem0.ace", admin_api_key="k", agent_id="a", user_id="u",
        ca_bundle=str(ca_pem),
    )
    assert c3._ssl_context is None


def _clear_mem0_env(monkeypatch):
    for var in (
        "MEM0_API_KEY", "MEM0_HOST", "MEM0_ADMIN_API_KEY",
        "MEM0_CA_BUNDLE", "MEM0_USER_ID", "MEM0_AGENT_ID",
    ):
        monkeypatch.delenv(var, raising=False)


def test_api_key_not_required_in_schema_so_selfhost_setup_is_not_blocked():
    """The config schema must NOT mark ``api_key`` as required.

    ``is_available()`` bypasses ``api_key`` entirely when ``host`` is set
    (self-hosted mode is gated on ``admin_api_key``). A schema that marks
    ``api_key`` required would force any validation/setup UI to demand a cloud
    key even for a self-hosted server that never uses one. Behavior contract,
    not a value snapshot: api_key is optional; the host/admin pair carries
    self-hosted availability.
    """
    provider = Mem0MemoryProvider()
    schema = {field["key"]: field for field in provider.get_config_schema()}
    assert schema["api_key"].get("required", False) is False, (
        "api_key must be optional — is_available() bypasses it in self-hosted mode"
    )


def test_is_available_selfhost_without_api_key(monkeypatch, tmp_path):
    """Self-hosted (host + admin_api_key, NO api_key) must report available."""
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    _clear_mem0_env(monkeypatch)
    monkeypatch.setenv("MEM0_HOST", "https://mem0.ace")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-secret")
    assert Mem0MemoryProvider().is_available() is True


def test_is_available_cloud_requires_api_key(monkeypatch, tmp_path):
    """Cloud mode (no host) still requires api_key — fix doesn't weaken that path."""
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    _clear_mem0_env(monkeypatch)
    assert Mem0MemoryProvider().is_available() is False
    monkeypatch.setenv("MEM0_API_KEY", "cloud-key")
    assert Mem0MemoryProvider().is_available() is True


def test_search_threads_keyword_search_to_the_wire():
    """Regression (PR #102 review, thread 1): keyword_search must reach the POST body.

    The param-drop fix listed keyword_search among the four fixed params, but
    initialize() never read it into self._keyword_search and neither call-site
    forwarded it, so `keyword_search: true` in mem0.json was a silent no-op. The
    client.search() signature accepts it; assert a non-None value lands in the body
    and that None is OMITTED (server resolves its own default — INV-8(i)).
    """
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")
    client = mod._DirectRestMem0Client(
        host="http://mem0.test", admin_api_key="k", agent_id="apollo", user_id="ace"
    )
    sent = []

    def _fake_request(method, path, *, body=None, params=None):
        sent.append({"method": method, "path": path, "body": body, "params": params})
        return {"results": []}

    client._request = _fake_request

    # keyword_search=True must appear on the wire
    client.search(query="q", keyword_search=True, top_k=5)
    assert sent[-1]["body"].get("keyword_search") is True

    # keyword_search=False is an explicit value -> also on the wire (caller intent)
    client.search(query="q", keyword_search=False, top_k=5)
    assert sent[-1]["body"].get("keyword_search") is False

    # keyword_search=None (unset) -> OMITTED so the server default applies
    client.search(query="q", keyword_search=None, top_k=5)
    assert "keyword_search" not in sent[-1]["body"]


def test_keyword_search_config_is_resolved_and_forwarded_from_both_call_sites(monkeypatch, tmp_path):
    """Regression (PR #102 review, thread 1): `keyword_search: true` in mem0.json must
    be read by initialize() into self._keyword_search and forwarded by BOTH the
    queue_prefetch and memory_search call-sites."""
    import json as _json
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")
    monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: tmp_path)
    (tmp_path / "mem0.json").write_text(_json.dumps({
        "host": "http://mem0.test", "admin_api_key": "k",
        "user_id": "ace", "agent_id": "apollo",
        "keyword_search": True,
        "prefetch_on_current_turn": True,  # the prefetch call-site below is the current-turn path
    }))

    provider = mod.Mem0MemoryProvider()
    provider.initialize("sess-kw")
    # init resolved the flag off the file
    assert provider._keyword_search is True

    sent = []

    class _FakeClient:
        def search(self, **kw):
            sent.append(kw)
            return {"results": []}

    monkeypatch.setattr(provider, "_get_client", lambda: _FakeClient())

    # memory_search call-site forwards it
    provider.handle_tool_call("memory_search", {"query": "what runs the relay"})
    assert any(c.get("keyword_search") is True for c in sent), \
        "memory_search did not forward keyword_search to the wire"

    # prefetch call-site forwards it: the turn's search starts in on_turn_start, prefetch() joins it
    sent.clear()
    handle = provider.on_turn_start(1, "what runs the relay", session_id="sess-kw")
    provider.prefetch("what runs the relay", session_id="sess-kw", turn_handle=handle)
    assert any(c.get("keyword_search") is True for c in sent), \
        "prefetch did not forward keyword_search to the wire"


def test_prefetch_zombie_worker_cannot_overwrite_fresh_results(monkeypatch, tmp_path):
    """Greptile P1 (PR #171): after an executor rotation on timeout, the abandoned
    worker's in-flight search may still complete later. Its stale results must NOT
    overwrite the fresh executor's results (epoch guard on the write side), and it
    must NOT drain pending queries submitted for the new epoch."""
    provider = _selfhost_provider(monkeypatch, tmp_path)
    provider._prefetch_current_turn = False  # the previous-message path (prefetch_on_current_turn: false)
    zombie_started = threading.Event()
    zombie_release = threading.Event()

    class _ZombieClient:
        def search(self, **kw):
            q = kw.get("query", "")
            if q == "zombie query":
                zombie_started.set()
                zombie_release.wait(timeout=10.0)
                return {"results": [{"memory": "STALE zombie data"}]}
            return {"results": [{"memory": "FRESH data"}]}

    monkeypatch.setattr(provider, "_get_client", lambda: _ZombieClient())
    try:
        # 1. zombie worker starts and hangs inside its network call
        provider.queue_prefetch("zombie query", session_id="sess-zombie")
        assert zombie_started.wait(timeout=2.0), "zombie worker did not start"

        # 2. caller times out on it -> rotation path fires on the next submit
        provider._prefetch_timed_out = True
        old_epoch = provider._prefetch_epoch
        provider.queue_prefetch("fresh query", session_id="sess-zombie")
        assert provider._prefetch_epoch == old_epoch + 1, "rotation did not bump epoch"

        # 3. fresh worker completes and commits its results
        fresh_future = provider._prefetch_future
        assert fresh_future is not None
        fresh_future.result(timeout=5)
        with provider._prefetch_lock:
            assert "FRESH" in provider._prefetch_result

        # 4. zombie finally completes -- its write must be discarded
        zombie_release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with provider._prefetch_lock:
                assert "STALE" not in provider._prefetch_result, \
                    "zombie overwrote fresh prefetch results"
            time.sleep(0.05)
        with provider._prefetch_lock:
            assert "FRESH" in provider._prefetch_result, "fresh results were lost"
    finally:
        zombie_release.set()
        provider.shutdown()


def test_prefetch_reuses_worker_without_unbounded_active_thread_growth(monkeypatch, tmp_path):
    provider = _selfhost_provider(monkeypatch, tmp_path)
    provider._prefetch_current_turn = False  # the previous-message path (prefetch_on_current_turn: false)
    started = threading.Event()
    release = threading.Event()

    class _SlowClient:
        def search(self, **kw):
            started.set()
            release.wait(timeout=5.0)
            return {"results": []}

    monkeypatch.setattr(provider, "_get_client", lambda: _SlowClient())
    baseline = threading.active_count()
    try:
        for i in range(8):
            provider.queue_prefetch(f"thread growth probe {i}", session_id="sess-thread-growth")

        assert started.wait(timeout=1.0), "prefetch worker did not start"
        time.sleep(0.1)
        assert threading.active_count() <= baseline + 2
    finally:
        release.set()
        provider.shutdown()


def test_temporal_the_nth_does_not_fire_on_rank_ordinals():
    """Regression (PR #102 review, thread 2): the bare-"the Nth" day-of-month pattern
    must NOT fire on rank/enumeration ordinals ("the 3rd result", "the 1st warning"),
    which would silently promote memories from that calendar day. Real date phrasings
    ("on the 21st") must still match."""
    from plugins.memory.mem0.temporal_parse import _RE_THE_NTH

    rank_phrases = [
        "show me the 3rd result", "what was the 1st warning I got",
        "recall the 2nd item", "the 4th example please", "the 5th option",
        "the 10th row", "the 2nd message", "open the 3rd page",
    ]
    for q in rank_phrases:
        assert _RE_THE_NTH.search(q) is None, f"false-positive on rank ordinal: {q!r}"

    date_phrases = [
        "on the 21st", "what did we ship on the 20th",
        "the 21st we deployed the fix", "on the 1st",
    ]
    for q in date_phrases:
        assert _RE_THE_NTH.search(q) is not None, f"missed real date: {q!r}"


def _temporal_provider(monkeypatch, tmp_path, client, **cfg):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "daedalus")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    monkeypatch.delenv("MEM0_CAPTURE", raising=False)
    base = {"rerank": "false"}
    base.update(cfg)
    (tmp_path / "mem0.json").write_text(json.dumps(base))
    provider = Mem0MemoryProvider()
    provider.initialize("test-session")
    monkeypatch.setattr(provider, "_get_client", lambda: client)
    return provider


class _DatedSearchClient:
    """Returns a fixed candidate set with created_at, capturing the requested top_k."""
    def __init__(self, results):
        self._results = results
        self.searches = []

    def search(self, **kwargs):
        self.searches.append(kwargs)
        return {"results": list(self._results)}

    def get_all(self, **kwargs):
        return {"results": []}


_FACTS = [
    {"memory": "off-window A", "score": 0.9, "created_at": "2026-05-01T12:00:00+00:00"},
    {"memory": "in-window on the 20th", "score": 0.4, "created_at": "2026-06-20T18:00:00+00:00"},
    {"memory": "off-window B", "score": 0.8, "created_at": "2026-06-01T12:00:00+00:00"},
]


def _provider_with(monkeypatch, tmp_path, client, *, rerank_cfg=None):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", "http://mem0.test")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "daedalus")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    monkeypatch.delenv("MEM0_CAPTURE", raising=False)
    if rerank_cfg is not None:
        (tmp_path / "mem0.json").write_text(json.dumps({"rerank": rerank_cfg}))
    provider = Mem0MemoryProvider()
    provider.initialize("test-session")
    monkeypatch.setattr(provider, "_get_client", lambda: client)
    return provider


def _capturing_client(**overrides):
    """A real _DirectRestMem0Client whose _request is stubbed to capture the call."""
    from importlib import import_module
    mod = import_module("plugins.memory.mem0")
    kw = {"host": "http://mem0.test", "admin_api_key": "k",
          "agent_id": "daedalus", "user_id": "ace"}
    kw.update(overrides)
    client = mod._DirectRestMem0Client(**kw)
    sent = []

    def _fake_request(method, path, *, body=None, params=None):
        sent.append({"method": method, "path": path, "body": body, "params": params})
        return {"results": []}

    client._request = _fake_request
    return client, sent


# --- the load-bearing regression: search() PUTS the flags in the POST body -----


def test_exact_token_query_detector_gates_rerank():
    """W2-RERANK gate: the detector flags exact-identifier lookups (where the
    cross-encoder regresses what RRF already nails) and passes NL queries through."""
    from importlib import import_module
    P = import_module("plugins.memory.mem0").Mem0MemoryProvider
    for q in ["what runs on port 8443", "what is at 192.168.1.34",
              "alex@angsciences.com", "what is commit 9315e3036f24",
              "firmware xvf-3510-v4.2.1"]:
        assert P._is_exact_token_query(q) is True, q
    for q in ["what is my coffee preference", "what did I decide about the theater",
              "who maintains the media stack", "", None]:
        assert P._is_exact_token_query(q) is False, q


def test_mem0_search_per_call_rerank_overrides_profile(monkeypatch, tmp_path):
    """The model may force rerank per-call, overriding the configured profile."""
    client = _SearchCapturingClient()
    provider = _provider_with(monkeypatch, tmp_path, client, rerank_cfg="true")
    provider.handle_tool_call("memory_search", {"query": "needle", "rerank": False})
    assert client.searches[-1]["rerank"] is False


# --- call-site lint (INV-8 / Pass-4 RC): keep the split true past today --------


def test_search_omits_none_flags_so_server_resolves_its_default():
    """INV-8(i)/INV-10: a None flag is OMITTED from the body so the server resolves it
    from its settings default (ships OFF). Only query + scope when nothing is passed."""
    client, sent = _capturing_client()
    client.search(query="q")  # every flag defaults to None
    body = sent[-1]["body"]
    for flag in ("rerank", "keyword_search", "top_k", "reference_date"):
        assert flag not in body, f"{flag}=None must be omitted, not sent"
    assert set(body) == {"query", "user_id"}


def test_search_partial_flags_only_sends_what_was_set():
    """A caller that sets only rerank must send ONLY rerank — the others stay omitted
    (server default), proving per-flag independence."""
    client, sent = _capturing_client()
    client.search(query="q", rerank=False, top_k=5)
    body = sent[-1]["body"]
    assert body["rerank"] is False          # explicit False is sent (not omitted)
    assert body["top_k"] == 5
    assert "keyword_search" not in body
    assert "reference_date" not in body


# --- sibling param-drop audit: the whole bug CLASS, one test per method ---------


def test_search_puts_retrieval_flags_in_post_body():
    """REGRESSION for the param-drop bug. A search() with explicit rerank/keyword_search/
    top_k/reference_date must place EACH in the POST body — not silently drop them."""
    client, sent = _capturing_client()
    client.search(query="q", rerank=True, keyword_search=True, top_k=7,
                  reference_date="2026-06-01")
    body = sent[-1]["body"]
    assert sent[-1]["method"] == "POST" and sent[-1]["path"] == "/search"
    assert body["query"] == "q"
    assert body["rerank"] is True
    assert body["keyword_search"] is True
    assert body["top_k"] == 7
    assert body["reference_date"] == "2026-06-01"
    # scope still floored to user_id (read scope, no agent_id)
    assert body["user_id"] == "ace"
    assert "agent_id" not in body


def test_sibling_audit_add_forwards_documented_params():
    """add() must forward its documented params (metadata/infer/run_id) into the body —
    not just user_id/agent_id scope."""
    client, sent = _capturing_client()
    client.add([{"role": "user", "content": "x"}],
               metadata={"write_kind": "deliberate"}, infer=False, run_id="r1")
    body = sent[-1]["body"]
    assert sent[-1]["path"] == "/memories"
    assert body["messages"] == [{"role": "user", "content": "x"}]
    assert body["metadata"] == {"write_kind": "deliberate"}
    assert body["infer"] is False
    assert body["run_id"] == "r1"
    assert body["user_id"] == "ace" and body["agent_id"] == "daedalus"


def test_sibling_audit_get_all_forwards_filters_into_request():
    """get_all() must forward its filters (scoped) into the request params."""
    client, sent = _capturing_client()
    client.get_all(filters={"agent_id": "explicit"})
    params = sent[-1]["params"]
    assert sent[-1]["method"] == "GET" and sent[-1]["path"] == "/memories"
    assert params["agent_id"] == "explicit"   # explicit caller filter honored
    assert params["user_id"] == "ace"         # user scope floored in


def test_sibling_audit_update_forwards_text_and_metadata():
    """update() must forward its documented text + metadata into the PUT body."""
    client, sent = _capturing_client()
    client.update("m-1", text="new text", metadata={"forgotten": True})
    body = sent[-1]["body"]
    assert sent[-1]["method"] == "PUT" and sent[-1]["path"] == "/memories/m-1"
    assert body["text"] == "new text"
    assert body["metadata"] == {"forgotten": True}


# --- call-site split (INV-8(ii)): the two enumerated flag-passing call-sites ----

class _SearchCapturingClient:
    def __init__(self):
        self.searches = []

    def search(self, **kwargs):
        self.searches.append(kwargs)
        return {"results": []}

    def get_all(self, **kwargs):
        return {"results": []}


def test_temporal_off_by_default_no_window(monkeypatch, tmp_path):
    """Feature ships OFF: even a clearly-temporal query gets the plain fetch (top_k as
    requested, no boost re-rank, no over-fetch)."""
    client = _DatedSearchClient(_FACTS)
    provider = _temporal_provider(monkeypatch, tmp_path, client)  # temporal_search unset
    assert provider._temporal_search is False
    provider.handle_tool_call("memory_search", {"query": "what did we do on June 20th", "top_k": 3})
    assert client.searches[-1]["top_k"] == 3        # no over-fetch when off


def test_temporal_on_but_no_expression_is_passthrough(monkeypatch, tmp_path):
    """Flag on but NO temporal expression in the query → behaves exactly like off
    (no over-fetch, original order preserved)."""
    client = _DatedSearchClient(_FACTS)
    provider = _temporal_provider(monkeypatch, tmp_path, client, temporal_search=True)
    out = provider.handle_tool_call("memory_search", {"query": "what is my postgres password", "top_k": 3})
    assert client.searches[-1]["top_k"] == 3         # no over-fetch
    memories = [r["memory"] for r in json.loads(out)["results"]]
    assert memories[0] == "off-window A"             # original semantic order kept


def test_temporal_on_overfetches_and_boosts_in_window_row(monkeypatch, tmp_path):
    """Flag on + a temporal expression: over-fetch the deeper pool, then boost the
    in-window row above higher-semantic-score out-of-window rows."""
    client = _DatedSearchClient(_FACTS)
    provider = _temporal_provider(monkeypatch, tmp_path, client,
                                  temporal_search=True, temporal_overfetch=50)
    out = provider.handle_tool_call("memory_search", {"query": "what did we do on June 20th", "top_k": 2})
    # over-fetched the deeper candidate pool
    assert client.searches[-1]["top_k"] == 50
    payload = json.loads(out)
    memories = [r["memory"] for r in payload["results"]]
    # the in-window 06-20 row is promoted to rank 0 despite a lower semantic score
    assert memories[0] == "in-window on the 20th"
    assert len(memories) == 2                        # trimmed back to top_k


def test_temporal_parse_failure_is_non_fatal(monkeypatch, tmp_path):
    """A parser exception must NOT break recall — the search proceeds windowless."""
    import plugins.memory.mem0 as mod
    client = _DatedSearchClient(_FACTS)
    provider = _temporal_provider(monkeypatch, tmp_path, client, temporal_search=True)
    monkeypatch.setattr(mod, "parse_temporal_window",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = provider.handle_tool_call("memory_search", {"query": "on the 20th", "top_k": 3})
    payload = json.loads(out)
    assert payload["count"] == 3                      # recall still works
    assert client.searches[-1]["top_k"] == 3         # fell back to plain fetch (no window)


class _TwoLegClient:
    """Reranked leg returns ``ranked``; the un-reranked deep leg returns ``deep`` (t_d8fba4f2)."""
    def __init__(self, ranked, deep, deep_delay=0.0, deep_error=None, suppressible=True):
        self._ranked, self._deep = ranked, deep
        self._deep_delay, self._deep_error = deep_delay, deep_error
        self._suppressible = suppressible
        self.probes = 0
        self.searches = []
        self._lock = threading.Lock()

    def recall_log_suppressible(self):
        self.probes += 1
        return self._suppressible

    def search(self, **kwargs):
        with self._lock:
            self.searches.append(kwargs)
        if kwargs.get("rerank"):
            return {"results": list(self._ranked)}
        if self._deep_delay:
            time.sleep(self._deep_delay)
        if self._deep_error:
            raise self._deep_error
        return {"results": list(self._deep)}

    def get_all(self, **kwargs):
        return {"results": []}


_RANKED = [
    {"id": "r1", "memory": "ranked out-of-window", "score": 0.9, "created_at": "2026-05-01T12:00:00+00:00"},
    {"id": "r2", "memory": "ranked in-window", "score": 0.8, "created_at": "2026-06-20T18:00:00+00:00"},
    {"id": "r3", "memory": "ranked out-of-window 2", "score": 0.7, "created_at": "2026-06-01T12:00:00+00:00"},
]
_DEEP = [
    {"id": "r1", "memory": "ranked out-of-window", "score": 0.5, "created_at": "2026-05-01T12:00:00+00:00"},
    {"id": "d1", "memory": "deep in-window", "score": 0.3, "created_at": "2026-06-21T05:16:00+00:00"},
    {"id": "d2", "memory": "deep out-of-window", "score": 0.2, "created_at": "2026-04-01T12:00:00+00:00"},
]


def _reranked_temporal_provider(monkeypatch, tmp_path, client):
    provider = _temporal_provider(monkeypatch, tmp_path, client, temporal_search=True,
                                  rerank="builtin")
    monkeypatch.setattr(provider, "_rerank_killed", lambda: False)
    monkeypatch.setattr(provider, "_observe_rerank_response", lambda *a, **k: None)
    return provider


def test_temporal_reranked_never_reranks_the_deep_pool(monkeypatch, tmp_path):
    """t_d8fba4f2 latency: the reranked search keeps top_k (as with the feature off) and the
    deep pool is a second, UN-reranked fetch; nothing ever reranks overfetch rows."""
    client = _TwoLegClient(_RANKED, _DEEP)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    assert provider._temporal_overfetch == 20                       # default deep pool
    provider.handle_tool_call("memory_search", {"query": "what did we do on June 20th", "top_k": 3})
    legs = sorted((bool(s["rerank"]), s["top_k"]) for s in client.searches)
    assert legs == [(False, 20), (True, 3)]


def test_temporal_reranked_merge_order(monkeypatch, tmp_path):
    """In-window reranked rows first, then in-window rows only the deep pool found, then the
    out-of-window reranked rows; the result is trimmed to top_k."""
    client = _TwoLegClient(_RANKED, _DEEP)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what did we do on June 20th", "top_k": 3}))
    assert [r["memory"] for r in out["results"]] == [
        "ranked in-window", "deep in-window", "ranked out-of-window"]


def test_temporal_reranked_late_deep_pool_is_dropped(monkeypatch, tmp_path):
    """A deep leg slower than the reranked leg plus the grace is dropped, not waited for."""
    import plugins.memory.mem0 as mod
    client = _TwoLegClient(_RANKED, _DEEP, deep_delay=1.0)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    t0 = time.monotonic()
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what did we do on June 20th", "top_k": 3}))
    assert time.monotonic() - t0 < 1.0 - mod._TEMPORAL_DEEP_GRACE_S / 2
    assert [r["memory"] for r in out["results"]] == [
        "ranked in-window", "ranked out-of-window", "ranked out-of-window 2"]
    provider.shutdown()


def test_temporal_reranked_failed_deep_pool_keeps_recall(monkeypatch, tmp_path):
    client = _TwoLegClient(_RANKED, _DEEP, deep_error=RuntimeError("deep down"))
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what did we do on June 20th", "top_k": 3}))
    assert out["count"] == 3
    assert out["results"][0]["memory"] == "ranked in-window"


def test_temporal_reranked_no_window_is_one_unchanged_search(monkeypatch, tmp_path):
    client = _TwoLegClient(_RANKED, _DEEP)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what is my postgres password", "top_k": 3}))
    assert [(bool(s["rerank"]), s["top_k"]) for s in client.searches] == [(True, 3)]
    assert [r["memory"] for r in out["results"]] == [r["memory"] for r in _RANKED]


def test_temporal_deep_leg_is_sent_unlogged(monkeypatch, tmp_path):
    """One question = one recall event: the deep leg carries no_recall_log, the reranked one does not."""
    client = _TwoLegClient(_RANKED, _DEEP)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    provider.handle_tool_call("memory_search", {"query": "what did we do on June 20th", "top_k": 3})
    flags = sorted((bool(s["rerank"]), bool(s.get("no_recall_log"))) for s in client.searches)
    assert flags == [(False, True), (True, False)]


def test_temporal_deep_leg_skipped_when_the_store_would_log_it(monkeypatch, tmp_path):
    """A key the store does not honour the no-log header for (scoped/per-user key, AUTH_DISABLED):
    no second search; the result is the reranked list with the in-window boost of the single search."""
    client = _TwoLegClient(_RANKED, _DEEP, suppressible=False)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what did we do on June 20th", "top_k": 3}))
    assert [(bool(s["rerank"]), s["top_k"]) for s in client.searches] == [(True, 3)]
    assert client.probes == 1
    assert [r["memory"] for r in out["results"]] == [
        "ranked in-window", "ranked out-of-window", "ranked out-of-window 2"]


def test_temporal_deep_leg_skipped_for_a_client_without_the_probe(monkeypatch, tmp_path):
    """A client that cannot send the no-log header (Platform client) never gets a second search."""
    class _NoProbe(_TwoLegClient):
        recall_log_suppressible = None
    client = _NoProbe(_RANKED, _DEEP)
    provider = _reranked_temporal_provider(monkeypatch, tmp_path, client)
    provider.handle_tool_call("memory_search", {"query": "what did we do on June 20th", "top_k": 3})
    assert [(bool(s["rerank"]), s["top_k"]) for s in client.searches] == [(True, 3)]


def _rest_client_with_server(statuses):
    """A _DirectRestMem0Client against a local server; ``statuses`` maps path -> HTTP status.
    Returns (client, seen) where seen lists (method, path, no-recall-log header) per request."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import plugins.memory.mem0 as mod
    seen = []

    class _H(BaseHTTPRequestHandler):
        def _reply(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            seen.append((self.command, self.path, self.headers.get_all("X-Mem0-No-Recall-Log")))
            code = statuses.get(self.path, 200)
            if code in (301, 302, 307, 308):
                self.send_response(code)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b'{"results": []}' if code == 200 else b'{"detail": "no"}'
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _reply

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = mod._DirectRestMem0Client(host=f"http://127.0.0.1:{server.server_address[1]}",
                                       admin_api_key="k", agent_id="a", user_id="ace")
    return client, seen, server


def test_rest_client_no_recall_log_header_only_when_asked():
    client, seen, server = _rest_client_with_server({})
    try:
        client.search(query="q", top_k=3)
        client.search(query="q", top_k=20, rerank=False, no_recall_log=True)
    finally:
        server.shutdown()
    assert seen == [("POST", "/search", None), ("POST", "/search", ["1"])]


@pytest.mark.parametrize("status,verdict", [(200, True), (403, False), (404, False)])
def test_rest_client_recall_log_probe_is_get_pages_and_cached(status, verdict):
    """GET /pages answers 200 only to the admin key, the one principal the store honours the
    no-log header for; 403 (scoped/per-user key, JWT) and 404 (AUTH_DISABLED, older store) are no."""
    client, seen, server = _rest_client_with_server({"/pages": status})
    try:
        assert client.recall_log_suppressible() is verdict
        assert client.recall_log_suppressible() is verdict
    finally:
        server.shutdown()
    assert seen == [("GET", "/pages", None)]                 # one probe per key


def test_rest_client_recall_log_probe_never_follows_a_redirect():
    """Prism 09991063b8c0: the probe does not re-send X-API-Key to a redirect target; a redirect is 'no'."""
    client, seen, server = _rest_client_with_server({"/pages": 302})
    try:
        assert client.recall_log_suppressible() is False
    finally:
        server.shutdown()
    assert [s[1] for s in seen] == ["/pages"]                # /elsewhere never requested


def test_rest_client_recall_log_probe_network_error_is_no_and_not_cached():
    import plugins.memory.mem0 as mod
    client = mod._DirectRestMem0Client(host="http://127.0.0.1:9", admin_api_key="k",
                                       agent_id="a", user_id="ace")
    assert client.recall_log_suppressible() is False
    assert getattr(client, "_recall_log_probe", None) is None


def test_rest_client_recall_log_probe_without_a_key_is_no():
    import plugins.memory.mem0 as mod
    client = mod._DirectRestMem0Client(host="http://127.0.0.1:9", admin_api_key="",
                                       agent_id="a", user_id="ace")
    assert client.recall_log_suppressible() is False


def test_temporal_window_is_padded_one_day(monkeypatch, tmp_path):
    """'June 21st' reaches a row written 22:00 PT on 06-20 (06-21 05:00 UTC) and one on 06-22."""
    rows = [
        {"memory": "far", "score": 0.9, "created_at": "2026-05-01T12:00:00+00:00"},
        {"memory": "day before, PT", "score": 0.5, "created_at": "2026-06-20T08:00:00+00:00"},
    ]
    client = _DatedSearchClient(rows)
    provider = _temporal_provider(monkeypatch, tmp_path, client, temporal_search=True)
    out = json.loads(provider.handle_tool_call(
        "memory_search", {"query": "what did we do on June 21st", "top_k": 2}))
    assert out["results"][0]["memory"] == "day before, PT"


def test_admin_api_key_is_scrubbed_from_tool_output_after_initialize(monkeypatch, tmp_path):
    """The admin key has no vendor prefix, so only exact-value registration masks it in a
    ``cat mem0.json`` result before state.db / blackbox persist it (t_9627c5fd)."""
    from agent import redact

    nonce = "e2e" + "9f1c" * 15 + "z"
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    home_a.mkdir()
    home_b.mkdir()
    cat_output = json.dumps({"host": "http://mem0.test", "admin_api_key": nonce}, indent=2)
    (home_a / "mem0.json").write_text(cat_output)
    (home_a / "state").mkdir()
    (home_a / "state" / "secret-guard-off").touch()  # the file mask (agent.redact_home_files) would hide it unregistered
    monkeypatch.delenv("MEM0_ADMIN_API_KEY", raising=False)
    try:
        monkeypatch.setenv("HERMES_HOME", str(home_a))
        # A bare value: the shape passes mask the ``"admin_api_key": …`` field itself since upstream fb637f5bc8.
        bare = f"the admin value is {nonce} for this host"
        assert nonce in redact.redact_sensitive_text(bare, force=True)  # shape passes miss it

        Mem0MemoryProvider().initialize("test-session")

        for text in (bare, cat_output, f"ADMIN_API_KEY={nonce}", f"X-API-Key: {nonce}"):
            assert nonce not in redact.redact_sensitive_text(text)
            assert nonce not in redact.redact_terminal_output(text, "cat mem0.json")
        # Another profile's output is not scrubbed with this profile's key.
        monkeypatch.setenv("HERMES_HOME", str(home_b))
        assert nonce in redact.redact_sensitive_text(bare, force=True)
    finally:
        monkeypatch.setenv("HERMES_HOME", str(home_a))
        redact.clear_vault_redaction_values()


def test_admin_api_key_redaction_survives_a_full_vault_cache(monkeypatch, tmp_path):
    """The provider registers the key once per session, so a burst of vault fills (passwords, OTP
    codes) after initialize must not evict it from the bounded vault bucket (Prism 7bb47633f67b)."""
    from agent import redact, redact_vault_values

    nonce = "e2e" + "7a3d" * 15 + "q"
    cat_output = json.dumps({"host": "http://mem0.test", "admin_api_key": nonce}, indent=2)
    (tmp_path / "mem0.json").write_text(cat_output)
    monkeypatch.delenv("MEM0_ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.redact_vault_values._VAULT_REDACTION_VALUES", {})
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})

    Mem0MemoryProvider().initialize("test-session")
    for i in range(redact_vault_values._VAULT_REDACTION_MAX_PER_PROFILE * 2):
        redact.register_vault_redaction_value(f"otp-{i:06d}")

    assert nonce not in redact.redact_terminal_output(cat_output, "cat mem0.json")
    assert nonce not in redact.redact_sensitive_text(cat_output)


def test_rotated_admin_api_key_stays_redacted_alongside_new_key(monkeypatch, tmp_path):
    """Re-initializing with a rotated key must not un-redact the previous one: both may be valid
    mid-rotation and a backup mem0.json still holds the old value (Prism d352a3deb1bc)."""
    from agent import redact

    old_key = "e2e" + "4b2a" * 15 + "o"
    new_key = "e2e" + "8d6e" * 15 + "n"
    monkeypatch.delenv("MEM0_ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("agent.redact_vault_values._VAULT_REDACTION_VALUES", {})
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})

    for key in (old_key, new_key):
        (tmp_path / "mem0.json").write_text(json.dumps({"host": "http://mem0.test", "admin_api_key": key}))
        Mem0MemoryProvider().initialize("test-session")

    backup = json.dumps({"host": "http://mem0.test", "admin_api_key": old_key}, indent=2)
    current = json.dumps({"host": "http://mem0.test", "admin_api_key": new_key}, indent=2)
    for text, key in ((backup, old_key), (current, new_key)):
        assert key not in redact.redact_terminal_output(text, "cat mem0.json.bak")
        assert key not in redact.redact_sensitive_text(text)
