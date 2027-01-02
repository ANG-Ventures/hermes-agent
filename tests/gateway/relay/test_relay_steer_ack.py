"""Behind a Discord holder, a message a running turn took in (steer) is acknowledged when that turn ends.

Until then its text is only in this process. The holder forgets a message at its ACK, so a gateway killed during the
turn lost it (t_4cd9a2b8).
"""
import asyncio

import pytest

import gateway.relay.ws_transport  # noqa: F401  # before a test patches what it imports by name
from gateway.session_results import execution_result
from tests.gateway.relay.test_relay_native_turn_lifecycle import _gateway, _stub_model
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("durable_chat_queue")

pytest.importorskip('websockets')

FIRST, ROOT = '1700000000.000500', 'D5'


class _Agent:
    def __init__(self):
        self.steered = []

    def steer(self, text, **_):
        self.steered.append(text)
        return True

    def interrupt(self, text=None):
        raise AssertionError('steer mode interrupted the turn')


@pytest.mark.asyncio
@pytest.mark.parametrize('holder', [True, False])
async def test_a_steered_message_is_acknowledged_when_its_turn_ends(tmp_path, monkeypatch, holder):
    monkeypatch.setattr('gateway.relay.holder_switch.process_has_holder', lambda: holder)
    agent, started, end = _Agent(), asyncio.Event(), asyncio.Event()
    async with _gateway(tmp_path, 'relay-steer-ack') as (runner, _authority, send, outgoing, _adapter):
        monkeypatch.setattr(runner, '_busy_input_mode', 'steer', raising=False)

        async def runs(event):
            runner._session_state(runner._session_key_for_source(event.source)).turn.agent = agent
            started.set()
            await end.wait()
            execution_result.get()['result'] = {'final_response': 'first done', 'messages': []}
            return 'first done'
        _stub_model(runner, monkeypatch, {'first': runs})

        def acks():
            return sum(f.get('type') == 'inbound_ack' for f in outgoing)
        await send(FIRST, ROOT, 'first')
        await asyncio.wait_for(started.wait(), 20)
        await async_wait_until(lambda: acks() == 1, timeout=20, what='the first message acknowledged')
        await send(f'1700000000.00050{1 + holder}', ROOT, 'and this', thread_id=FIRST)
        await async_wait_until(lambda: agent.steered, timeout=20, what='the message steered in')
        if holder:
            with pytest.raises((AssertionError, TimeoutError)):
                await async_wait_until(lambda: acks() > 1, timeout=2, what='an early ACK')
        else:
            await async_wait_until(lambda: acks() == 2, timeout=20, what='the steered message acknowledged at once')
        end.set()
        await async_wait_until(lambda: acks() == 2, timeout=20, what='the steered message acknowledged')


@pytest.mark.asyncio
async def test_a_steered_message_given_again_is_steered_once_and_acknowledged_on_the_new_link(tmp_path, monkeypatch):
    """The link ends during the turn. The ACK that waited on it names an id the next holder may have given to another
    message (its database can be a new one), so only the frame given again is acknowledged. That frame is known even
    when 512 later ones were (``_consumed`` forgot it)."""
    from gateway import session_ingress_live_turn as live
    monkeypatch.setattr('gateway.relay.holder_switch.process_has_holder', lambda: True)
    monkeypatch.setattr('gateway.relay.ws_transport.process_has_holder', lambda: True)
    agent, started, end = _Agent(), asyncio.Event(), asyncio.Event()
    async with _gateway(tmp_path, 'relay-steer-again', reconnect=True) as (runner, _authority, send, outgoing, _adapter):
        monkeypatch.setattr(runner, '_busy_input_mode', 'steer', raising=False)

        async def runs(event):
            runner._session_state(runner._session_key_for_source(event.source)).turn.agent = agent
            started.set()
            await end.wait()
            execution_result.get()['result'] = {'final_response': 'first done', 'messages': []}
            return 'first done'
        _stub_model(runner, monkeypatch, {'first': runs})
        second = '1700000000.000509'

        def acks():
            return [f['bufferId'] for f in outgoing if f.get('type') == 'inbound_ack'].count('buf-' + second)
        await send(FIRST, ROOT, 'first')
        await asyncio.wait_for(started.wait(), 20)
        await send(second, ROOT, 'and this', thread_id=FIRST)
        await async_wait_until(lambda: agent.steered, timeout=20, what='the message steered in')
        await async_wait_until(lambda: any(second in one for one in live._consumed), timeout=20, what='it noted')
        live._consumed.clear()
        admitted, admit, kept = [], live.only_in_memory, live.kept_elsewhere
        monkeypatch.setattr(live, 'only_in_memory', lambda event: admitted.append('offered') or admit(event))

        async def waits(event):
            admitted.append('waits')
            return await kept(event)
        monkeypatch.setattr(live, 'kept_elsewhere', waits)
        await send.links[-1].close()
        await async_wait_until(lambda: len(send.links) == 2, timeout=20, what='the next link')
        await async_wait_until(lambda: set(admitted) == {'offered', 'waits'}, timeout=20, what='the frame given again')
        await send('1700000000.000510', 'D6', 'another chat')  # behind it on the same link
        await async_wait_until(lambda: 'buf-1700000000.000510' in [f.get('bufferId') for f in outgoing], timeout=20,
                               what='the frame behind it acknowledged')
        assert len(agent.steered) == 1 and acks() == 0
        end.set()
        await async_wait_until(acks, timeout=20, what='the steered message acknowledged')
        with pytest.raises((AssertionError, TimeoutError)):
            await async_wait_until(lambda: acks() > 1, timeout=2, what='the ACK of the link that ended')


@pytest.mark.asyncio
async def test_a_steer_that_a_stop_holds_is_acknowledged_when_it_leaves_the_held_queue(tmp_path, monkeypatch):
    """/stop keeps an unread steer in the held queue, which is memory too: acknowledged at the turn's end, a kill
    lost the message /stop is there to keep."""
    from gateway import queue_mgmt
    monkeypatch.setattr('gateway.relay.holder_switch.process_has_holder', lambda: True)
    agent, started, end = _Agent(), asyncio.Event(), asyncio.Event()
    async with _gateway(tmp_path, 'relay-steer-held') as (runner, _authority, send, outgoing, _adapter):
        monkeypatch.setattr(runner, '_busy_input_mode', 'steer', raising=False)
        sources = []

        async def runs(event):
            sources.append(event.source)
            runner._session_state(runner._session_key_for_source(event.source)).turn.agent = agent
            started.set()
            await end.wait()
            execution_result.get()['result'] = {'final_response': 'first done', 'messages': []}
            return 'first done'
        _stub_model(runner, monkeypatch, {'first': runs})
        second = '1700000000.000511'

        def acks():
            return [f['bufferId'] for f in outgoing if f.get('type') == 'inbound_ack'].count('buf-' + second)
        await send(FIRST, ROOT, 'first')
        await asyncio.wait_for(started.wait(), 20)
        await send(second, ROOT, 'and this', thread_id=FIRST)
        await async_wait_until(lambda: agent.steered, timeout=20, what='the message steered in')
        key = runner._session_key_for_source(sources[0])
        queue_mgmt.hold_leftover_steer(runner, key, runner._leftover_steer_event(agent.steered[0], {}, sources[0], None))
        end.set()
        runner._session_state(key).turn.agent = None
        with pytest.raises((AssertionError, TimeoutError)):
            await async_wait_until(acks, timeout=2, what='an early ACK')
        runner._session_state(key).conversation.held_queue.clear()
        await async_wait_until(acks, timeout=20, what='the steer acknowledged')


@pytest.mark.asyncio
async def test_without_a_holder_a_frame_whose_link_ended_is_still_acknowledged(monkeypatch):
    """Any other connector keeps its buffer over links: with no ACK it gives the message again on each one."""
    from gateway.relay.ws_transport import WebSocketRelayTransport
    transport, sent = WebSocketRelayTransport('ws://127.0.0.1:1/relay', 'slack', 'fixture-bot'), []

    async def send(frame):
        sent.append(frame)
    monkeypatch.setattr(transport, '_send', send)
    await transport._ack_when_kept('buf-1', None, link=object())
    assert sent == [{'type': 'inbound_ack', 'bufferId': 'buf-1'}]


@pytest.mark.asyncio
@pytest.mark.parametrize('holder', [True, False])
async def test_a_command_that_waits_for_a_turn_is_acknowledged_when_it_begins(tmp_path, monkeypatch, holder):
    """The holder forgot it as soon as the gateway had it in memory, so a kill before it ran lost it. Acknowledged
    only after it ran, a kill in between would run it twice."""
    monkeypatch.setattr('gateway.relay.holder_switch.process_has_holder', lambda: holder)
    started, end, order = asyncio.Event(), asyncio.Event(), []
    async with _gateway(tmp_path, 'relay-command-ack') as (runner, _authority, send, outgoing, _adapter):
        command = f'1700000000.00060{holder:d}'

        def acks():
            return [f['bufferId'] for f in outgoing if f.get('type') == 'inbound_ack'].count('buf-' + command)
        runner.config.quick_commands = {'q1': {'type': 'exec', 'command': 'true'}}

        async def execute(*_a, **_k):
            await async_wait_until(acks, timeout=5, what='the ACK while the command runs')
            order.append(acks())
            return 'ran'
        monkeypatch.setattr(runner, '_hm_run_exec_quick_command', execute, raising=False)

        async def runs(event):
            runner._session_state(runner._session_key_for_source(event.source)).turn.agent = _Agent()
            started.set()
            await end.wait()
            runner._release_running_agent_state(runner._session_key_for_source(event.source))
            execution_result.get()['result'] = {'final_response': 'first done', 'messages': []}
            return 'first done'
        _stub_model(runner, monkeypatch, {'first': runs})
        await send(FIRST, ROOT, 'first')
        await asyncio.wait_for(started.wait(), 20)
        await send(command, ROOT, '/q1', thread_id=FIRST)
        if holder:
            with pytest.raises((AssertionError, TimeoutError)):
                await async_wait_until(acks, timeout=2, what='an early ACK')
        else:
            await async_wait_until(acks, timeout=20, what='the command acknowledged at once')
        assert not order
        end.set()
        await async_wait_until(lambda: order, timeout=20, what='the command run')
        await async_wait_until(acks, timeout=20, what='the command acknowledged')
        assert order == [1] and acks() == 1
