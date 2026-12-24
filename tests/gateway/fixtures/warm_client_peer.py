"""The voice warm client's wire against a real gateway: ``/api/ws``, the canonical dispatcher, a real turn.

Frames are the ones pipecat-house-voice exports (``tests/fixtures/warm_wire_contract.json``). Steps are
recorded here and asserted by the caller, so the receipt names what the gateway refused.
"""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import threading
import traceback

from tests.waiting import async_wait_until

FRAMES = json.loads((Path(__file__).resolve().parents[2] / 'fixtures' / 'warm_wire_contract.json').read_text())['frames']


def frame(method, **changed):
    """The client's own params for *method*; a ``None`` drops the key."""
    params = next(f['params'] for f in FRAMES if f['method'] == method)
    return {key: value for key, value in {**params, **changed}.items() if value is not None}


class ModelPeer(BaseHTTPRequestHandler):
    """USE_TOOL in the newest message calls ``tool_search``; HOLD blocks until released; else ``four``."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data": []}')

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.requests.append(request)
        last = json.dumps((request.get('messages') or [''])[-1])
        if 'HOLD' in last:
            self.server.held.set()
            self.server.release.wait(20)
        tool = 'USE_TOOL' in last and any(t['function']['name'] == 'tool_search' for t in request.get('tools') or [])
        message = {'role': 'assistant', 'content': 'four'}
        if tool:
            message = {'role': 'assistant', 'content': None, 'tool_calls': [{
                'index': 0, 'id': 'c1', 'type': 'function', 'function': {
                    'name': 'tool_search', 'arguments': '{"queries": ["todo"]}'}}]}
        finish = 'tool_calls' if tool else 'stop'
        base = {'id': 'x', 'created': 1, 'model': 'local',
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream' if request.get('stream') else 'application/json')
            self.end_headers()
            if request.get('stream'):
                for delta, reason in ((message, None), ({}, finish)):
                    self.wfile.write(('data: ' + json.dumps({**base, 'object': 'chat.completion.chunk', 'choices': [
                        {'index': 0, 'delta': delta, 'finish_reason': reason}]}) + '\n\n').encode())
                self.wfile.write(b'data: [DONE]\n\n')
            else:
                self.wfile.write(json.dumps({**base, 'object': 'chat.completion', 'choices': [
                    {'index': 0, 'message': message, 'finish_reason': finish}]}).encode())
        except OSError:  # the interrupted turn hung up
            pass


class Socket:
    def __init__(self, ws):
        self.ws, self.events, self.replies, self.sent = ws, [], {}, 0
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for raw in self.ws:
            data = json.loads(raw)
            if data.get('method') == 'event':
                self.events.append(data['params'])
            elif 'id' in data:
                self.replies[data['id']] = data

    async def rpc(self, method, params):
        self.sent += 1
        rid = f'warm-{self.sent}'
        await self.ws.send(json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params}))
        await async_wait_until(lambda: rid in self.replies, timeout=20)
        return self.replies[rid]

    async def event(self, kind, sid=None, after=0, timeout=25):
        def found():
            return [e for e in self.events[after:] if e['type'] == kind and sid in (None, e.get('session_id'))]
        try:
            await async_wait_until(found, timeout=timeout)
        except (AssertionError, TimeoutError):
            return None
        return found()[0].get('payload') or {}


async def probe(peer, out):
    import websockets
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionRef
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket

    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=os.environ['HERMES_HOME'], instance_id='warm')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    ticket = mint_ticket(user_id='voice', provider='local-fixture')
    ws = await websockets.connect(f'ws://127.0.0.1:{api.socket.getsockname()[1]}/api/ws?ticket={ticket}')
    sock, store = Socket(ws), authority.persistence.sessions
    try:
        out['ready'] = await sock.event('gateway.ready') is not None
        first = await sock.rpc('session.create', frame('session.create'))
        second = await sock.rpc('session.create', frame('session.create', profile=None))
        out['create'], out['create_without_profile'] = first.get('error'), second.get('error')
        if out['create'] or out['create_without_profile']:
            return
        sid, other = first['result']['session_id'], second['result']['session_id']
        out.update(distinct=sid != other, info=first['result']['info'],
                   stored=[store.get(s).source for s in (sid, other)])

        mark = len(sock.events)
        out['submit'] = (await sock.rpc('prompt.submit', frame(
            'prompt.submit', session_id=sid, text='USE_TOOL two plus two'))).get('error')
        if out['submit']:
            return
        out['complete'] = await sock.event('message.complete', sid, mark)
        out['tool_start'] = await sock.event('tool.start', sid, mark, 1)
        out['tool_complete'] = await sock.event('tool.complete', sid, mark, 1)
        agent = authority.agent(SessionRef(authority.profile_id, sid))
        out['agent_scope'] = getattr(agent, '_declared_cache_scope', None)
        out['agent_platform'] = getattr(agent, 'platform', None)
        out['stored_after_turn'] = store.get(sid).source
        context = frame('prompt.submit')['system_context']
        turns = [r['messages'] for r in peer.requests if r.get('tools')]
        out['context_in_system'] = [context in str(m[0].get('content')) for m in turns if m[0]['role'] == 'system']
        out['context_in_user'] = any(context in str(m.get('content')) for t in turns for m in t if m['role'] == 'user')

        # A turn that names no context must not inherit the previous turn's.
        mark, seen = len(sock.events), len(peer.requests)
        await sock.rpc('prompt.submit', frame('prompt.submit', session_id=sid, text='plain', system_context=None))
        await sock.event('message.complete', sid, mark)
        out['context_left_over'] = any(context in str(r['messages'][0].get('content'))
                                       for r in peer.requests[seen:] if r.get('tools'))

        mark = len(sock.events)
        await sock.rpc('prompt.submit', frame('prompt.submit', session_id=sid, text='HOLD the line'))
        out['held'] = await asyncio.to_thread(peer.held.wait, 20)
        out['interrupt'] = (await sock.rpc('session.interrupt', frame('session.interrupt', session_id=sid))).get('error')
        out['interrupted'] = await sock.event('message.complete', sid, mark, 10)
        peer.release.set()
        closed = await sock.rpc('session.close', frame('session.close', session_id=sid))
        out['close'], out['closed'] = closed.get('error'), closed.get('result')
        if closed.get('result'):
            await async_wait_until(lambda: store.get(sid).ended_at is not None, timeout=10)
        out['ended'], out['other_open'] = store.get(sid).ended_at is not None, store.get(other).ended_at is None
        out['closed_again'] = (await sock.rpc('session.close', frame('session.close', session_id=sid))).get('result')
    finally:
        peer.release.set()
        await ws.close()
        await stop_gateway_api(api)


def main():
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests, peer.held, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, TERMINAL_ENV='local')
    home, out = Path(os.environ['HERMES_HOME']), {}
    (home / 'config.yaml').write_text(
        f'model:\n  default: local\n  provider: custom\n  base_url: {url}\n'
        'platform_toolsets:\n  cli: [todo]\n'
        # One authority, no multiplex registry: a named profile's route keys need the standalone mode.
        'gateway:\n  standalone: true\n'
        'auxiliary:\n  title_generation:\n    enabled: false\n')
    try:
        asyncio.run(probe(peer, out))
    finally:
        (home / 'receipt.json').write_text(json.dumps(out, default=str))


if __name__ == '__main__':
    status = 0
    try:
        main()
    except BaseException:
        traceback.print_exc()
        status = 1
    os._exit(status)
