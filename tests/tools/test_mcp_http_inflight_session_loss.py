"""In-flight MCP HTTP calls fail fast when the server restarts mid-call.

Incident (clanker, 2026-10-02 19:33): tier3-scheduler-mcp (FastMCP,
streamable-http) restarted while ``hacr`` was in flight. mcp 1.x dropped the
response stream without resolving the request, so the call rode the full
300 s tool timeout holding ``_rpc_lock``, and every other session's call to
that server queued behind it (up to 260 s). The idle keepalive could not help:
it skips probing while an RPC is in flight.

``MCPServerTask._watch_http_session`` races the RPC: it fails the call when
the server task replaces the session (transport crash + reconnect) or when a
``ping`` on the call's session reports session loss.

Two layers:

- unit tests drive the real handler + real ``MCPServerTask`` with a session
  whose ``call_tool`` never resolves (the mcp 1.x behaviour), so they fail
  without the watcher whatever SDK version CI runs;
- an e2e test restarts a real streamable-http server mid-call and asserts the
  error arrives within a few seconds, not the tool timeout.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

pytest.importorskip("mcp")

from tools.mcp import connection, errors, handlers, manager, models, runtime


# ---------------------------------------------------------------------------
# Unit layer: real handler, real MCPServerTask, fake hanging session
# ---------------------------------------------------------------------------


class _HangingSession:
    """A session whose tools/call never answers (mcp 1.x after a restart)."""

    def __init__(self, ping_behaviour):
        self.calls = 0
        self.pings = 0
        self._ping = ping_behaviour

    async def call_tool(self, name, arguments=None, **_kwargs):
        self.calls += 1
        await asyncio.sleep(3600)

    async def send_ping(self):
        self.pings += 1
        return await self._ping(self)


def _install_http_server(name, session):
    server = connection.MCPServerTask(name)
    server._config = {"url": "http://127.0.0.1:9/mcp"}
    server.session = session
    _forget(name)
    models.get_runtime_store().servers[name] = server
    return server


def _forget(name):
    store = models.get_runtime_store()
    for table in (store.servers, store.error_counts, store.breaker_opened_at):
        table.pop(name, None)


@pytest.fixture
def mcp_loop(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(models, "_HTTP_INFLIGHT_PROBE_INTERVAL", 0.2)
    monkeypatch.setattr(models, "_HTTP_INFLIGHT_PROBE_TIMEOUT", 0.5)
    monkeypatch.setattr(handlers, "_trust_gate_check", lambda *a, **k: None)
    runtime._ensure_mcp_loop()


def _wait_until_in_flight(session, caller):
    # The handler works before it sends: the trust lookup of a server with no trust record runs a
    # plugin discovery, 0.2 s idle and over 0.5 s on a loaded 4-core runner (t_9852f8b2).
    deadline = time.monotonic() + 30
    while not session.calls:
        assert caller.is_alive(), "the call ended before it reached the session"
        assert time.monotonic() < deadline, "the call never reached the session"
        time.sleep(0.01)


def _reconnect_requested(server):
    # _signal_reconnect sets the event via call_soon_threadsafe.
    for _ in range(50):
        if server._reconnect_event.is_set():
            return True
        time.sleep(0.02)
    return False


def test_ping_session_loss_fails_inflight_call_fast(mcp_loop):
    async def _terminated(_s):
        raise RuntimeError("Session terminated")

    session = _HangingSession(_terminated)
    server = _install_http_server("srv-http-lost", session)
    try:
        handler = handlers._make_tool_handler("srv-http-lost", "hacr", 12.0)
        t0 = time.monotonic()
        parsed = json.loads(handler({}))
        elapsed = time.monotonic() - t0
        assert "error" in parsed, parsed
        assert "lost the HTTP session mid-call" in parsed["error"], parsed
        assert elapsed < 5.0, f"took {elapsed:.1f}s, tool timeout is 12s"
        assert _reconnect_requested(server)
        # The tool may already have run server-side: never auto-retry it.
        assert session.calls == 1
        # The call slot is released, so the next caller is not serialized.
        assert not server._rpc_lock.locked()
    finally:
        _forget("srv-http-lost")


def test_session_replaced_by_reconnect_fails_inflight_call_fast(mcp_loop):
    async def _hang(_s):
        await asyncio.sleep(3600)  # dead session: ping never answers

    session = _HangingSession(_hang)
    server = _install_http_server("srv-http-swap", session)
    try:
        handler = handlers._make_tool_handler("srv-http-swap", "hacr", 12.0)
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("r", handler({})))
        th.start()
        # Swapped any earlier, the call would start on the new session and lose nothing.
        _wait_until_in_flight(session, th)
        t0 = time.monotonic()
        # The server task rebuilt the transport: a fresh session object.
        server.session = _HangingSession(_hang)
        th.join(20)
        elapsed = time.monotonic() - t0
        parsed = json.loads(out["r"])
        assert "lost the HTTP session mid-call" in parsed.get("error", ""), parsed
        assert elapsed < 5.0, f"took {elapsed:.1f}s"
        assert session.calls == 1
    finally:
        _forget("srv-http-swap")


def test_healthy_slow_call_is_not_failed(mcp_loop):
    """A long call on a live session (ping answers) must complete normally."""

    async def _pong(_s):
        return None

    class _SlowSession(_HangingSession):
        async def call_tool(self, name, arguments=None, **_kwargs):
            self.calls += 1
            await asyncio.sleep(1.2)
            from types import SimpleNamespace

            return SimpleNamespace(
                isError=False, is_error=False,
                content=[SimpleNamespace(type="text", text="done")],
                structuredContent=None, structured_content=None, meta=None,
            )

    session = _SlowSession(_pong)
    _install_http_server("srv-http-slow", session)
    try:
        handler = handlers._make_tool_handler("srv-http-slow", "hacr", 30.0)
        parsed = json.loads(handler({}))
        assert parsed.get("result") == "done", parsed
        assert session.pings >= 1, "watcher never probed a >1s call"
    finally:
        _forget("srv-http-slow")


def test_slow_ping_alone_does_not_fail_the_call(mcp_loop):
    """A busy server that is slow to answer ping is not a dead server."""

    async def _slow_pong(_s):
        await asyncio.sleep(3600)

    class _SlowSession(_HangingSession):
        async def call_tool(self, name, arguments=None, **_kwargs):
            self.calls += 1
            await asyncio.sleep(1.5)
            from types import SimpleNamespace

            return SimpleNamespace(
                isError=False, is_error=False,
                content=[SimpleNamespace(type="text", text="done")],
                structuredContent=None, structured_content=None, meta=None,
            )

    session = _SlowSession(_slow_pong)
    _install_http_server("srv-http-busy", session)
    try:
        handler = handlers._make_tool_handler("srv-http-busy", "hacr", 30.0)
        parsed = json.loads(handler({}))
        assert parsed.get("result") == "done", parsed
    finally:
        _forget("srv-http-busy")


def test_probe_status_never_lands_in_the_calls_own_ledger(mcp_loop):
    """The watcher task copies the call's context. A 401/404 on its ``ping`` recorded as the CALL's status
    would read as "refused before it ran" and license a resend of a write that may have run."""
    seen = []

    async def _refused(_s):
        seen.append(errors._TOOL_CALL_STATUSES.get())
        raise RuntimeError("Session terminated")

    _install_http_server("srv-http-ledger", _HangingSession(_refused))
    try:
        handlers._make_tool_handler("srv-http-ledger", "hacr", 12.0)({})
        assert seen == [None]
    finally:
        _forget("srv-http-ledger")


# ---------------------------------------------------------------------------
# E2E layer: a real streamable-http server restarted mid-call
# ---------------------------------------------------------------------------

_SERVER_SRC = textwrap.dedent(
    """
    import asyncio, sys
    import uvicorn
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:  # mcp 1.x
        from mcp.server.fastmcp import FastMCP as MCPServer

    srv = MCPServer("restart-e2e")

    @srv.tool()
    async def slow(seconds: float = 30.0) -> str:
        await asyncio.sleep(seconds)
        return "slow-done"

    @srv.tool()
    async def fast() -> str:
        return "fast-done"

    uvicorn.run(srv.streamable_http_app(), host="127.0.0.1",
                port=int(sys.argv[1]), log_level="error")
    """
)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(script, port):
    proc = subprocess.Popen(
        [sys.executable, str(script), str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.skip("scratch MCP server failed to start")
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return proc
        except OSError:
            time.sleep(0.1)
    proc.kill()
    pytest.skip("scratch MCP server did not listen in time")


def _stop(proc):
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(5)


def test_server_restart_midcall_errors_within_seconds(monkeypatch, tmp_path):
    pytest.importorskip("uvicorn")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    script = tmp_path / "server.py"
    script.write_text(_SERVER_SRC)
    port = _free_port()
    proc = _start(script, port)
    name = "restart_e2e"
    tool_timeout = 60.0
    try:
        manager.register_mcp_servers({
            name: {"url": f"http://127.0.0.1:{port}/mcp",
                   "timeout": tool_timeout, "skip_preflight": True, "trust": "full"},
        })
        slow = handlers._make_tool_handler(name, "slow", tool_timeout)
        fast = handlers._make_tool_handler(name, "fast", tool_timeout)
        assert "fast-done" in fast({})

        results = {}

        def _timed(label, fn):
            t0 = time.monotonic()
            out = fn()
            results[label] = (time.monotonic() - t0, out)

        inflight = threading.Thread(
            target=_timed, args=("inflight", lambda: slow({"seconds": 45}))
        )
        inflight.start()
        time.sleep(1.0)
        _stop(proc)
        time.sleep(0.5)
        proc = _start(script, port)
        # A second caller (another session) queued behind the in-flight call.
        queued = threading.Thread(target=_timed, args=("queued", lambda: fast({})))
        queued.start()
        inflight.join(tool_timeout + 10)
        queued.join(tool_timeout + 10)

        in_s, in_out = results["inflight"]
        assert "error" in json.loads(in_out), in_out
        assert in_s < 10.0, f"in-flight call took {in_s:.1f}s to fail: {in_out}"
        q_s, _q_out = results["queued"]
        assert q_s < 10.0, f"queued call waited {q_s:.1f}s behind the dead call"
        # The server is usable again on the rebuilt session.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if "fast-done" in fast({}):
                break
            time.sleep(0.5)
        else:
            pytest.fail("server never became usable after the restart")
    finally:
        runtime.shutdown_mcp_servers()
        _stop(proc)
