"""A local chat's goal under ``hermes pause``, in a real GatewayRunner + session authority + WS API.

A turn is running when the pause lands. It ends, is judged ``continue``, and its continuation goes through the
durable queue. Writes receipt.json: the goal turns the model saw while paused and after the resume.
"""
import asyncio
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback

CONTINUATION = '[Continuing toward your standing goal]'


async def probe():
    from agent import estop
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from hermes_cli.goals import manager as goals
    from tests.gateway.fixtures.local_recovery_probe import Model, rpc
    from websockets.asyncio.client import connect

    verdicts = iter(['continue'])  # the turn under the pause; the continuation's own turn is done
    goals.judge_goal = lambda *a, **k: (next(verdicts, 'done'), 'as scripted', False, None, False)
    home = Path(os.environ['HERMES_HOME'])
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.requests, peer.blocked, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url)
    (home / 'config.yaml').write_text(json.dumps({
        'model': {'provider': 'custom', 'default': 'loopback', 'base_url': url}, 'goals': {'checkin_minutes': 0},
        'auxiliary': {'title_generation': {'enabled': False}}, 'platform_toolsets': {'cli': []}}))
    runner = GatewayRunner()
    await initialize_session_authority(runner, profile_id=str(home), instance_id='estop-goal-probe')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True

    def goal_turns():
        return sum(str(next((m.get('content') for m in reversed(body['messages']) if m['role'] == 'user'), ''))
                   .startswith(CONTINUATION) for body in peer.requests)

    def rows():
        import sqlite3
        with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True) as db:
            return [status for request_id, status in db.execute('SELECT request_id, status FROM session_admissions')
                    if request_id.startswith('["goal-continuation"')]

    async def until(done, what):
        deadline = time.monotonic() + 20
        while not await asyncio.to_thread(done):
            assert time.monotonic() < deadline, (what, rows(), goal_turns())
            await asyncio.sleep(.05)

    receipt = {}
    try:
        ticket = mint_ticket(user_id='owner', provider='fixture')
        async with connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket, max_queue=None) as ws:
            sid = (await rpc(ws, 'session.create', request_id='goal', source='tui', cwd=str(home),
                             toolsets=[]))['result']['session_id']
            await rpc(ws, 'slash.exec', session_id=sid, command='goal write the probe')
            await rpc(ws, 'prompt.submit', session_id=sid, input_id='running', text='BLOCK_STARTED')
            assert await asyncio.to_thread(peer.blocked.wait, 30), 'model never reached'
            estop.engage(reason='maintenance window')
            peer.release.set()
            await until(lambda: rows() == ['terminal'], 'the continuation met the pause')
            await runner._goal_idle_wake_scan()
            receipt['paused'] = {'goal_turns': goal_turns(), 'rows': rows()}
            estop.disengage()
            drop, cut = runner._drop_held_continuation, []

            async def die(session_id, held):
                cut.append(held)
                raise OSError('the gateway died here')
            runner._drop_held_continuation = die
            await runner._goal_idle_wake_scan()
            runner._drop_held_continuation = drop
            receipt['cut_short'] = len(cut) == 1
            await runner._goal_idle_wake_scan()
            await until(lambda: rows() == ['terminal', 'terminal'], 'the continuation ran after the resume')
            await runner._goal_idle_wake_scan()
            receipt['resumed'] = {'goal_turns': goal_turns(), 'rows': rows()}
            source = next(e.origin for e in runner.session_store.list_sessions() if e.session_id == sid)
            await runner._admit_goal_continuation(source, cut[0]['prompt'], cut[0]['round'], None, cut[0]['id'])
            receipt['admitted_again'] = rows()
    finally:
        await stop_gateway_api(api)
        peer.shutdown()
        (home / 'receipt.json').write_text(json.dumps(receipt))


if __name__ == '__main__':
    status = 0
    try:
        asyncio.run(probe())
    except BaseException:
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
