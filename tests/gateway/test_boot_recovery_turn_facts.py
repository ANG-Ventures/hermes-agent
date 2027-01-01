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
    from gateway.run_runtime import recover_profile_native_sessions, release_unknown_turn_markers
    from gateway.session_authority import initialize_session_authority
    from gateway.session_ingress_context import native_callback
    from gateway.session_results import claimed_turn, execution_result, stored_question
    from persistence.authority.vocabulary import ADMISSION_WAKE_MAX
    from persistence.conversation.messages import NewMessage
    from tests.gateway.test_command_bypass_active_session import _StubAdapter

    if (home / 'holder').exists():  # every message of this chat came through a Discord holder
        import gateway.session_results as results
        results.came_through_holder = lambda row: True
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=False, sessions_dir=home / 'sessions'))
    adapter = _StubAdapter(PlatformConfig(enabled=True, token='fixture', typing_indicator=False), Platform.TELEGRAM)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._wire_adapter_handlers(adapter)
    if (home / 'relay').exists():
        _deliver_through_relay(runner, adapter, lambda line: log(line))
    if (home / 'private').exists() and phase != 'finish':
        # Slack's answer for a channel slash command: only the process that received it can reply privately.
        adapter.reply_is_private = lambda event: event.message_id == 'question'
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
        turn = db.turn_facts.get(claimed_turn.get()[0]) if claimed_turn.get() else None
        log(f'run {event.text} ' + (f'{turn.attempt} {turn.turn_id} {turn.resume_of}' if turn else 'unrecorded'))
        if phase == 'finish' and (home / 'model').exists() and turn and turn.resume_of:
            log('model ' + _model_input(runner, event, turn.session_id))
        if phase == 'finish' and (home / 'redelivery').exists():
            log(f'redelivered {runner._is_telegram_boot_redelivered_duplicate(event, turn)} reply_to {event.message_id}')
        if phase != 'finish' and event.text == 'question':
            sid = turn.session_id
            if phase == 'unasked_superseded':
                assert db.turn_facts.stop(turn_id=turn.turn_id, cause='superseded')
            if phase in ('unasked', 'unasked_again', 'unasked_superseded'):
                os.kill(os.getpid(), signal.SIGKILL)
            if phase in ('compacted', 'rotated', 'edit_compacted', 'edit_absorbed_compacted', 'edit_carried_compacted'):
                _compact(runner, db, sid, rotate=phase == 'rotated', absorb=phase == 'edit_absorbed_compacted')
                os.kill(os.getpid(), signal.SIGKILL)
            # A continued question is stored as the empty row the turn runner writes for it.
            user = db.messages.append(sid, NewMessage(role='user', content='' if stored_question.get() else event.text,
                                                      platform_message_id=event.message_id))
            if phase in ('asked_compacted', 'absorbed_compacted'):
                _compact(runner, db, sid, absorb=phase == 'absorbed_compacted')
            if phase == 'silent':
                key = runner.session_store.get_or_create_session(event.source).session_key
                assert runner.session_store.mark_turn_active(key)
                db.messages.append(sid, NewMessage(role='assistant', content='NO_REPLY'))
                if not (home / 'undecided').exists():
                    await runner._record_room_silence_decision(key, {'final_response': 'NO_REPLY'}, True)
            elif phase in ('reply', 'flush', 'chatter'):
                reply = db.messages.append(sid, NewMessage(role='assistant', content='stored answer'))
                if phase == 'chatter':
                    db.messages.append(sid, NewMessage(role='user', content='side chatter', observed=True))
                if phase == 'reply':
                    assert db.turn_facts.finish(turn_id=turn.turn_id, user_row=user, reply_row=reply)
            elif phase != 'early':
                tool = 'write_file' if phase in ('unsafe', 'observed') else 'read_file'
                db.messages.append(sid, NewMessage(role='assistant', content='', tool_calls=[
                    {'id': 'c', 'type': 'function', 'function': {'name': tool, 'arguments': '{}'}}]))
                if phase == 'full':
                    for i in range(ADMISSION_WAKE_MAX):
                        await owner.admit_automation(adapter, MessageEvent(
                            text=f'wake{i}', source=event.source, internal=True, allow_gateway_control=False,
                            metadata={'gateway_session_id': sid}), f'["completion","probe",{i}]')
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
    if phase in ('finish', 'again', 'handoff', 'unasked_again'):
        release_unknown_turn_markers(runner)
        if (home / 'moved').exists():
            runner.session_store.reset_session(runner.session_store.list_sessions()[0].session_key)
        if (home / 'offline').exists():
            runner.adapters = {}
            log(str(await recover_profile_native_sessions(runner, owner)))
            log('offline ' + ' '.join(sorted(row.status for sid in db.admissions.pending_targets(
                statuses=frozenset({'unknown', 'queued'})) for row in db.admissions.list(session_id=sid))))
            runner.adapters = {Platform.TELEGRAM: adapter}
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
        for update, text in enumerate(() if phase == 'wake' else ('question', 'next')):
            event = MessageEvent(text=text, source=source, message_id=text,
                                 platform_update_id=101 + update if (home / 'redelivery').exists() else None)
            with native_callback(runner, event, home):
                receipt = await owner.admit_native(event)
        if 'compacted' in phase or phase == 'rotated':
            # A Telegram edit is a new turn under the id of the message it edits, which an earlier turn stored.
            edits = 'question' if phase.startswith('edit_') else None
            # Compacted before it was first stored, that message is only a uid its summary absorbed.
            held = {'compressed_summary': True, 'absorbed_message_uids': ('original',)} if 'carried' in phase else {}
            db.messages.append_batch(receipt.ref.session_id, [
                NewMessage(role='user', content='old question', platform_message_id=edits, **held),
                NewMessage(role='assistant', content='old answer')])
        if phase == 'waiting':
            os.kill(os.getpid(), signal.SIGKILL)  # both messages are committed and neither was claimed
        owner._schedule = schedule
        schedule(receipt.ref)
    await asyncio.gather(*(s.task for s in owner.sessions.values() if s.task))
    await asyncio.gather(*getattr(owner, 'lost_turn_notices', ()))
    runner.session_store.close_all_db_handles()


def _compact(runner, db, sid, rotate=False, absorb=False):
    """Compact as a turn does: a summary, then the kept messages written again as new rows."""
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage
    rows = [NewMessage(role='user', content='summary', compressed_summary=True),
            *map(NewMessage.from_live, runner.session_store.load_transcript(sid))]
    if absorb:  # the summary holds the message it was merged with, under that message's id, and names its uid
        held = next(row for row in rows if row.platform_message_id == 'question')
        rows = [NewMessage(role='user', content=held.content, compressed_summary=True, platform_message_id='question',
                           absorbed_message_uids=(held.message_uid,)), *(row for row in rows[1:] if row is not held)]
    if rotate:
        rows.append(NewMessage(role='user', content='[Your active task list]', origin='context_note'))
        db.lineage.publish_compression_child(sid, CompressionChild(session_id=sid + '-2', source='telegram'), rows,
                                             require_compression_lease=False)
    else:
        db.messages.compact(sid, rows)


def _model_input(runner, event, session_id):
    """What the real turn runner sends the model for *event*, and the user row it stores."""
    import json
    from types import SimpleNamespace

    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext
    sent = {}

    def run_conversation(message, **kwargs):
        sent.update(message=message, stored=kwargs.get('persist_user_message'),
                    history=[m.get('content') for m in kwargs['conversation_history'] or []])
        return {}
    entry = runner.session_store.get_or_create_session(event.source)
    turn = TurnRunner(runner, TurnContext(
        source=event.source, session_id=session_id, session_key=entry.session_key, message=event.text, user_config={},
        history=runner.session_store.load_transcript(session_id), inbound_message_id=event.message_id))
    agent = SimpleNamespace(run_conversation=run_conversation, session_id=session_id)
    history, observed, _ = turn._load_turn_history(agent, False)
    turn._run_conversation_with_approval(agent, history, observed, *turn._prepare_turn_message(history, agent))
    return json.dumps(sent)


def _deliver_through_relay(runner, adapter, log):
    """Replay owed replies as a Relay does: one without a recorded tenant is refused."""
    from unittest.mock import AsyncMock

    from gateway.delivery_ledger import sweep_recoverable
    from gateway.relay.obligation_replay import send_relay_obligation

    async def redeliver():
        for row in sweep_recoverable():
            relay = AsyncMock()
            runner._release_runtime_claim_quiet = AsyncMock()
            await send_relay_obligation(runner, relay, row, row['content'], {})
            log(f"relayed {relay.send_for_platform.await_count} to {row['routing_metadata']}")
    runner._redeliver_pending_obligations = redeliver
    adapter._final_delivery_metadata = lambda source, metadata: {**metadata, 'user_id': source.user_id}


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


def _recovered(home, phase, *flags):
    """Kill a turn in *phase*, boot again; the events of both lives."""
    (home / 'config.yaml').write_text('records: {turn_facts: "on"}\n')
    for flag in flags:
        (home / flag).touch()
    _process(home, phase)
    _process(home, 'finish')
    return (home / 'events').read_text().splitlines()


def _runs(events):
    return [line.split()[1] for line in events if line.startswith('run ')]


@pytest.mark.platforms("posix")
def test_recovery_refused_at_the_claim_tells_the_chat_once(tmp_path):
    """The person stopped the turn after its recovery was queued: closed, told, and the queue moves."""
    import sqlite3
    from contextlib import closing
    (tmp_path / 'config.yaml').write_text('records: {turn_facts: "on"}\n')
    _process(tmp_path, 'cut')
    _process(tmp_path, 'handoff')
    with closing(sqlite3.connect(tmp_path / 'state.db')) as db, db:
        assert db.execute("UPDATE turn_facts SET stop_cause='user_stop'").rowcount == 1
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text().splitlines()
    assert _runs(events) == ['question', 'next']
    assert sum('not be run again' in line for line in events) == 1


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('phase', ['cut', 'unasked', 'compacted', 'rotated', 'edit_compacted', 'edit_absorbed_compacted',
                                   'edit_carried_compacted', 'asked_compacted', 'absorbed_compacted'])
def test_resumed_turn_model_input(tmp_path, phase):
    """A question the transcript holds is continued, not asked again; one it never stored is asked, also when
    a compaction before it wrote the earlier turns again as new rows (their answer is not this turn's)."""
    import json
    events = _recovered(tmp_path, phase, 'model')
    sent = json.loads(next(line for line in events if line.startswith('model ')).removeprefix('model '))
    assert _runs(events) == ['question', 'question', 'next'] and 'old answer' not in events
    if phase in ('unasked', 'compacted', 'rotated', 'edit_compacted', 'edit_absorbed_compacted',
                 'edit_carried_compacted'):
        assert sent['message'] == 'question' and 'question' not in sent['history']
    else:
        assert 'question' in sent['history'] and sent['stored'] == ''
        assert 'question' not in sent['message'] and 'NEW message' not in sent['message']
        assert 'continue your interrupted work' in sent['message'] and 'read_file' in sent['message']


@pytest.mark.parametrize('case, kept', [('carrier_again', []), ('original_present', []), ('edit_stored', ['edit']),
                                        ('edit_absorbed', ['carrier2'])])
def test_turn_rows_of_a_telegram_edit(tmp_path, monkeypatch, case, kept):
    """The claimed question edits message 42, which an earlier summary absorbed. Only a row holding a uid from
    after the claim is the edit, and a row with malformed absorbed uids names none and stops nothing."""
    import sqlite3
    from contextlib import closing

    from gateway.session_unattended_unknown import _turn_rows
    from persistence.conversation.messages import NewMessage
    from tests.gateway.test_session_authority_cancel_settlement import _authority

    db, owner = _authority(tmp_path, monkeypatch)

    def carrier(uid, *absorbed):
        return NewMessage(role='user', content='summary', compressed_summary=True, origin='summary',
                          platform_message_id='42', message_uid=uid, absorbed_message_uids=absorbed)
    before = [NewMessage(role='assistant', content='bad', message_uid='bad-before'), carrier('carrier', 'original')]
    if case == 'original_present':
        before.insert(0, NewMessage(role='user', content='q', platform_message_id='42', message_uid='original'))
    after = [carrier('carrier', 'original'),
             NewMessage(role='user', content='bad', message_uid='bad-after', origin='context_note')]
    if case == 'edit_stored':
        after.append(NewMessage(role='user', content='edited', platform_message_id='42', message_uid='edit'))
    if case == 'edit_absorbed':
        after.append(carrier('carrier2', 'original', 'edit'))
    with db:
        messages = owner.persistence.messages
        messages.append_batch('s', before)  # ``append`` stores no absorbed uids
        with closing(sqlite3.connect(tmp_path / 'state.db')) as raw, raw:
            mark, = raw.execute('SELECT max(id) FROM messages').fetchone()
        messages.append_batch('s', after)
        group = [{'payload': {'native_text_v1': {'event': {'message_id': '42'}}}}]
        for malformed in (None, 'not json', '{"original": 1}', '7', '[["original"], null]'):
            with closing(sqlite3.connect(tmp_path / 'state.db')) as raw, raw:
                assert raw.execute("UPDATE messages SET absorbed_message_uids=? WHERE message_uid LIKE 'bad-%' "
                                   "OR message_uid='edit'", (malformed,)).rowcount == 2 + (case == 'edit_stored')
            assert [row['message_uid'] for row in _turn_rows(owner.persistence, 's', mark, group)] == kept, malformed


@pytest.mark.platforms("posix")
def test_resumed_turn_is_no_telegram_redelivery(tmp_path):
    events = _recovered(tmp_path, 'cut', 'redelivery')
    assert [line for line in events if line.startswith('redelivered')] == [
        'redelivered False reply_to question', 'redelivered False reply_to next']


@pytest.mark.platforms("posix")
def test_full_wake_queue_still_recovers(tmp_path):
    runs = _runs(_recovered(tmp_path, 'full'))
    assert runs[:3] == ['question', 'question', 'next'] and len(runs) > 3


@pytest.mark.platforms("posix")
def test_stored_reply_survives_later_chatter_and_names_its_relay_tenant(tmp_path):
    events = _recovered(tmp_path, 'chatter', 'relay')
    assert _runs(events) == ['question', 'next']
    assert "relayed 1 to {'user_id': '42'}" in events


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('phase', ['reply', 'flush', 'cut', 'unasked'])
def test_private_reply_is_not_recovered_into_the_channel(tmp_path, phase):
    """The next process can answer only in public: neither the stored reply nor a second run. The chat is told."""
    events = _recovered(tmp_path, phase, 'private')
    assert _runs(events) == ['question', 'next']
    assert not any('stored answer' in line for line in events)
    assert sum('not be run again' in line for line in events) == 1


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('turn_facts', ['on', 'off'])
@pytest.mark.parametrize('private', [True, False])
def test_private_command_still_queued_at_a_restart_is_dropped(tmp_path, turn_facts, private):
    """Its private lane died with the process that received it, so it never runs in the next one: the chat is told
    once and the queue moves on. A public message that waited beside it runs as before."""
    (tmp_path / 'config.yaml').write_text(f'records: {{turn_facts: "{turn_facts}"}}\n')
    if private:
        (tmp_path / 'private').touch()
    _process(tmp_path, 'waiting')
    _process(tmp_path, 'finish')
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text().splitlines()
    assert _runs(events) == (['next'] if private else ['question', 'next'])
    assert sum('not be run again' in line for line in events) == private


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('decided', [True, False])
def test_stored_silence_is_judged_as_live_delivery(tmp_path, decided):
    events = _recovered(tmp_path, 'silent', *(() if decided else ('undecided',)))
    assert _runs(events) == ['question', 'next']
    assert sum('only a silence marker' in line for line in events) == (not decided)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('where', ['moved', 'offline'])
def test_cut_wake_without_a_recovery_pass(tmp_path, where):
    """No pass ever visits a conversation its chat left: closed at boot. A platform still down is
    visited when it connects, so its wake waits and then runs."""
    import sqlite3
    from contextlib import closing
    events = _recovered(tmp_path, 'wake', where)
    assert _runs(events) == ['question'] * (2 if where == 'offline' else 1)
    if where == 'offline':
        assert 'offline unknown' in events
    with closing(sqlite3.connect(tmp_path / 'state.db')) as db:
        assert not db.execute("SELECT 1 FROM session_admissions WHERE status!='terminal'").fetchone()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['ordinary', 'missing', 'user_stop', 'other'])
async def test_claim_parent_is_owner_only(tmp_path, monkeypatch, case):
    from gateway.session_authority import admission_row
    from gateway.session_queue_batch import claim_ready
    from gateway.session_unattended_unknown import _RECOVERY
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
            assert await claim_ready(*args) is False  # the drain takes the next row
            closed = store.admissions.get(admission_id=row.admission_id)
            assert (closed.status, closed.outcome) == ('terminal', 'cancelled')
            assert not owner.executing

@pytest.mark.platforms("posix")
@pytest.mark.parametrize('mode', ['off', 'shadow'])
def test_a_message_a_holder_handed_over_is_recovered_whatever_the_switch_says(tmp_path, mode):
    """t_4cd9a2b8: the holder forgets a message once it is stored, so a kill before its turn ended lost it."""
    (tmp_path / 'config.yaml').write_text(f'records: {{turn_facts: "{mode}"}}\n')
    (tmp_path / 'holder').touch()
    _process(tmp_path, 'cut')
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text()
    assert _runs(events.splitlines()) == ['question', 'question', 'next'] and 'not be run again' not in events


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('holder', [True, False])
def test_an_interrupted_message_no_transcript_has_is_run_when_a_holder_handed_it_over(tmp_path, holder):
    """A newer message interrupted its turn before the question was stored, then the gateway was killed: the next
    turn did not see it, and nothing else had it."""
    (tmp_path / 'config.yaml').write_text('records: {turn_facts: "on"}\n')
    if holder:
        (tmp_path / 'holder').touch()
    _process(tmp_path, 'unasked_superseded')
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text()
    assert _runs(events.splitlines()) == ['question', *(['question'] if holder else []), 'next']


@pytest.mark.platforms("posix")
def test_a_stopped_turn_a_holder_handed_over_is_not_run_again(tmp_path):
    (tmp_path / 'config.yaml').write_text('records: {turn_facts: "off"}\n')
    (tmp_path / 'holder').touch()
    _process(tmp_path, 'user_stop')
    _process(tmp_path, 'finish')
    assert _runs((tmp_path / 'events').read_text().splitlines()) == ['question', 'next']


@pytest.mark.platforms("posix")
@pytest.mark.parametrize('holder,kills,ran', [(True, 3, True), (True, 5, False), (False, 3, False)])
def test_a_holders_message_no_model_was_asked_is_tried_longer_but_not_for_ever(tmp_path, holder, kills, ran):
    """Killed three times before the model was asked, it used up the attempts meant for turns that replay work."""
    (tmp_path / 'config.yaml').write_text('records: {turn_facts: "on"}\n')
    (tmp_path / 'limit').touch()  # one attempt
    if holder:
        (tmp_path / 'holder').touch()
    for kill in range(kills if holder else 2):
        _process(tmp_path, 'unasked_again' if kill else 'unasked')
    _process(tmp_path, 'finish')
    events = (tmp_path / 'events').read_text()
    assert ('sent ok' in events.split('run next')[0]) is ran and ('not be run again' in events) is not ran


@pytest.mark.parametrize('changed,holder,expected', [
    ({}, True, True), ({}, False, False), ({'provenance': {}}, True, False), ({'automation': {}}, True, False),
    ({'source': {'platform': 'slack'}}, True, False)])
def test_which_rows_came_through_a_holder(monkeypatch, changed, holder, expected):
    from gateway.session_results import came_through_holder
    monkeypatch.setattr('gateway.relay.holder_switch.process_has_holder', lambda: holder)
    native = {'provenance': {'relay': {}}, 'source': {'platform': 'discord'}, **changed}
    assert came_through_holder({'payload': {'native_text_v1': native}}) is expected


def test_a_lost_turn_of_several_messages_says_how_many():
    from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE, lost_chat_turn_text
    assert lost_chat_turn_text(1) == LOST_CHAT_TURN_NOTICE
    assert 'your last 3 messages' in lost_chat_turn_text(3) and 'will not be run again' in lost_chat_turn_text(3)


if __name__ == '__main__':
    asyncio.run(_boot(Path(os.environ['HERMES_HOME']), sys.argv[1]))
