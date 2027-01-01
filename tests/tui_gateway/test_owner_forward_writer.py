"""A prompt the TUI backend forwards to the chat's owner keeps its writer (t_7056f975).

Only the backend saw the command that made the text, so the owner stored every forwarded text as the person's. The
forward, the owner's dispatch, its contract check and its admission are real; the socket and the turn are not.
"""
import asyncio
import contextlib
import threading
from types import SimpleNamespace

import pytest

from gateway import written
from gateway.session_authority import LiveSession, SessionAuthority, admission_row
from gateway.session_controls import AuthorityConnection
from persistence_assembly import open_persistence, profile_scope
from session_rules import origin
from tests.fixtures.storage_seed import seed_session
from tui_gateway import owner_forward, server
from hermes_cli.gateway_client import GatewayClientError, rpc_error

KEY = "chat"
NATIVE = {"user_id": "desktop", "native_bootstrap": True}
BACKEND = {**NATIVE, "backend_forward": True}  # the ticket ``_Relay`` dials with when it has a writer to name


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, KEY, "test")
    authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id="owned", instance_id="gateway",
                                 persistence=db, epoch=db.runtime.begin_epoch(instance_id="gateway"))
    authority.sessions[KEY] = LiveSession(SimpleNamespace(platform=None, user_id="desktop"), "route")
    monkeypatch.setattr(authority, "_schedule", lambda ref: None)
    yield authority
    db.close()


def _connection(authority, identity):
    return AuthorityConnection(authority, SimpleNamespace(write=lambda _frame: True), dict(identity))


def _stored_origins(authority):
    rows = [admission_row(r) for r in authority.persistence.admissions.list(session_id=KEY, pending_only=False)]
    return [written.claimed(row)[0].origin for row in rows]


def _wire(monkeypatch, connection, *, knows_field=True):
    """``forward_prompt`` talks to *connection* on this test's loop."""
    loop, sent = asyncio.get_running_loop(), []

    class Client:
        events = asyncio.Queue()

        async def rpc(self, method, **params):
            sent.append((method, params))
            if "host_prompt" in params and not knows_field:
                raise rpc_error({"code": 4001, "message": "unknown field", "data": {"reason": "invalid_params"}})
            reply = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
                connection.dispatch({"id": 1, "method": method, "params": params}), loop))
            if "error" in reply:
                raise rpc_error(reply["error"])
            return reply["result"]

    @contextlib.asynccontextmanager
    async def connect(_home, _endpoint, **_ticket):
        client = Client()
        client.events = asyncio.Queue()
        client.events.put_nowait(GatewayClientError("gone"))  # nothing to relay
        yield client
    monkeypatch.setattr(owner_forward, "discover_owner", lambda _home: "ready")
    monkeypatch.setattr(owner_forward, "connect_owner", connect)
    monkeypatch.setattr(server, "_emit", lambda *_a: None)
    return sent


async def _submit(session, text, **params):
    refusal = SimpleNamespace(ledger_status="started")
    reply = await asyncio.to_thread(server._submit_to_ledger_owner, "r", "ui", session, text, params, refusal)
    assert reply.get("result", {}).get("forwarded") is True, reply


@pytest.mark.asyncio
@pytest.mark.parametrize("knows_field", [True, False])
async def test_a_forwarded_text_keeps_its_writer(owner, monkeypatch, tmp_path, knows_field):
    connection = _connection(owner, BACKEND)
    sent = _wire(monkeypatch, connection, knows_field=knows_field)
    session = {"session_key": KEY, "profile_home": str(tmp_path)}
    try:
        server._note_directive(session, "skill", {"type": "send", "message": "do the skill"}, "")
        await _submit(session, "do the skill")
        await _submit(session, "do the skill")  # typed: the command's one send is used up
        server._note_host_prompt(session, "card done", "wake")  # /retry of a wake
        await _submit(session, "card done")
        await _submit(session, "widget intent", display_kind="hidden")
        await _submit(session, "ship it")
        origins = _stored_origins(owner)
        assert len(origins) == 5  # an owner that predates the field still takes each prompt once
        if knows_field:
            assert origins == [None, "human", "wake", None, "human"]
        assert [params.get("host_prompt") for method, params in sent if method == "prompt.submit"
                and params["text"] == "ship it"] == [None]
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity, sent", [
    ({"user_id": "desktop"}, {"origin": "wake"}), (NATIVE, {"origin": "wake"}),
    (BACKEND, {"origin": 1}), (BACKEND, {"origin": "wake", "extra": 1}),
    (BACKEND, {"origin": "human"}), (BACKEND, {"origin": "review"})])  # no TUI command's text has these writers
async def test_a_client_does_not_name_the_writer(owner, identity, sent):
    connection = _connection(owner, identity)
    try:
        await connection.dispatch({"id": 1, "method": "session.resume", "params": {"session_id": KEY}})
        params = {"session_id": KEY, "text": "ship it", "submission_id": "s"}
        reply = await connection.dispatch({"id": 2, "method": "prompt.submit", "params": {**params, "host_prompt": sent}})
        assert reply["error"]["data"]["reason"] == "invalid_params" and _stored_origins(owner) == []
        reply = await connection.dispatch({"id": 3, "method": "prompt.submit", "params": params})
        assert "result" in reply and _stored_origins(owner) == ["human"]
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
async def test_every_writer_a_retry_names_is_one_the_owner_takes(owner, monkeypatch, tmp_path, mode):
    """A refused origin is resent without the field and stored as the person's, so none a command can name is refused."""
    monkeypatch.setattr(origin, "_mode", lambda *_a: mode)
    connection = _connection(owner, BACKEND)
    _wire(monkeypatch, connection)
    expected = []
    try:
        for writer in origin.ORIGINS:
            session = {"session_key": KEY, "profile_home": str(tmp_path), "history_lock": threading.RLock(), "history_version": 0,
                       "history": [{"role": "user", "content": f"by {writer}", "origin": writer},
                                   {"role": "assistant", "content": "ok"}]}
            server._note_retried_prompt(session, session["history"][0], f"by {writer}")
            if writer == "review":  # a review's transcript is never stored; were one sent, it would name nobody
                assert server._forwarded_host_prompt(session, "by review", {}) == {"origin": None}
                continue
            if not origin.user_indices(session["history"]):
                continue  # /retry cannot pick this row under this switch
            await _submit(session, f"by {writer}")
            expected.append(writer)
        assert _stored_origins(owner) == expected and len(expected) >= 5
    finally:
        await connection.close()
