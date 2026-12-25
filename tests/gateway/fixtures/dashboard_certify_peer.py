"""``scripts/certify/dashboard_loop_certify.py`` as a process against a real gateway API and a loopback model.

argv: the harness's own arguments. Writes its exit code, output, JSON report and what the gateway stored to
``receipt.json``; the caller asserts.
"""
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import traceback
from http.server import ThreadingHTTPServer

from tests.gateway.fixtures.warm_client_peer import ModelPeer

HARNESS = Path(__file__).resolve().parents[3] / 'scripts' / 'certify' / 'dashboard_loop_certify.py'


class HoldingPeer(ModelPeer):
    """Holds the ``--client-gone`` child's turn (it asks for ``sleep 120``) until the run is over."""

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.rfile = io.BytesIO(body)
        if b'sleep 120' in body:
            self.server.release.wait(120)
        super().do_POST()


async def probe(peer, out, argv):
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.registry import register_provider
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    runner = GatewayRunner()
    await initialize_session_authority(runner, profile_id=os.environ['HERMES_HOME'], instance_id='certify')
    api = await start_gateway_api(runner)
    register_provider(StubAuthProvider())  # the liveness probe reads /api/auth/providers: 503 without one
    report = Path(os.environ['HERMES_HOME']) / 'report.json'
    env = {**os.environ, 'CERTIFY_BASE': f'http://127.0.0.1:{api.socket.getsockname()[1]}', 'CERTIFY_NO_LOGIN': '1',
           'CERTIFY_SESSION_TOKEN': web_server._SESSION_TOKEN}
    try:
        run = await asyncio.to_thread(
            subprocess.run, [sys.executable, str(HARNESS), *argv, '--json-out', str(report)],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=150, check=False)
        out.update(code=run.returncode, stdout=run.stdout[-4000:], stderr=run.stderr[-3000:],
                   report=json.loads(report.read_text()) if report.exists() else None,
                   prompts=[json.dumps(r.get('messages', [])[-1:])[:200] for r in peer.requests if r.get('tools')],
                   largest_prompt=max((len(json.dumps(r.get('messages', []))) for r in peer.requests), default=0))
    finally:
        peer.release.set()
        await stop_gateway_api(api)


def main():
    peer = ThreadingHTTPServer(('127.0.0.1', 0), HoldingPeer)
    peer.requests, peer.held, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, TERMINAL_ENV='local')
    home, out = Path(os.environ['HERMES_HOME']), {}
    (home / 'config.yaml').write_text(
        f'model:\n  default: local\n  provider: custom\n  base_url: {url}\n'
        'platform_toolsets:\n  cli: [todo]\n'
        'dashboard:\n  ws_orphan_reap_grace_s: 2\n  ws_orphan_activity_stale_s: 0\n'
        'gateway:\n  standalone: true\n'
        'auxiliary:\n  title_generation:\n    enabled: false\n')
    try:
        asyncio.run(probe(peer, out, sys.argv[1:]))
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
