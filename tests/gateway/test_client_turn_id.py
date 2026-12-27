"""A client names its turn on ``prompt.submit`` and the name comes back on ``tool.start`` and on MCP calls.

The voice hub submits over ``/api/ws`` and must tell which spoken turn a house command belongs to (G1-03).
"""
import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket
from tests.gateway.test_surface_admission import _authority
from tests.waiting import async_wait_until

A, B, C = 'a' * 32, 'b' * 32, 'c' * 32
MALFORMED = ['A' * 32, 'a' * 31, 'a' * 33, 'g' * 32, 'a' * 32 + '\n', '', 7, True, ['a' * 32]]

# argv: the file every tools/call is recorded in.
MCP_SERVER = '''import json, sys
for line in sys.stdin:
    r = json.loads(line); method = r.get("method"); ident = r.get("id")
    if ident is None: continue
    if method == "initialize":
        result = {"protocolVersion": r["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "house", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "act", "description": "act in the house",
                             "inputSchema": {"type": "object", "properties": {"turn": {"type": "string"}}}}]}
    elif method == "tools/call":
        with open(sys.argv[1], "a") as f: f.write(json.dumps(r["params"]) + "\\n")
        result = {"content": [{"type": "text", "text": "done"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
'''


class ModelPeer(BaseHTTPRequestHandler):
    """Each turn calls ``act`` on both servers with the turn's own text, then answers. HOLD_TURN waits first."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body.get('messages') or [{'role': 'tool'}]
        self.server.requests.append(body)
        message = {'role': 'assistant', 'content': 'ok'}
        if messages[-1]['role'] == 'user':
            text = str(messages[-1]['content'])
            if 'HOLD_TURN' in text:
                self.server.held.set()
                self.server.release.wait(60)
            message = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'index': i, 'id': f'{server}-{len(messages)}', 'type': 'function', 'function': {
                    'name': f'mcp__{server}__act', 'arguments': json.dumps({'turn': text})}}
                for i, server in enumerate(('opted', 'plain'))]}
        choice = {'index': 0, 'finish_reason': 'tool_calls' if message.get('tool_calls') else 'stop',
                  'delta' if body.get('stream') else 'message': message}
        frame = json.dumps({'id': 'm', 'model': 'local', 'choices': [choice],
                            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}})
        payload = (f'data: {frame}\n\ndata: [DONE]\n\n' if body.get('stream') else frame).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if body.get('stream') else 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def _calls(path):
    """``{turn text: _meta}`` of every recorded tools/call."""
    return {call['arguments']['turn']: call.get('_meta') or {}
            for call in map(json.loads, path.read_text().splitlines())}


@pytest.mark.platforms('posix')
@pytest.mark.live_system_guard_bypass
@pytest.mark.slow_test(240, reason='boots a real gateway daemon; the managed case also starts one interpreter per turn')
@pytest.mark.parametrize('managed', [False, True], ids=['in_process', 'managed_worker'])
def test_the_name_comes_back_from_a_real_gateway(tmp_path, managed):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests, peer.held, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'house.py').write_text(MCP_SERVER)
    seen = {name: tmp_path / f'{name}.jsonl' for name in ('opted', 'plain')}
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False, 'managed_workers': managed},
        'model': {'provider': 'custom', 'default': 'local', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}},
        'platform_toolsets': {'cli': ['opted', 'plain']},
        'mcp_servers': {name: {'command': sys.executable, 'args': [str(home / 'house.py'), str(path)], 'trust': 'full',
                               **({'send_turn_id': True} if name == 'opted' else {})} for name, path in seen.items()}}))
    env = child_env() | dict(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
                             OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1')

    def rows():
        with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
            return {rid: (status, json.loads(payload)) for rid, status, payload in db.execute(
                'SELECT request_id, status, payload_json FROM session_admissions')}

    async def drive(desc):
        async with websocket(home, desc) as ws:
            created = (await rpc(ws, 'session.create', request_id='named', source='cli', cwd=str(home), model='local',
                                 provider='custom', base_url=url, api_key='loopback-only', toolsets=['opted', 'plain'],
                                 ignore_rules=True))['result']
            sid = created['session_id']

            async def submit(name, **extra):
                return await rpc(ws, 'prompt.submit', session_id=sid, submission_id=name, text=name, **extra)

            async def settled(name):
                await async_wait_until(lambda: rows()[name][0] == 'terminal', timeout=90, what=f'{name} settled')

            refused = [await submit('bad', client_turn_id=value) for value in MALFORMED]
            assert 'result' in await submit('HOLD_TURN', client_turn_id=A)
            assert await asyncio.to_thread(peer.held.wait, 90)
            assert 'result' in await submit('queued', client_turn_id=B)
            peer.release.set()
            await settled('HOLD_TURN')
            await settled('queued')
            assert 'result' in await submit('unnamed')
            await settled('unnamed')
            assert 'result' in await submit('later', client_turn_id=C)
            await settled('later')
            resumed = (await rpc(ws, 'session.resume', session_id=sid))['result']
            replay = await rpc(ws, 'session.events.since', session_id=sid, replay_epoch=resumed['replay_epoch'],
                               last_sequence=0)
            return created, resumed, refused, replay['result']['events']

    try:
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            created, resumed, refused, events = asyncio.run(drive(desc))
        log = (home / 'restart.log').read_text()[-3000:]
        if managed:
            with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
                assert db.execute('SELECT COUNT(*) FROM worker_executions').fetchone() == (4,)
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()

    assert created['info']['client_turn_id'] is True and resumed['info']['client_turn_id'] is True
    assert [reply['error']['message'] for reply in refused] == ['invalid_params'] * len(MALFORMED), refused
    names = {'HOLD_TURN': A, 'queued': None, 'unnamed': None, 'later': C}
    opted, plain = _calls(seen['opted']), _calls(seen['plain'])
    assert {turn: meta.get('hermes/client_turn_id') for turn, meta in opted.items()} == names, log
    assert all(meta.get('hermes/turn_id') for meta in opted.values()), opted
    assert set(plain) == set(names) and not any('hermes/' in key for meta in plain.values() for key in meta), plain
    starts = [event['payload'] for event in events if event['type'] == 'tool.start']
    assert len(starts) == 8, starts
    assert {start['args']['turn']: start.get('client_turn_id') for start in starts} == names
    assert all('client_turn_id' not in event['payload'] for event in events if event['type'] == 'tool.complete')
    assert not any(name in json.dumps(peer.requests) for name in (A, B, C)), 'the name never reaches the model'
    print(json.dumps({'managed_worker': managed, 'mcp_meta_opted_in': opted, 'mcp_meta_not_opted_in': plain,
                      'tool_start': [[s['name'], s['args']['turn'], s.get('client_turn_id')] for s in starts],
                      'advertised': [created['info']['client_turn_id'], resumed['info']['client_turn_id']]}, indent=1))


@pytest.mark.asyncio
async def test_a_submit_behind_a_running_turn_is_stored_and_retried_as_an_unnamed_one(tmp_path, monkeypatch):
    from gateway.session_controls import AuthorityConnection
    from gateway.session_surface import surface_client_turn_id
    from persistence.authority.vocabulary import admission_fingerprint

    ran, entered, go = [], asyncio.Event(), asyncio.Event()

    async def answer(event):
        ran.append((event.text, surface_client_turn_id()))
        entered.set()
        await go.wait()
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})

    async def submit(request_id, **extra):
        return (await connection.dispatch({'id': 1, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': request_id, 'text': request_id, **extra}}))['result']
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        await submit('first', client_turn_id=A)
        await asyncio.wait_for(entered.wait(), 10)
        queued = await submit('named', client_turn_id=B)
        await submit('typed')
        # A lost reply: the same request, name included, is the same admission although the name was dropped.
        assert (await submit('named', client_turn_id=B))['admission_id'] == queued['admission_id']
        go.set()
        await authority.sessions['s'].task
    finally:
        go.set()
        await connection.close()
    assert ran[0] == ('first', A) and all(name is None for _text, name in ran[1:]), ran
    assert surface_client_turn_id() is None
    payloads = {row.request_id: row.payload for row in authority.persistence.admissions.list(session_id='s', pending_only=False)}
    assert payloads['first']['surface_v1'] == {'client_turn_id': A}
    assert {**payloads['named'], 'text': 'typed'} == payloads['typed'], 'stored exactly as a submit without the field'
    with closing(sqlite3.connect(tmp_path / 'state.db')) as db:
        digests = dict(db.execute('SELECT request_id, payload_digest FROM session_admissions'))
    # The fingerprint of an unnamed submit is over its whole stored payload, as before the field existed.
    assert digests['typed'] == admission_fingerprint(
        canonical_target='s', payload={'input': payloads['typed'], 'intent': 'queue'})


@pytest.mark.parametrize('value', MALFORMED)
def test_a_malformed_name_is_refused_by_admission_and_from_a_worker(value):
    from gateway.run_turn_progress import publish_worker_tool_event
    from gateway.session_surface import admit_surface, restore_surface
    from persistence.core.errors import AuthorityRefusal

    for check in (admit_surface, restore_surface):
        with pytest.raises(AuthorityRefusal, match='invalid_params'):
            check({'client_turn_id': value})
    frame = {'type': 'tool.start', 'tool_call_id': 'c', 'name': 'terminal', 'args': {}, 'client_turn_id': value}
    assert publish_worker_tool_event(None, 's', 1, frame) is False


def test_only_tool_start_frames_may_carry_the_name():
    from gateway.run_turn_progress import publish_worker_tool_event

    frame = {'type': 'tool.complete', 'tool_call_id': 'c', 'name': 'terminal', 'args': {}, 'result': '', 'is_error': False}
    assert publish_worker_tool_event(None, 's', 1, {**frame, 'client_turn_id': A}) is False
