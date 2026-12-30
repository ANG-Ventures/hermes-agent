"""A relay chat on the durable queue: /new and /stop end a reply that is still being sent.

A relay message has no adapter task waiting for its reply: the drain sends it (``session_ingress.deliver_settled``).
Real GatewayRunner, authority, RelayAdapter, WebSocket transport and SQLite; the model turn is a stand-in, and one
outbound frame is held by an event.
"""
import asyncio

import pytest

from tests.gateway.relay.test_relay_native_turn_lifecycle import _gateway, _stub_model
from tests.gateway.test_chat_reply_order import _ledger_states, _stopped, _stored
from tests.gateway.test_shared_busy_receive_loop import _statuses
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures('durable_chat_queue')


class HeldReply:
    """The first reply's frame waits for ``gate``; a cancelled one ends only once ``unwound`` is set."""

    def __init__(self, adapter, monkeypatch):
        self.entered, self.gate, self.unwound, self.sent = asyncio.Event(), asyncio.Event(), asyncio.Event(), []
        self.cancelled = asyncio.Event()
        send = adapter._transport.send_outbound

        async def held(action, **kwargs):
            text = action.get('content') if action.get('op') == 'send' else None
            if text == 'reply one':
                self.entered.set()
                try:
                    await self.gate.wait()
                except asyncio.CancelledError:
                    self.cancelled.set()
                    await self.unwound.wait()
                    raise
            result = await send(action, **kwargs)
            if text:
                self.sent.append(text)
            return result
        monkeypatch.setattr(adapter._transport, 'send_outbound', held)


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/new', '/stop'])
async def test_a_command_ends_the_reply_being_sent_and_the_next_turn_waits_for_that(tmp_path, monkeypatch, command):
    async with _gateway(tmp_path, 'relay-order') as (runner, authority, send, _outgoing, adapter):
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        ran, reply = _stub_model(runner, monkeypatch), HeldReply(adapter, monkeypatch)
        try:
            await send('1.1', 'D1', 'one', thread_id='T1')
            await asyncio.wait_for(reply.entered.wait(), 15)
            await send('1.2', 'D1', command, thread_id='T1')
            await async_wait_until(lambda: reply.sent, timeout=15, what='the reply to the command')
            assert command == '/new' or 'Stopping' in reply.sent[0]
            await asyncio.wait_for(reply.cancelled.wait(), 15)
            await send('1.3', 'D1', 'four', thread_id='T1')
            await send('1.4', 'D2', 'elsewhere', thread_id='T2')
            await async_wait_until(lambda: 'reply elsewhere' in reply.sent, timeout=15, what='the second chat')
            assert 'four' not in ran, 'a turn started while the cancelled reply could still be sent'
            reply.unwound.set()
            await async_wait_until(lambda: 'reply four' in reply.sent, timeout=15, what='the next reply')
            assert 'reply one' not in reply.sent
            assert set(_statuses(authority).values()) == {'terminal'}, 'the cancel reached the settlement'
            await async_wait_until(lambda: set(_ledger_states()) == {'delivered'},
                                   what='nothing owed: the next boot would send the stopped reply')
            await async_wait_until(lambda: not authority.replies_owed, what='no finished reply is kept')
        finally:
            reply.unwound.set()  # else a failure here waits for ever for the send to end
            reply.gate.set()


@pytest.mark.asyncio
async def test_a_hung_frame_does_not_hold_a_restart_past_its_drain_budget(tmp_path, monkeypatch):
    async with _gateway(tmp_path, 'relay-stop') as (runner, authority, send, _outgoing, adapter):
        ran, reply = _stub_model(runner, monkeypatch), HeldReply(adapter, monkeypatch)
        reply.unwound.set()
        await send('1.1', 'D1', 'one', thread_id='T1')
        await asyncio.wait_for(reply.entered.wait(), 15)
        await send('1.2', 'D1', 'two', thread_id='T1')
        await async_wait_until(lambda: _statuses(authority).get('two') == 'queued', timeout=15, what='message 2')
        await _stopped(runner)
        assert _stored('session_admissions', 'status') == ['terminal', 'queued']
        assert ran == ['one']
        assert _ledger_states() == ['attempting'], 'the cut reply is not owed to the next boot'


@pytest.mark.asyncio
@pytest.mark.parametrize('command', ['/new', '/stop'])
async def test_a_stopped_reply_the_connector_already_has_is_not_posted_after_the_next_one(
        tmp_path, monkeypatch, command):
    """No cancel recalls a frame on the wire: the next turn waits until the connector has posted it."""
    posted, holding, gate = [], asyncio.Event(), asyncio.Event()

    async def post(action):
        if action.get('content') == 'reply one':
            holding.set()
            await gate.wait()
        if action.get('op') == 'send':
            posted.append(action['content'])

    async with _gateway(tmp_path, 'relay-wire', post=post) as (runner, authority, send, _outgoing, _adapter):
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        ran = _stub_model(runner, monkeypatch)
        try:
            await send('1.1', 'D1', 'one', thread_id='T1')
            await asyncio.wait_for(holding.wait(), 15)
            await send('1.2', 'D1', command, thread_id='T1')
            await async_wait_until(lambda: posted, timeout=15, what='the reply to the command')
            assert command == '/new' or 'Stopping' in posted[0]
            await send('1.3', 'D1', 'four', thread_id='T1')
            await send('1.4', 'D2', 'elsewhere', thread_id='T2')
            await async_wait_until(lambda: 'reply elsewhere' in posted, timeout=15, what='the second chat')
            assert 'four' not in ran, 'a turn started while the connector could still post the stopped reply'
            gate.set()
            await async_wait_until(lambda: 'reply four' in posted, timeout=15, what='the next reply')
            assert posted.index('reply one') < posted.index('reply four')
            await async_wait_until(lambda: set(_ledger_states()) == {'delivered'}, what='nothing owed')
        finally:
            gate.set()


@pytest.mark.asyncio
async def test_a_teardown_ends_the_wait_for_a_stopped_frame_and_owes_nothing(tmp_path, monkeypatch):
    holding = asyncio.Event()

    async def post(action):
        if action.get('content') == 'reply one':
            holding.set()
            await asyncio.Event().wait()

    async with _gateway(tmp_path, 'relay-wire-stop', post=post) as (runner, authority, send, outgoing, _adapter):
        _stub_model(runner, monkeypatch)
        await send('1.1', 'D1', 'one', thread_id='T1')
        await asyncio.wait_for(holding.wait(), 15)
        [[(_released, sender, _source)]] = authority.replies_owed.values()
        await send('1.2', 'D1', '/stop', thread_id='T1')
        await async_wait_until(sender.cancelling, timeout=15, what='the stop')
        await _stopped(runner)
        assert sender.cancelled()
        assert _ledger_states() == ['delivered'], 'the next boot would send the stopped reply'
