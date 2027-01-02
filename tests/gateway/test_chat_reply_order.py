"""Replies of one chat reach the platform in the order their turns finished, on both chat queues.

Real GatewayRunner, SessionAuthority, drain, delivery ledger and SQLite; the agent turn and the platform are
stand-ins. A send is held by an event. Nothing here passes by running one thing at a time: while a send is
held, a second chat gets a whole turn and its reply (``_another_chat_is_answered``), which is also the
time in which a follower that is free to run would run.
"""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from agent.i18n import t
from gateway import session_settlement_recovery as recovery
from gateway.config import GatewayConfig, Platform
from gateway.obligation_resend import chat_resends
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from tests.gateway.test_shared_busy_receive_loop import Adapter, _statuses
from tests.waiting import async_wait_until


class HeldAdapter(Adapter):
    """``hold(text)`` keeps the send of *text* open until ``release(text)``. ``one_at_a_time``: a chat's
    sends share a lock, as Telegram's do."""

    def __init__(self, one_at_a_time=False, platform=Platform.TELEGRAM):
        super().__init__(platform)
        self.gates, self.entered, self.failures, self.locks = {}, {}, {}, {}
        self.one_at_a_time = one_at_a_time
        self.unwinding = None  # a gate the cancelled send waits on before it ends

    def hold(self, text):
        self.gates[text], self.entered[text] = asyncio.Event(), asyncio.Event()

    def release(self, text):
        self.gates[text].set()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        lock = self.locks.setdefault(chat_id, asyncio.Lock()) if self.one_at_a_time else asyncio.Lock()
        async with lock:
            if self.failures.get(content):
                return self.failures[content].pop(0)()
            if content in self.gates:
                self.entered[content].set()
                try:
                    await self.gates[content].wait()
                except asyncio.CancelledError:
                    if self.unwinding is not None:
                        await self.unwinding.wait()
                    raise
            return await super().send(chat_id, content, reply_to, metadata)

    @property
    def replies(self):
        return [text.removeprefix('reply to ') for text in self.sent if text.startswith('reply to ')]


@pytest.fixture(params=['durable', 'in-process'])
def queue(request):
    if request.param == 'durable':
        request.getfixturevalue('durable_chat_queue')
    return request.param


async def _chat(monkeypatch, *, mark=True, adapter=None):
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_results import execution_result

    adapter = adapter or HeldAdapter()
    monkeypatch.setenv(f'{adapter.platform.name}_ALLOWED_USERS', 'fixture-user')
    runner = GatewayRunner(GatewayConfig())
    monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
    adapter.gateway_runner = runner  # as GatewayRunner._create_adapter binds every adapter
    runner.adapters = {adapter.platform: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    turns, ran = {}, []

    async def turn(event, source, quick_key, run_generation):
        if mark:
            await runner._mark_durable_active_turn(event, quick_key)
        ran.append(event.text)
        if event.text in turns:
            await turns[event.text].wait()
        if (captured := execution_result.get()) is not None:  # None on the in-process queue
            captured['result'] = {'final_response': 'reply to ' + event.text, 'messages': []}
        return 'reply to ' + event.text
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    async def say(text, chat='chat-a'):
        source = adapter.build_source(chat_id=chat, chat_type='dm', user_id='fixture-user')
        await asyncio.wait_for(
            adapter.handle_message(MessageEvent(text=text, source=source, message_id=f'{chat}-{text}')), 15)
    return SimpleNamespace(runner=runner, authority=authority, adapter=adapter, turns=turns, ran=ran, say=say)


async def _sending(chat, held, texts=('one', 'two')):
    """*texts* arrive while the first turn runs; returns once the reply to *held* is being sent, and held."""
    chat.turns[texts[0]] = asyncio.Event()
    chat.adapter.hold('reply to ' + held)
    await chat.say(texts[0])
    await async_wait_until(lambda: chat.ran == [texts[0]], what='the first turn')
    for text in texts[1:]:
        await chat.say(text)
    chat.turns[texts[0]].set()
    await asyncio.wait_for(chat.adapter.entered['reply to ' + held].wait(), 15)


async def _another_chat_is_answered(chat, text='elsewhere'):
    await chat.say(text, chat='chat-b')
    await async_wait_until(lambda: text in chat.adapter.replies, what='the second chat, not held by the first')


async def _answered(chat, *texts):
    """Exactly these replies of chat A, in this order."""
    def of_a():
        return [text for text in chat.adapter.replies if not text.startswith('elsewhere')]
    await async_wait_until(lambda: len(of_a()) >= len(texts), what=f'{texts}, got {of_a()}', timeout=20)
    assert of_a() == list(texts)


def _stored(table, column):
    """*column* of every row of *table* on disk, oldest first (a stopped gateway has closed its handles)."""
    from hermes_constants import get_hermes_home
    values = []
    for path in get_hermes_home().rglob('*.db'):
        with sqlite3.connect(f'file:{path}?mode=ro', uri=True) as db:
            if db.execute('select 1 from sqlite_master where name = ?', (table,)).fetchone():
                values += [row[0] for row in db.execute(f'select {column} from {table} order by rowid')]
    return values


async def _queued(chat, text):
    """Say *text* and return once it is stored: a reply saved before that is not one it waits for."""
    await chat.say(text)
    await async_wait_until(lambda: _statuses(chat.authority).get(text) == 'queued', what=f'{text} to be stored')


async def _waits(chat, text):
    """The queued message *text* waits for a reply that the chat is owed."""
    rows = chat_resends(chat.runner).waiting_rows
    await async_wait_until(lambda: any(text in str(row['payload']) for _live, row, _stops in rows.values()),
                           what=f'{text} to wait for the owed reply')
    assert text not in chat.ran


def _dated_messages():
    """Store when each message was sent: a plainly queued one waits for an owed reply only then."""
    from hermes_constants import get_hermes_home
    (get_hermes_home() / 'config.yaml').write_text('records: {turn_facts: "on"}\n')


def _ledger_states():
    return _stored('delivery_obligations', 'state')


@pytest.mark.asyncio
async def test_delayed_final_stream_edit_keeps_followers_behind_it(monkeypatch, queue):
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
    chat = await _chat(monkeypatch)
    entered, release = asyncio.Event(), asyncio.Event()
    edit = chat.adapter.edit_message
    turn = chat.runner._handle_message_with_agent

    async def delayed(chat_id, message_id, content, **kwargs):
        if content == 'finished answer':
            entered.set()
            await release.wait()
            chat.adapter.sent.append('reply to streamed')
        return await edit(chat_id, message_id, content, **kwargs)

    async def stream(event, source, quick_key, run_generation):
        if event.text != 'streamed':
            return await turn(event, source, quick_key, run_generation)
        await turn(event, source, quick_key, run_generation)
        consumer = GatewayStreamConsumer(chat.adapter, source.chat_id,
                                         StreamConsumerConfig(edit_interval=0, buffer_threshold=1))
        task = asyncio.create_task(consumer.run())
        consumer.on_delta('preview of the answer')
        await async_wait_until(lambda: any('preview' in s for s in chat.adapter.sent))
        consumer.finish('finished answer')
        await task

    monkeypatch.setattr(chat.adapter, 'edit_message', delayed)
    monkeypatch.setattr(chat.runner, '_handle_message_with_agent', stream)
    try:
        await chat.say('streamed')
        await asyncio.wait_for(entered.wait(), 15)
        await chat.say('two')
        await _another_chat_is_answered(chat)
        assert 'two' not in chat.ran
    finally:
        release.set()
    await _answered(chat, 'streamed', 'two')


@pytest.mark.asyncio
async def test_a_stop_holds_until_the_fresh_reply_is_out(monkeypatch, durable_chat_queue):
    chat = await _chat(monkeypatch)
    turn = chat.runner._handle_message_with_agent

    async def completes(event, source, quick_key, run_generation):
        from gateway.session_results import execution_result
        reply = await turn(event, source, quick_key, run_generation)
        execution_result.get()['result']['completed'] = True
        return reply
    monkeypatch.setattr(chat.runner, '_handle_message_with_agent', completes)
    chat.turns['one'] = asyncio.Event()
    chat.adapter.hold('reply to hello')
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
    await chat.say('two')
    await chat.say('/stop')
    chat.turns['one'].set()
    store = chat.authority.persistence.admissions
    [sid] = [sid for sid in chat.authority.sessions if store.queue_hold(session_id=sid)]
    await chat.say('hello')
    await asyncio.wait_for(chat.adapter.entered['reply to hello'].wait(), 15)
    await _another_chat_is_answered(chat)
    assert store.queue_hold(session_id=sid) == {'chat-a-two'} and chat.ran[-1] != 'two'
    chat.adapter.release('reply to hello')
    await _answered(chat, 'hello', 'two')
    assert not store.queue_hold(session_id=sid)


@pytest.mark.asyncio
@pytest.mark.parametrize('mark', [True, False], ids=['crash-marker', 'no-crash-marker'])
async def test_a_held_first_reply_is_not_overtaken(monkeypatch, queue, mark):
    chat = await _chat(monkeypatch, mark=mark)
    await _sending(chat, 'one')
    await _another_chat_is_answered(chat)
    assert chat.ran == ['one', 'elsewhere'], 'the next turn started before the reply was out'
    chat.adapter.release('reply to one')
    await _answered(chat, 'one', 'two')


@pytest.mark.asyncio
async def test_a_reply_held_for_minutes_is_not_overtaken(monkeypatch, queue, later):
    """There is no time limit after which the next turn goes ahead."""
    chat = await _chat(monkeypatch)
    chat.turns['two'] = asyncio.Event()
    chat.adapter.hold('reply to two')
    await _sending(chat, 'one')
    chat.adapter.release('reply to one')
    await async_wait_until(lambda: 'two' in chat.ran, what='the second turn')
    await chat.say('three')
    chat.turns['two'].set()
    await asyncio.wait_for(chat.adapter.entered['reply to two'].wait(), 15)
    for n in range(3):
        later(100)
        await _another_chat_is_answered(chat, f'elsewhere {n}')
    assert 'three' not in chat.ran
    chat.adapter.release('reply to two')
    await _answered(chat, 'one', 'two', 'three')


@pytest.mark.asyncio
async def test_a_chat_is_told_once_that_its_messages_wait_behind_a_send_that_does_not_return(
        monkeypatch, durable_chat_queue):
    from agent.turn_failure_copy import LATE_REPLY_NOTICE
    monkeypatch.setattr('gateway.session_settlement_recovery._LATE_AFTER_S', 0.5)
    tell, looks = recovery._tell_reply_late, []

    async def counted(*args):
        await tell(*args)
        looks.append(args)

    async def looked_again():
        seen = len(looks)
        await async_wait_until(lambda: len(looks) >= seen + 3, timeout=20, what="three more of the send's timers")
    monkeypatch.setattr(recovery, '_tell_reply_late', counted)
    chat = await _chat(monkeypatch)
    chat.turns['one'] = asyncio.Event()
    chat.adapter.hold('reply to one')
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the turn')
    chat.turns['one'].set()
    await asyncio.wait_for(chat.adapter.entered['reply to one'].wait(), 15)
    await looked_again()
    assert not chat.adapter.sent, 'nothing waits yet'
    await chat.say('two')  # sent after the reply was saved
    notice = f'⚠️ {LATE_REPLY_NOTICE}'
    await async_wait_until(lambda: notice in chat.adapter.sent, timeout=20, what='the notice')
    await looked_again()
    assert chat.adapter.sent.count(notice) == 1 and chat.ran == ['one']
    chat.adapter.release('reply to one')
    await _answered(chat, 'one', 'two')


@pytest.mark.asyncio
async def test_a_new_conversation_during_a_wait_leaves_the_chats_later_waits_working(monkeypatch, durable_chat_queue):
    _dated_messages()
    chat = await _chat(monkeypatch)
    monkeypatch.setattr('gateway.platforms.base._SEND_RETRY_INLINE_WAIT_CAP_SECS', 0)  # the ledger sends it again
    chat.runner._running = True
    send, refused = chat.adapter.send, []

    async def refuse(chat_id, content, *args, **kwargs):
        for reply, seconds in (('reply to one', 6), ('reply to three', 6)):
            if content.endswith(reply) and reply not in refused:
                refused.append(reply)
                return SendResult(success=False, error=f'flood_control:{seconds}', retry_after=seconds)
        return await send(chat_id, content, *args, **kwargs)
    monkeypatch.setattr(chat.adapter, 'send', refuse)

    async def queued_behind(first, second):
        chat.turns[first] = asyncio.Event()
        await chat.say(first)
        await async_wait_until(lambda: first in chat.ran, what='the turn')
        await _queued(chat, second)
        chat.turns[first].set()
        await async_wait_until(lambda: 'reply to ' + first in refused, what='the refused reply')
        await _waits(chat, second)
    await queued_behind('one', 'two')
    [first] = chat.authority.sessions.values()
    route = first.route
    await chat.say('/new')
    await async_wait_until(lambda: first.route != route, what='the chat on another session, while the first one waits')
    chat_resends(chat.runner)._wake()  # as the next settled reply does: the first wait looks again, and ends
    await queued_behind('three', 'four')
    await async_wait_until(lambda: 'four' in chat.ran, timeout=40, what='the message that waited after /new')
    assert any(text.endswith('reply to three') for text in chat.adapter.sent)


@pytest.mark.asyncio
async def test_a_restart_called_off_during_a_wait_leaves_the_message_waiting_for_the_owed_reply(
        monkeypatch, durable_chat_queue):
    from gateway.restart_when_idle import _reopen_after_restart
    _dated_messages()
    monkeypatch.setattr(recovery, '_OWED_REREAD_S', 0.2)
    monkeypatch.setattr('gateway.platforms.base._SEND_RETRY_INLINE_WAIT_CAP_SECS', 0)  # the ledger sends it again
    chat = await _chat(monkeypatch)
    chat.runner._running = True
    chat.adapter.failures['reply to one'] = [
        lambda: SendResult(success=False, error='flood_control:5', retry_after=5)]
    chat.turns['one'] = asyncio.Event()
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
    await _queued(chat, 'two')
    chat.turns['one'].set()
    await _waits(chat, 'two')
    chat.runner._draining = True
    await async_wait_until(lambda: not chat_resends(chat.runner).waiting_rows, what='the wait to end for the restart')
    _reopen_after_restart(chat.runner, 'test')
    await _waits(chat, 'two')
    await async_wait_until(lambda: 'reply to two' in chat.adapter.sent, timeout=30, what='the message that waited')
    assert [text.endswith('reply to one') for text in chat.adapter.sent] == [True, False], chat.adapter.sent


@pytest.mark.asyncio
@pytest.mark.parametrize('stamp', ['attempting', 'delivered'])
@pytest.mark.parametrize('photos', [False, True], ids=['text', 'photos'])
async def test_a_reply_that_arrived_frees_the_next_message_though_the_ledger_missed_it(
        monkeypatch, tmp_path, queue, stamp, photos):
    """One failed write of the text's row, or of the first of two photos sent as one batch."""
    from persistence.sqlite.gateway._delivery_ledger import DeliveryObligationVerbs
    _dated_messages()
    monkeypatch.setattr(recovery, '_OWED_REREAD_S', 0.2)
    monkeypatch.setattr(recovery, '_LATE_AFTER_S', 0.5)
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    first, batches = 'one', []
    if photos:
        for name in ('a.png', 'b.png'):
            (tmp_path / name).write_bytes(b'content')
            first += f' MEDIA:{tmp_path / name}'

    class Album(HeldAdapter):
        async def send_multiple_images(self, chat_id, images, *_args, **_kwargs):
            batches.append(images)
    write, writes = DeliveryObligationVerbs._update_state, []

    def fails_once(self, obligation_id, state, *args, **kwargs):
        if state == stamp:
            writes.append(obligation_id)
            if len(writes) == 1 + photos:  # the text's row comes first
                raise sqlite3.OperationalError('disk I/O error')
        return write(self, obligation_id, state, *args, **kwargs)
    monkeypatch.setattr(DeliveryObligationVerbs, '_update_state', fails_once)
    chat = await _chat(monkeypatch, adapter=Album())
    chat.turns[first] = asyncio.Event()
    await chat.say(first)
    await async_wait_until(lambda: chat.ran == [first], what='the first turn')
    await (_queued(chat, 'two') if queue == 'durable' else chat.say('two'))
    chat.turns[first].set()
    await async_wait_until(lambda: 'reply to two' in chat.adapter.sent, timeout=20, what='the next message')
    assert len(writes) > photos and len(batches) == photos
    assert [text.strip() for text in chat.adapter.replies] == ['one', 'two']
    assert not any(text.startswith('⚠️') for text in chat.adapter.sent), 'the chat was told of a loss'


@pytest.mark.asyncio
async def test_a_reply_that_is_retried_is_not_overtaken(monkeypatch, queue):
    chat = await _chat(monkeypatch)
    chat.adapter.failures['reply to one'] = [
        lambda: SendResult(success=False, error='ConnectError: network', retryable=True)]
    chat.turns['one'] = asyncio.Event()
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
    await chat.say('two')
    chat.turns['one'].set()
    await _answered(chat, 'one', 'two')


@pytest.mark.asyncio
async def test_a_send_that_raises_frees_the_next_turn_once(monkeypatch, queue):
    def down():
        raise RuntimeError('platform down')
    chat = await _chat(monkeypatch)
    chat.adapter.failures['reply to one'] = [down] * 9
    chat.turns['one'] = asyncio.Event()
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
    await chat.say('two')
    chat.turns['one'].set()
    await _answered(chat, 'two')
    assert chat.ran == ['one', 'two']


@pytest.mark.asyncio
@pytest.mark.parametrize('during', ['the send', 'the turn'])
async def test_a_cancelled_sender_frees_the_next_turn_once(monkeypatch, durable_chat_queue, during):
    chat = await _chat(monkeypatch)
    if during == 'the send':
        await _sending(chat, 'one')
        await _another_chat_is_answered(chat)
        assert 'two' not in chat.ran
    else:
        chat.turns['one'] = asyncio.Event()
        await chat.say('one')
        await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
        await chat.say('two')
    [sender] = [task for key, task in chat.adapter._session_tasks.items() if 'chat-a' in key]
    sender.cancel()
    await asyncio.wait({sender})
    chat.turns['one'].set()
    await _answered(chat, 'two')
    assert [text for text in chat.ran if text != 'elsewhere'] == ['one', 'two']


@pytest.mark.asyncio
async def test_a_kill_during_the_send_finds_one_owner_for_each_message(monkeypatch, durable_chat_queue):
    """The crash marker goes before the send (the ledger row owns the reply, so no boot sends it twice for
    the marker) and the next message is still ``queued``, not a started turn boot calls lost."""
    chat = await _chat(monkeypatch)
    await _sending(chat, 'one')
    await _another_chat_is_answered(chat)
    [entry] = [entry for key, entry in chat.runner.session_store._entries.items() if 'chat-a' in key]
    assert entry.active_turn_token is None
    assert _statuses(chat.authority) == {'one': 'terminal', 'two': 'queued', 'elsewhere': 'terminal'}
    assert _ledger_states()[0] == 'attempting'
    chat.adapter.release('reply to one')
    await _answered(chat, 'one', 'two')


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/stop', '/new'])
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
async def test_a_command_ends_the_held_reply_before_the_next_turn(monkeypatch, durable_chat_queue, command, held):
    """The old reply never arrives after the new one: the command cancels its sender, and the next turn
    waits until that sender has ended, not until the command returned."""
    chat = await _chat(monkeypatch)
    await _sending(chat, held)
    chat.adapter.unwinding = asyncio.Event()
    commanded = asyncio.create_task(chat.say(command))
    try:
        if held == 'two':  # the first reply's own task is awaited by the adapter's command path
            await commanded
            await async_wait_until(lambda: any(not text.startswith('reply to') for text in chat.adapter.sent),
                                   what='the reply to the command')
            await chat.say('four')
            await _another_chat_is_answered(chat)
            assert 'four' not in chat.ran, 'a turn started while the cancelled sender could still send'
    finally:
        chat.adapter.unwinding.set()
    await commanded
    if held == 'one':
        await chat.say('four')
    chat.adapter.release('reply to ' + held)
    await _answered(chat, *(['one'] if held == 'two' else []), 'four')
    await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    assert 'reply to ' + held not in chat.adapter.sent
    assert set(_ledger_states()) == {'delivered'}, 'the next boot would send the reply the user stopped'


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/stop', '/new', '/reset'])
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
async def test_a_command_is_answered_while_a_reply_holds_the_chats_send_lock(
        monkeypatch, durable_chat_queue, held, command):
    chat = await _chat(monkeypatch, adapter=HeldAdapter(one_at_a_time=True))
    await _sending(chat, held)
    await chat.say(command)

    def answers():
        return [text for text in chat.adapter.sent if not text.startswith('reply to')]
    await async_wait_until(answers, what=f'the answer to {command}')  # the reply is never released
    if command == '/stop':
        assert answers()[0].startswith(t('gateway.stop.stopped')), 'it did stop a reply'
    assert 'reply to ' + held not in chat.adapter.sent
    await async_wait_until(lambda: set(_ledger_states()) == {'delivered'}, what='the stopped reply to be closed')


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['_draining', 'retiring', '_external_drain_active'])
async def test_no_turn_starts_behind_a_held_reply_when_the_gateway_drains(monkeypatch, durable_chat_queue, flag):
    chat = await _chat(monkeypatch)
    await _sending(chat, 'one')
    [live] = chat.authority.sessions.values()
    owner = chat.authority if flag == 'retiring' else chat.runner
    monkeypatch.setattr(owner, flag, True, raising=False)
    if flag == 'retiring':  # an unserve joins this work, so a hung send must not hold it
        await async_wait_until(lambda: live.task.done(), what='the drain to exit without a claim')
    assert _statuses(chat.authority) == {'one': 'terminal', 'two': 'queued'}
    monkeypatch.setattr(owner, flag, False, raising=False)
    # Reopened: the next message starts another drain, or finds this one; both wait for the same reply.
    await chat.say('three')
    await _another_chat_is_answered(chat)
    assert chat.ran == ['one', 'elsewhere']
    chat.adapter.release('reply to one')
    await _answered(chat, 'one', 'two', 'three')


async def _drain_exited(chat):
    [live] = [live for live in chat.authority.sessions.values() if 'chat-a' in live.route]
    await async_wait_until(lambda: live.task.done(), what='the drain to exit without a claim')


@pytest.mark.asyncio
@pytest.mark.parametrize('cancelled', ['during the send', 'after the send'])
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
async def test_a_restart_waits_for_the_send_and_a_cancelled_one_strands_nothing(
        monkeypatch, durable_chat_queue, held, cancelled):
    from gateway.restart_when_idle import _reopen_after_restart
    from gateway.run_runtime import managed_turn_count
    chat = await _chat(monkeypatch)
    await _sending(chat, held, ('one', 'two', 'three'))
    await _another_chat_is_answered(chat)
    await async_wait_until(lambda: managed_turn_count(chat.runner) <= 1, what='the second chat to settle')
    chat.runner._draining = True
    assert managed_turn_count(chat.runner) == 1, 'the shutdown would cut the send off as if nothing ran'
    if cancelled == 'after the send':
        chat.adapter.release('reply to ' + held)
        await _drain_exited(chat)
        assert _statuses(chat.authority)['three'] == 'queued'
    _reopen_after_restart(chat.runner, 'test')
    chat.adapter.release('reply to ' + held)
    await _answered(chat, 'one', 'two', 'three')  # with no further message to wake the queue


@pytest.mark.asyncio
@pytest.mark.parametrize('lifted_first', ['restart', 'external drain'])
async def test_a_cancelled_restart_leaves_the_queue_to_an_operators_drain(monkeypatch, durable_chat_queue, lifted_first):
    """Under an external drain a claimed message is answered with the maintenance notice and is gone."""
    from gateway.restart_when_idle import _reopen_after_restart
    chat = await _chat(monkeypatch)
    await _sending(chat, 'one')
    chat.runner._draining = True
    monkeypatch.setattr(chat.runner, '_running', True)
    chat.runner._enter_external_drain()
    chat.adapter.release('reply to one')
    await _drain_exited(chat)
    lifts = [lambda: _reopen_after_restart(chat.runner, 'test'), chat.runner._exit_external_drain]
    first, last = lifts if lifted_first == 'restart' else reversed(lifts)
    first()
    [live] = chat.authority.sessions.values()
    assert live.task.done(), 'a drain woke while the gateway still refuses turns'
    assert _statuses(chat.authority) == {'one': 'terminal', 'two': 'queued'}
    last()
    await _answered(chat, 'one', 'two')


@pytest.mark.asyncio
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
async def test_a_reply_handed_over_during_a_restart_wait_is_waited_for(monkeypatch, durable_chat_queue, held):
    """The turn ends after the restart was requested: its send is still work the restart waits for."""
    from gateway.restart_when_idle import _reopen_after_restart
    from gateway.run_runtime import managed_turn_count
    chat = await _chat(monkeypatch)
    chat.turns.update(one=asyncio.Event(), two=asyncio.Event())
    chat.adapter.hold('reply to ' + held)
    await chat.say('one')
    await async_wait_until(lambda: chat.ran == ['one'], what='the first turn')
    await chat.say('two')
    await chat.say('three')
    if held == 'two':
        chat.turns['one'].set()
        await async_wait_until(lambda: 'two' in chat.ran, what='the second turn')
    chat.runner._draining = True
    chat.turns['one'].set()
    chat.turns['two'].set()
    await asyncio.wait_for(chat.adapter.entered['reply to ' + held].wait(), 15)
    await chat.say('elsewhere', chat='chat-b')  # refused by the drain; its notice takes a loop round trip
    await async_wait_until(lambda: any('elsewhere' not in text and not text.startswith('reply to')
                                       for text in chat.adapter.sent), what='the drain notice')
    assert managed_turn_count(chat.runner) == 1, 'the restart would cut the send off as if nothing ran'
    chat.adapter.release('reply to ' + held)
    await _drain_exited(chat)
    assert 'three' not in chat.ran
    _reopen_after_restart(chat.runner, 'test')
    await _answered(chat, 'one', 'two', 'three')


@pytest.mark.asyncio
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
@pytest.mark.parametrize('ended_by', ['/stop', '/new', 'teardown'])
async def test_only_a_reply_the_user_did_not_stop_is_still_owed_at_the_next_boot(monkeypatch, queue, ended_by, held):
    from gateway import delivery_ledger
    chat = await _chat(monkeypatch)
    await _sending(chat, held)
    if ended_by == 'teardown':
        await chat.adapter.cancel_background_tasks()
    else:
        await chat.say(ended_by)
        await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    assert 'reply to ' + held not in chat.adapter.sent
    pid, _started = delivery_ledger._owner_stamp()
    monkeypatch.setattr(delivery_ledger, '_owner_stamp', lambda: (pid + 1, 1))  # the next boot
    monkeypatch.setattr(delivery_ledger, '_owner_alive', lambda pid, started: False)
    resent = [row['content'] for row in delivery_ledger.sweep_recoverable()]
    assert ('reply to ' + held in resent) is (ended_by == 'teardown')


@pytest.mark.asyncio
async def test_an_external_drain_keeps_messages_queued_and_answers_them_when_it_lifts(monkeypatch, durable_chat_queue):
    chat = await _chat(monkeypatch)
    await _sending(chat, 'one')
    monkeypatch.setattr(chat.runner, '_running', True)
    chat.runner._enter_external_drain()
    chat.adapter.release('reply to one')
    await _drain_exited(chat)
    await chat.say('three')  # one that arrives during it
    await async_wait_until(lambda: 'three' in _statuses(chat.authority), what='message 3 saved')
    await _drain_exited(chat)
    assert _statuses(chat.authority) == {'one': 'terminal', 'two': 'queued', 'three': 'queued'}
    await async_wait_until(lambda: any('saved' in text for text in chat.adapter.sent), what='the notice')
    assert not any('resend' in text for text in chat.adapter.sent)
    chat.runner._exit_external_drain()
    await _answered(chat, 'one', 'two', 'three')


@pytest.mark.asyncio
async def test_an_external_drain_holds_a_persons_message_but_not_an_internal_turn(monkeypatch, durable_chat_queue):
    """A background completion, a delegation result, a wake or a goal round runs, as on the in-process queue."""
    chat = await _chat(monkeypatch)
    await chat.say('one')
    await _answered(chat, 'one')
    monkeypatch.setattr(chat.runner, '_running', True)
    chat.runner._enter_external_drain()
    [(key, entry)] = chat.runner.session_store._entries.items()
    source = chat.adapter.build_source(chat_id='chat-a', chat_type='dm', user_id='fixture-user')
    await chat.authority.admit_automation(chat.adapter, MessageEvent(
        text='background work ended', source=source, internal=True,
        metadata={'gateway_session_key': key, 'gateway_session_id': entry.session_id}), 'completion')
    await _answered(chat, 'one', 'background work ended')
    await chat.say('two')
    await async_wait_until(lambda: any('saved' in text for text in chat.adapter.sent), what='the notice')
    await _drain_exited(chat)
    assert _statuses(chat.authority) == {'one': 'terminal', 'background work ended': 'terminal', 'two': 'queued'}
    chat.runner._exit_external_drain()
    await _answered(chat, 'one', 'background work ended', 'two')


@pytest.mark.asyncio
async def test_an_external_drain_that_begins_during_the_claims_checks_keeps_the_message(monkeypatch, durable_chat_queue):
    import gateway.session_queue_batch as batching
    chat = await _chat(monkeypatch)
    monkeypatch.setattr(chat.runner, '_running', True)
    ready_batch = batching.ready_batch

    async def drain_begins(*args):
        chat.runner._enter_external_drain()
        return await ready_batch(*args)
    monkeypatch.setattr(batching, 'ready_batch', drain_begins)
    await chat.say('one')
    await async_wait_until(lambda: any('saved' in text for text in chat.adapter.sent), what='the notice')
    assert _statuses(chat.authority) == {'one': 'queued'} and not chat.ran
    monkeypatch.setattr(batching, 'ready_batch', ready_batch)
    chat.runner._exit_external_drain()
    await _answered(chat, 'one')


@pytest.mark.asyncio
async def test_a_turn_claimed_as_an_external_drain_begins_runs(monkeypatch, durable_chat_queue):
    import gateway.session_ingress_context as context
    chat = await _chat(monkeypatch)
    monkeypatch.setattr(chat.runner, '_running', True)

    async def drain_begins(runner, provenance):  # awaited between the claim and the turn's own gate
        runner._enter_external_drain()
    monkeypatch.setattr(context, 'relay_link_ready', drain_begins)
    await chat.say('one')
    await _answered(chat, 'one')


async def _stopped(runner):
    """The real stop, whose drain budget the hung send uses up. Main's settle then waited 45 s more for it."""
    runner._running, runner._restart_drain_timeout, runner._cron_drain_timeout = True, 0.2, 0.2
    await asyncio.wait_for(runner.stop(restart=True), 20)


@pytest.mark.asyncio
@pytest.mark.parametrize('held', ['one', 'two'], ids=['first', 'follow-up'])
async def test_a_hung_send_does_not_hold_a_restart_past_its_drain_budget(monkeypatch, durable_chat_queue, held):
    chat = await _chat(monkeypatch)
    await _sending(chat, held, ('one', 'two', 'three'))
    await _stopped(chat.runner)
    assert _stored('session_admissions', 'status')[-1] == 'queued'
    assert 'three' not in chat.ran
    assert 'attempting' in _ledger_states(), 'the cut reply is not owed to the next boot'


@pytest.mark.asyncio
@pytest.mark.parametrize('ended_by', ['/stop', 'teardown'])
async def test_a_file_cut_after_its_text_is_owed_unless_the_user_stopped_it(monkeypatch, tmp_path, queue, ended_by):
    from gateway import delivery_ledger
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    file, uploading = tmp_path / 'report.pdf', asyncio.Event()
    file.write_bytes(b'content')

    class Uploading(HeldAdapter):
        async def send_document(self, *_args, **_kwargs):
            uploading.set()
            await asyncio.Event().wait()
    chat = await _chat(monkeypatch, adapter=Uploading())
    await chat.say(f'here MEDIA:{file}')
    await asyncio.wait_for(uploading.wait(), 15)
    if ended_by == 'teardown':
        await chat.adapter.cancel_background_tasks()
    else:
        await chat.say(ended_by)
        await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    pid, _started = delivery_ledger._owner_stamp()
    monkeypatch.setattr(delivery_ledger, '_owner_stamp', lambda: (pid + 1, 1))  # the next boot
    monkeypatch.setattr(delivery_ledger, '_owner_alive', lambda pid, started: False)
    owed = [row['routing_metadata']['attachment']['path'] for row in delivery_ledger.sweep_recoverable()]
    assert owed == ([str(file)] if ended_by == 'teardown' else [])
