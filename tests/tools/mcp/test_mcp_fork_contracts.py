"""Fork contracts carried into the ``tools/mcp`` package (upstream parity slice 3).

Ported from the fork cases of the retired ``tests/tools/test_mcp_*.py`` files. The main one: a write the
server REFUSED with HTTP 404 for its session never ran (t_90d34dcf: the first tool call after every tier3
restart), so it is resent once on the rebuilt session. The JSON-RPC message alone is not evidence (a tool can
commit, then answer HTTP 200 with the same error: Prism 36d0ba56a234); only the 404 in THIS call's own status
ledger is. Any other failure of the resend stays at-most-once.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import sys
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from mcp.shared.exceptions import MCPError

from tools.mcp import connection, handlers, models, policy, runtime, transport
from tools.mcp.errors import _is_jsonrpc_session_refusal, _make_http_rejection_recorder


def _refusal(message: str = "Session not found") -> MCPError:
    return MCPError(-32600, message)


@pytest.mark.parametrize("exc, expected", [
    (_refusal(), True),
    (_refusal("Session terminated"), True),  # mcp 2.x's stand-in for a bare HTTP 404
    (RuntimeError("Session not found"), False),  # no JSON-RPC reply
    (_refusal("Invalid params"), False),
    (ExceptionGroup("g", [_refusal()]), False),  # groups are not trusted
])
def test_is_jsonrpc_session_refusal(exc, expected):
    assert _is_jsonrpc_session_refusal(exc) is expected


async def _answer(status: int, rid: int = 1) -> None:
    """What the owned client's response hook does when the server answers this call's POST."""
    request = httpx.Request("POST", "http://127.0.0.1:1/mcp",
                            json={"jsonrpc": "2.0", "id": rid, "method": "tools/call"})
    await _make_http_rejection_recorder({})(httpx.Response(status, request=request, json={}))


@pytest.fixture
def write_tool(monkeypatch, tmp_path):
    """``write_tool(send)`` -> handler of a write-capable tool whose n-th send runs ``await send(n)``."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    @asynccontextmanager
    async def _noop(*_a, **_k):
        yield

    server = SimpleNamespace(name="srv", _is_http=lambda: True)
    box = SimpleNamespace(sends=0, reconnects=0)

    def _reconnect(*_a, **_k):
        box.reconnects += 1
        return True

    monkeypatch.setattr(handlers, "_trust_gate_check", lambda *a, **k: None)
    monkeypatch.setattr(handlers, "_check_circuit_breaker", lambda name: None)
    monkeypatch.setattr(handlers, "_acquire_call_server", lambda name, timeout: (server, None))
    monkeypatch.setattr(handlers, "_tool_call_scope", _noop)
    monkeypatch.setattr(handlers, "_track_inflight_rpc", _noop)
    monkeypatch.setattr(handlers, "_run_admitted", lambda name, srv, call, timeout: asyncio.run(call()))
    monkeypatch.setattr(handlers, "_lookup_reconnectable_server", lambda *a, **k: server)
    monkeypatch.setattr(runtime, "_signal_reconnect_and_wait", _reconnect)

    def make(send):
        async def _call_tool(*_a, **_k):
            box.sends += 1
            await send(box.sends)
            return SimpleNamespace(is_error=False, content=[SimpleNamespace(type="text", text="done")],
                                   structured_content=None, meta=None)

        monkeypatch.setattr(handlers, "_call_tool_racing_stdio_death", _call_tool)
        handler = handlers._make_tool_handler("srv", "set_timer", 5.0)
        return lambda: json.loads(handler({"m": 5}))

    yield make, box
    models._reset_server_error("srv")


@pytest.mark.parametrize("second, want", [
    (None, "result"),  # refused by 404, then resent once: the tool runs exactly once
    (RuntimeError("Connection closed"), "outcome_uncertain"),  # the resend may have run: never a 3rd send
    ("refused", "error"),  # refused by 404 again: nothing ran, plain error, no 3rd send
], ids=["resent-once", "resend-uncertain", "resend-refused"])
def test_write_refused_by_404_is_resent_once(write_tool, second, want):
    make, box = write_tool

    async def send(n):
        if n == 1 or second == "refused":
            await _answer(404, n)
            raise _refusal()
        if second is not None:
            raise second

    parsed = make(send)()
    assert (box.sends, box.reconnects) == (2, 1)
    if want == "result":
        assert parsed.get("result") == "done", parsed
    elif want == "outcome_uncertain":
        assert parsed.get("outcome_uncertain") is True, parsed
        assert "resent once" in parsed["error"]  # it WAS resent (Prism 9820a365b56b)
        assert "NOT automatically retried" not in parsed["error"]
    else:
        assert "error" in parsed and not parsed.get("outcome_uncertain"), parsed


@pytest.mark.parametrize("answers, exc", [
    ([200], _refusal()),  # the tool committed, then answered 200 with the same JSON-RPC error
    ([], _refusal()),  # no status seen for this call
    ([200, 404], _refusal()),  # an answered input round ran before the refused one
    ([404], MCPError(-32603, "Internal error: session not found in tenant table")),  # 404, not a refusal
], ids=["ran-over-200", "no-status", "earlier-round", "not-a-refusal"])
def test_write_without_proof_of_refusal_is_sent_once(write_tool, answers, exc):
    make, box = write_tool

    async def send(_n):
        for rid, status in enumerate(answers):
            await _answer(status, rid)
        raise exc

    parsed = make(send)()
    assert box.sends == 1, parsed
    assert "result" not in parsed


def test_late_404_of_an_earlier_call_does_not_license_a_resend(write_tool):
    """Prism 6260596e067d: call A ends with its POST unanswered; identical call B commits and answers 200 with
    "Session not found" while A's late 404 arrives. B runs once."""
    make, box = write_tool
    ctx: list[contextvars.Context] = []

    async def send(n):
        if n == 1:
            ctx.append(contextvars.copy_context())
            raise RuntimeError("tool timeout")
        await _answer(200, 2)
        await asyncio.create_task(_answer(404, 1), context=ctx[0])
        raise _refusal()

    call = make(send)
    assert "result" not in call()
    assert call().get("outcome_uncertain") is True
    assert box.sends == 2


def test_each_call_is_judged_by_its_own_404(write_tool):
    """An error reply leaves nothing pending, so a later refused call is still resent; and that 404 does not
    license resending the next identical call, which ran and answered 200."""
    make, box = write_tool

    async def send(n):
        if n == 1:
            raise MCPError(-32602, "Invalid params: minutes must be positive")
        if n == 2:
            await _answer(404, n)
            raise _refusal()
        if n == 4:
            await _answer(200, n)
            raise _refusal()

    call = make(send)
    assert "result" not in call()
    assert call().get("result") == "done"
    assert box.sends == 3
    assert call().get("outcome_uncertain") is True
    assert box.sends == 4


def test_breaker_without_an_open_time_is_not_open(monkeypatch):
    """``time.monotonic()`` starts near 0 at host boot: a missing open time must read as long ago."""
    monkeypatch.setattr(policy.time, "monotonic", lambda: 1.0)
    store = models.get_runtime_store()
    key = models._resolve_server_key("fresh-boot")
    monkeypatch.setitem(store.error_counts, key, models._CIRCUIT_BREAKER_THRESHOLD)
    store.breaker_opened_at.pop(key, None)
    assert policy._check_circuit_breaker("fresh-boot") is None


def test_stdio_child_gets_the_board_db_pin_but_no_board_pointer(monkeypatch):
    """S7 C1b (t_a0462737): the global board pointers are gone; only the DB pin crosses to a child."""
    monkeypatch.setenv("HERMES_KANBAN_DB", "/tmp/k.db")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "some-board")
    env = transport._build_safe_env(None)
    assert env["HERMES_KANBAN_DB"] == "/tmp/k.db"
    assert "HERMES_KANBAN_BOARD" not in env


def test_live_endpoint_token_is_a_long_lived_credential(tmp_path, monkeypatch):
    """The token sits in a per-server credential slot: vault fills must not evict it from redaction."""
    from agent import redact
    from hermes_cli import agent_plugins
    from hermes_platform import declaration

    app = tmp_path / "example-app"
    app.write_text("fixture", encoding="utf-8")
    declaration.register("example-server", declaration.parse_declaration(
        "Example App", {sys.platform: {"presence": "executable", "location": str(app)}}, {"app": True}, where="test"))
    runtime_file = tmp_path / "server.json"
    monkeypatch.setattr(agent_plugins, "liveness_for", lambda name: {"kind": "server_json", "path": str(runtime_file)},
                        raising=False)
    calls = []
    monkeypatch.setattr(redact, "register_credential_redaction_value", lambda name, value: calls.append((name, value)))
    try:
        for token in ({"token": "first-value"}, {"token": "second-value"}, {}):
            runtime_file.write_text(json.dumps({"http": "http://127.0.0.1:1111", "pid": os.getpid(), **token}))
            _url, headers = transport._live_endpoint("example-server")
            assert ("Authorization" in headers) is bool(token)
    finally:
        declaration.unregister("example-server")
    assert calls == [("mcp:example-server.token", "first-value"), ("mcp:example-server.token", "second-value")]


def test_shutdown_is_parallel(monkeypatch):
    """All shutdowns must be in flight at once before any completes; a serial one breaks the barrier."""
    store = models.get_runtime_store()
    rendezvous, cleared = threading.Barrier(3), []

    class _Server:
        def __init__(self, name):
            self.name = name

        async def shutdown(self):
            await asyncio.to_thread(rendezvous.wait, 10)
            cleared.append(self.name)

    servers = {f"srv_{i}": _Server(f"srv_{i}") for i in range(3)}
    monkeypatch.setattr(store, "servers", dict(servers))
    runtime._ensure_mcp_loop()
    runtime.shutdown_mcp_servers()
    assert sorted(cleared) == sorted(servers)


class _CM:
    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *_exc):
        return False


def _stub_stdio(monkeypatch, session):
    monkeypatch.setattr(connection, "stdio_client", lambda *a, **k: _CM((object(), object())))
    monkeypatch.setattr(connection, "ClientSession", lambda *a, **k: _CM(session))


def test_hanging_stdio_handshake_unwinds_by_itself(monkeypatch):
    """#59349, asserted as an ordering fact: ``connect_timeout`` cancels the handshake, nobody else does."""
    cancelled = []

    class _Hanging:
        async def initialize(self):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

    _stub_stdio(monkeypatch, _Hanging())
    monkeypatch.setattr(transport, "check_package_for_malware", lambda *_a: None)

    async def drive():
        server = connection.MCPServerTask("leak-guard")
        task = asyncio.ensure_future(server._run_stdio(
            {"command": sys.executable, "args": [], "connect_timeout": 0.2}))
        done, pending = await asyncio.wait({task}, timeout=10.0)  # a hang guard, not the assertion
        for stuck in pending:
            stuck.cancel()
            await asyncio.gather(stuck, return_exceptions=True)
        assert task in done, "connect_timeout was not applied to the handshake"
        with pytest.raises(asyncio.TimeoutError):
            task.result()

    asyncio.run(drive())
    assert cancelled == [True]


def test_hung_malware_check_fails_open(monkeypatch):
    """A malware preflight that outlives its bound must not hold startup: the launch goes on while it still hangs."""
    release, returned = threading.Event(), threading.Event()

    def _hung(_command, _args):
        release.wait(10)
        returned.set()
        return "MALWARE"

    monkeypatch.setattr(transport, "check_package_for_malware", _hung)
    monkeypatch.setattr(connection, "_OSV_MALWARE_CHECK_TIMEOUT_S", 0.2)
    still_hanging = []

    class _Session:
        async def initialize(self):
            still_hanging.append(not returned.is_set())
            raise RuntimeError("reached the handshake")

    _stub_stdio(monkeypatch, _Session())

    async def drive():
        try:
            with pytest.raises(RuntimeError, match="reached the handshake"):
                await connection.MCPServerTask("srv")._run_stdio({"command": sys.executable, "args": []})
        finally:
            release.set()

    asyncio.run(drive())
    assert still_hanging == [True]
    assert returned.wait(10)
