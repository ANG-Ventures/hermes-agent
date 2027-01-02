"""The voice warm client (pipecat-house-voice ``tier3_warm_client.py``) on the gateway's own dispatcher.

Its label is no surface, it names every pooled session alike, and it sends neither a submission id nor an
execution generation. The 2026-12-22 parity merge refused each of those, so a pool host could not move (t_435f47e2).
"""
from dataclasses import asdict
import json
from pathlib import Path
import subprocess
import sys

import pytest
from persistence_assembly import close_stores_under

from gateway.session_policy import build_policy, restore_policy
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.child_env import hermes_child_env
from tests.gateway.test_session_client_env import _home, _owner

LABEL = 'clanker-warm-client'


def test_the_warm_clients_frames_run_a_real_turn(tmp_path):
    home = tmp_path / 'home'
    state = home / '.hermes' / 'profiles' / 'clanker'  # the profile the client's session.create names
    state.mkdir(parents=True)
    env = hermes_child_env(('PATH', 'SYSTEMROOT', 'LANG', 'TZ'))
    env.update(HOME=str(home), USERPROFILE=str(home), HERMES_HOME=str(state),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    run = subprocess.run([sys.executable, str(Path(__file__).parent / 'fixtures' / 'warm_client_peer.py')],
                         cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=150, check=False)
    receipt = state / 'receipt.json'
    got = json.loads(receipt.read_text()) if receipt.exists() else {}
    log = json.dumps(got, indent=1) + run.stderr[-3000:]
    assert run.returncode == 0, log
    assert got['ready'] and (got['create'], got['create_without_profile']) == (None, None), log
    # One title for the whole pool: a second create is a second conversation, never the first one again.
    assert got['distinct'], log
    assert got['stored'] == [LABEL] * 2 and got['stored_after_turn'] == LABEL, log
    assert got['info']['turn_system_context'] is True and got['info']['declared_cache_scope'] is True, log
    assert got['submit'] is None and (got['complete']['status'], got['complete']['text']) == ('complete', 'four'), log
    assert got['tool_start']['name'] and got['tool_start']['tool_id'], log
    assert isinstance(got['tool_complete']['result'], dict), log  # it reads tool failures off a result OBJECT
    assert got['agent_scope'] == f'declared:clanker-warm:{LABEL}:clanker' and got['agent_platform'] == LABEL, log
    assert got['context_in_system'] and all(got['context_in_system']) and not got['context_in_user'], log
    assert got['context_left_over'] is False, log
    assert got['held'] and got['interrupt'] is None and got['interrupted']['status'] == 'interrupted', log
    assert got['close'] is None and got['closed']['closed'] is True and got['ended'] and got['other_open'], log
    assert got['closed_again']['closed'] is False, log


@pytest.mark.asyncio
async def test_only_a_client_label_session_takes_the_older_control_shapes(tmp_path, monkeypatch):
    home = _home(tmp_path)
    owner, connection = await _owner(home, monkeypatch)
    try:
        async def call(method, **params):
            return await connection.dispatch({'id': 1, 'method': method, 'params': params})
        owner._schedule = lambda _ref: None  # no drain: a submitted turn stays queued
        sid = (await call('session.create', source=LABEL, title='warm'))['result']['session_id']
        sent = await call('prompt.submit', session_id=sid, text='lights off', room='kitchen')
        assert sent['result']['status'] == 'queued'
        # An interrupt right behind the submit stops the turn the FIFO has not started yet.
        assert 'result' in await call('session.interrupt', session_id=sid)
        assert [row.status for row in owner.persistence.admissions.list(session_id=sid)] in ([], ['terminal'])
        assert (await call('prompt.receipt', session_id=sid,
                           admission_id=sent['result']['admission_id']))['result']['status'] == 'terminal'
        # A surface client keeps the fence, the idempotency key and the closed verb set.
        cli = (await call('session.create', source='cli', cwd=str(home)))['result']['session_id']
        assert (await call('session.interrupt', session_id=cli))['error']['message'] == 'stale_generation'
        assert (await call('session.close', session_id=cli))['error']['code'] == -32601
        assert (await call('prompt.submit', session_id=cli, text='x'))['error']['message'] == 'invalid_params'
        # ``a2a`` has a policy builder of its own; no socket may name it.
        for source in ('a2a', 'telegram', 'cron', 'kanban', 'Not A Label'):
            assert (await call('session.create', source=source))['error']['data'] == {
                'reason': 'invalid_params', 'fields': ['source']}, source
    finally:
        await connection.close()
        close_stores_under(owner.persistence.scope.profile_dir)


def test_a_client_label_gets_the_terminal_toolsets_and_no_reserved_name(tmp_path):
    config = {'platform_toolsets': {'cli': ['todo'], LABEL: ['terminal']}}

    def policy(source):
        return build_policy({'source': source, 'cwd': str(tmp_path), 'model': 'm'}, json.loads(json.dumps(config)))
    # Old main read ``platform_toolsets.cli`` for every client label and folded ``project`` in: the TUI's set.
    for label in (LABEL, 'clanker-probe-client', 'codex-health-probe'):
        warm = policy(label)
        assert (warm.source, warm.platform, warm.toolsets) == (label, label, policy('tui').toolsets)
        assert 'terminal' not in warm.toolsets and 'desktop_ui' not in warm.toolsets
        assert restore_policy(asdict(warm)) == warm
        with pytest.raises(AuthorityRefusal):
            restore_policy({**asdict(warm), 'platform': 'cli'})
    for label in ('telegram', 'cron', 'kanban', 'subagent', 'bot_room', 'api_server', 'local', 'desktop', '',
                  'Clanker', 'a b', 'x' * 25, True):
        with pytest.raises(AuthorityRefusal):
            policy(label)
