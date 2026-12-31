"""Kill a native chat owner, reopen its SQLite store and drain through startup recovery."""
import asyncio
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest


async def _boot(home, phase):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.run_runtime import recover_profile_native_sessions
    from gateway.session_authority import initialize_session_authority
    from gateway.session_ingress_context import native_callback
    from gateway.session_results import claimed_turn, execution_result
    from persistence.conversation.messages import NewMessage
    from tests.gateway.test_command_bypass_active_session import _StubAdapter

    runner = GatewayRunner(GatewayConfig(multiplex_profiles=False, sessions_dir=home / 'sessions'))
    adapter = _StubAdapter(PlatformConfig(enabled=True, token='fixture', typing_indicator=False), Platform.TELEGRAM)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._wire_adapter_handlers(adapter)
    from gateway.session_ingress_context import register_transport_home
    register_transport_home(runner, None, home)
    owner = await initialize_session_authority(runner, profile_id=str(home), instance_id=str(os.getpid()))
    db = owner.persistence

    def log(line):
        with (home / 'events').open('a') as out:
            print(line, file=out)
        print(os.getpid(), line, flush=True)

    async def send(chat_id, content, **kwargs):
        log('sent ' + content)
        return SendResult(success=True, message_id='sent')

    async def handle(event):
        turn = db.turn_facts.get(claimed_turn.get()[0])
        log(f'run {event.text} {turn.attempt} {turn.turn_id} {turn.resume_of}')
        if phase != 'finish' and event.text == 'question':
            sid = turn.session_id
            user = db.messages.append(sid, NewMessage(role='user', content=event.text))
            if phase in ('reply', 'flush'):
                reply = db.messages.append(sid, NewMessage(role='assistant', content='stored answer'))
                if phase == 'reply':
                    assert db.turn_facts.finish(turn_id=turn.turn_id, user_row=user, reply_row=reply)
            elif phase != 'early':
                tool = 'write_file' if phase in ('unsafe', 'observed') else 'read_file'
                db.messages.append(sid, NewMessage(role='assistant', content='', tool_calls=[
                    {'id': 'c', 'type': 'function', 'function': {'name': tool, 'arguments': '{}'}}]))
                if phase == 'observed':
                    db.messages.append(sid, NewMessage(role='user', content='side chatter', observed=True))
            if phase in ('user_stop', 'user_reset'):
                assert db.turn_facts.stop(turn_id=turn.turn_id, cause=phase)
            os.kill(os.getpid(), signal.SIGKILL)
        execution_result.get()['result'] = {'completed': True, 'messages': [], 'final_response': 'ok'}
        return 'ok'

    adapter.send = send
    runner._handle_message = handle
    if phase == 'handoff':
        async def before_close(*args, **kwargs):
            queued = db.admissions.list(session_id=args[0].session_id)
            assert sum(r.status == 'queued' and r.intent == 'redirect' for r in queued) == 1
            log('handoff')
            os.kill(os.getpid(), signal.SIGKILL)
        owner.resolve_unknown_as_owner = before_close
    if phase in ('finish', 'again', 'handoff'):
        log(str(await recover_profile_native_sessions(runner, owner)))
    else:
        source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')
        schedule = owner._schedule
        owner._schedule = lambda ref: None
        if phase == 'wake':
            seed = MessageEvent(text='seed', source=source, message_id='seed')
            with native_callback(runner, seed, home):
                receipt = await owner.admit_native(seed)
            db.admissions.cancel(epoch=owner.epoch, admission_id=receipt.admission_id)
            event = MessageEvent(text='question', source=source, internal=True, allow_gateway_control=False,
                                 metadata={'gateway_session_id': receipt.ref.session_id})
            await owner.admit_automation(adapter, event, '["completion","probe",1]')
        for text in (() if phase == 'wake' else ('question', 'next')):
            event = MessageEvent(text=text, source=source, message_id=text)
            with native_callback(runner, event, home):
                receipt = await owner.admit_native(event)
        owner._schedule = schedule
        schedule(receipt.ref)
    await asyncio.gather(*(s.task for s in owner.sessions.values() if s.task))
    await asyncio.gather(*getattr(owner, 'lost_turn_notices', ()))
    runner.session_store.close_all_db_handles()


def _process(home, phase):
    env = dict(os.environ, HERMES_HOME=str(home), TELEGRAM_ALLOWED_USERS='42', HERMES_DISABLE_LAZY_INSTALLS='1',
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    env['HERMES_AUTO_RESUME_MAX_ATTEMPTS'] = '1' if (home / 'limit').exists() else '3'
    result = subprocess.run([sys.executable, '-m', 'tests.gateway.test_boot_recovery_turn_facts', phase],
                            env=env, stdin=subprocess.DEVNULL, timeout=90)
    assert result.returncode == (0 if phase == 'finish' else -signal.SIGKILL)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('case', ['cut', 'wake', 'early', 'user_stop', 'user_reset', 'unsafe', 'observed', 'reply', 'flush', 'again', 'limit', 'handoff'])
def test_boot(tmp_path, case):
    (tmp_path / 'config.yaml').write_text('records: {turn_facts: "on"}\n')
    if case == 'limit':
        (tmp_path / 'limit').touch()
    _process(tmp_path, 'cut' if case in ('again', 'limit', 'handoff') else case)
    if case in ('again', 'limit', 'handoff'):
        _process(tmp_path, 'again' if case == 'limit' else case)
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text()
    runs = [line.split() for line in events.splitlines() if line.startswith('run ')]
    resumes = 2 if case == 'again' else int(case in ('cut', 'wake', 'early', 'limit', 'handoff'))
    assert [row[1] for row in runs] == ['question'] * (1 + resumes) + ([] if case == 'wake' else ['next'])
    if case != 'wake':
        assert runs[-1][2::2] == ['1', 'None']
    for i in range(1, resumes + 1):
        assert (runs[i][2], runs[i][4]) == (str(i + 1), runs[i-1][3])
    if case in ('reply', 'flush'):
        assert events.count('stored answer') == 1
    if case == 'observed':
        assert events.count('not be run again') == 1
    elif case not in ('unsafe', 'limit'):
        assert 'not be run again' not in events


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('mode,phase', [('shadow', 'cut'), ('shadow', 'reply'),
                                        ('ledger_off', 'reply'), ('ledger_off', 'flush')])
def test_boot_legacy_notice(tmp_path, mode, phase):
    config = ('records: {turn_facts: "shadow"}\n' if mode == 'shadow' else
              'records: {turn_facts: "on"}\ngateway: {delivery_ledger: false}\n')
    (tmp_path / 'config.yaml').write_text(config)
    _process(tmp_path, phase)
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text()
    assert [line.split()[1] for line in events.splitlines() if line.startswith('run ')] == ['question', 'next']
    assert events.count('not be run again') == 1
    assert 'Recovered reply' not in events and 'stored answer' not in events
    if mode == 'shadow':
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(tmp_path / 'state.db')) as db:
            assert not db.execute("SELECT 1 FROM session_admissions WHERE principal_id='gateway:boot-resume'").fetchone()
            assert not db.execute("SELECT 1 FROM admission_facts WHERE author_kind='resume'").fetchone()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['ordinary', 'missing', 'user_stop', 'other'])
async def test_claim_parent_is_owner_only(tmp_path, monkeypatch, case):
    from gateway.session_authority import admission_row
    from gateway.session_queue_batch import claim_ready
    from gateway.session_unattended_unknown import _RECOVERY
    from persistence.core.errors import AuthorityRefusal
    from tests.gateway.test_session_authority_cancel_settlement import REF, _authority
    from tests.fixtures.storage_seed import seed_session

    db, owner = _authority(tmp_path, monkeypatch)
    with db:
        store = owner.persistence
        sid = 'other' if case == 'other' else 's'
        if sid == 'other':
            seed_session(store, sid, 'test')
        store.admissions.admit(epoch=owner.epoch, session_id=sid, principal_id='p', request_id='first', payload={'text': 'q'})
        parent = store.admissions.claim(epoch=owner.epoch, session_id=sid, turn_cause='person')
        if case == 'user_stop':
            assert store.turn_facts.stop(turn_id=parent.turn_id, cause=case)
        owner.epoch = store.runtime.begin_epoch(instance_id='reboot')
        store.admissions.recover(epoch=owner.epoch)
        store.admissions.resolve_unknown(epoch=owner.epoch, admission_id=parent.admission_id, generation=parent.generation)
        row, _ = store.admissions.admit(epoch=owner.epoch, session_id='s', intent='redirect',
                                        principal_id='p' if case == 'ordinary' else _RECOVERY,
                                        request_id='missing' if case == 'missing' else parent.turn_id,
                                        payload={'text': 'input', 'resume_of': parent.turn_id})
        args = owner, store, REF, owner.sessions['s'], admission_row(row), []
        if case == 'ordinary':
            from unittest.mock import patch
            with patch.object(store.admissions, 'claim', wraps=store.admissions.claim) as claim:
                assert await claim_ready(*args)
                assert 'resume_of' not in claim.call_args.kwargs
        else:
            with pytest.raises(AuthorityRefusal, match='invalid_params'):
                await claim_ready(*args)
            assert store.admissions.get(admission_id=row.admission_id).status == 'queued'
            assert not owner.executing


if __name__ == '__main__':
    asyncio.run(_boot(Path(os.environ['HERMES_HOME']), sys.argv[1]))
