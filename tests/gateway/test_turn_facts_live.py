"""``records.turn_facts``: what the gateway writes about who caused a turn and how it ended (ontology G1-11)."""
import asyncio
import json
import sqlite3
import sys
import threading
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.session_contract import SessionRef
from gateway.session_queue_hold import begin_ledger, next_queued
from gateway.session_results import claimed_turn, input_facts, run_as_claimed, turn_cause, turn_facts_mode
from persistence.authority.admissions import AdmissionFacts
from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX, ADMISSION_WAKE_MAX
from persistence.core.errors import PersistenceError
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.local_recovery_probe import child_env, daemon, rpc, websocket
from tests.gateway.test_client_turn_id import MCP_SERVER, ModelPeer, _calls
from tests.gateway.test_prompt_queued_controls import Turn, interactive
from tests.gateway.test_session_authority_cancel_settlement import _authority, _submit
from tests.gateway.test_session_queue_hold import _held_on, _route_runner
from tests.waiting import async_wait_until


def _switch(home, value):
    (home / 'config.yaml').write_text(f'records: {{turn_facts: "{value}"}}\n', encoding='utf-8')


def _rows(home, table):
    with closing(sqlite3.connect(home / 'state.db')) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]


@pytest.mark.asyncio
@pytest.mark.parametrize(('switch', 'turns', 'facts'), [('off', 0, 0), ('shadow', 2, 0), ('on', 2, 2)])
async def test_the_switch_decides_what_a_drained_queue_leaves_behind(tmp_path, monkeypatch, switch, turns, facts):
    db, authority = _authority(tmp_path, monkeypatch)
    interactive(authority.persistence)
    _switch(tmp_path, switch)
    await begin_ledger(authority.runner)  # as ``initialize_session_authority`` does before the first message
    turn = Turn(monkeypatch)
    turn.release.set()
    with db:
        first = await _submit(authority, 'one')
        await asyncio.wait_for(authority.sessions['s'].task, 30)
        await _submit(authority, 'two')
        await asyncio.wait_for(authority.sessions['s'].task, 30)
    assert turn.ran == ['one', 'two']
    recorded = _rows(tmp_path, 'turn_facts')
    assert len(recorded) == turns and len(_rows(tmp_path, 'admission_facts')) == facts
    assert all(row['cause'] == 'person' and row['ended_at'] for row in recorded)
    if turns:
        assert recorded[0]['head_admission_id'] == first.admission_id


NATIVE = {'native_text_v1': {'source': {}}}
AUTOMATION = {'native_text_v1': {'automation': {'identity': 'x', 'owner': 's'}}}


@pytest.mark.parametrize(('payload', 'principal', 'request_id', 'wake', 'expected'), [
    (NATIVE, 'messaging:route', 'm1', None, ('person', None)),
    ({'text': 'typed'}, 'human', 'r', None, ('person', None)),
    ({'api_turn_v1': {}}, 'api', 'r', None, ('api', None)),
    ({'text': 'task'}, 'human', 'hosted:1', None, ('api', None)),
    ({}, 'cron-owner', 'cron:job:1', None, ('cron', None)),
    ({'kanban_card_v1': {}}, 'human', 'r', None, ('wake', 'kanban')),
    ({'native_text_v1': {'webhook_delivery': {}}}, 'messaging:route', 'r', None, ('wake', 'webhook')),
    (AUTOMATION, 'msgraph:route', 'r', None, ('wake', 'webhook')),
    (AUTOMATION, 'automation:route', json.dumps(['completion', 'proc', 1]), None, ('wake', 'process')),
    (AUTOMATION, 'automation:route', json.dumps(['async_delegation', 'd', 1]), None, ('wake', 'delegation')),
    (AUTOMATION, 'automation:route', json.dumps(['goal-continuation', 'g']), None, ('goal', None)),
    (AUTOMATION, 'automation:route', json.dumps(['completion', 'proc', 1]), 'restart', ('resume', None)),
    ({'local_automation_v1': {}}, 'automation:s', 'bot:7', None, ('wake', 'bot')),
    (AUTOMATION, 'automation:route', 'free text', None, ('wake', None)),
])
def test_who_wrote_an_input(payload, principal, request_id, wake, expected):
    facts = input_facts(payload, principal_id=principal, request_id=request_id, wake_kind=wake)
    assert (facts.author_kind, facts.wake_kind, facts.coalesce_key) == (*expected, None)


def test_a_turn_that_took_a_persons_message_in_is_a_persons(tmp_path):
    _switch(tmp_path, 'shadow')
    store = SimpleNamespace(scope=SimpleNamespace(profile_dir=tmp_path))
    assert turn_facts_mode(SimpleNamespace(scope=SimpleNamespace(profile_dir=tmp_path / 'profiles' / 'other'))) == 'off'
    wake = {'payload': AUTOMATION, 'principal_id': 'automation:route', 'request_id': 'n', 'author_kind': None}
    person = {'payload': NATIVE, 'principal_id': 'messaging:route', 'request_id': 'm', 'author_kind': None}
    assert turn_cause(store, [wake]) == 'wake'
    assert turn_cause(store, [wake, person]) == 'person'
    assert turn_cause(store, []) is None


def test_the_agent_runs_once_under_the_claims_id_and_a_reserved_id_never_stops_the_turn():
    from agent.turn_facade import DuplicateTurnIdError
    from persistence.core.errors import TransientStoreError
    ran = []

    class Agent:
        def run_conversation(self, message, *, turn_id=None):
            if turn_id == 'trn_taken':
                raise DuplicateTurnIdError('turn_id already used')
            if turn_id == 'trn_busy':  # the reservation reads the turn leases from the store
                raise TransientStoreError('the store stayed busy', reason='busy')
            ran.append(turn_id)

    class Started(Agent):
        def run_conversation(self, message, *, turn_id=None):
            self._relay_pending_turn_id = turn_id
            ran.append(turn_id)
            raise OSError('the provider went away')

    def under(turn_id, agent, times=1):
        token = claimed_turn.set([turn_id])
        try:
            for _ in range(times):
                run_as_claimed(agent, 'hi', {})
        finally:
            claimed_turn.reset(token)
    under('trn_a', Agent(), times=2)
    under('trn_taken', Agent())
    under('trn_busy', Agent())
    assert ran == ['trn_a', None, None, None]
    with pytest.raises(OSError):
        under('trn_b', Started())
    assert ran[4:] == ['trn_b'], 'a turn that already started ran twice'


@pytest.mark.asyncio
async def test_a_person_moved_beside_a_stopped_wake_waits_for_resume(tmp_path, monkeypatch):
    """The reset moves a person's message into a session whose queued wake a Stop holds. The message sorts ahead of
    that wake, so without the hold it would run in a queue the person stopped."""
    from gateway.session_automation import reset_and_rehome_messages
    db, authority = _authority(tmp_path, monkeypatch)
    seed_session(authority.persistence, 's2', 'test')
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    with db:
        db.admissions.admit(epoch=authority.epoch, principal_id='automation:route', session_id='s2', request_id='wake',
                            payload={'text': 'wake'}, facts=AdmissionFacts('wake', 'kanban'))
        db.admissions.hold_queue(epoch=authority.epoch, session_id='s2', request_ids=['wake'])
        db.admissions.admit(epoch=authority.epoch, principal_id='messaging:human', session_id='s', request_id='person',
                            payload={'text': 'person'}, facts=AdmissionFacts('person'))
        _entry, release = await reset_and_rehome_messages(_route_runner(authority), 'route', 's')
        release()
        assert next_queued(authority._pending_rows(SessionRef('owned', 's2')))['request_id'] == 'person'
        assert db.admissions.queue_hold(session_id='s2') == {'wake', 'person'}
        assert await _held_on(authority, 's2'), 'the moved message runs in a stopped queue without Resume'


@pytest.mark.asyncio
async def test_whoever_waits_on_a_wake_the_move_replaced_is_told(tmp_path, monkeypatch):
    from gateway.session_automation import reset_and_rehome_messages
    db, authority = _authority(tmp_path, monkeypatch)
    seed_session(authority.persistence, 's2', 'test')
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    with db:
        old, new = (db.admissions.admit(
            epoch=authority.epoch, principal_id='messaging:human', session_id=sid, request_id=sid, payload={'text': sid},
            facts=AdmissionFacts('wake', 'kanban', 'card:t_1'))[0] for sid in ('s2', 's'))
        waiter = authority.waiters.setdefault(old.admission_id, asyncio.get_running_loop().create_future())
        _entry, release = await reset_and_rehome_messages(_route_runner(authority), 'route', 's')
        release()
        assert [row.admission_id for row in db.admissions.list(session_id='s2')] == [new.admission_id]
        assert waiter.done() and old.admission_id not in authority.waiters


@pytest.mark.asyncio
async def test_whoever_waits_on_a_wake_a_newer_one_replaced_is_told(tmp_path, monkeypatch, durable_chat_queue):
    from gateway import session_results
    from gateway.platforms.event import MessageEvent
    from tests.gateway.test_automation_notification_category import _native_owner
    _runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'human-1')
    monkeypatch.setattr(session_results, 'admission_facts', lambda *a, **k: AdmissionFacts('wake', 'kanban', 'card:t_1'))
    try:
        def wake(name):
            return authority.admit_automation(
                adapter, MessageEvent(text=name, source=source, internal=True, metadata=dict(metadata)), name)
        old = await wake('old')
        waiter = authority.waiters.setdefault(old.admission_id, asyncio.get_running_loop().create_future())
        new = await wake('new')
        rows = authority.persistence.admissions
        assert rows.get(admission_id=old.admission_id).outcome == 'cancelled'
        assert rows.get(admission_id=new.admission_id).status == 'queued'
        assert waiter.done() and old.admission_id not in authority.waiters
    finally:
        authority.runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_results_fold_behind_a_person_who_wrote_between_them(tmp_path, monkeypatch, durable_chat_queue):
    from tests.gateway.test_completion_fold import _discord_session
    _switch(tmp_path, 'on')
    authority, human, complete, queued = await _discord_session(tmp_path, monkeypatch)
    try:
        await complete('proc_a')
        await human('queued follow-up')
        await complete('proc_b')
        rows = queued()
        assert [row.author_kind for row in rows] == ['person', 'person', 'wake']
        assert all(f'{name} finished' in rows[-1].payload['text'] for name in ('proc_a', 'proc_b'))
    finally:
        authority.persistence.close()


def test_a_retry_is_not_refused_for_queued_wakes(tmp_path, monkeypatch):
    from gateway import session_authorities, slash_commands_session
    from persistence.authority.vocabulary import ADMISSION_QUEUE_MAX

    def refusal(authors):
        rows = [SimpleNamespace(status='queued', author_kind=author) for author in authors]
        store = SimpleNamespace(admissions=SimpleNamespace(list=lambda session_id: rows))
        authority = SimpleNamespace(_require_admission_open=lambda: None, logical_owner=lambda sid: sid)
        monkeypatch.setattr(session_authorities, 'active_authority', lambda runner: authority)
        monkeypatch.setattr(slash_commands_session, '_authority_store', lambda authority: store)
        runner = SimpleNamespace(_session_key_for_source=lambda source: 'route', session_store=SimpleNamespace(
            lookup_by_session_key=lambda key: SimpleNamespace(session_id='s')))
        mixin = next(value for value in vars(slash_commands_session).values()
                     if isinstance(value, type) and '_retry_authority_refusal' in vars(value))
        return mixin._retry_authority_refusal(runner, None)
    assert refusal(['wake'] * 8 + ['person'] * (ADMISSION_QUEUE_MAX - 1)) is None
    assert refusal(['person'] * ADMISSION_QUEUE_MAX) and refusal([None] * ADMISSION_QUEUE_MAX)


def _queue_row(name, seq, status='queued', author=None, rank=None):
    return {'admission_id': name, 'seq': seq, 'status': status, 'intent': 'queue', 'author_kind': author, 'rank': rank}


def test_a_run_behind_a_person_admitted_later_does_not_read_as_started():
    from gateway.platforms.api_server_run_busy import _running_head
    run, person = _queue_row('run', 1, author='api'), _queue_row('person', 2, author='person')
    assert _running_head([run, person], run) is None, 'queued behind the person'
    assert _running_head([run, person], person) is False
    running = _queue_row('running', 3, status='started', author='person')
    assert _running_head([run, running], run) is running
    plain = [_queue_row('a', 1), _queue_row('b', 2)]
    assert _running_head(plain, plain[0]) is False and _running_head(plain, plain[1]) is None


def test_a_restart_rejoins_a_batch_in_the_order_it_was_claimed(tmp_path, monkeypatch):
    from gateway.session_detached_workers import _resume_row
    db, authority = _authority(tmp_path, monkeypatch)
    with db:
        ids = [db.admissions.admit(epoch=authority.epoch, principal_id='p', session_id='s', request_id=name,
                                   payload={'text': name}, facts=AdmissionFacts('person'))[0].admission_id for name in 'abc']
        assert db.turn_facts.move(admission_id=ids[2], before=ids[1])
        claim = db.admissions.claim(epoch=authority.epoch, session_id='s', head=ids[0], batch=(ids[2], ids[1]))
        row = _resume_row(db, db.admissions.get(admission_id=claim.admission_id))
    assert row['payload']['text'].split() == ['a', 'c', 'b']


@contextmanager
def _live_home(tmp_path, switch, **gateway):
    """A gateway home whose model and tool servers are local, ``(root, home, env, url, peer, calls)``."""
    root = Path(__file__).resolve().parents[2]
    home, user, calls = tmp_path / 'state', tmp_path / 'user', tmp_path / 'opted.jsonl'
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests, peer.held, peer.release = [], threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'house.py').write_text(MCP_SERVER)
    servers = {name: {'command': sys.executable, 'args': [str(home / 'house.py'), str(path)], 'trust': 'full',
                      **({'send_turn_id': True} if name == 'opted' else {})}
               for name, path in (('opted', calls), ('plain', tmp_path / 'plain.jsonl'))}
    (home / 'config.yaml').write_text(json.dumps({
        'blackbox': {'enabled': True}, 'gateway': {'multiplex_profiles': False, **gateway}, 'records': {'turn_facts': switch},
        'model': {'provider': 'custom', 'default': 'local', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}},
        'platform_toolsets': {'cli': ['opted', 'plain']}, 'mcp_servers': servers}))
    env = child_env() | dict(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
                             OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1')
    try:
        yield root, home, env, url, peer, calls
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()


async def _create(ws, home, url):
    return (await rpc(ws, 'session.create', request_id='named', source='cli', cwd=str(home), model='local',
                      provider='custom', base_url=url, api_key='loopback-only', toolsets=['opted', 'plain'],
                      ignore_rules=True))['result']['session_id']


async def _settled(home, request_id):
    await async_wait_until(lambda: any(row['request_id'] == request_id and row['status'] == 'terminal'
                                       for row in _rows(home, 'session_admissions')), timeout=90, what=f'{request_id} settled')


@pytest.mark.platforms('posix')
@pytest.mark.live_system_guard_bypass
@pytest.mark.slow_test(240, reason='boots a real gateway daemon twice')
@pytest.mark.parametrize('switch', ['off', 'shadow', 'on'])
def test_a_real_gateway_records_each_turn_under_the_id_its_agent_ran_with(tmp_path, switch):
    """Two turns settle, a third is running when the gateway is killed; the next gateway still lists that one as cut."""
    async def drive(desc):
        async with websocket(home, desc) as ws:
            sid = await _create(ws, home, url)
            for name in ('one', 'two', 'HOLD_TURN'):
                assert 'result' in await rpc(ws, 'prompt.submit', session_id=sid, submission_id=name, text=name)
                if name != 'HOLD_TURN':
                    await _settled(home, name)
            assert await asyncio.to_thread(peer.held.wait, 90)
    with _live_home(tmp_path, switch) as (root, home, env, url, peer, calls):
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            asyncio.run(drive(desc))
        with daemon(root, home, env, barrier=False):
            pass
    turns = _rows(home, 'turn_facts')
    print(json.dumps({'switch': switch, 'turn_facts': turns, 'admission_facts': _rows(home, 'admission_facts')}, indent=1))
    assert len(_rows(home, 'admission_facts')) == (3 if switch == 'on' else 0)
    if switch == 'off':
        assert turns == []
        return
    names = {row['admission_id']: row['request_id'] for row in _rows(home, 'session_admissions')}
    text = {row['id']: (row['role'], row['content']) for row in _rows(home, 'messages')}
    assert [names[turn['head_admission_id']] for turn in turns] == ['one', 'two', 'HOLD_TURN']
    assert {turn['cause'] for turn in turns} == {'person'}
    sent = {name: meta['hermes/turn_id'] for name, meta in _calls(calls).items()}
    for turn, name in zip(turns, ('one', 'two')):
        assert sent[name] == turn['turn_id'], 'the agent ran under another id than the record'
        assert text[turn['user_row']] == ('user', name) and text[turn['reply_row']] == ('assistant', 'ok')
        assert turn['ended_at'] >= turn['started_at']
    assert (turns[2]['ended_at'], turns[2]['reply_row']) == (None, None), 'the killed turn reads as finished'


@pytest.mark.platforms('posix')
@pytest.mark.live_system_guard_bypass
@pytest.mark.slow_test(240, reason='boots a real gateway daemon, a managed worker and a cron run')
def test_worker_and_cron_turns_run_under_the_id_of_their_record(tmp_path, monkeypatch):
    from cron.jobs import create_job

    async def drive(desc, job_id):
        async with websocket(home, desc) as ws:
            sid = await _create(ws, home, url)
            assert 'result' in await rpc(ws, 'prompt.submit', session_id=sid, submission_id='worker', text='WORKER_TURN')
            await _settled(home, 'worker')
            assert 'result' in await rpc(ws, 'cron.submit', job_id=job_id, request_id='e1', extra_prompt=None)
            await _settled(home, f'cron:{job_id}:e1')
            return sid
    with _live_home(tmp_path, 'on', managed_workers=True) as (root, home, env, url, _peer, calls):
        monkeypatch.setenv('HERMES_HOME', str(home))
        job = create_job('CRON_TURN', '0 0 1 1 *', enabled_toolsets=['opted', 'plain'])
        with daemon(root, home, env, barrier=False) as (_proc, desc):
            sid = asyncio.run(drive(desc, job['id']))
    recorded = {row['cause']: row['turn_id'] for row in _rows(home, 'turn_facts')}
    sent = {name: meta['hermes/turn_id'] for text, meta in _calls(calls).items()
            for name in ('WORKER_TURN', 'CRON_TURN') if name in text}
    assert sent == {'WORKER_TURN': recorded['person'], 'CRON_TURN': recorded['cron']}
    with closing(sqlite3.connect(home / 'blackbox' / 'turns.db')) as db:  # what finds a killed turn's cost
        assert set(db.execute('SELECT session_id FROM turn_api_calls WHERE turn_id=?', (recorded['person'],))) == {(sid,)}


def test_a_cards_worker_runs_its_first_turn_under_the_id_the_claim_recorded(tmp_path, monkeypatch):
    """A steer the card's turn hands back is a second run: it takes an id of its own."""
    from agent.managed_worker import validate_bootstrap
    from gateway import session_kanban
    from gateway.session_managed_worker import _bootstrap
    from tests.gateway.test_managed_turn_contract import assignment
    _frame, (authority, ref, row, policy, scope) = assignment(tmp_path, monkeypatch)
    card = replace(policy, kanban_json=json.dumps({'skills': [], 'context': '', 'task_id': 't_1', 'goal_mode': False}))
    frame = validate_bootstrap(json.loads(json.dumps(_bootstrap(authority, ref, {**row, 'turn_id': 'trn_card'}, card, scope))))
    ran = []

    class Agent:
        session_id, valid_tool_names = 'sid', set()

        def run_conversation(self, text, *, turn_id=None, **kwargs):
            ran.append(turn_id)
            return {'final_response': 'ok', 'completed': True, 'messages': [{'role': 'user', 'content': text}],
                    **({'pending_steer': 'more'} if len(ran) == 1 else {})}
    monkeypatch.setattr(session_kanban, '_bound_claim_is_live', lambda context: True)
    monkeypatch.setattr(session_kanban, '_record_worker_result', lambda *a: None)
    monkeypatch.setattr('agent.kanban_turn_recovery.recover_failed_kanban_turns', lambda *a, **k: None)
    session_kanban.run_worker_turns(Agent(), frame, [])
    assert ran == ['trn_card', None]


@pytest.mark.asyncio
async def test_a_reset_settles_only_what_the_move_cancelled(tmp_path, monkeypatch):
    """A row that ran on the fresh session, before the move or while it commits, is not published as cancelled."""
    from gateway.session_automation import reset_and_rehome_messages
    db, authority = _authority(tmp_path, monkeypatch)
    seed_session(authority.persistence, 's2', 'test')
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    admissions, told = authority.persistence.admissions, []
    monkeypatch.setattr(authority, '_settle_cancelled', lambda ref, admission_id: told.append(admission_id))

    def start(name):
        db.admissions.admit(epoch=authority.epoch, principal_id='messaging:human', session_id='s2', request_id=name,
                            payload={'text': name})
        return db.admissions.claim(epoch=authority.epoch, session_id='s2')

    def settle(claim):
        db.admissions.settle(epoch=authority.epoch, admission_id=claim.admission_id, generation=claim.generation,
                             outcome='completed', result={})
    with db:
        settle(start('done'))
        running, rehome = start('running'), admissions.rehome_queued
        db.admissions.admit(epoch=authority.epoch, principal_id='messaging:human', session_id='s2', request_id='next',
                            payload={'text': 'next'})

        def rehome_as_it_ends(**kwargs):
            settle(running)
            settle(db.admissions.claim(epoch=authority.epoch, session_id='s2'))  # queued when the move began
            return rehome(**kwargs)
        monkeypatch.setattr(admissions, 'rehome_queued', rehome_as_it_ends)
        db.admissions.admit(epoch=authority.epoch, principal_id='messaging:human', session_id='s', request_id='moved',
                            payload={'text': 'moved'})
        _entry, release = await reset_and_rehome_messages(_route_runner(authority), 'route', 's')
        release()
        assert [row.request_id for row in db.admissions.list(session_id='s2')] == ['moved']
    assert told == []


@pytest.mark.asyncio
@pytest.mark.parametrize(('switch', 'waiting'), [('on', ADMISSION_WAKE_MAX), ('off', ADMISSION_QUEUE_MAX)])
async def test_a_full_queue_of_wakes_moves_whole_beside_a_new_one(tmp_path, monkeypatch, switch, waiting):
    from gateway.session_automation import move_route_wakes
    db, authority = _authority(tmp_path, monkeypatch)
    seed_session(authority.persistence, 's2', 'test')
    _switch(tmp_path, switch)
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    facts = AdmissionFacts('wake', 'loop') if switch == 'on' else None

    def wake(session_id, name):
        request_id = json.dumps(['loop-tick', name])
        db.admissions.admit(epoch=authority.epoch, principal_id='automation:route', session_id=session_id, facts=facts,
                            request_id=request_id, payload={'text': name, 'native_text_v1': {
                                'automation': {'owner': session_id}, 'provenance': []}})
        return request_id
    with db:
        moved = [wake('s', str(n)) for n in range(waiting)]
        fresh = wake('s2', 'fresh')
        await move_route_wakes(_route_runner(authority), 'route', 's')
        assert [row.request_id for row in db.admissions.list(session_id='s2')] == [fresh, *moved]
        assert db.admissions.list(session_id='s') == []
        with pytest.raises(PersistenceError, match='queue_full'):
            wake('s2', 'one more')


@pytest.mark.asyncio
@pytest.mark.parametrize('switch', ['off', 'on'])
@pytest.mark.parametrize('refusal', ['drain', 'store', 'busy'])
async def test_a_wake_whose_move_meets_a_refusal_is_not_lost(tmp_path, monkeypatch, switch, refusal):
    """A restart that begins during ``/new`` does not strand the queued wakes on the closed conversation, where no drain
    runs them; a move the store refuses or fails leaves its wake queued and does not stop the next one."""
    from gateway.session_automation import move_route_wakes
    from persistence.core.errors import AuthorityRefusal, TransientStoreError
    db, authority = _authority(tmp_path, monkeypatch)
    seed_session(authority.persistence, 's2', 'test')
    _switch(tmp_path, switch)
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    wakes = [json.dumps(['loop-tick', name]) for name in ('one', 'two')]
    admissions, waiter = authority.persistence.admissions, asyncio.get_running_loop().create_future()
    with db:
        rows = [db.admissions.admit(epoch=authority.epoch, principal_id='automation:route', session_id='s', request_id=wake,
                                    payload={'text': wake, 'native_text_v1': {'automation': {'owner': 's'}, 'provenance': []}})[0]
                for wake in wakes]
        authority.waiters[rows[1].admission_id] = waiter
        if refusal == 'drain':
            authority.runner._draining = True
        else:
            admit = admissions.admit

            def refuse_the_first(**kwargs):
                if kwargs['request_id'] == wakes[0]:
                    raise (AuthorityRefusal('admission_conflict') if refusal == 'store'
                           else TransientStoreError('the store stayed busy', reason='busy'))
                return admit(**kwargs)
            monkeypatch.setattr(admissions, 'admit', refuse_the_first)
        await move_route_wakes(_route_runner(authority), 'route', 's')
        left, moved = ([row.request_id for row in db.admissions.list(session_id=sid)] for sid in ('s', 's2'))
    assert (left, moved) == (([], wakes) if refusal == 'drain' else (wakes[:1], wakes[1:]))
    assert waiter.done(), 'whoever waits on the old row still waits'
