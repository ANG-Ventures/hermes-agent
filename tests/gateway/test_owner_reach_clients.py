"""What counts as the owner when a request names nobody: desktop, web, terminal and API server clients.

Requests sent from a client's timer are found by ``tests-js/owner-reach-client-polls.test.ts``.
"""

import asyncio
import types

import httpx
import pytest

from gateway import owner_reach, session_server_requests
from gateway.config import PlatformConfig


@pytest.fixture
def seen(monkeypatch):
    seen = []
    monkeypatch.setattr(owner_reach, "_active", types.SimpleNamespace(
        saw=lambda platform, kind, idle=0.0: seen.append(kind), gap=lambda why: seen.append(("gap", why))))
    return seen


# Sent when a client connects, reconnects or shows a chat, or by a script or another gateway.
BY_ITSELF = [
    ("subagent.roster", {}), ("session.resume", {"session_id": "s"}), ("session.activate", {"session_id": "s"}),
    ("session.history", {}), ("approval.pending", {}), ("approval.received", {}), ("model.options", {}),
    ("setup.runtime_check", {}), ("free_tier.status", {}), ("provider.auth.status", {}), ("i18n.catalog", {}),
    ("projects.tree", {}), ("connectors.accounts", {}), ("wake.start", {"surface": "gui"}), ("wake.stop", {}),
    ("complete.path", {"word": "@file:"}), ("config.set", {"key": "display.in_app_tips", "value": "true"}),
    ("cron.manage", {"action": "list"}), ("plugins.manage", {"action": "presence", "names": []}),
    ("plugins.manage", {"action": "auto_update"}), ("reload.mcp", {"confirm": True, "rev": "2"}),
    ("profiles.configure", {"name": "default", "ui_meta": {"hermes-bots-groups": {}}}),
    ("session.automation", {"kind": "heartbeat", "call": "due_prompt"}), ("slash.exec", {"command": "goal status"}),
    ("session.create", {"source": "tool"}), ("session.create", {"source": "oneshot"}),
    ("prompt.submit", {"text": "x", "finite": True}), ("prompt.submit", {"text": "x", "display_kind": "process"}),
    ("client.activity", {"idle_seconds": 40, "away": True}), ("client.activity", {}), ("terminal.resize", {"cols": 80}),
]
BY_HAND = [
    ("prompt.submit", {"text": "x"}), ("prompt.submit", {"text": "x", "display_kind": "hidden"}),
    ("wake.start", {"persist": True}), ("wake.stop", {"persist": True}), ("complete.path", {"word": "@file:src"}),
    ("config.set", {"key": "model"}), ("cron.manage", {"action": "run"}),
    ("plugins.manage", {"action": "auto_update", "enable": False}), ("reload.mcp", {"confirm": True}),
    ("profiles.configure", {"name": "default", "ui_meta": {"color": "red"}}), ("profiles.configure", {"name": "x"}),
    ("session.automation", {"kind": "goal", "call": "set"}), ("slash.exec", {"command": "goal clear"}),
    ("session.create", {"source": "cli"}), ("session.interrupt", {}), ("approval.respond", {}),
    ("a.method.added.later", {}),
]


@pytest.mark.parametrize("method,params", BY_ITSELF)
def test_what_a_client_sends_by_itself_is_not_him(seen, method, params):
    owner_reach.saw_request({"id": 1, "method": method, "params": params})
    assert seen == []


@pytest.mark.parametrize("method,params", BY_HAND)
def test_what_he_does_by_hand_is(seen, method, params):
    owner_reach.saw_request({"id": 1, "method": method, "params": params})
    assert seen == [method]


@pytest.mark.parametrize("path,counts", [
    ("/api/git/review/pr-list", False), ("/api/relay/a/api/git/review/pr-list", False),
    ("/api/profiles/sessions/pull-requests", False), ("/api/git/review/commit", True), ("/api/git/review/create-pr", True),
])
def test_a_post_a_client_sends_by_itself_is_not_him(seen, path, counts):
    owner_reach.saw_http("POST", path)
    assert bool(seen) is counts


def test_the_automatic_requests_exist():
    from gateway.owner_reach_requests import AUTOMATIC, AUTOMATIC_WHEN
    from tui_gateway.contracts.registry import CANONICAL_METHODS, METHODS
    assert not (AUTOMATIC | set(AUTOMATIC_WHEN)) - {"gateway.ping"} - set(METHODS) - set(CANONICAL_METHODS)
    assert not AUTOMATIC & set(AUTOMATIC_WHEN)


@pytest.mark.parametrize("asked,answer,counts", [
    ("window.read", {"result": {"value": "x"}}, False), ("theme.apply", {"result": {}}, False),
    ("clarify", {"error": {"code": 4404}}, False), ("clarify", {"result": {"value": "yes"}}, True),
    ("sudo", {"result": {"value": ""}}, True), (None, {"result": {}}, True),
])
def test_an_answer_counts_unless_the_window_gave_it(seen, monkeypatch, asked, answer, counts):
    if asked:
        monkeypatch.setitem(session_server_requests._open, "srq-1", session_server_requests._Pending("s", method=asked))
    owner_reach.saw_request({"id": "srq-1", **answer})
    assert bool(seen) is counts


@pytest.mark.asyncio
@pytest.mark.parametrize("path,message,counts", [
    ("/api/pty", {"text": "y"}, True), ("/api/pty", {"bytes": b"\x1b[A"}, True),
    ("/api/pty", {"text": "\x1b[200~pasted\x1b[201~"}, True), ("/api/pty", {"text": "\x1b[RESIZE:80;24]"}, False),
    ("/api/pty", {"text": "\x1b[?62;4c\x1b[12;40R"}, False), ("/api/host-terminal", {"text": "\x1b[RESIZE:80;24]y"}, True),
    ("/api/display/ws", {"bytes": b"RFB 003.008\n"}, False), ("/api/display/ws", {"bytes": b"\x03" + bytes(9)}, False),
    ("/api/display/ws", {"bytes": b"\x05" + bytes(5)}, True), ("/api/console", {"text": "{}"}, True),
    ("/api/relay/a/api/pty", {"text": "\x1b[RESIZE:80;24]"}, False), ("/api/relay/a/api/pty", {"text": "y"}, True),
    ("/api/relay/a/api/ws", {"text": '{"method": "subagent.roster"}'}, False),
    ("/api/relay/a/api/ws", {"text": '{"method": "prompt.submit", "params": {"text": "x"}}'}, True),
])
async def test_a_socket_message_counts_when_he_typed_or_clicked(seen, path, message, counts):
    sent = {"type": "websocket.receive", **message}

    async def receive():
        return sent

    assert await owner_reach.watch_listener({"type": "websocket", "path": path}, receive)() is sent
    assert bool(seen) is counts, seen


def test_the_session_socket_reports_each_request_itself():
    assert owner_reach.watch_listener({"type": "websocket", "path": "/api/ws"}, print) is print


# ── a refused request is not his ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_api_server_reports_only_a_request_it_lets_in(seen, unused_tcp_port, monkeypatch):
    from gateway.platforms.api_server import APIServerAdapter
    key = "k3y-" + "9f2c71d8a6b04e53" * 3
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": key, "host": "127.0.0.1", "port": unused_tcp_port}))
    assert await adapter.connect()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{unused_tcp_port}", trust_env=False) as client:
            for headers in ({}, {"Authorization": "Bearer wrong"}):
                refused = await client.post("/api/sessions", json={}, headers=headers)
                assert refused.status_code == 401
            for path in ("/nothing/here", "/api/cron/fire"):
                assert (await client.post(path, json={})).status_code in (401, 404)
            assert seen == []
            allowed = {"Authorization": f"Bearer {key}"}
            await client.get("/api/sessions", headers=allowed)
            assert seen == []
            assert (await client.post("/api/sessions", json={}, headers=allowed)).status_code < 300
            assert set(seen) == {"POST /api/sessions"}
    finally:
        await adapter.disconnect()


def test_an_object_without_a_method_is_let_in_and_not_reported(seen):
    check = owner_reach.reports_admitted(lambda self, request: None)
    assert check(None, types.SimpleNamespace(headers={}, remote="127.0.0.1")) is None
    assert seen == []


@pytest.mark.asyncio
async def test_the_listener_reports_only_a_request_it_lets_in(seen, monkeypatch):
    from gateway.run_api import GatewayRuntimeAPI
    from hermes_cli import web_server
    for key, value in {"bound_host": "127.0.0.1", "bound_port": 9119, "auth_required": False}.items():
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    runner = types.SimpleNamespace(_draining=False, session_runtime_descriptor=None)
    listener = GatewayRuntimeAPI(web_server.app, runner, web_server.app)
    signed_in = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=listener), base_url="http://127.0.0.1:9119") as client:
        async def post(path, headers):
            return (await client.post(path, json={}, headers=headers)).status_code

        assert await post("/api/no-such-route", {}) == 401
        assert await post("/api/no-such-route", {**signed_in, "Host": "evil.example"}) == 400
        await post("/api/cron/fire", {})  # public: checked by its own handler, sent by a machine
        await post("/api/audio/stt-lease", signed_in)  # the desktop's own
        await client.get("/api/status", headers=signed_in)
        assert seen == []
        await post("/api/no-such-route", signed_in)
        assert seen == ["POST /api/no-such-route"]


@pytest.mark.asyncio
async def test_a_plugin_request_another_process_answers_is_reported(seen, monkeypatch):
    from starlette.responses import JSONResponse
    from hermes_cli import web_server

    async def hosted(request, name):
        return JSONResponse({})

    async def allowed(name):
        return False

    for key, value in {"bound_host": "127.0.0.1", "bound_port": 9119, "auth_required": False}.items():
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    monkeypatch.setattr(web_server, "forward_secondary_plugin_request", hosted)
    monkeypatch.setattr(web_server, "_plugin_api_request_refused", allowed)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_server.app), base_url="http://127.0.0.1:9119") as client:
        assert (await client.post("/api/plugins/kanban/tasks", json={})).status_code == 401
        assert seen == []
        signed_in = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}
        assert (await client.post("/api/plugins/kanban/tasks", json={}, headers=signed_in)).status_code == 200
    assert seen == ["POST /api/plugins/kanban/tasks"]


@pytest.mark.asyncio
async def test_the_sign_in_gate_refuses_before_anything_is_reported(seen, monkeypatch):
    from hermes_cli import web_server
    for key, value in {"bound_host": "0.0.0.0", "bound_port": 9119, "auth_required": True}.items():
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_server.app), base_url="http://10.0.0.1:9119") as client:
        assert (await client.post("/api/no-such-route", json={})).status_code == 401
        assert (await client.post("/auth/password-login", json={})).status_code >= 400
    assert seen == []


@pytest.mark.asyncio
async def test_a_refused_socket_reads_no_message(seen, monkeypatch):
    """Why the listener may count every message a socket reads: each checks the caller first."""
    from gateway.run_api import GatewayRuntimeAPI
    from hermes_cli import web_server
    for key, value in {"bound_host": "127.0.0.1", "bound_port": 9119, "auth_required": False}.items():
        monkeypatch.setattr(web_server.app.state, key, value, raising=False)
    listener = GatewayRuntimeAPI(
        web_server.app, types.SimpleNamespace(_draining=False, session_runtime_descriptor=None), web_server.app)
    for path in ("/api/pty", "/api/console", "/api/host-terminal", "/api/display/ws", "/api/audio/transcribe-stream",
                 "/api/relay/x/api/pty"):
        messages = [{"type": "websocket.connect"}, {"type": "websocket.receive", "text": "y"}]
        sent = []

        async def receive():
            return messages.pop(0) if messages else {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            sent.append(message["type"])

        await asyncio.wait_for(listener(
            {"type": "websocket", "path": path, "raw_path": path.encode(), "query_string": b"", "subprotocols": [],
             "headers": [(b"host", b"127.0.0.1:9119")], "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 9119),
             "scheme": "ws", "root_path": ""}, receive, send), 20)
        assert "websocket.close" in sent, path
        assert seen == [], path
