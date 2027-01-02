"""A chat whose adapter is down at boot: no message a Stop held may start before the owed reply is out.

One gateway stops a chat with five queued messages and is killed. The next answers a fresh ``hello``, settles that
turn as completed and is killed as its send begins, so the ledger owes the reply. Both are real processes. The third
gateway runs here with the real boot and reconnect steps; its chat adapters connect before or after boot.
"""
import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.turn_failure_copy import LATE_REPLY_NOTICE, LOST_REPLY_NOTICE, UNKNOWN_REPLY_NOTICE
from evals.gateway_queue_switch import replay
from gateway import session_settlement_recovery as recovery
from gateway.config import Platform
from gateway.platforms._shared import note_send, request_starts
from gateway.platforms.base import SendResult
from gateway.session_results import execution_result
from tests.gateway.test_chat_reply_order import HeldAdapter, _chat, _ledger_states
from tests.waiting import async_wait_until

TELEGRAM, DISCORD = Platform.TELEGRAM, Platform.DISCORD
HELD = [f'item{i}x' for i in range(5)]
TWO_GATEWAYS = 'two gateway processes, one after another, on a loaded host'


def _home():
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home()).resolve()


def _owe_a_reply(platform=TELEGRAM):
    """Chat 42 of *platform*: five held messages, and a finished turn whose reply a killed gateway owes."""
    replay.child(_home(), 'stop', platform=platform.value)
    replay.child(_home(), 'hello-send', platform=platform.value)
    assert _ledger_states()[-1] == 'attempting', 'the killed gateway owes the reply'


async def _boot(monkeypatch, *platforms, late=True):
    """The third gateway, past ``_start_finish_wiring``. ``seen[platform]``: each turn start and each text sent there."""
    chat = await _chat(monkeypatch, adapter=HeldAdapter(platform=platforms[0]))
    runner = chat.runner
    adapters = {chat.adapter.platform: chat.adapter}
    for platform in platforms[1:]:
        monkeypatch.setenv(f'{platform.name}_ALLOWED_USERS', 'fixture-user')
        adapters[platform] = adapter = HeldAdapter(platform=platform)
        adapter.gateway_runner = runner
        runner._wire_adapter_handlers(adapter)
    seen = {platform: [] for platform in platforms}
    turn = runner._handle_message_with_agent

    async def started(event, source, *args):
        seen[source.platform].append(event.text)
        reply = await turn(event, source, *args)
        if (captured := execution_result.get()) is not None:
            captured['result']['completed'] = True  # only a completed answer releases held messages
        return reply

    def recorded(platform, send):
        async def sent(chat_id, content, *args, **kwargs):
            result = await send(chat_id, content, *args, **kwargs)
            if result.success:
                seen[platform].append(content)
            return result
        return sent

    async def no_hosted(_runner):
        return None
    monkeypatch.setattr(runner, '_handle_message_with_agent', started)
    monkeypatch.setattr('gateway.session_hosted_service.ensure_hosted_service', no_hosted)
    monkeypatch.setattr(runner, '_schedule_restart_notice_replay', lambda: None)
    for platform, adapter in adapters.items():
        monkeypatch.setattr(adapter, 'send', recorded(platform, adapter.send))
        adapter._running = True
    runner._running = True
    runner.adapters = {} if late else dict(adapters)

    from gateway.run_runtime import recover_gateway_native_sessions
    await runner._await_startup_boot_sends(planned_restart_notification_pending=False)
    await recover_gateway_native_sessions(runner)

    async def connect(platform):
        """As the reconnect watcher installs the adapter."""
        runner._failed_platforms[platform] = {}
        await runner._install_reconnected_adapter(platform, adapters[platform])

    return SimpleNamespace(chat=chat, adapters=adapters, seen=seen, connect=connect)


def _ledger(statement, *values):
    for path in _home().rglob('state.db'):
        with sqlite3.connect(path) as db:
            return db.execute(statement, values).fetchall()


def _another_row(oid, state, seconds):
    """A second row of the chat, saved *seconds* after the owed reply's."""
    _ledger("""insert into delivery_obligations (obligation_id, session_key, platform, chat_id, content, state, attempts,
                   created_at, updated_at, owner_pid, owner_started_at, adapter_profile)
               select ?, session_key, platform, chat_id, ?, ?, 0, created_at + ?, updated_at, owner_pid,
                   owner_started_at, adapter_profile from delivery_obligations""", oid, oid, state, seconds)


def _refused_for(seconds):
    """The killed gateway's owed reply was refused by flood control: no pass sends it before *seconds* are over."""
    _ledger("update delivery_obligations set state = 'failed', last_error = ?, updated_at = ?",
            f'flood_control:{seconds}', time.time())


async def _before_held(seen):
    """What the chat saw before its first held message started, once all five ran, in their order."""
    try:
        await async_wait_until(lambda: set(HELD) <= set(seen), timeout=30, what='the five held messages')
    except AssertionError:
        pytest.fail(f'the five held messages did not run: saw {seen}, ledger {_ledger_states()}')
    assert [text for text in seen if text in HELD] == HELD
    return seen[:seen.index(HELD[0])]


def _count_reads(monkeypatch):
    """``await`` the returned call: the chat's wait then reads the ledger four more times, and could act on each."""
    replies_before, reads = recovery.replies_before, []

    async def counted(*args):
        waits = await replies_before(*args)
        reads.append(waits)
        return waits
    monkeypatch.setattr(recovery, 'replies_before', counted)

    async def read_again():
        seen = len(reads)
        await async_wait_until(lambda: len(reads) >= seen + 4, timeout=20, what='four more reads of the ledger')
    return read_again


def _owed_reply_is_out(before):
    return sum(text.endswith('reply to hello') for text in before) == 1


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('late, next_message', [(False, True), (True, True), (True, False)],
                         ids=['up-at-boot', 'late-then-next-message', 'late-and-no-message'])
async def test_no_held_message_starts_before_the_owed_reply_is_out(monkeypatch, durable_chat_queue, late, next_message):
    _owe_a_reply()
    third = await _boot(monkeypatch, TELEGRAM, late=late)
    seen = third.seen[TELEGRAM]
    if late:
        assert not seen and _ledger_states() == ['attempting']
        await third.connect(TELEGRAM)
    if next_message:
        await third.chat.say('later', chat='42')
    before = await _before_held(seen)
    assert _owed_reply_is_out(before), f'the reply was still owed: {seen}, ledger {_ledger_states()}'


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_stop_restart_then_a_new_answer_waits_for_the_owed_reply(monkeypatch, durable_chat_queue):
    """The reply is owed, a /stop ends the release its turn earned, the gateway restarts, and a new message is answered
    while flood control still holds the reply back. Held messages ran at 21 s here, and the reply went out at 405 s."""
    _owe_a_reply()
    _refused_for(6)
    _ledger("delete from state_meta where key like 'gateway.queue_hold_release.%'")  # what storing that /stop does
    third = await _boot(monkeypatch, TELEGRAM, late=False)
    await third.chat.say('later', chat='42')
    before = await _before_held(third.seen[TELEGRAM])
    assert before[:2] == ['later', 'reply to later'] and _owed_reply_is_out(before), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_plain_queued_messages_wait_for_the_owed_reply_and_the_chat_is_told_once(monkeypatch, durable_chat_queue):
    monkeypatch.setattr('gateway.session_settlement_recovery._OWED_REREAD_S', 0.3)
    monkeypatch.setattr('gateway.session_settlement_recovery._LATE_AFTER_S', 0.5)
    _owe_a_reply()
    _refused_for(6)
    _ledger("delete from state_meta where key like 'gateway.queue_hold%'")
    third = await _boot(monkeypatch, TELEGRAM, late=False)
    before = await _before_held(third.seen[TELEGRAM])
    assert before[0] == f'⚠️ {LATE_REPLY_NOTICE}' and len(before) == 2 and _owed_reply_is_out(before), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('fate', ['sent', 'lost'])
async def test_a_later_reply_told_lost_does_not_end_the_wait_for_an_older_one(monkeypatch, durable_chat_queue, fate):
    """``last`` waits only for the reply to ``later``. The chat is told that this one is lost, and nothing about the older
    reply, which flood control still holds back: the held messages wait for that one's own end."""
    monkeypatch.setattr('gateway.session_settlement_recovery._OWED_REREAD_S', 0.3)
    _owe_a_reply(DISCORD)
    _refused_for(300)
    read_again = _count_reads(monkeypatch)
    third = await _boot(monkeypatch, DISCORD, late=False)
    adapter, seen = third.adapters[DISCORD], third.seen[DISCORD]
    send = adapter.send

    async def refuse_later(chat_id, content, *args, **kwargs):
        if content.endswith('reply to later'):
            return SendResult(success=False, error='unknown channel', error_kind='not_found')
        return await send(chat_id, content, *args, **kwargs)
    monkeypatch.setattr(adapter, 'send', refuse_later)
    third.chat.turns['later'] = asyncio.Event()
    await third.chat.say('later', chat='42')
    await async_wait_until(lambda: 'later' in seen, timeout=15, what='the later turn')
    await third.chat.say('last', chat='42')
    third.chat.turns['later'].set()
    await async_wait_until(lambda: 'reply to last' in seen, timeout=20, what='the message behind the lost reply')
    lost = f'⚠️ {LOST_REPLY_NOTICE}'
    await async_wait_until(lambda: lost in seen, timeout=20, what='the notice')
    await read_again()
    assert seen.count(lost) == 1 and not set(HELD) & set(seen), seen
    if fate == 'sent':
        _ledger("update delivery_obligations set last_error = 'flood_control:0.1' where last_error = 'flood_control:300'")
        await third.chat.runner._redeliver_failed_obligations_for_platform(DISCORD)
    else:
        _ledger("update delivery_obligations set state = 'abandoned' where last_error = 'flood_control:300'")
    before = await _before_held(seen)
    assert (_owed_reply_is_out(before), before.count(lost)) == ((True, 1) if fate == 'sent' else (False, 2)), seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('fault', ['unreadable', 'table-lost-while-down', 'table-lost-while-up'])
async def test_a_ledger_that_cannot_say_what_is_owed_holds_the_messages_and_the_chat_is_told_once(
        monkeypatch, durable_chat_queue, fault):
    monkeypatch.setattr('gateway.session_settlement_recovery._OWED_REREAD_S', 0.3)
    _owe_a_reply()
    _refused_for(2)
    read_again = _count_reads(monkeypatch)
    with monkeypatch.context() as broken:
        if fault == 'unreadable':
            def unreadable(_key):
                raise sqlite3.DatabaseError('database disk image is malformed')
            broken.setattr('gateway.delivery_ledger.replies_of', unreadable)
        elif fault == 'table-lost-while-down':
            _ledger('drop table delivery_obligations')
        else:
            from gateway.run_runtime import recover_gateway_native_sessions

            async def lost_first(runner):
                _ledger('drop table delivery_obligations')
                return await recover_gateway_native_sessions(runner)
            broken.setattr('gateway.run_runtime.recover_gateway_native_sessions', lost_first)
        third = await _boot(monkeypatch, TELEGRAM, late=False)
        seen, notice = third.seen[TELEGRAM], f'⚠️ {UNKNOWN_REPLY_NOTICE}'
        await async_wait_until(lambda: notice in seen, timeout=20, what='the notice')
        await read_again()
        assert seen.count(notice) == 1 and not set(HELD) & set(seen), seen
    if fault != 'unreadable':  # that record does not come back: the person decides
        await third.chat.say('/queue run', chat='42')
    before = await _before_held(seen)
    assert seen.count(notice) == 1 and _owed_reply_is_out(before) is (fault == 'unreadable'), seen
    await third.chat.say('next', chat='42')
    await async_wait_until(lambda: 'reply to next' in seen, timeout=15, what='a later message, which waits for nothing')


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_queue_run_does_not_wait_for_the_owed_reply(monkeypatch, durable_chat_queue):
    _owe_a_reply()
    _refused_for(300)
    third = await _boot(monkeypatch, TELEGRAM, late=False)
    seen = third.seen[TELEGRAM]
    await third.chat.say('elsewhere', chat='43')
    await async_wait_until(lambda: 'reply to elsewhere' in seen, timeout=15, what='another chat')
    assert not set(HELD) & set(seen), seen
    await third.chat.say('/queue run', chat='42')
    assert not _owed_reply_is_out(await _before_held(seen)), seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason='four gateway processes, one after another, on a loaded host')
async def test_two_chats_connect_in_the_opposite_order_and_each_waits_for_its_own_reply(monkeypatch, durable_chat_queue):
    for platform in (TELEGRAM, DISCORD):
        _owe_a_reply(platform)
    third = await _boot(monkeypatch, TELEGRAM, DISCORD)
    for platform, other in ((DISCORD, TELEGRAM), (TELEGRAM, None)):
        await third.connect(platform)
        before = await _before_held(third.seen[platform])
        assert _owed_reply_is_out(before), third.seen
        if other:
            assert not third.seen[other] and sorted(_ledger_states()[:2]) == ['attempting', 'delivered']


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('next_message', [False, True], ids=['no-message', 'next-message-answered-first'])
async def test_a_refused_owed_reply_still_goes_before_the_held_messages(monkeypatch, durable_chat_queue, next_message):
    monkeypatch.setattr('gateway.delivery_ledger._RETRY_BACKOFF_SECONDS', (0.5, 0.5))
    _owe_a_reply()
    third = await _boot(monkeypatch, TELEGRAM)
    adapter, send, refused = third.adapters[TELEGRAM], third.adapters[TELEGRAM].send, []

    async def refuse_once(chat_id, content, *args, **kwargs):
        if not refused:
            refused.append(content)
            return SendResult(success=False, error='HTTP 503')
        return await send(chat_id, content, *args, **kwargs)
    monkeypatch.setattr(adapter, 'send', refuse_once)
    await third.connect(TELEGRAM)
    await async_wait_until(lambda: refused, timeout=15, what='the refused resend')
    if next_message:
        await third.chat.say('later', chat='42')
    before = await _before_held(third.seen[TELEGRAM])
    assert refused and _owed_reply_is_out(before), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('spent, out', [(0, 'sent'), (1, 'named')], ids=['a-timer-sends-it', 'last-attempt-left-to-boot'])
async def test_a_connection_lost_under_a_connected_adapter_does_not_strand_the_held_messages(
        monkeypatch, durable_chat_queue, spent, out):
    """Discord's client reconnects by itself: no adapter is replaced, so no reconnect pass sends the reply again."""
    monkeypatch.setattr('gateway.delivery_ledger._RETRY_BACKOFF_SECONDS', (0.5, 0.5))
    _owe_a_reply(DISCORD)
    _ledger('update delivery_obligations set attempts = ?', spent)
    third = await _boot(monkeypatch, DISCORD)
    adapter, send, lost = third.adapters[DISCORD], third.adapters[DISCORD].send, []

    async def lost_once(chat_id, content, *args, **kwargs):
        if not lost:
            lost.append(content)
            return SendResult(success=False, error='send_path_degraded', retryable=True)
        return await send(chat_id, content, *args, **kwargs)
    monkeypatch.setattr(adapter, 'send', lost_once)
    await third.connect(DISCORD)
    before = await _before_held(third.seen[DISCORD])
    assert _owed_reply_is_out(before) if out == 'sent' else before == [f'⚠️ {LOST_REPLY_NOTICE}'], third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('stopped', [False, True], ids=['released', 'a-new-stop-keeps-them'])
async def test_a_later_turn_that_fails_does_not_undo_the_release(monkeypatch, durable_chat_queue, stopped):
    monkeypatch.setattr('gateway.delivery_ledger._RETRY_BACKOFF_SECONDS', (0.5, 0.5))
    _owe_a_reply()
    third = await _boot(monkeypatch, TELEGRAM)
    adapter, send, seen = third.adapters[TELEGRAM], third.adapters[TELEGRAM].send, third.seen[TELEGRAM]
    may_send, turn = asyncio.Event(), third.chat.runner._handle_message_with_agent

    async def refuse_the_owed_reply(chat_id, content, *args, **kwargs):
        if content.endswith('reply to hello') and not may_send.is_set():
            return SendResult(success=False, error='flood_control:0.5')
        return await send(chat_id, content, *args, **kwargs)

    async def later_fails(event, source, *args):
        reply = await turn(event, source, *args)
        if event.text == 'later':
            execution_result.get()['result'].update(completed=False, failed=True)
        return reply
    monkeypatch.setattr(adapter, 'send', refuse_the_owed_reply)
    monkeypatch.setattr(third.chat.runner, '_handle_message_with_agent', later_fails)
    await third.connect(TELEGRAM)
    await async_wait_until(lambda: _ledger_states() == ['failed'], timeout=15, what='the refused resend')
    await third.chat.say('later', chat='42')
    await async_wait_until(lambda: 'reply to later' in seen, timeout=15, what='the failed turn')
    assert len(_ledger("select 1 from state_meta where key like 'gateway.queue_hold_earned.%'")) == 1, 'a restart loses it'
    if stopped:
        await third.chat.say('/stop', chat='42')
    may_send.set()
    if not stopped:
        assert _owed_reply_is_out(await _before_held(seen)), seen
        return
    await async_wait_until(lambda: _owed_reply_is_out(seen), timeout=15, what='the owed reply')
    await third.chat.say('elsewhere', chat='43')
    await async_wait_until(lambda: 'reply to elsewhere' in seen, timeout=15, what='another chat')
    assert not set(HELD) & set(seen), seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_a_platform_started_after_its_dependency_install_sends_the_owed_reply_first(monkeypatch, durable_chat_queue):
    _owe_a_reply(DISCORD)
    third = await _boot(monkeypatch, DISCORD)
    runner, slot = third.chat.runner, {'config': None, 'deferred_install': True}
    runner._failed_platforms[DISCORD] = slot

    async def connected(items, **_kwargs):
        for platform, *_rest in items:
            runner._publish_primary_adapter(platform, third.adapters[platform])
    monkeypatch.setattr('gateway.platform_registry.platform_registry.ensure_deps', lambda _name: True)
    monkeypatch.setattr(runner, '_hot_start_primary_platforms', connected)
    await runner._start_after_deferred_install(DISCORD, slot, None, False)
    assert _owed_reply_is_out(await _before_held(third.seen[DISCORD])), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
@pytest.mark.parametrize('file_sent', [False, True], ids=['text-only', 'its-file-is-delivered'])
async def test_a_given_up_reply_is_named_in_the_chat_before_the_held_messages(monkeypatch, durable_chat_queue, file_sent):
    _owe_a_reply()
    _ledger('update delivery_obligations set attempts = 3')
    if file_sent:
        _another_row('the file', 'pending', 0.001)
    third = await _boot(monkeypatch, TELEGRAM)
    assert not third.seen[TELEGRAM] and _ledger_states() == ['abandoned', 'pending'][:1 + file_sent]
    await third.connect(TELEGRAM)
    assert await _before_held(third.seen[TELEGRAM]) == ['the file'] * file_sent + [f'⚠️ {LOST_REPLY_NOTICE}']


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_an_earlier_turns_lost_reply_is_not_named_again(monkeypatch, durable_chat_queue):
    _owe_a_reply()
    _another_row('an earlier reply', 'abandoned', -3600)
    third = await _boot(monkeypatch, TELEGRAM)
    await third.connect(TELEGRAM)
    before = await _before_held(third.seen[TELEGRAM])
    assert len(before) == 1 and _owed_reply_is_out(before), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
@pytest.mark.slow_test(280, reason=TWO_GATEWAYS)
async def test_an_adapter_that_cannot_send_yet_keeps_the_last_attempt(monkeypatch, durable_chat_queue):
    """Telegram is published before its send path is proven, and refuses without a request until then."""
    _owe_a_reply()
    _ledger('update delivery_obligations set attempts = 2')
    third = await _boot(monkeypatch, TELEGRAM)
    adapter, send, refused, degraded = third.adapters[TELEGRAM], third.adapters[TELEGRAM].send, [], True

    async def proven_later(chat_id, content, *args, **kwargs):
        note_send(waiting=True)
        if degraded:
            refused.append(content)
            return SendResult(success=False, error='send_path_degraded', retryable=True)
        await request_starts()
        return await send(chat_id, content, *args, **kwargs)
    monkeypatch.setattr(adapter, 'tells_request_start', True, raising=False)
    monkeypatch.setattr(adapter, 'send', proven_later)
    await third.connect(TELEGRAM)
    await async_wait_until(lambda: refused and _ledger_states() == ['failed'], timeout=15, what='the local refusal')
    assert _ledger('select attempts from delivery_obligations') == [(2,)] and not third.seen[TELEGRAM]
    degraded = False
    await third.chat.runner._redeliver_failed_obligations_for_platform(TELEGRAM)  # as Telegram's healthy edge does
    assert _owed_reply_is_out(await _before_held(third.seen[TELEGRAM])), third.seen


@pytest.mark.asyncio
@pytest.mark.platforms('posix')
async def test_the_in_process_queue_sends_the_owed_reply_on_a_late_connect_too(monkeypatch):
    from gateway.run import GatewayRunner
    monkeypatch.setattr(GatewayRunner, '_load_chat_queue_in_process', staticmethod(lambda: True))
    replay.child(_home(), 'send-cut', memory=True)
    third = await _boot(monkeypatch, TELEGRAM)
    assert not third.seen[TELEGRAM]
    await third.connect(TELEGRAM)
    await async_wait_until(lambda: third.seen[TELEGRAM], timeout=15, what='the owed reply')
    assert [text.endswith('reply to one') for text in third.seen[TELEGRAM]] == [True]
