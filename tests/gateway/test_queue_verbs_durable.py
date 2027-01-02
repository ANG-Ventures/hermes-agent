"""Replay busy chat commands against the native Discord callback and SQLite."""
import asyncio
import re
from contextlib import asynccontextmanager

import pytest

from tests.gateway.test_obligation_wake_freshness import decisions  # noqa: F401
from tests.waiting import async_wait_until


@asynccontextmanager
async def chat(monkeypatch, in_process, **where):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_authority import SessionAuthority, initialize_session_authority
    from gateway.session_ingress import admit_message
    from gateway.session_ingress_context import native_callback
    from hermes_constants import get_hermes_home
    from plugins.platforms.discord.adapter import DiscordAdapter

    monkeypatch.setattr(SessionAuthority, '_schedule', lambda self, ref: None)
    monkeypatch.setenv('DISCORD_ALLOWED_USERS', '42')
    monkeypatch.setattr('gateway.session_results.turn_facts_mode', lambda store: 'on')
    runner = GatewayRunner(GatewayConfig())
    adapter = DiscordAdapter(PlatformConfig(enabled=True, token='fixture-token', typing_indicator=False))
    runner.chat_queue_in_process = in_process
    runner.adapters = {Platform.DISCORD: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(**{'chat_id': '42', 'chat_type': 'dm', 'user_id': '42', **where})

    # Turn A is running; follow-up B is committed to the durable FIFO behind it.
    follow_up = MessageEvent(text='B', source=source, message_id='B')
    with native_callback(runner, follow_up, get_hermes_home()):
        waiter = asyncio.create_task(admit_message(authority, follow_up))
        for _ in range(200):
            if authority.waiters:
                break
            await asyncio.sleep(0.01)
    key = runner.session_store._generate_session_key(source)
    owner = runner.session_store.peek_session_id(key)
    assert [r.status for r in authority.persistence.admissions.list(session_id=owner)] == ['queued']

    class RunningAgent:
        interrupted = []

        def interrupt(self, message=None):
            self.interrupted.append(message)

    runner._session_state(key).turn.agent = RunningAgent()
    async def send(text, **kwargs):
        event = MessageEvent(text=text, source=source, message_id=text, **kwargs)
        with native_callback(runner, event, get_hermes_home()):
            return await runner._handle_message(event)

    try:
        yield runner, adapter, authority, owner, key, send
    finally:
        tasks = [waiter, *adapter._background_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('in_process', [False, True])
async def test_busy_stop(monkeypatch, in_process):
    async with chat(monkeypatch, in_process) as (_, _, authority, owner, _, send):
        reply = await send('/stop')
        rows = authority.persistence.admissions.list(session_id=owner, pending_only=False)
        result = [(row.request_id, row.status.value, row.outcome) for row in rows]
        print('stop', in_process, str(reply), result)
        if in_process:  # A stale durable row is not the adapter's FIFO.
            assert result == [('B', 'terminal', 'cancelled')]
        else:
            assert result == [('B', 'queued', None)]
            assert authority.persistence.admissions.queue_hold(session_id=owner) == {'B'}
        from agent.i18n import t
        assert str(reply) == (t('gateway.stop.stopped') +
                              '\nAutomatic work is paused. Send a message or /queue run to resume.' +
                              ('' if in_process else '\n' + t('gateway.stop.queue_held', count=1) + '\n1. B'))
        if not in_process:
            assert (await send('/queue list')).startswith(t('gateway.queue.held_header', count=1))


@pytest.mark.asyncio
async def test_a_stopped_list_shows_the_wakes_that_wait_beside_it(monkeypatch):
    from agent.i18n import t
    from gateway import queue_mgmt
    from gateway.platforms.event import MessageEvent

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        await send('/stop')
        source = authority.sessions[owner].source
        assert queue_mgmt.hold_leftover_steer(runner, key, MessageEvent(text='steer', source=source))
        for text in ('first', 'second'):   # the adapter's slot, then the overflow
            runner._enqueue_fifo(key, MessageEvent(text=text, source=source, internal=True), adapter)
        listing = await send('/queue list')
        assert listing.startswith(t('gateway.queue.held_header', count=2) + '\n1. steer\n2. B\n')
        assert t('gateway.queue.active_after_held', count=2) + '\n  · first\n  · second' in listing


@pytest.mark.asyncio
@pytest.mark.parametrize('end', ['completed', 'failed', 'interrupted', 'partial', 'stop', 'mixed'])
async def test_fresh_turn_precedes_stopped_person(monkeypatch, end):
    from gateway.platforms.event import MessageEvent
    from gateway.session_contract import SessionRef
    from gateway.session_ingress_context import native_callback
    from hermes_constants import get_hermes_home

    async with chat(monkeypatch, False) as (runner, _, authority, owner, _, send):
        live = authority.sessions[owner]
        if end == 'mixed':
            await wake(send, 'saved', 't_00000001')
        await send('/stop')
        held = authority.persistence.admissions.queue_hold(session_id=owner)
        assert 'B' in held and len(held) == (2 if end == 'mixed' else 1)
        event = MessageEvent(text='hello', source=live.source, message_id='hello')
        with native_callback(runner, event, get_hermes_home()):
            await authority.admit_native(event)
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await authority._claim_next(ref, live)
        assert row['payload']['text'] == 'hello'
        store = authority.persistence.admissions
        assert store.queue_hold(session_id=owner) == held

        async def answer(event):
            from gateway.session_results import execution_result
            if end == 'stop':
                await send('/stop')  # even a late successful answer cannot undo this Stop
            execution_result.get()['result'] = {'completed': True, end: True, 'messages': [], 'final_response': ''}

        monkeypatch.setattr(runner, '_handle_message', answer)
        await authority._run_claimed(ref, live, row)
        success = end in ('completed', 'mixed')
        following, _ = await authority._claim_next(ref, live)
        assert store.queue_hold(session_id=owner) == (set() if success else held)
        if success:
            assert following['request_id'] == 'B'
        else:
            assert following == 'held'


async def _stopped(send, authority, owner):
    await send('/stop')
    store = authority.persistence.admissions
    assert store.queue_hold(session_id=owner) == {'B'}
    return store


async def _arrives(runner, authority, text, source):
    from gateway.platforms.event import MessageEvent
    from gateway.session_ingress_context import native_callback
    from hermes_constants import get_hermes_home
    event = MessageEvent(text=text, source=source, message_id=text)
    with native_callback(runner, event, get_hermes_home()):
        await authority.admit_native(event)


@pytest.mark.asyncio
async def test_a_refused_fresh_message_leaves_the_held_one_alone(monkeypatch):
    from gateway import session_envelope
    from gateway.session_contract import SessionRef
    from persistence.core.errors import AuthorityRefusal
    async with chat(monkeypatch, False) as (runner, _, authority, owner, _, send):
        live = authority.sessions[owner]
        store = await _stopped(send, authority, owner)
        await _arrives(runner, authority, 'hello', live.source)

        async def moved(*args):
            raise AuthorityRefusal('admission_conflict')
        monkeypatch.setattr(session_envelope, 'check_native_route', moved)
        assert await asyncio.wait_for(
            authority._claim_with_retry(SessionRef(authority.profile_id, owner), live), 10) is None
        rows = store.list(session_id=owner, pending_only=False)
        assert [(r.request_id, r.status.value, r.outcome) for r in rows] == [
            ('B', 'queued', None), ('hello', 'terminal', 'cancelled')]
        assert store.queue_hold(session_id=owner) == {'B'}


@pytest.mark.asyncio
async def test_a_message_stored_while_the_drain_reads_the_held_queue_runs(monkeypatch):
    from gateway import session_queue_hold
    from gateway.session_contract import SessionRef
    async with chat(monkeypatch, False) as (runner, _, authority, owner, _, send):
        live = authority.sessions[owner]
        await _stopped(send, authority, owner)
        real = session_queue_hold.drain_holds_head

        async def arrives_meanwhile(*args):
            monkeypatch.setattr(session_queue_hold, 'drain_holds_head', real)
            held = await real(*args)
            await _arrives(runner, authority, 'hello', live.source)
            live.rescan = True  # what ``_schedule`` (off in this fixture) leaves a drain still running
            return held
        monkeypatch.setattr(session_queue_hold, 'drain_holds_head', arrives_meanwhile)
        live.rescan = True
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await asyncio.wait_for(authority._claim_with_retry(ref, live), 10)
        assert row['request_id'] == 'hello'


@pytest.mark.asyncio
@pytest.mark.parametrize('between', ['bot', 'old wake'])
async def test_an_unheld_row_in_between_waits_behind_the_held_one(monkeypatch, between):
    from gateway.session_contract import SessionRef
    from gateway.session_results import execution_result
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        live = authority.sessions[owner]
        store = await _stopped(send, authority, owner)
        if between == 'bot':
            await _arrives(runner, authority, 'between', adapter.build_source(
                chat_id='42', chat_type='dm', user_id='42', is_bot=True))
        else:  # admitted by a build that stored no facts, so it sorts with the people
            store.admit(epoch=authority.epoch, principal_id='automation:' + key, session_id=owner,
                        request_id='between', payload={'text': 'between'})
        await _arrives(runner, authority, 'hello', live.source)
        assert store.queue_hold(session_id=owner) == {'B'}
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await authority._claim_next(ref, live)
        assert row and row != 'held' and row['request_id'] == 'hello'

        async def answer(event):
            execution_result.get()['result'] = {'completed': True, 'messages': [], 'final_response': ''}
        monkeypatch.setattr(runner, '_handle_message', answer)
        await authority._run_claimed(ref, live, row)
        following, _ = await authority._claim_next(ref, live)
        assert following['request_id'] == 'B' and not store.queue_hold(session_id=owner)
        assert [r.request_id for r in store.list(session_id=owner) if r.status == 'queued'] == ['between']


@pytest.mark.asyncio
async def test_stop_then_new(monkeypatch):
    async with chat(monkeypatch, False) as (runner, _, authority, owner, _, send):
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        store = authority.persistence.admissions
        await send('/stop')
        assert store.queue_hold(session_id=owner) == {'B'}
        await send('/new')
        assert [(r.request_id, r.outcome) for r in store.list(session_id=owner, pending_only=False)] == [('B', 'cancelled')]
        assert not store.list(session_id=owner)  # Hold ids outlive cancelled rows; none is runnable.


@pytest.mark.asyncio
@pytest.mark.parametrize('memory', [True, False])
async def test_stop_mixed_wake(monkeypatch, memory):
    from gateway import queue_mgmt
    async with chat(monkeypatch, memory) as (runner, adapter, authority, owner, key, send):
        if not memory:
            await wake(send, 'notice', 't_00000001')
        else:
            from gateway.platforms.event import MessageEvent
            runner._enqueue_fifo(key, MessageEvent(text='notice', source=authority.sessions[owner].source,
                                 internal=True, wake_kind='kanban', metadata={'hermes_gateway_wake': True}), adapter)
            assert [e.text for e in queue_mgmt.active_items(runner, key, adapter)] == ['notice']
        await send('/stop')
        if memory:
            assert [e.text for e in queue_mgmt.held_list(runner, key)] == ['notice']
        else:
            store = authority.persistence.admissions
            rows = store.list(session_id=owner)
            assert [r.author_kind for r in rows] == ['person', 'wake']
            assert store.queue_hold(session_id=owner) == {r.request_id for r in rows}


@pytest.mark.asyncio
async def test_queue_commands(monkeypatch):
    from gateway import queue_mgmt
    from gateway.session_authority import admission_row
    from gateway.session_queue_hold import queue_order
    from gateway.platforms.event import MessageEvent

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        source = authority.sessions[owner].source
        replies = []
        async def ack(event, adapter, message):
            replies.append(message)
        monkeypatch.setattr(runner, '_send_busy_reply', ack)
        for memory in (False, True):
            runner.chat_queue_in_process = memory
            if memory:
                runner._enqueue_fifo(key, MessageEvent(text='B', source=source), adapter)
            answers = []
            for verb in ['list', 'add C', 'edit 1 D', 'move 2 1', 'list', 'rm 2', 'clear', 'list']:
                reply = await send('/queue ' + verb)
                await asyncio.sleep(0)
                answers.append(reply if reply is not None else replies.pop(0))
                if memory:
                    order = [e.text for e in queue_mgmt.active_items(runner, key, adapter)]
                else:
                    rows = authority.persistence.admissions.list(session_id=owner)
                    order = [row.payload['text'] for row in sorted(rows, key=lambda row: queue_order(admission_row(row)))]
                print(memory, verb, answers[-1], order)
                answers.append(order)
            if not memory:
                durable = answers
                assert answers[1] == ['B'] and answers[7] == ['C', 'D']
            else:
                assert answers == durable


@pytest.mark.asyncio
async def test_digest_reopen(monkeypatch):
    from persistence_assembly import open_persistence
    from gateway import queue_mgmt
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        from gateway.wake import deliver_wake
        original = authority.persistence
        adapter._active_sessions[key] = asyncio.Event()
        adapter._session_tasks[key] = asyncio.current_task()
        for i in range(12):
            with open_persistence(original.scope, eager=True) as reopened:
                authority.persistence = reopened
                try:
                    await deliver_wake(adapter, text=f'notice {i}', source=authority.sessions[owner].source,
                                       wake_kind='kanban', metadata={'card_id': f't_{i:08x}'})
                finally:
                    authority.persistence = original
        wakes = [row for row in original.admissions.list(session_id=owner) if row.author_kind == 'wake']
        assert not queue_mgmt.active_items(runner, key, adapter)
        assert len(wakes) == 9
        digest = wakes[-1].payload['text']
        print(digest)
        assert digest.startswith('[wake digest] 4 more cards need you: ')
        assert all(f't_{i:08x}' in digest for i in range(8, 12))
        assert 'notice 0' in await send('/queue list')
        await send('/queue clear')
        assert len(original.admissions.list(session_id=owner)) == 9
        from gateway.session_envelope import check_native_route
        await check_native_route(runner, wakes[-1].payload, owner, authority.sessions[owner].source, adapter)

@pytest.mark.asyncio
async def test_run_releases_held_admission(monkeypatch):
    from agent.i18n import t
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        store = authority.persistence.admissions
        store.hold_queue(epoch=authority.epoch, session_id=owner, request_ids=['B'])
        authority.sessions[owner].held_requests.add('B')
        assert await send('/queue run') == t('gateway.queue.released_interrupting', count=1)
        assert not store.queue_hold(session_id=owner)
        assert not authority.sessions[owner].held_requests
        assert store.claim(epoch=authority.epoch, session_id=owner).payload['text'] == 'B'


@pytest.mark.asyncio
async def test_refusal_and_separate_caps(monkeypatch):
    from agent.i18n import t
    from gateway import queue_mgmt
    from gateway.session_ingress import ALREADY_ADMITTED_REPLY
    from persistence.core.errors import StoreUnavailable
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 1)
        assert await send('/queue add full') == t('gateway.queue.cap_reached', cap=1)
        await send('wake', internal=True, allow_gateway_control=False, wake_kind='kanban',
                   metadata={'hermes_gateway_wake': True})
        assert [r.author_kind for r in authority.persistence.admissions.list(session_id=owner)] == ['person', 'wake']
        monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 32)
        def refuse(**kwargs):
            raise StoreUnavailable('test refusal')
        monkeypatch.setattr(type(authority.persistence.admissions), 'admit', staticmethod(refuse))
        assert await send('/queue add refused') == ALREADY_ADMITTED_REPLY
        assert not queue_mgmt.active_items(runner, key, adapter)


async def wake(send, text, card, **meta):
    await send(text, internal=True, allow_gateway_control=False, wake_kind='kanban',
               metadata={'hermes_gateway_wake': True, 'card_id': card, **meta})


@pytest.mark.asyncio
async def test_run_adapter_wake(monkeypatch):
    from gateway import queue_mgmt
    from agent.i18n import t
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        await send('/queue rm 1')  # No pending person in this adapter-only case.
        await send('/stop')
        await wake(send, 'parked', 't_00000001')
        assert not authority.persistence.admissions.list(session_id=owner)
        assert await send('/queue run') == t('gateway.queue.released', count=1)
        assert [e.text for e in queue_mgmt.active_items(runner, key, adapter)] == ['parked']
        assert not queue_mgmt.held_list(runner, key)


@pytest.mark.asyncio
async def test_stop_saved_wake(monkeypatch):
    from gateway.session_contract import SessionRef
    async with chat(monkeypatch, False) as (_, _, authority, owner, key, send):
        await wake(send, 'saved', 't_00000001')
        await send('/queue rm 1')  # Isolate the saved wake; mixed holds are tested separately.
        await send('/stop')
        store = authority.persistence.admissions
        ref = SessionRef(authority.profile_id, owner)
        result, first = await authority._claim_next(ref, authority.sessions[owner])
        assert result == 'held'
        assert first['request_id'] in store.queue_hold(session_id=owner)
        await send('/queue run')
        assert store.claim(epoch=authority.epoch, session_id=owner).payload['text'] == 'saved'


@pytest.mark.asyncio
async def test_deadman_keeps_result(monkeypatch):
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        await wake(send, 'full result', 't_00000001', wake_sub='boomerang')
        await wake(send, 'page', 't_00000001', wake_name='kanban review deadman')
        row, = [r for r in authority.persistence.admissions.list(session_id=owner) if r.author_kind == 'wake']
        assert row.payload['text'] == 'full result\n\n[1 earlier notice for this card: review deadman]'


@pytest.mark.asyncio
async def test_digest_keeps_card_after_slot_opens(monkeypatch):
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(9):
            await wake(send, f'first {n}', f't_{n:08x}')
        await send('/queue clear')
        store = authority.persistence.admissions
        assert store.claim(epoch=authority.epoch, session_id=owner).payload['text'] == 'first 0'
        await wake(send, 'updated', 't_00000008')
        pending = [r for r in store.list(session_id=owner) if r.status == 'queued']
        assert len(pending) == 8
        digest, = [r for r in pending if 'wake_digest' in r.payload]
        assert 'updated' in digest.payload['text'] and 'first 8' not in digest.payload['text']


@pytest.mark.asyncio
@pytest.mark.parametrize('obligation', [False, True])
async def test_claim_rechecks_freshness(monkeypatch, obligation):
    from gateway import kanban_wake_freshness as freshness
    from gateway.session_contract import SessionRef
    from gateway.session_ingress import execute_admission
    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        card = 't_00000001'
        meta = {freshness.META_KEY: [freshness.card_entry('', card, ['review_requested'], 1, 'review')]}
        if obligation:
            meta = {freshness.OBLIGATION_META_KEY: {'text': 'review', 'rows': [], 'task_id': card}}
        await wake(send, 'review', card, **meta)
        await send('/queue clear')
        runner._session_state(key).turn.agent = None
        monkeypatch.setattr(freshness, 'read_status', lambda *_: 'done')
        dropped = []
        async def dequeue(event):
            from gateway.queue_mgmt import gate_stopped_event
            assert not await gate_stopped_event(runner, key, event, runner._adapter_for_source(event.source))
            dropped.append(await freshness.drop_stale(event))
        monkeypatch.setattr(runner, '_handle_message', dequeue)
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await authority._claim_next(ref, authority.sessions[owner])
        await execute_admission(authority, ref, row)
        assert dropped == [True]


@pytest.mark.asyncio
async def test_each_timer_end_in_a_saved_digest_leaves_its_row_when_it_is_delivered(monkeypatch):
    """Prism 882941c8ca70: the stored digest kept no event ids, so its timer ends had no receipt."""
    import json

    from gateway import kanban_wake_freshness as freshness
    from gateway.queue_mgmt import gate_stopped_event
    from gateway.session_contract import SessionRef
    from gateway.session_ingress import execute_admission
    from hermes_constants import get_hermes_home

    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        for n in range(8):
            await wake(send, f'first {n}', f't_{n:08x}')
        for n in (8, 9):
            card = f't_{n:08x}'
            await wake(send, f'timer {n}', card, **{freshness.META_KEY: [
                freshness.card_entry('', card, ['schedule_elapsed'], 1, f'timer {n}', events=[100 + n])]})
        await send('/queue clear')
        runner._session_state(key).turn.agent = None
        monkeypatch.setattr(freshness, 'read_status', lambda *_: 'review')
        turns = []

        async def dequeue(event):
            assert not await gate_stopped_event(runner, key, event, runner._adapter_for_source(event.source))
            assert await freshness.drop_stale(event) is False
            turns.append(event.text)
        monkeypatch.setattr(runner, '_handle_message', dequeue)
        for row in saved_wakes(authority, owner)[:8]:
            authority.persistence.admissions.cancel(epoch=authority.epoch, admission_id=row.admission_id)
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await authority._claim_next(ref, authority.sessions[owner])
        await execute_admission(authority, ref, row)
        assert turns[0].startswith('[wake digest] 2 more cards')
        rows = [json.loads(line) for log in (get_hermes_home() / 'logs' / freshness.RELEASE_LOG_DIR).glob('*.jsonl')
                for line in log.read_text().splitlines()]
        assert [(r['card'], r['event'], r['action'], r['stage'], r['message_cards'], r['chat']) for r in rows] == [
            (f't_{n:08x}', 100 + n, 'delivered', 'digest', 2, 'discord:42') for n in (8, 9)]


@pytest.mark.asyncio
async def test_new_native_message_resumes_saved_wake(monkeypatch):
    from gateway.platforms.event import MessageEvent
    from gateway.session_contract import SessionRef
    from gateway.session_ingress_context import native_callback
    from hermes_constants import get_hermes_home

    async with chat(monkeypatch, False) as (runner, _, authority, owner, _, send):
        live = authority.sessions[owner]
        ref = SessionRef(authority.profile_id, owner)
        await wake(send, 'saved', 't_00000001')
        await send('/stop')
        store = authority.persistence.admissions
        await send('/queue rm 1')  # Keep the cancelled-redelivery case independent of Stop.
        for text in ('B', 'hello'):  # Redelivery of the cancelled message must not resume work.
            event = MessageEvent(text=text, source=live.source, message_id=text)
            with native_callback(runner, event, get_hermes_home()):
                await authority.admit_native(event)
            assert bool(store.queue_hold(session_id=owner)) == (text == 'B')
            assert bool(live.held_requests) == (text == 'B')
        row, _ = await authority._claim_next(ref, live)
        assert row['payload']['text'] == 'hello'


@pytest.mark.asyncio
@pytest.mark.parametrize('mixed', [False, True])
async def test_folded_obligation_rechecks_saved_text(monkeypatch, mixed, decisions):
    import sqlite3
    from gateway import kanban_wake_freshness as fresh, queue_mgmt
    from gateway.session_contract import SessionRef
    from gateway.session_ingress import execute_admission
    from tests.gateway.test_obligation_wake_freshness import _text

    path, boards, _ = decisions
    ids = ['ob_66296ecbf9d0', 'ob_2baa438fdfca']
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        await wake(send, 'notice', 't_a486319d')
        text, meta = fresh.obligation_wake(_text(ids if mixed else ids[:1]), now=100)
        await wake(send, text, 't_a486319d', **meta)
        with sqlite3.connect(path) as db:
            db.execute("UPDATE obligations SET state='resolved' WHERE id=?", ids[:1])
        await send('/queue clear')
        runner._session_state(key).turn.agent = None
        results = []

        async def dequeue(event):
            await queue_mgmt.gate_stopped_event(runner, key, event, adapter)
            results.append((await fresh.drop_stale(event), event.text))

        monkeypatch.setattr(runner, '_handle_message', dequeue)
        ref = SessionRef(authority.profile_id, owner)
        row, _ = await authority._claim_next(ref, authority.sessions[owner])
        await execute_admission(authority, ref, row)
        assert boards == ['default'] * (2 if mixed else 1)
        expected, _ = fresh.obligation_wake(_text(ids[1:] if mixed else ids[:1]), now=100)
        assert results == [(not mixed, expected + '\n\n[1 earlier notice for this card: kanban]')]


def saved_wakes(authority, owner):
    return [r for r in authority.persistence.admissions.list(session_id=owner) if r.author_kind == 'wake']


def busy(runner, adapter, key):
    """The chat's own turn is running; returns its session-store entry."""
    adapter._active_sessions[key] = asyncio.Event()
    adapter._session_tasks[key] = asyncio.current_task()
    return runner.session_store.lookup_by_session_key(key)


@pytest.mark.asyncio
async def test_owner_wake_is_saved_and_folds_with_the_notifiers(monkeypatch):
    """Prism 4c844f1be4c7 / 1db2bb0da83b: the owner-wake producer sets its own marker, not deliver_wake's."""
    from gateway import kanban_owner_wake, queue_mgmt
    from gateway.session_contract import SessionRef
    from gateway.session_ingress import execute_admission
    from gateway.wake import deliver_wake

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        entry = busy(runner, adapter, key)
        await deliver_wake(adapter, text='notifier', source=entry.origin, wake_kind='kanban',
                           metadata={'card_id': 't_00000001'})
        card = {'board': 'default', 'task_id': 't_00000001', 'items': []}
        assert await kanban_owner_wake.deliver_turn(runner, entry, 'owner', [card])
        assert not queue_mgmt.active_items(runner, key, adapter)
        row, = saved_wakes(authority, owner)
        assert row.payload['text'].startswith('owner\n\n[1 earlier notice for this card: ')
        assert 'owner' in await send('/queue list')

        # A drop at the turn's route check pages only for an event still marked as an owner wake.
        await send('/queue clear')
        runner._session_state(key).turn.agent = None
        seen = []

        async def dequeue(event):
            await queue_mgmt.gate_stopped_event(runner, key, event, adapter)
            seen.append((event.metadata.get('kanban_owner_wake'), event.metadata.get('card_id')))

        monkeypatch.setattr(runner, '_handle_message', dequeue)
        ref = SessionRef(authority.profile_id, owner)
        claimed, _ = await authority._claim_next(ref, authority.sessions[owner])
        await execute_admission(authority, ref, claimed)
        assert seen == [(True, 't_00000001')]


@pytest.mark.asyncio
async def test_wake_without_a_saved_person_keeps_the_adapter_queue(monkeypatch):
    """Prism fabec4228b04: a shared thread after /new has no committed message to borrow a sender from."""
    from gateway import queue_mgmt
    from gateway.wake import deliver_wake

    async with chat(monkeypatch, False, chat_type='thread', chat_id='42', thread_id='43') as (
            runner, adapter, authority, owner, key, send):
        runner.session_store.reset_session(key)
        entry = busy(runner, adapter, key)
        await deliver_wake(adapter, text='card', source=entry.origin, wake_kind='kanban',
                           metadata={'card_id': 't_00000001'})
        assert [e.text for e in queue_mgmt.active_items(runner, key, adapter)] == ['card']
        assert 'card' in await send('/queue list')


@pytest.mark.asyncio
async def test_first_busy_wake_after_new_is_saved(monkeypatch):
    """A direct chat borrows its predecessor's sender, but no message has opened the fresh session yet."""
    from gateway.wake import deliver_wake

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        fresh = runner.session_store.reset_session(key).session_id
        entry = busy(runner, adapter, key)
        await deliver_wake(adapter, text='card', source=entry.origin, wake_kind='kanban',
                           metadata={'card_id': 't_00000001'})
        assert [r.payload['text'] for r in saved_wakes(authority, fresh)] == ['card']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['refusal', 'store'])
async def test_refused_busy_wake_is_not_a_dead_chat(monkeypatch, failure):
    """Prism fabec4228b04: the notifier drops a subscription after 12 errors that are not WakeRefused."""
    from gateway import kanban_owner_wake
    from gateway.wake import WakeRefused, deliver_wake
    from persistence.core.errors import AuthorityRefusal, StoreUnavailable

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        entry = busy(runner, adapter, key)
        error = AuthorityRefusal('stale_epoch') if failure == 'refusal' else StoreUnavailable('locked')

        def refuse(self, **kwargs):
            raise error

        monkeypatch.setattr(type(authority.persistence.admissions), 'admit_wake', refuse)
        with pytest.raises(WakeRefused) as caught:
            await deliver_wake(adapter, text='card', source=entry.origin, wake_kind='kanban',
                               metadata={'card_id': 't_00000001'})
        assert caught.value.reason == ('stale_epoch' if failure == 'refusal' else None)
        with pytest.raises(WakeRefused):   # the owner-wake tick holds the card for its next try
            await kanban_owner_wake.deliver_turn(runner, entry, 'owner', [])


def category(row):
    return row.payload['native_text_v1']['automation'].get('notification_category', 'result')


@pytest.mark.asyncio
@pytest.mark.parametrize('kinds, expected', [
    (['result', 'diagnostic'], 'result'), (['diagnostic', 'result'], 'result'),
    (['diagnostic', 'diagnostic'], 'diagnostic')])
async def test_digest_with_a_result_is_never_muted(monkeypatch, kinds, expected):
    """Prism c4dfe06907e9: a diagnostic reply is suppressed whole in a chat that hides warnings."""
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8):
            await wake(send, f'first {n}', f't_{n:08x}')
        for n, kind in enumerate(kinds, 8):
            await wake(send, kind, f't_{n:08x}', notification_category=kind)
        digest, = [r for r in saved_wakes(authority, owner) if 'wake_digest' in r.payload]
        assert category(digest) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('waiting, page', [('result', 'diagnostic'), ('diagnostic', 'result')])
async def test_deadman_page_keeps_the_waiting_notices_category(monkeypatch, waiting, page):
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        await wake(send, 'notice', 't_00000001', notification_category=waiting)
        await wake(send, 'page', 't_00000001', wake_name='kanban review deadman', notification_category=page)
        row, = saved_wakes(authority, owner)
        assert row.payload['text'].startswith('notice') and category(row) == waiting


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_unpinned_deadman_page_joins_the_pinned_wake(monkeypatch, digest):
    """Prism 01db92445018: the control page carries no gateway_session_* binding."""
    async with chat(monkeypatch, False) as (_, _, authority, owner, key, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        before = len(saved_wakes(authority, owner))
        await wake(send, 'pinned', 't_00000009', gateway_session_key=key, gateway_session_id=owner)
        await wake(send, 'page', 't_00000009', wake_name='kanban review deadman')
        rows = saved_wakes(authority, owner)
        assert len(rows) == before + 1
        assert 'pinned' in rows[-1].payload['text'] and 'review deadman' in rows[-1].payload['text']
        assert ('wake_digest' in rows[-1].payload) == digest


@pytest.mark.asyncio
async def test_commands_reach_what_stop_holds(monkeypatch):
    """Prism 5252738ef997: /stop still puts an unread steer in the held store."""
    from agent.i18n import t
    from gateway import queue_mgmt
    from gateway.platforms.event import MessageEvent

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        source = authority.sessions[owner].source

        def hold(*texts):
            for text in texts:
                assert queue_mgmt.hold_leftover_steer(runner, key, MessageEvent(text=text, source=source))

        def texts():
            return ([e.text for e in queue_mgmt.held_list(runner, key)],
                    [r.payload['text'] for r in authority.persistence.admissions.list(session_id=owner)])

        hold('steer 1', 'steer 2')
        listing = await send('/queue list')
        assert '1. steer 1\n2. steer 2\n3. B' in listing and t('gateway.queue.still_held', count=2) in listing
        await send('/queue edit 1 edited')
        await send('/queue move 1 2')
        assert texts() == (['steer 2', 'edited'], ['B'])
        assert await send('/queue move 3 1') == t('gateway.queue.move_out_of_range', size=3)
        await send('/queue rm 1')
        await send('/queue edit 2 B2')
        assert texts() == (['edited'], ['B2'])
        assert await send('/queue rm 2') == t('gateway.queue.removed', index=2, preview='B2')
        assert await send('/queue clear') == t('gateway.queue.cleared_one', count=1)
        assert texts() == ([], [])
        assert await send('/queue list') == t('gateway.queue.empty')


@pytest.mark.asyncio
async def test_an_edited_row_names_no_message(monkeypatch):
    """The message did not say the new text, so a memory of the turn must not cite it."""
    from gateway.inbound_record import one_message
    from gateway.session_envelope import restore_native

    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        def queued():
            [row] = authority.persistence.admissions.list(session_id=owner)
            return row
        before = queued()
        assert one_message(restore_native(before.payload))
        await send('/queue edit 1 B2')
        after = queued()
        assert after.payload['text'] == 'B2' and not one_message(restore_native(after.payload))
        assert (after.admission_id, after.request_id) == (before.admission_id, before.request_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('verb', ['clear', 'rm 1'])
async def test_a_saved_message_dropped_by_a_queue_verb_is_settled(monkeypatch, verb):
    """No turn runs it and no transcript row will say so: the start after a restart ran the dropped message."""
    async with chat(monkeypatch, False) as (_, adapter, authority, owner, _, send):
        settled = []
        monkeypatch.setattr(adapter, 'note_inbound_settled', lambda event: settled.append(event.message_id))
        await send('/queue ' + verb)
        assert not authority.persistence.admissions.list(session_id=owner)
        assert settled == ['B']


@pytest.mark.asyncio
async def test_every_message_of_a_saved_burst_is_settled_when_its_row_is_dropped(monkeypatch):
    """The row names the burst's first message only; the start after a restart ran the others."""
    from types import SimpleNamespace

    from gateway.platforms.base import merge_pending_message_event
    from gateway.platforms.event import MessageEvent
    from gateway.session_ingress_burst import _Burst, _commit

    async with chat(monkeypatch, False) as (_, adapter, authority, owner, key, send):
        state, source = adapter._restart_recovery, authority.sessions[owner].source
        head, second = (MessageEvent(text=mid, source=source, message_id=mid) for mid in ('700', '701'))
        for event in (head, second):
            state.note_seen(42, event.message_id, hold=True)
        merge_pending_message_event({key: head}, key, second, merge_text=True)

        async def saved(*args, **kwargs):
            pass
        monkeypatch.setattr('gateway.session_ingress.dispatch_shared_busy', saved)
        await _commit(adapter, key, _Burst(head, asyncio.get_running_loop().create_future(), 0, 0), None)

        adapter.note_inbound_settled(SimpleNamespace(message_id='700'))  # what the dropped row still names
        assert state.unfinished_of(['700', '701']) == []


PAGE = {'wake_name': 'kanban review deadman'}
FAILSAFE = {**PAGE, 'wake_sub': 'deadman-failsafe'}


@pytest.mark.asyncio
@pytest.mark.parametrize('digest_pinned', [False, True])
async def test_card_in_a_digest_takes_no_second_slot(monkeypatch, digest_pinned):
    """Prism 38ca45a37e86: a slot is free again, and the card's next wake carries another binding than the digest."""
    async with chat(monkeypatch, False) as (_, _, authority, owner, key, send):
        pin = {'gateway_session_key': key, 'gateway_session_id': owner}
        for n in range(8):
            await wake(send, f'first {n}', f't_{n:08x}')
        for card in ('t_00000008', 't_00000009'):
            await wake(send, 'in digest', card, **(pin if digest_pinned else {}))
        await send('/queue clear')
        assert authority.persistence.admissions.claim(epoch=authority.epoch, session_id=owner).payload['text'] == 'first 0'
        await wake(send, 'newest', 't_00000008', **({} if digest_pinned else pin))
        naming = [r.payload['text'] for r in saved_wakes(authority, owner)
                  if 'newest' in r.payload['text'] or 't_00000008' in r.payload['text']]
        assert len(naming) == 1 and 'newest' in naming[0] and '- t_00000009 (kanban): in digest' in naming[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('waiting, page, expected', [('diagnostic', 'result', 'result'), ('result', 'diagnostic', 'result')])
async def test_page_that_adds_a_card_to_a_digest_is_not_muted(monkeypatch, waiting, page, expected):
    """Prism 0152ed85c1a7: only a page about a card the digest names already is an annotation."""
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, 'notice', 't_00000008', notification_category=waiting)
        await wake(send, 'page', 't_00000009', **PAGE, notification_category=page)
        digest, = [r for r in saved_wakes(authority, owner) if 'wake_digest' in r.payload]
        assert 't_00000009' in digest.payload['text'] and category(digest) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_new_leaves_pinned_wakes_out_of_the_fresh_conversation(monkeypatch, digest):
    """Prism c5550c0396fb: an owner wake follows a compression, never a /new. A notice for the chat moves on."""
    from gateway import turn_error_pager
    from gateway.kanban_wake_freshness import META_KEY, card_entry

    paged = []
    monkeypatch.setattr(turn_error_pager, 'page_dropped_wake',
                        lambda event, reason, key=None: paged.append(event.metadata['card_id']))
    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        entry = {n: {META_KEY: [card_entry('', f't_{n:08x}', ['blocked'], 1, 'x', events=[n])]} for n in (8, 9)}
        await wake(send, 'for the chat', 't_00000008', **entry[8])
        if digest:
            await wake(send, 'older', 't_00000009')
        await wake(send, 'for the session', 't_00000009', gateway_session_key=key, gateway_session_id=owner, **entry[9])
        await wake(send, 'page', 't_00000009', **PAGE)
        await send('/new')
        fresh = runner.session_store.peek_session_id(key)
        assert fresh != owner
        moved = [r.payload['text'] for r in saved_wakes(authority, fresh)]
        assert any('for the chat' in text for text in moved)
        assert not any('for the session' in text or 't_00000009' in text for text in moved)
        assert [c['task_id'] for r in saved_wakes(authority, fresh)
                for c in r.payload.get('wake_freshness', {}).get(META_KEY, ())] == ['t_00000008']
        assert not saved_wakes(authority, owner)
        assert paged == ['t_00000009']


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_failsafe_page_folded_in_the_saved_queue_files_one_item(monkeypatch, digest):
    """As in the in-process queue: the card waited past tier 2 and its session took no turn for it."""
    filed = []
    monkeypatch.setattr('gateway.wake.record_deadman_suppression', lambda key, card: filed.append(card))
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, 'notice', 't_00000009')
        await wake(send, 'page', 't_00000009', **PAGE)
        assert filed == []
        for _ in range(2):
            await wake(send, 'review deadman FAILSAFE (tier 2)', 't_00000009', **FAILSAFE)
        assert filed == ['t_00000009']
        assert sum('notice' in r.payload['text'] for r in saved_wakes(authority, owner)) == 1


READ = 'handback\n\nline 1 of the child\'s read\nline 2 of it'


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
@pytest.mark.parametrize('sub', ['boomerang', 'deadman'])
async def test_a_notice_keeps_the_childs_read_that_waits(monkeypatch, digest, sub):
    """Prism 31b73f20e270 / 5253c3bff0f6: a boomerang turn's text is the only full copy of the child's read.
    43f019f2464f: the read of a deadman page shows that page's sub-kind. c698d7787586: it stays a result."""
    child = {'wake_sub': sub, 'wake_child_read': True}
    async with chat(monkeypatch, False) as (_, _, authority, owner, key, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, READ, 't_00000009', **child, gateway_session_key=key, gateway_session_id=owner)
        # A stale notice is dropped whole at its turn: not one that carries the read.
        await wake(send, 'notice', 't_00000009', kanban_wake_cards=[{'task_id': 't_00000009'}])
        await wake(send, 'page', 't_00000009', **PAGE)
        await wake(send, 'newest', 't_00000009', notification_category='diagnostic')
        row = saved_wakes(authority, owner)[-1]
        assert category(row) == 'result'
        assert row.payload['text'].count(READ) == 1 and 'newest' in row.payload['text']
        entries = row.payload.get('wake_freshness', {}).get('kanban_wake_cards', [])
        assert [c['text'] for c in entries] == ([''] if digest else []), "no text of its own: never dropped as stale"
        await wake(send, 'line 1 of', 't_00000009', **child)   # 91febcf433c4: quoted by the first, still its own read
        await wake(send, 'last', 't_00000009')
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert text.count(READ) == 1 and text.endswith(READ + '\n\nline 1 of')


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
@pytest.mark.parametrize('waiting', [[], ['notice']], ids=['the-read', 'a-notice-over-it'])
async def test_a_read_saved_before_the_list_shape_stays_whole(monkeypatch, digest, waiting):
    """t_649f0706: the code before it saved a card's reads as ONE text, and no ``wake_child_read``. A gateway start
    reads those rows: the text is one read, never its characters."""
    from gateway import saved_wakes as sw

    merge, old_code = sw._merge_wake, False

    def merge_wake(event, payload, previous, **kw):
        payload = merge(event, payload, previous, **kw)
        if old_code:
            payload.pop('wake_child_read', None)
            for held, name in ((payload, 'wake_reads'), *((line, 'full') for line in
                               payload.get('wake_digest', {}).get('cards', {}).values())):
                if name in held:
                    held[name] = '\n\n'.join(held[name])
        return payload

    monkeypatch.setattr(sw, '_merge_wake', merge_wake)
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        sent = [(READ, {'wake_sub': 'boomerang', 'wake_child_read': True}), *((text, {}) for text in waiting)]
        for n, (text, meta) in enumerate(sent, 1):
            old_code = n == len(sent)
            await wake(send, text, 't_00000009', **meta)
        old_code = False
        saved = saved_wakes(authority, owner)[-1].payload
        assert 'wake_child_read' not in saved
        if digest or waiting:
            assert (saved['wake_digest']['cards']['t_00000009']['full'] if digest else saved['wake_reads']) == READ
        await wake(send, 'page', 't_00000009', **PAGE)
        await wake(send, 'newest', 't_00000009')
        await wake(send, 'second read', 't_00000009', wake_sub='boomerang', wake_child_read=True)
        await wake(send, 'last', 't_00000009')
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert text.endswith(f"--- t_00000009, the child's read:\n{READ}\n\nsecond read"), text


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_a_saved_card_keeps_its_newest_eight_reads_and_says_what_went(monkeypatch, digest):
    """Prism 6497b094383b: the in-process queue's bound (test_wake_digest_keeps_child_read), in a saved row."""
    child = {'wake_sub': 'boomerang', 'wake_child_read': True}
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        for n in range(1, 10):
            await wake(send, f'report {n}.', 't_00000009', **child)
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert sorted(set(re.findall(r'report (\d)\.', text))) == list('23456789')
        assert text.count('1 earlier report of this card was dropped') == 1
        await wake(send, 'page', 't_00000009', **PAGE)
        await wake(send, 'notice', 't_00000009')
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert re.findall(r'report (\d)\.', text) == list('23456789')
        assert text.count('1 earlier report of this card was dropped') == 1
        await wake(send, 'report 2.', 't_00000009', **child)   # again: now the newest (Prism 5d3b7d45f25e)
        await wake(send, 'report 1.', 't_00000009', **child)
        await wake(send, 'notice', 't_00000009')
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert re.findall(r'report (\d)\.', text) == list('45678921')
        assert text.count('1 earlier report of this card was dropped') == 1   # 3; 1 is back


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_a_folded_wake_the_other_queue_spooled_is_known_by_its_bare_text(monkeypatch, digest):
    """Prism 834aafa0f49a: the restart that turns the saved queue on brings back slots the in-process queue folded."""
    child = {'wake_sub': 'boomerang', 'wake_child_read': True}
    folded = ("second read\n\n[2 earlier notices for this card: boomerang, handback]\n\n"
              "--- t_00000009, the child's read:\nfirst read")
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, folded, 't_00000009', **child, wake_kept_reads=['first read'], wake_folded=2,
                   wake_folded_kinds=['boomerang', 'handback'])
        await wake(send, 'second read', 't_00000009', **child)
        await wake(send, 'notice', 't_00000009')
        text = saved_wakes(authority, owner)[-1].payload['text']
        assert text.endswith("--- t_00000009, the child's read:\nfirst read\n\nsecond read"), text
        assert digest or '[4 earlier notices for this card: boomerang, handback, boomerang, boomerang]' in text


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_a_saved_notice_that_says_the_same_as_a_read_does_not_replace_it(monkeypatch, digest):
    """Prism 37bdb50a70e8, in a saved row."""
    async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, READ, 't_00000009', wake_sub='boomerang', wake_child_read=True)
        await wake(send, READ, 't_00000009')
        await wake(send, 'newest', 't_00000009')
        assert saved_wakes(authority, owner)[-1].payload['text'].count(READ) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
@pytest.mark.parametrize('waiting, later', [('page', FAILSAFE), ('notice', {})])
async def test_an_unpinned_wake_does_not_unpin_the_waiting_one(monkeypatch, digest, waiting, later):
    """Prism d0f7c2ccba90: newer text in the slot of an owner wake does not take it to the next conversation."""
    from gateway import turn_error_pager

    paged = []
    monkeypatch.setattr(turn_error_pager, 'page_dropped_wake',
                        lambda event, reason, key=None: paged.append(event.metadata['card_id']))
    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        await wake(send, waiting, 't_00000009', gateway_session_key=key, gateway_session_id=owner,
                   **(PAGE if waiting == 'page' else {}))
        await wake(send, 'later', 't_00000009', **later)
        await send('/new')
        fresh = runner.session_store.peek_session_id(key)
        assert not any('t_00000009' in r.payload['text'] or 'later' in r.payload['text']
                       for r in saved_wakes(authority, fresh))
        assert paged == ['t_00000009']


@pytest.mark.asyncio
@pytest.mark.parametrize('digest', [False, True])
async def test_a_wake_moved_by_new_keeps_its_cards_slot(monkeypatch, digest):
    """Prism 4cbe715c3b39: the card's next wake finds the moved one."""
    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        for n in range(8 if digest else 0):
            await wake(send, f'first {n}', f't_{n:08x}')
        if digest:
            await wake(send, 'pinned', 't_00000008', gateway_session_key=key, gateway_session_id=owner)
        await wake(send, 'older', 't_00000009')
        agent = runner._session_state(key).turn.agent
        await send('/new')
        runner._session_state(key).turn.agent = agent
        fresh = runner.session_store.peek_session_id(key)
        before = len(saved_wakes(authority, fresh))
        await wake(send, 'newest', 't_00000009')
        rows = saved_wakes(authority, fresh)
        assert len(rows) == before
        assert sum('newest' in r.payload['text'] for r in rows) == 1
        assert not any('older' in r.payload['text'] for r in rows)


@pytest.mark.asyncio
async def test_a_moved_wake_never_replaces_a_newer_one(monkeypatch):
    """A wake for the same card can reach the fresh session before the old one is moved there: both stay."""
    from gateway import session_automation

    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        await wake(send, 'older', 't_00000009')
        agent = runner._session_state(key).turn.agent
        fresh = runner.session_store.reset_session(key).session_id
        runner._session_state(key).turn.agent = agent
        await wake(send, 'newest', 't_00000009')
        await session_automation.move_route_wakes(runner, key, owner)
        assert sorted(r.payload['text'] for r in saved_wakes(authority, fresh)) == ['newest', 'older']
        assert not saved_wakes(authority, owner)


@pytest.mark.asyncio
@pytest.mark.parametrize('in_digest', [False, True], ids=['past-the-budget', 'its-card-waits-there'])
async def test_a_saved_digest_masks_the_line_its_producer_built(monkeypatch, in_digest):
    """Prism b4cb8129196f / 9640b7b97bd0: the line is built from the raw reason, beside the text that is masked."""
    from gateway.wake_digest import mechanical_line_meta
    from tests.agent.test_redact_cards import VISA, _cfg

    reason = f'Check card {VISA}. Then rebase.'
    line = mechanical_line_meta([{'trigger': 'mechanical_wake', 'reason': reason, 'payload': {'pr': 'o/r#7'}}], str)
    assert VISA in line['wake_digest_line']
    with _cfg(mask_card_numbers_user_messages=True):
        async with chat(monkeypatch, False) as (_, _, authority, owner, _, send):
            for n in range(8):
                await wake(send, f'first {n}', f't_{n:08x}')
            if in_digest:
                await wake(send, 'older', 't_00000009')
            await wake(send, f'Card nine. Reason: {reason}', 't_00000009', **line)
            saved = saved_wakes(authority, owner)[-1].payload
            assert VISA not in str(saved)
            assert f'o/r#7: Check card {"X" * 12}{VISA[-4:]}.' in saved['text']


@pytest.mark.asyncio
@pytest.mark.parametrize('pinned', [False, True])
@pytest.mark.parametrize('begun', [False, True], ids=['before-its-write', 'in-its-write'])
async def test_a_wake_that_races_new_never_stays_on_the_closed_conversation(monkeypatch, pinned, begun):
    """Prism 903b46a488d6: /new rotates the route while the wake's write is on its way. Written before /new reads the
    old queue it is moved, or paged if pinned; later it is refused, so its producer keeps it."""
    import threading

    from gateway import session_runtime_workers, turn_error_pager
    from persistence.core.errors import AuthorityRefusal

    paged = []
    monkeypatch.setattr(turn_error_pager, 'page_dropped_wake',
                        lambda event, reason, key=None: paged.append(event.metadata['card_id']))
    async with chat(monkeypatch, False) as (runner, _, authority, owner, key, send):
        store, real = type(authority.persistence.admissions), session_runtime_workers.tracked_write
        waiting, go = asyncio.Event(), asyncio.Event()
        writing, write_on = threading.Event(), threading.Event()
        admit = store.admit_wake

        def held_in_write(self, **kwargs):
            if not kwargs.get('moves'):
                writing.set()
                assert write_on.wait(15)
            return admit(self, **kwargs)

        async def held_before_write(authority, write, *args, **kwargs):
            if not waiting.is_set():   # the wake's own write comes first
                waiting.set()
                await go.wait()
            return await real(authority, write, *args, **kwargs)

        reset, loop = runner.session_store.reset_session, asyncio.get_running_loop()

        def rotated_during_the_write(*args, **kwargs):   # in a worker thread
            loop.call_soon_threadsafe(go.set)
            assert writing.wait(15)
            return reset(*args, **kwargs)

        monkeypatch.setattr(session_runtime_workers, 'tracked_write', held_before_write)
        pin = {'gateway_session_key': key, 'gateway_session_id': owner} if pinned else {}
        sent = asyncio.create_task(wake(send, 'raced', 't_00000009', **pin))
        await asyncio.wait_for(waiting.wait(), 15)
        if begun:
            monkeypatch.setattr(store, 'admit_wake', held_in_write)
            monkeypatch.setattr(runner.session_store, 'reset_session', rotated_during_the_write)
            new = asyncio.create_task(send('/new'))
            await async_wait_until(lambda: runner.session_store.peek_session_id(key) != owner, timeout=15)
            await asyncio.wait({new}, timeout=0.5)   # /new reads the old queue now, unless it waits for the write
            write_on.set()
            await new
        else:
            await send('/new')
            go.set()
        result, = await asyncio.gather(sent, return_exceptions=True)
        assert not saved_wakes(authority, owner)
        moved = [r.payload['text'] for r in saved_wakes(authority, runner.session_store.peek_session_id(key))]
        if begun:
            assert result is None
            assert (moved, paged) == (([], ['t_00000009']) if pinned else (['raced'], []))
        else:
            assert isinstance(result, AuthorityRefusal) and result.reason == 'stale_generation'
            assert not moved and not paged


@pytest.mark.asyncio
async def test_list_shows_the_wakes_that_wait_beside_a_held_steer(monkeypatch):
    """Prism 43517003686e: a fresh message moves parked wakes to the active queue and leaves an unread steer held."""
    from agent.i18n import t
    from gateway import queue_mgmt
    from gateway.platforms.event import MessageEvent

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, key, send):
        source = authority.sessions[owner].source
        assert queue_mgmt.hold_leftover_steer(runner, key, MessageEvent(text='steer', source=source))
        runner._enqueue_fifo(key, MessageEvent(text='parked', source=source, internal=True, wake_kind='kanban',
                                               metadata={'hermes_gateway_wake': True}), adapter)
        listing = await send('/queue list')
        assert '1. steer\n2. B\n' in listing
        assert t('gateway.queue.active_after_held', count=1) + '\n  · parked' in listing


@pytest.mark.asyncio
async def test_a_wake_without_a_label_that_races_new_is_refused(monkeypatch):
    """903b46a488d6 through the other door of the saved queue: ``admit_route_wake``, for a bare wake and a loop tick."""
    from gateway import session_runtime_workers
    from gateway.wake import WakeRefused, deliver_wake

    async with chat(monkeypatch, False) as (runner, adapter, authority, owner, _, send):
        adapter.gateway_runner = runner
        real, waiting, go = session_runtime_workers.tracked_write, asyncio.Event(), asyncio.Event()

        async def held(authority, write, *args, **kwargs):
            if not waiting.is_set():
                waiting.set()
                await go.wait()
            return await real(authority, write, *args, **kwargs)

        monkeypatch.setattr(session_runtime_workers, 'tracked_write', held)
        sent = asyncio.create_task(deliver_wake(adapter, text='bare', source=authority.sessions[owner].source))
        await asyncio.wait_for(waiting.wait(), 15)
        await send('/new')
        go.set()
        with pytest.raises(WakeRefused) as refused:
            await sent
        assert refused.value.reason == 'stale_generation' and not refused.value.permanent
        assert not saved_wakes(authority, owner)
