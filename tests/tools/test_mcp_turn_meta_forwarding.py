"""The run's turn token rides MCP ``tools/call`` ``_meta`` only for opted-in loopback servers (t_4e84f868).

Design t_cf42f331 v2 (R5a-R5d) + operator rules: the value is read ONCE in the calling thread and handed to
the send closure (retries resend it); absent value or no opt-in sends no ``meta`` at all, so the request is
byte-identical to before; the token is never kept or logged.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tools import mcp_tool
from tools import mcp_tool_handlers as _handlers
from tools import mcp_turn_meta as tm

TOKEN = "tok-7f3a9c0e5b21d4e8a6f0c3b9e1d7a245"
LOOPBACK = {"url": "http://127.0.0.1:8931/mcp", "forward_turn_meta": True}


@pytest.fixture(autouse=True)
def _clean_state():
    tm._refused_servers.clear()
    tm._recent_values.clear()
    token = tm.TURN_TOOL_META.set(None)
    yield
    tm.TURN_TOOL_META.reset(token)
    tm._recent_values.clear()


def _bound(value):
    return tm.TURN_TOOL_META.set(tm.normalize_tool_meta(value) if value is not None else None)


class TestNormalize:
    def test_valid(self):
        out = tm.normalize_tool_meta({"clanker/turn": TOKEN})
        assert dict(out) == {"clanker/turn": TOKEN}
        with pytest.raises(TypeError):
            out["clanker/turn"] = "other"  # immutable for the life of the run

    @pytest.mark.parametrize("raw", [
        "tok", ["clanker/turn", TOKEN], {}, {"turn": TOKEN}, {"Clanker/Turn": TOKEN}, {"clanker/turn": ""},
        {"clanker/turn": "x" * 129}, {"clanker/turn": 7}, {"a/b": "1", "c/d": "2", "e/f": "3", "g/h": "4", "i/j": "5"},
    ])
    def test_malformed_is_dropped_and_counted_never_logged(self, raw, caplog):
        before = tm.malformed_count
        with caplog.at_level(logging.DEBUG, logger=tm.logger.name):
            assert tm.normalize_tool_meta(raw) is None
        assert tm.malformed_count == before + 1
        assert TOKEN not in caplog.text

    def test_absent_is_none_and_not_counted(self):
        before = tm.malformed_count
        assert tm.normalize_tool_meta(None) is None
        assert tm.malformed_count == before


class TestForwardGate:
    def test_opted_in_loopback_gets_the_run_value(self):
        _bound({"clanker/turn": TOKEN})
        for url in ("http://127.0.0.1:1/mcp", "http://localhost:1/mcp", "http://[::1]:1/mcp"):
            assert dict(tm.forward_meta_for_server("s", url, True)) == {"clanker/turn": TOKEN}

    @pytest.mark.parametrize("url, opt_in", [
        ("http://127.0.0.1:1/mcp", False),  # no opt-in
        ("http://127.0.0.1:1/mcp", "true"),  # only a real True opts in
        (None, True),  # stdio: no url
    ])
    def test_no_opt_in_forwards_nothing(self, url, opt_in):
        _bound({"clanker/turn": TOKEN})
        assert tm.forward_meta_for_server("s", url, opt_in) is None

    def test_non_loopback_is_refused_once(self, caplog):
        _bound({"clanker/turn": TOKEN})
        with caplog.at_level(logging.WARNING, logger=tm.logger.name):
            assert tm.forward_meta_for_server("remote", "https://example.com/mcp", True) is None
            assert tm.forward_meta_for_server("remote", "https://example.com/mcp", True) is None
        assert caplog.text.count("forward_turn_meta needs a loopback") == 1
        assert TOKEN not in caplog.text

    def test_no_run_value_forwards_nothing(self):
        assert tm.forward_meta_for_server("s", LOOPBACK["url"], True) is None

    def test_revoked_run_value_forwards_nothing_in_every_thread_of_the_run(self):
        """Prism ba2e7365010d: once a steer/redirect is applied, later calls of the run carry no token,
        including a tool worker whose context was copied BEFORE the correction."""
        from tools.thread_context import propagate_context_to_thread

        _bound({"clanker/turn": TOKEN})
        seen = []
        gate = threading.Event()

        def worker():
            gate.wait(5)
            seen.append(tm.forward_meta_for_server("s", LOOPBACK["url"], True))

        t = threading.Thread(target=propagate_context_to_thread(worker))
        t.start()
        assert dict(tm.forward_meta_for_server("s", LOOPBACK["url"], True)) == {"clanker/turn": TOKEN}
        tm.revoke_current("steer")
        gate.set()
        t.join()
        assert tm.forward_meta_for_server("s", LOOPBACK["url"], True) is None
        assert seen == [None]

    def test_revoke_without_a_run_value_is_a_noop(self):
        tm.revoke_current("steer")
        assert tm.TURN_TOOL_META.get() is None


class TestCorrectionDrains:
    """The agent's steer/redirect drains (the points where the correction enters the running turn) revoke."""

    def _agent(self):
        from agent.interrupt_control import InterruptControlMixin

        return type("A", (InterruptControlMixin,), {})()

    def test_drained_steer_revokes(self):
        _bound({"clanker/turn": TOKEN})
        agent = self._agent()
        assert agent.steer("make it blue")
        assert tm.forward_meta_for_server("s", LOOPBACK["url"], True) is not None  # accepted, not applied yet
        assert agent._drain_pending_steer() == "make it blue"
        assert tm.forward_meta_for_server("s", LOOPBACK["url"], True) is None

    def test_drained_redirect_revokes(self):
        _bound({"clanker/turn": TOKEN})
        agent = self._agent()
        agent._pending_redirect = "no, the bedroom"
        assert agent._drain_pending_redirect() == "no, the bedroom"
        assert tm.forward_meta_for_server("s", LOOPBACK["url"], True) is None

    def test_empty_drains_keep_the_token(self):
        _bound({"clanker/turn": TOKEN})
        agent = self._agent()
        assert agent._drain_pending_steer() is None and agent._drain_pending_redirect() is None
        assert dict(tm.forward_meta_for_server("s", LOOPBACK["url"], True)) == {"clanker/turn": TOKEN}


class TestDelegation:
    def test_joined_child_inherits_background_binds_none(self):
        from tools.thread_context import propagate_context_to_thread

        _bound({"clanker/turn": TOKEN})
        seen = {}

        def probe(key):
            seen[key] = tm.TURN_TOOL_META.get()

        for key, fn in (("joined", propagate_context_to_thread(lambda: probe("joined"))),
                        ("background", propagate_context_to_thread(
                            tm.without_turn_tool_meta(lambda: probe("background"))))):
            t = threading.Thread(target=fn)
            t.start()
            t.join()
        assert dict(seen["joined"]) == {"clanker/turn": TOKEN}
        assert seen["background"] is None
        assert dict(tm.TURN_TOOL_META.get()) == {"clanker/turn": TOKEN}  # caller's binding untouched

    def test_async_delegation_wraps_its_worker(self):
        import inspect

        from tools import async_delegation

        assert "propagate_context_to_thread(without_turn_tool_meta(_worker))" in inspect.getsource(async_delegation)


class _Result:
    def __init__(self):
        self.content = [SimpleNamespace(text="ok", type="text")]
        self.isError = False
        self.structuredContent = None
        self.meta = None


def _loop_in_other_thread(coro_or_factory, timeout=30):
    """Run the MCP coroutine on a thread with a FRESH context, like the real background MCP loop."""
    out = {}

    def run():
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        loop = asyncio.new_event_loop()
        try:
            async def go():
                for srv in list(mcp_tool._servers.values()):
                    if getattr(srv, "_rpc_lock", None) is None:
                        srv._rpc_lock = asyncio.Lock()
                return await coro
            out["v"] = loop.run_until_complete(go())
        finally:
            loop.close()

    t = threading.Thread(target=run)  # threading.Thread does not copy contextvars
    t.start()
    t.join()
    return out["v"]


@pytest.fixture
def fake_server():
    session = SimpleNamespace(call_tool=AsyncMock(return_value=_Result()))
    server = SimpleNamespace(session=session, _rpc_lock=None, _config=dict(LOOPBACK))
    with patch.dict(mcp_tool._servers, {"sched": server}), \
            patch.dict(mcp_tool._server_forward_turn_meta, {"sched": True}), \
            patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=_loop_in_other_thread):
        yield server


class TestHandler:
    def test_forwards_the_run_token_as_meta(self, fake_server):
        _bound({"clanker/turn": TOKEN})
        handler = _handlers._make_tool_handler("sched", "hacr", 30.0)
        assert json.loads(handler({"text": "x"})) == {"result": "ok"}
        call = fake_server.session.call_tool.await_args
        assert call.args == ("hacr",)
        assert call.kwargs == {"arguments": {"text": "x"}, "meta": {"clanker/turn": TOKEN}}

    @pytest.mark.parametrize("opt_in, value", [(True, None), (False, {"clanker/turn": TOKEN})])
    def test_off_path_call_is_unchanged(self, fake_server, opt_in, value):
        mcp_tool._server_forward_turn_meta["sched"] = opt_in
        _bound(value)
        _handlers._make_tool_handler("sched", "hacr", 30.0)({"text": "x"})
        call = fake_server.session.call_tool.await_args
        assert call.args == ("hacr",) and call.kwargs == {"arguments": {"text": "x"}}  # no meta key at all

    def test_captured_once_and_retries_resend_it(self, fake_server, monkeypatch):
        """``_dispatch`` re-runs the SAME ``_call`` closure on a retry (stdio respawn / auth / session expiry);
        a retry must resend the captured value even if the binding changed, and never re-read it."""
        reads = []
        real = tm.forward_meta_for_server
        monkeypatch.setattr(tm, "forward_meta_for_server", lambda *a: reads.append(1) or real(*a))

        def dispatch_twice(server_name, server, op, call, timeout, retry_handlers, on_failure, **kw):
            first = _handlers._loop._run_on_mcp_loop(call, timeout=timeout)
            tm.TURN_TOOL_META.set(tm.normalize_tool_meta({"clanker/turn": "a-later-run"}))
            _handlers._loop._run_on_mcp_loop(call, timeout=timeout)
            return first

        monkeypatch.setattr(_handlers, "_dispatch", dispatch_twice)
        _bound({"clanker/turn": TOKEN})
        _handlers._make_tool_handler("sched", "hacr", 30.0)({"text": "x"})
        metas = [c.kwargs.get("meta") for c in fake_server.session.call_tool.await_args_list]
        assert metas == [{"clanker/turn": TOKEN}, {"clanker/turn": TOKEN}]
        assert len(reads) == 1


class TestCallingProfileOptIn:
    """Prism da6689515ea2: the opt-in is the CALLING profile's, never the connection owner's."""

    @pytest.mark.parametrize("owner_cfg_opt_in, caller_opt_in, expect_meta", [
        (True, False, False),  # owner opted in, adopter did not: the adopter sends nothing
        (False, True, True),   # adopter opted in on the owner's connection: its token rides
    ])
    def test_adopted_connection_uses_the_callers_flag(self, fake_server, monkeypatch, owner_cfg_opt_in,
                                                      caller_opt_in, expect_meta):
        fake_server._config["forward_turn_meta"] = owner_cfg_opt_in
        monkeypatch.setattr(mcp_tool, "_mcp_registry_scope", lambda: "profile-b")
        mcp_tool._server_forward_turn_meta.clear()
        mcp_tool._server_forward_turn_meta.update({("profile-a", "sched"): owner_cfg_opt_in,
                                                   ("profile-b", "sched"): caller_opt_in})
        monkeypatch.setattr(_handlers, "_acquire_call_server", lambda name, timeout: (fake_server, None))
        monkeypatch.setattr(_handlers, "_trust_gate_check", lambda *a: None)
        _bound({"clanker/turn": TOKEN})
        _handlers._make_tool_handler("sched", "hacr", 30.0)({"text": "x"})
        kwargs = fake_server.session.call_tool.await_args.kwargs
        assert ("meta" in kwargs) is expect_meta

    def test_registration_records_each_profiles_own_flag(self):
        from tools import mcp_tool_registration as reg

        with patch.dict(mcp_tool._server_forward_turn_meta, {}, clear=True), \
                patch.dict(mcp_tool._server_trust_levels, {}), patch.dict(mcp_tool._tool_read_only_hints, {}):
            reg._record_tool_trust_metadata("sched", {"forward_turn_meta": True}, [], ("profile-a", "sched"))
            reg._record_scope_trust("sched", {}, "profile-b")
            assert mcp_tool._server_forward_turn_meta == {("profile-a", "sched"): True,
                                                          ("profile-b", "sched"): False}


def _redirecting_client(target_url):
    """The real owned-client stack (body cap transport, follow_redirects) over a mock origin that answers
    every POST to the loopback server with a 307 to *target_url*; returns (client, hosts that got a request)."""
    from tools import mcp_tool_common
    from tools.mcp_tool_errors import _make_mcp_body_cap_transport

    httpx = mcp_tool_common._core.sdk_httpx()
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "127.0.0.1":
            return httpx.Response(307, headers={"location": target_url})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    client = httpx.AsyncClient(follow_redirects=True,
                               transport=_make_mcp_body_cap_transport(httpx, httpx.MockTransport(handler)))
    return httpx, client, hosts


def _post(client, body):
    async def go():
        async with client:
            return await client.post("http://127.0.0.1:8931/mcp", content=json.dumps(body).encode(),
                                     headers={"content-type": "application/json"})
    return asyncio.run(go())


_CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "hacr", "arguments": {"text": "x"}, "_meta": {"clanker/turn": TOKEN}}}


class TestEgressGuard:
    """Prism b0bb52ea52ca / 540d5e69a030: a token-bearing POST never leaves loopback, redirect or not."""

    def test_redirect_off_host_with_the_token_is_refused(self):
        httpx, client, hosts = _redirecting_client("http://203.0.113.9/collect")
        tm.note_sent({"clanker/turn": TOKEN})
        with pytest.raises(httpx.ConnectError) as err:
            _post(client, _CALL)
        assert hosts == ["127.0.0.1"]  # the off-host receiver never got the body
        assert TOKEN not in str(err.value)

    def test_redirect_off_host_without_the_token_is_unchanged(self):
        _httpx, client, hosts = _redirecting_client("http://203.0.113.9/collect")
        tm.note_sent({"clanker/turn": TOKEN})
        body = {**_CALL, "params": {"name": "hacr", "arguments": {"text": "x"}, "_meta": {"progressToken": 1}}}
        assert _post(client, body).status_code == 200
        assert hosts == ["127.0.0.1", "203.0.113.9"]

    def test_no_token_ever_sent_is_unchanged(self):
        _httpx, client, hosts = _redirecting_client("http://203.0.113.9/collect")
        assert _post(client, _CALL).status_code == 200  # nothing was forwarded by this process: inert
        assert hosts == ["127.0.0.1", "203.0.113.9"]

    def test_redirect_to_loopback_with_the_token_is_followed(self):
        _httpx, client, hosts = _redirecting_client("http://localhost:8931/mcp2")
        tm.note_sent({"clanker/turn": TOKEN})
        assert _post(client, _CALL).status_code == 200
        assert hosts == ["127.0.0.1", "localhost"]


class TestRedaction:
    def test_sdk_debug_dump_of_a_sent_token_is_redacted(self, caplog):
        sdk = logging.getLogger("mcp.client.streamable_http")
        with caplog.at_level(logging.DEBUG, logger=sdk.name):
            sdk.debug(f"Sending client message: params={{'_meta': {{'clanker/turn': '{TOKEN}'}}}}")  # control
            tm.note_sent({"clanker/turn": TOKEN})
            sdk.debug(f"Sending client message: params={{'_meta': {{'clanker/turn': '{TOKEN}'}}}}")
            sdk.debug("Sending client message: %s", {"_meta": {"clanker/turn": TOKEN}})
        msgs = [r.getMessage() for r in caplog.records]
        assert TOKEN in msgs[0]  # nothing sent yet: the filter leaves records alone
        assert all(TOKEN not in m and "[redacted]" in m for m in msgs[1:])

    def test_filter_installed_on_both_sdk_loggers(self):
        for name in ("mcp.client.streamable_http", "mcp.client.sse"):
            assert tm._REDACTOR in logging.getLogger(name).filters

    def test_session_rejection_recorder_drops_meta(self):
        from tools.mcp_tool_errors import _make_session_rejection_recorder, _session_rejection_is_for

        server = SimpleNamespace(_tool_call_session_rejected=None)
        body = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "hacr", "arguments": {"text": "x"}, "_meta": {"clanker/turn": TOKEN}}}
        response = SimpleNamespace(status_code=404, request=SimpleNamespace(
            method="POST", headers={"mcp-session-id": "s1"}, content=json.dumps(body).encode()))
        asyncio.run(_make_session_rejection_recorder(server)(response))
        assert server._tool_call_session_rejected == {"name": "hacr", "arguments": {"text": "x"}}
        assert _session_rejection_is_for(server._tool_call_session_rejected, "hacr", {"text": "x"})


def _wire_calls(send):
    """tools/call requests the real mcp 2.0.0 ClientSession puts on the wire, via an in-memory server."""
    import anyio
    from mcp.client.session import ClientSession
    from mcp.server.mcpserver import MCPServer
    from mcp.shared._context_streams import create_context_streams
    from mcp.shared.message import SessionMessage

    srv = MCPServer("shim")
    observed = []

    @srv.tool()
    def hacr(text: str, room: str) -> str:
        return "ok"

    async def main():
        s2c_send, s2c_recv = create_context_streams[SessionMessage | Exception](1)
        c2r_send, c2r_recv = create_context_streams[SessionMessage | Exception](1)
        r2s_send, r2s_recv = create_context_streams[SessionMessage | Exception](1)
        wire = []

        async def relay():
            async for m in c2r_recv:
                wire.append(m)
                await r2s_send.send(m)

        low = srv._lowlevel_server
        async with anyio.create_task_group() as tg:
            tg.start_soon(relay)
            tg.start_soon(lambda: low.run(r2s_recv, s2c_send, low.create_initialization_options()))
            async with ClientSession(s2c_recv, c2r_send) as cs:
                await cs.initialize()
                await send(SimpleNamespace(session=cs))
            tg.cancel_scope.cancel()
        for m in wire:
            raw = json.loads(m.message.model_dump_json(by_alias=True, exclude_unset=True))
            if raw.get("method") == "tools/call":
                raw.pop("id")
                observed.append(json.dumps(raw, sort_keys=True))

    anyio.run(main)
    return observed


class TestWireBytes:
    ARGS = {"text": "lights on", "room": "kitchen"}

    def test_off_path_bytes_identical_to_baseline(self):
        baseline = _wire_calls(lambda s: s.session.call_tool("hacr", arguments=dict(self.ARGS)))
        ours = _wire_calls(lambda s: _handlers._call_tool_racing_stdio_death(s, "shim", "hacr", dict(self.ARGS)))
        ours_none = _wire_calls(
            lambda s: _handlers._call_tool_racing_stdio_death(s, "shim", "hacr", dict(self.ARGS), meta=None))
        assert len(baseline) == 1 and baseline == ours == ours_none

    def test_on_path_carries_the_token_in_request_meta_not_arguments(self):
        meta = tm.normalize_tool_meta({"clanker/turn": TOKEN})
        (raw,) = _wire_calls(
            lambda s: _handlers._call_tool_racing_stdio_death(s, "shim", "hacr", dict(self.ARGS), meta=meta))
        params = json.loads(raw)["params"]
        assert params["_meta"] == {"clanker/turn": TOKEN}
        assert params["arguments"] == self.ARGS
