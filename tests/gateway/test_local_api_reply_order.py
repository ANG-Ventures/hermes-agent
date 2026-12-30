"""LOCAL and API sessions under the default chat queue: a client that never takes its reply holds nothing.

These sessions use the session authority's queue whatever ``gateway.chat_queue_in_process`` says, but no
adapter task sends their reply (a LOCAL viewer reads the event stream, an API caller its own HTTP response),
so the queue never waits for one (``session_ingress.previous_reply_out``). Real GatewayRunner, authority,
drain, SQLite, viewer mailboxes, API routes and sockets; the agent turn is a stand-in.
"""
import asyncio
import json
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from gateway.config import GatewayConfig, Platform, PlatformConfig
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures('authority_cwd_in_tmp')

KEY = 'reply-order-key-long-enough'
SOON = 10  # seconds; main's cap on the wait for a messaging reply was 60


def _states(session):
    """Each message's admission status, oldest first (a settled API row keeps no text to name it by)."""
    rows = session.authority.persistence.admissions.list(session_id=session.sid, pending_only=False)
    return [row.status for row in rows]


class Viewer:
    """An attached client. ``taking`` cleared: its socket takes nothing. ``gone``: its socket is closed."""

    def __init__(self):
        self.taking, self.writing, self.gone, self.completed = threading.Event(), threading.Event(), False, []
        self.taking.set()

    def write(self, frame):
        frame = json.loads(frame) if isinstance(frame, str) else frame
        if (frame.get('params') or {}).get('type') != 'message.complete':
            return True
        self.writing.set()
        self.taking.wait()
        if self.gone:
            raise BrokenPipeError('client gone')
        self.completed.append(frame['params']['payload']['text'])
        return True

    def close(self):
        pass


@pytest_asyncio.fixture
async def sessions(tmp_path, monkeypatch):
    """``open(kind)`` -> a LOCAL or API session with ``say(text)`` on the shipped default queue."""
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from gateway.session_results import execution_result

    runner = GatewayRunner(GatewayConfig())
    assert runner.chat_queue_in_process is True, 'the default, which LOCAL and API sessions do not follow'
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    api = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': KEY}))
    api.gateway_runner = runner
    runner.adapters[Platform.API_SERVER] = api
    turns, ran, replies, responding, clients = {}, [], {}, set(), []

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        ran.append(event.text)
        if event.text in turns:
            await turns[event.text].wait()
        reply = replies.get(event.text, 'reply to ' + event.text)
        execution_result.get()['result'] = {'final_response': reply, 'messages': []}
        return reply
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    @web.middleware
    async def track(request, handler):
        responding.add(asyncio.current_task())
        try:
            return await handler(request)
        finally:
            responding.discard(asyncio.current_task())
    app = web.Application(middlewares=[track])
    app.router.add_post('/api/sessions', api._handle_create_session)
    app.router.add_post('/api/sessions/{session_id}/chat/stream', api._handle_session_chat_stream)
    server = TestServer(app)
    await server.start_server()

    async def post(path, body):
        """A raw client whose small receive buffer fills when it stops reading."""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, (server.host, server.port))
        reader, writer = await asyncio.open_connection(sock=sock, limit=4096)
        clients.append(writer)
        data = json.dumps(body).encode()
        writer.write((f'POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {KEY}\r\nConnection: close\r\n'
                      f'Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n').encode() + data)
        await writer.drain()
        return reader, writer

    async def local():
        viewer = Viewer()
        connection = AuthorityConnection(authority, viewer, {'user_id': 'uid:1000'})
        sid = create_local_session(authority, connection.actor, {
            'request_id': 'open', 'source': 'cli', 'cwd': str(tmp_path), 'toolsets': [], 'model': 'fixture',
            'provider': 'custom', 'base_url': 'http://127.0.0.1:9/v1', 'api_key': 'loopback-only'}).session_id
        attached = await connection.dispatch({'id': 0, 'method': 'session.resume', 'params': {'session_id': sid}})
        assert 'result' in attached, attached

        async def say(text, **params):
            sent = await connection.dispatch({'id': text, 'method': 'prompt.submit', 'params': {
                'session_id': sid, 'input_id': text, 'text': text, **params}})
            assert 'result' in sent, sent
        clients.append(viewer)
        return SimpleNamespace(say=say, client=viewer, sid=sid)

    async def remote():
        reader, _ = await post('/api/sessions', {})
        sid = json.loads((await reader.read()).split(b'\r\n\r\n', 1)[1])['session']['id']

        async def say(text):
            return await post(f'/api/sessions/{sid}/chat/stream', {'message': text})
        return SimpleNamespace(say=say, sid=sid)

    async def open_(kind):
        opened = await (local if kind == 'local' else remote)()
        vars(opened).update(runner=runner, authority=authority, api=api, turns=turns, ran=ran, replies=replies,
                            responding=responding)
        return opened
    try:
        yield open_
    finally:
        for client in clients:
            if isinstance(client, Viewer):
                client.taking.set()
            else:
                client.transport.abort()
        await server.close()


async def _first_reply_stuck(session, kind, how, followers=('two',)):
    """*followers* are queued while turn one runs; returns once one's reply has a client that never takes it."""
    session.turns['one'] = asyncio.Event()
    if kind == 'api':
        session.replies['one'] = 'x' * 12_000_000  # more than the sockets buffer
    else:
        session.client.taking.clear()
        session.client.gone = how == 'closed'
    first = await session.say('one')
    await async_wait_until(lambda: session.ran == ['one'], what='the first turn')
    rest = [await session.say(text) for text in followers]
    await async_wait_until(lambda: len(_states(session)) == 1 + len(followers), what='the followers queued')
    session.turns['one'].set()
    await async_wait_until(lambda: _states(session)[0] == 'terminal', what='the first turn settled')
    if kind == 'local':
        await async_wait_until(session.client.writing.is_set, what='the write to the viewer')
        if how == 'closed':
            session.client.taking.set()  # the write under way fails now
    elif how == 'closed':
        await first[0].readexactly(1)
        first[1].transport.abort()
    return first, rest


@pytest.mark.asyncio
@pytest.mark.parametrize('how', ['hangs', 'closed'])
@pytest.mark.parametrize('kind', ['local', 'api'])
async def test_a_client_that_never_takes_its_reply_does_not_hold_the_session(sessions, kind, how):
    session = await sessions(kind)
    first, rest = await _first_reply_stuck(session, kind, how)
    await async_wait_until(lambda: _states(session) == ['terminal', 'terminal'],
                           timeout=SOON, what='the second turn, behind a reply nobody takes')
    await async_wait_until(lambda: not getattr(session.authority, 'replies_owed', None), timeout=SOON,
                           what='no reply left that the queue would wait for')
    if kind == 'api':
        assert b'reply to two' in await asyncio.wait_for(rest[0][0].read(), SOON)
    if how == 'hangs':
        assert session.responding if kind == 'api' else not session.client.taking.is_set(), 'reply one was taken'
    assert session.ran == ['one', 'two']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['local', 'api'])
async def test_a_slow_then_a_fast_reply_keep_their_order(sessions, kind):
    session = await sessions(kind)
    first, rest = await _first_reply_stuck(session, kind, 'hangs')
    await async_wait_until(lambda: _states(session) == ['terminal', 'terminal'], timeout=SOON, what='turn two')
    if kind == 'local':  # one viewer, one mailbox: the fast reply waits in it behind the slow one
        assert session.client.completed == []
        session.client.taking.set()
        await async_wait_until(lambda: len(session.client.completed) == 2, what='both replies')
        assert session.client.completed == ['reply to one', 'reply to two']
    else:  # each request has its own response, so neither can overtake the other in it
        assert b'reply to two' in await asyncio.wait_for(rest[0][0].read(), SOON)

        async def slow():
            got = 0
            while chunk := await first[0].read(1 << 20):
                got += chunk.count(b'x')
            return got
        assert await asyncio.wait_for(slow(), 60) >= 12_000_000
    assert session.ran == ['one', 'two']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['local', 'api'])
async def test_a_gateway_drain_ends_inside_its_budget_behind_a_stuck_reply(sessions, kind):
    from gateway.run_runtime import managed_turn_count, settle_gateway_runtime
    session = await sessions(kind)
    await _first_reply_stuck(session, kind, 'hangs')
    await async_wait_until(lambda: _states(session) == ['terminal', 'terminal'], timeout=SOON, what='turn two')
    session.runner._draining = True
    started = time.monotonic()
    _, timed_out = await asyncio.wait_for(session.runner._drain_active_agents(5.0, 5.0), 20)
    drained = time.monotonic() - started
    await asyncio.wait_for(settle_gateway_runtime(session.runner, budget=20.0), 20)
    assert drained < 6.0, 'an open API response counts as work, up to the budget'
    assert managed_turn_count(session.runner) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['local', 'api'])
async def test_a_restart_called_off_answers_a_message_queued_during_it(sessions, kind):
    """What does change here by default: the drain that exited for the restart is started again."""
    from gateway.restart_when_idle import _reopen_after_restart
    session = await sessions(kind)
    session.turns['one'] = asyncio.Event()
    await session.say('one')
    await async_wait_until(lambda: session.ran == ['one'], what='the first turn')
    await session.say('two')
    await async_wait_until(lambda: len(_states(session)) == 2, what='the second message queued')
    session.runner._draining = True
    session.turns['one'].set()
    live = session.authority.sessions[session.sid]
    await async_wait_until(lambda: live.task.done(), what='the drain to exit for the restart')
    assert _states(session) == ['terminal', 'queued']
    _reopen_after_restart(session.runner, 'test')
    await async_wait_until(lambda: _states(session) == ['terminal', 'terminal'], timeout=SOON, what='turn two')
    assert session.ran == ['one', 'two']


@pytest.mark.parametrize('kind', ['local', 'api'])
def test_their_adapters_send_never_waits(kind):
    """The queue sends a wake's or a recovered turn's reply through the adapter and waits for that send, so it
    must finish in one step: there is no connection behind it that could hang."""
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.session_local import LocalSessionAdapter
    adapter = (LocalSessionAdapter(SimpleNamespace(runner=None)) if kind == 'local'
               else APIServerAdapter(PlatformConfig(enabled=True)))
    with pytest.raises(StopIteration):
        adapter.send('chat', 'reply').send(None)


@pytest.mark.asyncio
async def test_a_local_send_that_never_returns_does_not_hold_a_restart_past_its_drain_budget(sessions, monkeypatch):
    """Forced: the real send cannot hang (above). The restart drops nothing: message 2 is still queued."""
    from gateway.session_local import LocalSessionAdapter
    from tests.gateway.test_chat_reply_order import _stopped, _stored
    session, sending = await sessions('local'), asyncio.Event()

    async def hung(self, *args, **kwargs):
        sending.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(LocalSessionAdapter, 'send', hung)
    await session.say('one')
    await asyncio.wait_for(sending.wait(), SOON)
    await session.say('two')
    await _stopped(session.runner)
    assert _stored('session_admissions', 'status') == ['terminal', 'queued']
    assert session.ran == ['one']


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['prompt', 'finite'])
async def test_a_local_prompt_under_an_external_drain(sessions, monkeypatch, kind):
    """A person's prompt stays queued and is answered when the drain lifts. A finite one (``chat -q``) gets its
    verdict now: a script waits for it."""
    session = await sessions('local')
    monkeypatch.setattr(session.runner, '_running', True)
    session.runner._enter_external_drain()
    await session.say('one', **({'finite': True} if kind == 'finite' else {}))
    live = session.authority.sessions[session.sid]
    await async_wait_until(lambda: live.task is not None and live.task.done(), timeout=SOON, what='the drain to exit')
    assert _states(session) == ['queued' if kind == 'prompt' else 'terminal']
    session.runner._exit_external_drain()
    if kind == 'prompt':
        await async_wait_until(lambda: _states(session) == ['terminal'], timeout=SOON, what='the answer')
    assert session.ran == (['one'] if kind == 'prompt' else [])
