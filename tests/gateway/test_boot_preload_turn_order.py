"""No turn starts until the boot preload has finished (t_3d23aaf7).

The session authority schedules turns it recovered from the previous life before the boot preload has
imported the tree. Both import in their own thread, and two threads inside one import cycle end in
``_DeadlockError`` or a half-initialized module, so the turn failed. ``gateway.boot_preload.hold_turns``
is the one ordering rule; nothing here depends on which module the two meet in.
"""
import asyncio
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import boot_preload
from gateway.session_authority import SessionAuthority
from tests.gateway.fixtures.local_recovery_probe import Model, child_env, daemon, rpc, websocket
from tests.gateway.test_native_telegram_startup_recovery import wait_for


class TimedModel(Model):
    def do_POST(self):
        self.server.times.append(time.time())
        super().do_POST()


def _last_user_text(request):
    return str(next((m['content'] for m in reversed(request['messages']) if m['role'] == 'user'), ''))


@pytest.mark.slow_test(180, reason="two real daemon boots, each with the full module preload")
@pytest.mark.platforms("linux")
def test_recovered_spooled_and_first_inbound_turns_run_once_after_the_preload(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user, order = tmp_path / 'state', tmp_path / 'user', tmp_path / 'order.jsonl'
    home.mkdir(mode=0o700)
    user.mkdir()
    model = ThreadingHTTPServer(('127.0.0.1', 0), TimedModel)
    model.requests, model.times = [], []
    model.blocked, model.release = threading.Event(), threading.Event()
    threading.Thread(target=model.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{model.server_port}/v1'
    config = {
        'model': {'provider': 'custom', 'default': 'local-wire-stub', 'base_url': base},
        'gateway': {'multiplex_profiles': False},
        'auxiliary': {'title_generation': {'enabled': False}},
        'platform_toolsets': {'telegram': [], 'cli': []}, 'terminal': {'cwd': str(home)}}
    (home / 'config.yaml').write_text(json.dumps(config))
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=base, PYTHONUNBUFFERED='1',
               BOOT_ORDER_LOG=str(order))

    async def bot_chat(desc):
        async with websocket(home, desc) as ws:
            created = await rpc(ws, 'session.create', request_id='bot', source='gui', toolsets=[], cwd=str(home))
            sid = created['result']['session_id']
            renamed = await rpc(ws, 'session.mutate', session_id=sid, request_id='name',
                                expected_revision=created['result']['revision'], operation='rename',
                                payload={'title': 'Bot Chat'})
            assert 'result' in renamed, renamed
            return sid

    def events(name):
        lines = order.read_text().splitlines() if order.exists() else []
        return [e for e in map(json.loads, lines) if e['event'] == name]

    def answers(chat):
        return [e['text'] for e in events('sent') if e['chat'] == chat and 'RECOVERY_ACK_' in e['text']]

    def logs():
        return '\n'.join(p.read_text() for p in (*home.glob('*.log'), *(home / 'logs').glob('*.log')))[-15000:]

    try:
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            sid = asyncio.run(bot_chat(desc))
        # What the previous life left behind: a queued Bot Chat delivery and a spooled chat follow-up.
        # The daemon below adds a user message that arrives as soon as the platform connects.
        from gateway.config import Platform
        from gateway.fork_ext.restart_followups import spool_dir, spool_followup
        from gateway.session import SessionSource
        from tools.bot_live_delivery import _locked, _read, _write
        key = 'd' * 32
        owner = dict(profile_home=str(home), session_id=sid, lease_id='departed', live_session_id='old')
        with _locked(home) as mailbox:
            receipt = mailbox / f'{key}.json'
            _write(receipt, dict(delivery_id=key, id=key, owner=owner, **owner, status='queued',
                                 message='RECOVERED_TURN', created_at=1, sequence=1))
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='101', chat_type='dm', user_id='101')
        assert spool_followup('agent:main:telegram:dm:101', 'SPOOLED_TURN', source.to_dict(), home=home)
        config['platforms'] = {'telegram': {'enabled': True, 'extra': {'dm_policy': 'allowlist'}}}
        (home / 'config.yaml').write_text(json.dumps(config))
        env.update(TELEGRAM_BOT_TOKEN='owned-loopback-fixture', TELEGRAM_ALLOWED_USERS='101,202')
        model.times.clear()

        with daemon(root, home, env, barrier=True, fixture='boot_preload_turn_daemon.py'):
            wait_for(lambda: _read(receipt)['status'] in {'settled', 'failed'}, logs)
            settled = _read(receipt)
            assert settled['status'] == 'settled' and 'RECOVERY_ACK_' in settled['reply'], (settled, logs())
            wait_for(lambda: answers('101') and answers('202'), logs)
            wait_for(lambda: not list(spool_dir(home).glob('*.json')), logs)
        assert events('parked'), 'the preload no longer imports run_agent: this test proves nothing'
        texts = [_last_user_text(r) for r in model.requests]
        for text in ('RECOVERED_TURN', 'SPOOLED_TURN', 'INBOUND_TURN'):
            assert sum(text in t for t in texts) == 1, (text, texts)
        assert len(answers('101')) == 1 and len(answers('202')) == 1, events('sent')
        assert min(model.times) >= events('preload_end')[0]['at'], 'a turn ran while the preload was importing'
    finally:
        model.shutdown()
        model.server_close()


def _drain_probe(stopping):
    claims = []

    async def claim(ref, live):
        claims.append(ref.session_id)

    authority = SimpleNamespace(sessions={'s': object()}, _claim_with_retry=claim,
                                _drain_stopping=lambda ref, live: stopping)
    return SessionAuthority._drain(authority, SimpleNamespace(session_id='s')), claims


@pytest.mark.asyncio
@pytest.mark.parametrize('stopping, claimed', [(False, ['s']), (True, [])])
async def test_a_drain_claims_only_after_the_hold_and_not_when_the_gateway_stopped_in_it(stopping, claimed):
    boot_preload.hold_turns()
    try:
        drain, claims = _drain_probe(stopping)
        task = asyncio.create_task(drain)
        for _ in range(5):
            await asyncio.sleep(0)
        assert claims == [] and not task.done()
        boot_preload.release_turns()
        await asyncio.wait_for(task, 5)
        assert claims == claimed
    finally:
        boot_preload.release_turns()


@pytest.mark.asyncio
async def test_a_drain_outside_boot_never_waits():
    drain, claims = _drain_probe(stopping=True)
    await asyncio.wait_for(drain, 5)
    assert claims == ['s']
