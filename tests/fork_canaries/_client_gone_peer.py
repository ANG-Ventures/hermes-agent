"""A real gateway API, a loopback model that holds, and clients in their own processes that are SIGKILLed.

argv: nothing runs the gateway side and writes what each case ended as to ``receipt.json`` (the canary asserts);
``client <ws url> <create params> <prompt>...`` is one client.
"""
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import traceback
import uuid

GRACE_S = 2
SETTLE_S = 10  # far under the hold: only an interrupt ends a held turn this soon


def client(url, create, *prompts):
    """Open a session, submit *prompts* and stay until killed."""
    from websockets.sync.client import connect
    ws = connect(url, open_timeout=60, max_size=None)

    def call(method, params):
        rid = uuid.uuid4().hex
        ws.send(json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params}))
        while (reply := json.loads(ws.recv(timeout=60))).get('id') != rid:
            pass
        return reply
    created = call('session.create', {'request_id': uuid.uuid4().hex, **json.loads(create)})
    sid = (created.get('result') or {}).get('session_id')
    sent = [call('prompt.submit', {'session_id': sid, 'text': text, 'submission_id': uuid.uuid4().hex})
            for text in prompts] if sid else []
    print(json.dumps({'sid': sid, 'errors': [r['error'] for r in (created, *sent) if 'error' in r]}), flush=True)
    while True:
        ws.recv()


async def probe(model, held, release, out):
    import websockets
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import web_server
    from tests.gateway.fixtures.warm_client_peer import Socket
    from tests.waiting import async_wait_until, kill_if_alive, pid_gone

    home = Path(os.environ['HERMES_HOME'])
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='client-gone')
    api = await start_gateway_api(runner)
    url = f'ws://127.0.0.1:{api.socket.getsockname()[1]}/api/ws?token={web_server._SESSION_TOKEN}'
    children, sockets = [], []

    def rows(sql, sid):
        with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True, timeout=10) as conn:
            return [list(row) for row in conn.execute(sql, (sid,))]

    def cause(sid):  # what the turn record says stopped it
        admission = rows('SELECT admission_id FROM session_admissions WHERE target_session_id=? ORDER BY seq', sid)[0][0]
        stored = authority.persistence.admissions.settled_result(admission_id=admission).result
        return stored['result'].get('interrupt_message')

    def turns(sid):
        return rows('SELECT status, outcome FROM session_admissions WHERE target_session_id=? ORDER BY seq', sid)

    async def start(case, source, *more):
        child = await asyncio.create_subprocess_exec(
            sys.executable, __file__, 'client', url,
            json.dumps({'source': source, 'toolsets': ['terminal']}), f'HOLD {case}', *more,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        children.append(child)
        ready = json.loads(await asyncio.wait_for(child.stdout.readline(), 90))
        assert not ready['errors'], ready
        await async_wait_until(lambda: case in held, timeout=60)
        return child, ready['sid']

    async def attach(sid):
        sock = Socket(await websockets.connect(url, max_size=None))
        sockets.append(sock)
        return sock, (await sock.rpc('session.resume', {'session_id': sid})).get('result') or {}

    async def kill(child):
        child.kill()
        await child.wait()

    async def stopped(sid):
        try:
            await async_wait_until(lambda: turns(sid)[0][0] == 'terminal', timeout=SETTLE_S)
        except AssertionError:
            pass
        return turns(sid)[0]

    async def come_back(sid, case):
        sock, resumed = await attach(sid)
        mark = len(sock.events)
        reply = await sock.rpc('prompt.submit', {'session_id': sid, 'text': f'AGAIN {case}',
                                                 'submission_id': uuid.uuid4().hex})
        done = await sock.event('message.complete', sid, mark, 30) if 'error' not in reply else None
        return {'running': resumed.get('running'), 'submit': reply.get('error'), 'answered': 'four' in json.dumps(done)}

    async def alone(source):
        child, sid = await start(source, source)
        await kill(child)
        got = {'turn': await stopped(sid)}
        if got['turn'][0] == 'terminal':
            await async_wait_until(lambda: rows('SELECT ended_at FROM sessions WHERE id=?', sid)[0][0], timeout=SETTLE_S)
            got['end_reason'] = rows('SELECT end_reason FROM sessions WHERE id=?', sid)[0][0]
            got['cause'] = cause(sid)
            got['back'] = await come_back(sid, source)
        out[source] = got

    async def queued():
        child, sid = await start('queued', 'gui', 'WAITING message')
        written = home / 'background.pid'
        await async_wait_until(lambda: written.exists() and written.read_text().strip(), timeout=30)
        pid = int(written.read_text())
        await kill(child)
        got = {'turn': await stopped(sid)}
        if got['turn'][0] == 'terminal':  # the drain exits on a held queue; an unheld one it runs first
            await async_wait_until(lambda: (task := authority.sessions[sid].task) is None or task.done(), timeout=30)
        got['waiting'], got['waiting_ran'] = turns(sid)[1], model.saw('WAITING')
        got['background_alive'] = not pid_gone(pid)
        if got['turn'][0] == 'terminal':
            got['back'] = await come_back(sid, 'queued')
            await async_wait_until(lambda: all(t[0] == 'terminal' for t in turns(sid)), timeout=30)
            got['waiting_ran_after'], got['turns'] = model.saw('WAITING'), turns(sid)
        kill_if_alive(pid)
        out['queued'] = got

    async def kept(case, before):
        """Another client is attached before the kill (*before*), or comes back inside the grace."""
        child, sid = await start(case, 'gui')
        if before:
            await attach(sid)
        await kill(child)
        if not before:
            await attach(sid)
        # health: allow HX013 -- a Stop that must never come: outlast the grace it would come after
        await asyncio.sleep(GRACE_S + 3)
        out[case] = {'turn': turns(sid)[0]}

    async def busy():
        """The default rule: the held model call keeps the turn's activity clock fresh, so nobody stops it."""
        configure(home, model, stale=600)
        child, sid = await start('busy', 'gui')
        await kill(child)
        # health: allow HX013 -- a Stop that must never come: outlast three graces
        await asyncio.sleep(3 * GRACE_S + 1)
        out['busy'] = {'turn': turns(sid)[0], 'checking': sid in getattr(authority, 'client_gone_stops', ())}

    try:
        for case in (alone('gui'), alone('tui'), queued(), kept('watched', True), kept('returned', False), busy()):
            await case
    finally:
        release.set()
        for child in children:
            if child.returncode is None:
                child.kill()
        for sock in sockets:
            await sock.ws.close()
        await stop_gateway_api(api)


def configure(home, model, stale):
    (home / 'config.yaml').write_text(
        f'model:\n  default: local\n  provider: custom\n  base_url: {model.base_url}\n'
        f'dashboard:\n  ws_orphan_reap_grace_s: {GRACE_S}\n  ws_orphan_activity_stale_s: {stale}\n'
        'gateway:\n  standalone: true\n'
        'auxiliary:\n  title_generation:\n    enabled: false\n')


def main():
    from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
    home, held, release, seen = Path(os.environ['HERMES_HOME']), set(), threading.Event(), []

    def answer(record):
        messages = record['body'].get('messages') or []
        asked = next((json.dumps(m['content']) for m in reversed(messages) if m['role'] == 'user'), '')
        seen.append(asked)
        if 'HOLD' not in asked or 'AGAIN' in asked:
            return Text('four')
        if 'queued' in asked and messages[-1]['role'] != 'tool':
            return ToolCall('terminal', {'command': f'echo $$ > {home}/background.pid; exec sleep 300', 'background': True})
        held.add(asked.split('HOLD ')[1].split()[0].strip('"\\'))
        release.wait(120)
        return Text('late')

    class Model(FakeLLMServer):
        def saw(self, text):
            return any(text in asked for asked in seen)
    model = Model(answer)
    model.start()
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=model.base_url, TERMINAL_ENV='local')
    configure(home, model, stale=0)
    out = {}
    try:
        asyncio.run(probe(model, held, release, out))
    finally:
        (home / 'receipt.json').write_text(json.dumps(out, default=str))


if __name__ == '__main__':
    if sys.argv[1:2] == ['client']:
        client(*sys.argv[2:])
    status = 0
    try:
        main()
    except BaseException:
        traceback.print_exc()
        status = 1
    os._exit(status)
