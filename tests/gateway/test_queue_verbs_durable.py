"""Replay busy chat commands against the native Discord callback and SQLite."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from tests.gateway.test_obligation_wake_freshness import decisions  # noqa: F401


@asynccontextmanager
async def chat(monkeypatch, in_process):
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
    source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')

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
        assert result == [('B', 'terminal', 'cancelled')]
        from agent.i18n import t
        assert str(reply) == (t('gateway.stop.stopped') +
                              '\nAutomatic work is paused. Send a message or /queue run to resume.')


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
