"""A relay chat message admitted natively (``admit_producer``) gets the adapter processing lifecycle.

``RelayAdapter._on_inbound`` commits a non-command message through ``admit_relay_delivery`` and the
session authority's drain runs it, so ``BasePlatformAdapter._process_message_background`` (the
typing refresh, ``on_processing_start`` and ``on_processing_complete``) never brackets it. The turn
executor owns that bracket for producer deliveries: opened when the admission starts executing
(a message queued behind a running turn is acknowledged when it runs), typing stopped when
execution ends, and the outcome reaction swapped once the turn settled and its reply was sent.

Real ``GatewayRunner`` + session authority + ``RelayAdapter`` + ``WebSocketRelayTransport`` against
a fixture connector; only the model call (``_handle_message_with_agent``) is stubbed.
"""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.session_results import execution_result, record_unexecuted_failure
from tests.waiting import async_wait_until

websockets = pytest.importorskip('websockets')

EYES, OK, FAIL = '👀', '✅', '❌'


@asynccontextmanager
async def _relay(runner, *, refusing_chats=(), reconnect=False):
    """A real relay transport + adapter fronting Slack (``react`` advertised) against a fixture
    connector that answers every outbound frame; every ``send`` to a chat in ``refusing_chats`` is
    refused. With *reconnect* the transport dials again when its link ends, and the connector writes
    again, in order, what it sent with a ``bufferId`` and has no ACK for (``send.links`` counts the
    links). Yields ``(send, outgoing, adapter)``."""
    from gateway.relay.adapter import RelayAdapter
    from gateway.relay.descriptor import CapabilityDescriptor
    from gateway.relay.ws_transport import WebSocketRelayTransport

    outgoing, ready, links, owed = [], asyncio.Queue(), [], {}
    descriptor = CapabilityDescriptor(1, 'slack', 'Fixture', 4096, False, True, True, 'plain', 'chars',
                                      supported_ops=('send', 'edit', 'typing', 'react'))

    async def connector(ws):
        await ws.recv()  # hello
        await ws.send(json.dumps({'type': 'descriptor', 'descriptor': json.loads(descriptor.to_json())}) + '\n')
        links.append(ws)
        for again in list(owed.values()):
            await ws.send(again)
        await ready.put(ws)
        async for line in ws:
            frame = json.loads(line)
            outgoing.append(frame)
            if frame['type'] == 'inbound_ack':
                owed.pop(frame['bufferId'], None)
            if frame['type'] == 'outbound':
                refused = frame['action'].get('op') == 'send' and frame['action'].get('chat_id') in refusing_chats
                result = {'success': False, 'error': 'refused'} if refused else {'success': True, 'message_id': 'sent'}
                await ws.send(json.dumps({'type': 'outbound_result', 'requestId': frame['requestId'],
                                          'result': result}) + '\n')

    async with websockets.serve(connector, '127.0.0.1', 0) as server:
        transport = WebSocketRelayTransport(
            f'ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/relay', 'slack', 'fixture-bot',
            gateway_id='fixture-gateway', upgrade_secret='fixture-secret', reconnect=reconnect,
            reconnect_backoff_s=0.01, reconnect_max_backoff_s=0.01)
        adapter = RelayAdapter(PlatformConfig(enabled=True), descriptor, transport)
        adapter.gateway_runner = runner
        runner.adapters[Platform.RELAY] = adapter
        runner._wire_adapter_handlers(adapter)
        try:
            assert await adapter.connect()
            await asyncio.wait_for(ready.get(), 5)

            async def send(message_id, chat_id, text, thread_id=None, buffered=True):
                source = {'platform': 'slack', 'chat_type': 'dm', 'chat_id': chat_id, 'user_id': 'U-' + chat_id}
                if thread_id is not None:
                    source['thread_id'] = thread_id  # a reply in that message's thread: its session
                frame = {'type': 'inbound', 'event': {'text': text, 'message_id': message_id, 'source': source}}
                if buffered:
                    frame['bufferId'] = 'buf-' + message_id
                    owed[frame['bufferId']] = json.dumps(frame) + '\n'
                await links[-1].send(json.dumps(frame) + '\n')

            send.links = links
            yield send, outgoing, adapter
        finally:
            await adapter.disconnect()


@asynccontextmanager
async def _gateway(tmp_path, instance, **relay):
    from gateway.session_authority import initialize_session_authority
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    authority = await initialize_session_authority(runner, profile_id='default', instance_id=instance)
    try:
        async with _relay(runner, **relay) as (send, outgoing, adapter):
            yield runner, authority, send, outgoing, adapter
    finally:
        authority.persistence.close()


def _stub_model(runner, monkeypatch, behaviours=None):
    """Replace the model turn: ``behaviours[text]`` (async, gets the event) decides the reply, else
    ``'reply <text>'``. Returns the list of executed texts."""
    executed = []

    async def turn(event, *_args, **_kwargs):
        executed.append(event.text)
        behaviour = (behaviours or {}).get(event.text)
        if behaviour is not None:
            return await behaviour(event)
        execution_result.get()['result'] = {'final_response': 'reply ' + event.text, 'messages': []}
        return 'reply ' + event.text

    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)
    return executed


def _actions(outgoing):
    return [f['action'] for f in outgoing if f.get('type') == 'outbound']


def _reacts(outgoing, message_id):
    return [(a['emoji'], a['remove']) for a in _actions(outgoing)
            if a.get('op') == 'react' and a.get('message_id') == message_id]


def _index(outgoing, predicate):
    actions = _actions(outgoing)
    return next(i for i, a in enumerate(actions) if predicate(a))


def _last_index(outgoing, predicate):
    actions = _actions(outgoing)
    return max(i for i, a in enumerate(actions) if predicate(a))


def _heartbeats(outgoing, chat_id):
    return [a for a in _actions(outgoing)
            if a.get('op') == 'typing' and a.get('chat_id') == chat_id and a.get('content') != '']


def _is_reply(text):
    return lambda a: a.get('op') == 'send' and a.get('content') == text


def _settled(outgoing, message_id, final):
    return lambda: _reacts(outgoing, message_id)[-1:] == [final]


def _typing_cleared_after_last_heartbeat(outgoing, chat_id):
    actions = _actions(outgoing)
    typing = [i for i, a in enumerate(actions) if a.get('op') == 'typing' and a.get('chat_id') == chat_id]
    return bool(typing) and actions[typing[-1]].get('content') == ''


def _typing_refreshes():
    return [task for task in asyncio.all_tasks() if not task.done()
            and getattr(task.get_coro(), '__qualname__', '').endswith('._keep_typing')]


@pytest.mark.asyncio
async def test_toolless_chat_message_shows_typing_and_reactions_around_its_reply(tmp_path, monkeypatch):
    async with _gateway(tmp_path, 'relay-lifecycle-ok') as (runner, _authority, send, outgoing, _adapter):
        async def wait_for_typing(event):
            # The status is visible WHILE the turn runs (no tools, so nothing else sends one).
            await async_wait_until(lambda: _heartbeats(outgoing, 'D1'), timeout=10, what='typing during the turn')
            execution_result.get()['result'] = {'final_response': 'hi there', 'messages': []}
            return 'hi there'

        executed = _stub_model(runner, monkeypatch, {'hello': wait_for_typing})
        await send('1700000000.000100', 'D1', 'hello')
        await async_wait_until(_settled(outgoing, '1700000000.000100', (OK, False)), timeout=20,
                               what='the success reaction')
        assert executed == ['hello']
        assert _reacts(outgoing, '1700000000.000100') == [(EYES, False), (EYES, True), (OK, False)]
        reply = _index(outgoing, _is_reply('hi there'))
        assert _index(outgoing, lambda a: a.get('op') == 'react' and not a['remove']) < reply
        # The outcome follows the delivered reply.
        assert _last_index(outgoing, lambda a: a.get('op') == 'react') > reply
        await async_wait_until(lambda: _typing_cleared_after_last_heartbeat(outgoing, 'D1'), timeout=10,
                               what='the Slack status cleared')
        # No status refresh outlives the turn (a leaked one keeps Slack's "is working" up).
        await async_wait_until(lambda: not _typing_refreshes(), timeout=10, what='the typing refresh stopped')


def _acked(outgoing):
    return [frame['bufferId'] for frame in outgoing if frame.get('type') == 'inbound_ack']


@pytest.mark.asyncio
async def test_a_delivery_waits_for_its_adapter_to_be_registered_but_not_for_ever(tmp_path, monkeypatch):
    """At boot a connector writes before the gateway registers its adapters. A boot that hangs there leaves the
    frame unacknowledged, for the connector to give again, and no task that polls for as long as the process lives."""
    async with _gateway(tmp_path, 'relay-unregistered') as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000700', 'D7', 'early')
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the delivery waits')
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.000700'], timeout=20, what='its ACK')
        await async_wait_until(lambda: executed == ['early'], timeout=20, what='its turn')

        # The wait follows the connect timeout the operator set, so a boot inside that budget loses no delivery
        # (Prism 6d3eab4c2165); with no limit on a connect a delivery waits as long as the boot does.
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000750', 'D7', 'slow boot')
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the delivery waits')
        waiting, = adapter._admission_lanes.values()
        assert not (await asyncio.wait([waiting], timeout=2))[0]
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: executed == ['early', 'slow boot'], timeout=20, what='its turn')

        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'never')
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the delivery waits')
        waiting, = adapter._admission_lanes.values()
        await asyncio.wait([waiting], timeout=10)
        assert waiting.done() and isinstance(waiting.exception(), TimeoutError)
        assert (adapter._admission_lanes, executed) == ({}, ['early', 'slow boot'])
        assert 'buf-1700000000.000800' not in _acked(outgoing)


@pytest.mark.asyncio
async def test_a_delivery_given_up_on_comes_again_on_a_new_link_before_what_came_after_it(
        tmp_path, monkeypatch, caplog):
    """The reader's F5: a connector gives an unacknowledged frame again only on a new link. So giving up on a
    delivery drops the link, and the same chat's deliveries behind it give up with it instead of overtaking it.
    A frame that came with no bufferId cannot come again: the log says which chat lost a message."""
    async with _gateway(tmp_path, 'relay-given-again', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'first')
        await send('1700000000.000850', 'D9', 'not buffered', buffered=False)
        await async_wait_until(lambda: len(adapter._admission_lanes) == 2, timeout=10, what='both wait')
        began = asyncio.get_running_loop().time()  # on its own clock the second would outwait the first's give-up
        await async_wait_until(lambda: asyncio.get_running_loop().time() - began >= 0.1, what='half the wait')
        await send('1700000000.000900', 'D8', 'second')
        await async_wait_until(lambda: len(send.links) > 1, timeout=20, what='the link dialled again')
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: {'buf-1700000000.000800', 'buf-1700000000.000900'} <= set(_acked(outgoing)),
                               timeout=20, what='both ACKs')
        await async_wait_until(lambda: len(executed) >= 2, timeout=20, what='their turns')
        assert executed == ['first', 'second']
        assert [record.levelname for record in caplog.records
                if 'chat D9 that came with no bufferId' in record.getMessage()] == ['ERROR']


def _admission_failing(monkeypatch, failures):
    """Admission raises what ``failures[text]()`` returns for a message with that text (None: it goes through), and
    counts each try in the result."""
    from gateway.platforms import webhook_ingress
    real, tries = webhook_ingress.admit_producer, {}

    async def admit(adapter, event):
        tries[event.text] = tries.get(event.text, 0) + 1
        failure = failures[event.text]() if event.text in failures else None
        if failure is not None:
            raise failure
        return await real(adapter, event)

    monkeypatch.setattr(webhook_ingress, 'admit_producer', admit)
    return tries


def _failed(outgoing):
    return [(frame['bufferId'], frame['error']) for frame in outgoing if frame.get('type') == 'inbound_failed']


def _admissions_waiting():
    return [task for task in asyncio.all_tasks() if not task.done()
            and getattr(task.get_coro(), '__qualname__', '') == '_admit_after']


@pytest.mark.asyncio
async def test_a_message_whose_admission_fails_is_tried_once_and_left_for_the_next_link(tmp_path, monkeypatch):
    """The 16:3x ruling, point 1: no second try in the task and no wait in the chat's lane. A message whose
    admission fails with an error stays unacknowledged with the link up, as on main; the other chats' messages and
    the same chat's next one run; the connector gives it again on its next link, and nothing is said to a connector
    that is no holder."""
    async with _gateway(tmp_path, 'relay-one-try', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        tries = _admission_failing(monkeypatch, {'poison': lambda: RuntimeError('admission exploded')})
        await send('1700000000.001000', 'D-bad', 'poison')
        others = [(f'1700000000.0011{n:02d}', f'D-{n}', f'hello {n}') for n in range(10)]
        for message_id, chat, text in others:
            await send(message_id, chat, text)
        await send('1700000000.001200', 'D-bad', 'after it')
        wanted = {'buf-' + message_id for message_id, _chat, _text in others} | {'buf-1700000000.001200'}
        await async_wait_until(lambda: wanted <= set(_acked(outgoing)), timeout=30, what='the other ACKs')
        await async_wait_until(lambda: len(executed) == 11, timeout=30, what='the other turns')
        assert 'poison' not in executed and 'buf-1700000000.001000' not in _acked(outgoing)
        assert (tries['poison'], len(send.links), _failed(outgoing)) == (1, 1, [])
        await send.links[-1].close()
        await async_wait_until(lambda: tries['poison'] == 2, timeout=20, what='the next link gives it again')
        await async_wait_until(lambda: not adapter._admission_lanes, timeout=10, what='that try is over')
        assert 'buf-1700000000.001000' not in _acked(outgoing) and _failed(outgoing) == []


@pytest.mark.asyncio
async def test_a_rewritten_message_whose_commit_fails_once_is_kept_for_the_next_link(tmp_path, monkeypatch):
    """Prism a87b054b5d90 (the reader's F1): a ``pre_gateway_dispatch`` hook rewrites the message and its commit
    fails once. A second try in the same task was refused (the task's context held the first try's rewrite) and the
    frame acknowledged: the message was lost. Left unacknowledged, it comes again on the next link and runs."""
    import sqlite3
    from hermes_cli.plugins import get_plugin_manager

    manager = get_plugin_manager()
    monkeypatch.setattr(manager, '_discovered', True)
    monkeypatch.setitem(manager._hooks, 'pre_gateway_dispatch', [
        lambda event, **_kwargs: {'action': 'rewrite', 'text': 'rewritten ' + event.text}])
    async with _gateway(tmp_path, 'relay-f1', reconnect=True) as (runner, authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        admit_native, locked = authority.admit_native, [sqlite3.OperationalError('database is locked')]

        async def commit(event, **kwargs):
            if locked:
                raise locked.pop()
            return await admit_native(event, **kwargs)
        monkeypatch.setattr(authority, 'admit_native', commit)
        await send('1700000000.004000', 'D-f1', 'hello')
        await async_wait_until(lambda: not locked and not adapter._admission_lanes, timeout=20, what='the failed try')
        assert (executed, _acked(outgoing)) == ([], [])
        await send.links[-1].close()
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.004000'], timeout=20, what='its ACK')
        await async_wait_until(lambda: executed == ['rewritten hello'], timeout=20, what='its turn')


@pytest.mark.asyncio
async def test_a_refusal_that_only_says_the_link_went_is_no_acknowledgement(tmp_path, monkeypatch):
    """The 16:3x ruling, point 3 (the reader's F1-b): admission asks the link who the connector is, and with no
    link refuses ``permission_denied``. That refusal says nothing of the message. Its ACK would go out on the next
    link, for a message nobody read."""
    from gateway.platforms import webhook_ingress
    from persistence.core.errors import AuthorityRefusal
    async with _gateway(tmp_path, 'relay-link-went', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        real, tries, gates = webhook_ingress.admit_producer, [], [asyncio.Event(), asyncio.Event()]

        async def admit(adapter, event):
            tries.append(event.text)
            mine = len(tries)
            await gates[mine - 1].wait()
            if mine == 1:
                raise AuthorityRefusal('permission_denied')  # what a try says whose link went under it
            return await real(adapter, event)
        monkeypatch.setattr(webhook_ingress, 'admit_producer', admit)
        await send('1700000000.005000', 'D-went', 'kept')
        await async_wait_until(lambda: len(tries) == 1, timeout=10, what='the first try')
        await send.links[-1].close()
        await async_wait_until(lambda: len(send.links) == 2, timeout=20, what='the next link')
        gates[0].set()
        await async_wait_until(lambda: len(tries) == 2, timeout=20, what='the try of the frame given again')
        assert _acked(outgoing) == []
        gates[1].set()
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.005000'], timeout=20, what='its ACK')
        await async_wait_until(lambda: executed == ['kept'], timeout=20, what='its turn')

        # With the link up and ready the same refusal is for good, and acknowledged as ever.
        tries.clear()
        gates[0].set()
        await send('1700000000.005100', 'D-went', 'refused for good')
        await async_wait_until(lambda: 'buf-1700000000.005100' in _acked(outgoing), timeout=20, what='its ACK')
        assert executed == ['kept']


@pytest.mark.asyncio
async def test_behind_a_holder_a_failed_admission_is_reported_and_a_refusal_for_now_is_not(tmp_path, monkeypatch):
    """The 16:3x ruling, point 2, the gateway's half: a holder counts the failed offers of a message, so it is
    told of each with the error. A refusal for now (a drain) is no fault of the message and is not reported."""
    from gateway.relay import holder_switch
    from persistence.core.errors import AuthorityRefusal
    monkeypatch.setattr(holder_switch, 'discord_holder',
                        lambda **_kwargs: holder_switch.Holder('http://127.0.0.1:1', '999', 'fixture-gateway'))
    async with _gateway(tmp_path, 'relay-holder-told', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        _admission_failing(monkeypatch, {'poison': lambda: RuntimeError('admission exploded'),
                                         'draining': lambda: AuthorityRefusal('runtime_draining')})
        await send('1700000000.006000', 'D-a', 'poison')
        await send('1700000000.006100', 'D-b', 'draining')
        await send('1700000000.006200', 'D-c', 'hello')
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.006200'], timeout=20, what='the ACK')
        await async_wait_until(lambda: _failed(outgoing), timeout=20, what='the report')
        await async_wait_until(lambda: not adapter._admission_lanes, timeout=10, what='all three are over')
        await async_wait_until(lambda: executed == ['hello'], timeout=20, what='its turn')
        assert _failed(outgoing) == [('buf-1700000000.006000', 'RuntimeError: admission exploded')]


@pytest.mark.asyncio
async def test_a_delivery_with_no_limit_of_its_own_gives_up_with_its_link(tmp_path, monkeypatch):
    """A delivery that waits for its adapter asks on every round whether its link was given up on, not only when
    its own wait ends: one that came while no limit was set would otherwise poll for as long as the process lives,
    for a frame the connector gives again on the next link."""
    async with _gateway(tmp_path, 'relay-wait-ends', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        transport, closing = adapter._transport, asyncio.Event()
        drop_link = transport._drop_link

        async def slow_close(link):
            await closing.wait()
            await drop_link(link)
        monkeypatch.setattr(transport, '_drop_link', slow_close)
        del runner.adapters[Platform.RELAY]
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0')
        await send('1700000000.007000', 'D9', 'no limit')
        await async_wait_until(lambda: len(_admissions_waiting()) == 1, timeout=10, what='it waits')
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        await send('1700000000.007100', 'D8', 'gives up')
        await async_wait_until(lambda: transport._dropped_link is not None, timeout=20, what='the give-up')
        await async_wait_until(lambda: not _admissions_waiting(), timeout=10, what='the other one gives up with it')
        closing.set()


@pytest.mark.asyncio
async def test_a_frame_on_a_link_being_dropped_waits_for_the_next_link(tmp_path, monkeypatch):
    """The reader's P2-a: between the give-up and the close the old link can still carry a newer message. Admitted
    then, it would run before the one the connector gives again."""
    async with _gateway(tmp_path, 'relay-late-frame', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        transport, closing = adapter._transport, asyncio.Event()
        drop_link = transport._drop_link

        async def slow_close(link):
            await closing.wait()
            await drop_link(link)
        monkeypatch.setattr(transport, '_drop_link', slow_close)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'first')
        await async_wait_until(lambda: transport._dropped_link is not None, timeout=20, what='the give-up')
        runner.adapters[Platform.RELAY] = adapter
        await send('1700000000.000900', 'D8', 'second')
        await send('1700000000.000950', 'D7', 'read after it', buffered=False)
        await async_wait_until(lambda: 'read after it' in executed, timeout=20, what='the reader got past it')
        closing.set()
        await async_wait_until(lambda: len(executed) >= 3, timeout=20, what='their turns')
        assert executed == ['read after it', 'first', 'second']


@pytest.mark.asyncio
async def test_a_frame_being_prepared_when_the_link_is_dropped_waits_for_the_next_link(tmp_path, monkeypatch, caplog):
    """Prism ecd440291326: the second message's media is still being fetched when the first is given up on.
    Its chat's lane is empty by then, and admitted it would run before the first comes again."""
    async with _gateway(tmp_path, 'relay-prepared-late', reconnect=True) as (
            runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        localize, preparing, prepared = adapter._localize_inbound_media, [], asyncio.Event()
        transport, closing = adapter._transport, asyncio.Event()
        drop_link = transport._drop_link

        async def slow_close(link):
            await closing.wait()
            await drop_link(link)

        async def slow_media(event):
            if event.text == 'second' and not preparing:
                preparing.append(event.text)
                await prepared.wait()
            await localize(event)
        monkeypatch.setattr(adapter, '_localize_inbound_media', slow_media)
        monkeypatch.setattr(transport, '_drop_link', slow_close)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'first')
        await send('1700000000.000900', 'D8', 'second')
        await async_wait_until(lambda: preparing, timeout=10, what='the second is being prepared')
        await async_wait_until(lambda: transport._dropped_link is not None, timeout=20, what='the drop')
        runner.adapters[Platform.RELAY] = adapter
        prepared.set()
        await send('1700000000.000950', 'D7', 'read after it', buffered=False)
        await async_wait_until(lambda: 'read after it' in executed, timeout=20, what='the reader got past it')
        closing.set()
        await async_wait_until(lambda: len(executed) >= 3, timeout=20, what='their turns')
        assert executed == ['read after it', 'first', 'second']
        # The prepared frame never ran a step of admission: only the delivery given up on is a failure in the log.
        assert len([record for record in caplog.records if record.levelname == 'ERROR'
                    and 'inbound handler failed' in record.getMessage()]) == 1


@pytest.mark.asyncio
async def test_a_command_on_a_link_being_dropped_waits_for_the_next_link(tmp_path, monkeypatch):
    """A slash command is handled by the reader's own handler, with no admission to ask about the link: only the
    transport keeps one that came on a link being dropped from running before the message given up on."""
    async with _gateway(tmp_path, 'relay-late-command', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        transport, closing = adapter._transport, asyncio.Event()
        drop_link = transport._drop_link

        async def slow_close(link):
            await closing.wait()
            await drop_link(link)
        monkeypatch.setattr(transport, '_drop_link', slow_close)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'first')
        await async_wait_until(lambda: transport._dropped_link is not None, timeout=20, what='the give-up')
        runner.adapters[Platform.RELAY] = adapter
        await send('1700000000.000900', 'D8', '/help')
        await send('1700000000.000950', 'D7', 'read after it', buffered=False)
        await async_wait_until(_settled(outgoing, '1700000000.000950', (OK, False)), timeout=20,
                               what='the reader got past it')
        assert _reacts(outgoing, '1700000000.000900') == [] and 'buf-1700000000.000900' not in _acked(outgoing)
        closing.set()
        await async_wait_until(_settled(outgoing, '1700000000.000900', (OK, False)), timeout=20,
                               what='the command, on the next link')
        await async_wait_until(lambda: 'first' in executed, timeout=20, what='the first, given again')


@pytest.mark.asyncio
async def test_a_frame_with_no_link_between_two_buffered_ones_does_not_let_the_second_overtake_the_first(
        tmp_path, monkeypatch):
    """Prism 10d29f011eb0: the given-up delivery's link is asked about immediately before admission, so a frame
    that names no link, between two buffered ones of a chat, does not hide the give-up from the second."""
    async with _gateway(tmp_path, 'relay-order', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.1')  # a wait of 2 s
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000800', 'D8', 'first')
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the first waits')
        began = asyncio.get_running_loop().time()
        await async_wait_until(lambda: asyncio.get_running_loop().time() - began >= 1.5, timeout=10, what='most of it')
        await send('1700000000.000850', 'D8', 'not buffered', buffered=False)
        await send('1700000000.000900', 'D8', 'second')
        await async_wait_until(lambda: len(send.links) > 1, timeout=20, what='the link dialled again')
        runner.adapters[Platform.RELAY] = adapter  # inside the wait of the frame with no link
        await async_wait_until(lambda: {'buf-1700000000.000800', 'buf-1700000000.000900'} <= set(_acked(outgoing)),
                               timeout=20, what='both ACKs')
        await async_wait_until(lambda: {'first', 'second'} <= set(executed), timeout=20, what='their turns')
        assert executed.index('first') < executed.index('second')


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['runtime_draining', 'queue_full'])
async def test_a_refusal_for_now_leaves_the_frame_unacknowledged_and_the_link_up(tmp_path, monkeypatch, reason):
    """The reader's blocker 2: a message refused while the gateway drains (or its queue is full) is not a failed
    admission. Its frame stays unacknowledged, as ever; it is tried once; and the link stays,
    so a finished answer of a running turn is not held back behind a new dial."""
    from persistence.core.errors import AuthorityRefusal
    async with _gateway(tmp_path, 'relay-' + reason, reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        tries = _admission_failing(monkeypatch, {'refused': lambda: AuthorityRefusal(reason)})
        await send('1700000000.002000', 'D-full', 'refused')
        await send('1700000000.002100', 'D-other', 'hello')
        await async_wait_until(lambda: _settled(outgoing, '1700000000.002100', (OK, False))(), timeout=20,
                               what="the other chat's answer")
        await async_wait_until(lambda: not adapter._admission_lanes, timeout=10, what='the refused one is over')
        assert (executed, _acked(outgoing)) == (['hello'], ['buf-1700000000.002100'])
        assert (tries['refused'], len(send.links)) == (1, 1)


@pytest.mark.asyncio
async def test_a_frame_that_cannot_come_again_does_not_drop_the_link(tmp_path, monkeypatch, caplog):
    async with _gateway(tmp_path, 'relay-live-frame', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        """Nor does it take with it the same chat's message behind it, which still has time (Prism 6d3eab4c2165)."""
        executed = _stub_model(runner, monkeypatch)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.05')   # a wait of 1 s
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000850', 'D9', 'not buffered', buffered=False)
        began = asyncio.get_running_loop().time()
        await async_wait_until(lambda: asyncio.get_running_loop().time() - began >= 0.6, what='most of the wait')
        await send('1700000000.000900', 'D9', 'in time', buffered=False)
        await async_wait_until(lambda: 'chat D9 that came with no bufferId' in caplog.text, timeout=20, what='the loss')
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: executed == ['in time'], timeout=20, what='its turn')
        assert len(send.links) == 1


async def _raise(_event):
    raise RuntimeError('model exploded')


async def _recorded_failure(_event):
    # The real agent-exception path (``run_turn_persistence``): a failed result plus the apology.
    return record_unexecuted_failure('Sorry, that failed.')


@pytest.mark.asyncio
@pytest.mark.parametrize('behaviour', [_raise, _recorded_failure], ids=['raised', 'recorded'])
async def test_a_failed_turn_swaps_in_the_failure_reaction_and_clears_typing(tmp_path, monkeypatch, behaviour):
    async with _gateway(tmp_path, 'relay-lifecycle-fail') as (runner, _authority, send, outgoing, _adapter):
        _stub_model(runner, monkeypatch, {'boom': behaviour})
        await send('1700000000.000200', 'D2', 'boom')
        await async_wait_until(_settled(outgoing, '1700000000.000200', (FAIL, False)), timeout=20,
                               what='the failure reaction')
        assert _reacts(outgoing, '1700000000.000200') == [(EYES, False), (EYES, True), (FAIL, False)]
        await async_wait_until(lambda: _typing_cleared_after_last_heartbeat(outgoing, 'D2'), timeout=10,
                               what='the Slack status cleared')


@pytest.mark.asyncio
async def test_a_refused_reply_is_a_failure(tmp_path, monkeypatch):
    async with _gateway(tmp_path, 'relay-lifecycle-refused', refusing_chats=('D25',)) as (
            runner, _authority, send, outgoing, _adapter):
        _stub_model(runner, monkeypatch)
        await send('1700000000.000250', 'D25', 'nope')
        await async_wait_until(_settled(outgoing, '1700000000.000250', (FAIL, False)), timeout=20,
                               what='the failure reaction')
        assert _reacts(outgoing, '1700000000.000250') == [(EYES, False), (EYES, True), (FAIL, False)]


@pytest.mark.asyncio
async def test_an_interrupted_turn_only_removes_the_in_progress_reaction(tmp_path, monkeypatch):
    async def interrupted(_event):
        execution_result.get()['result'] = {'final_response': '', 'messages': [], 'interrupted': True}

    async with _gateway(tmp_path, 'relay-lifecycle-stop') as (runner, _authority, send, outgoing, _adapter):
        executed = _stub_model(runner, monkeypatch, {'long job': interrupted})
        await send('1700000000.000300', 'D3', 'long job')
        await async_wait_until(lambda: (EYES, True) in _reacts(outgoing, '1700000000.000300'), timeout=20,
                               what='the in-progress reaction removed')
        # Settled: a later message in its thread runs, so the interrupted one's bracket is closed.
        await send('1700000000.000301', 'D3', 'after', thread_id='1700000000.000300')
        await async_wait_until(_settled(outgoing, '1700000000.000301', (OK, False)), timeout=20,
                               what='the next turn settled')
        assert executed == ['long job', 'after']
        assert _reacts(outgoing, '1700000000.000300') == [(EYES, False), (EYES, True)]
        await async_wait_until(lambda: _typing_cleared_after_last_heartbeat(outgoing, 'D3'), timeout=10,
                               what='the Slack status cleared')


@pytest.mark.asyncio
async def test_a_follow_up_queued_behind_a_running_turn_is_acknowledged_when_it_starts(tmp_path, monkeypatch):
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def held(_event):
        first_started.set()
        await release.wait()
        execution_result.get()['result'] = {'final_response': 'first done', 'messages': []}
        return 'first done'

    async with _gateway(tmp_path, 'relay-lifecycle-queue') as (runner, authority, send, outgoing, _adapter):
        executed = _stub_model(runner, monkeypatch, {'first': held})
        await send('1700000000.000400', 'D4', 'first')
        await async_wait_until(lambda: _reacts(outgoing, '1700000000.000400') == [(EYES, False)], timeout=20,
                               what='the first message acknowledged')
        await asyncio.wait_for(first_started.wait(), timeout=20)
        await send('1700000000.000401', 'D4', 'second', thread_id='1700000000.000400')
        await async_wait_until(
            lambda: authority.persistence.admissions.match(request_id='1700000000.000401'),
            timeout=20, what='the follow-up committed')
        # Committed behind the running turn, not started: no acknowledgement yet.
        assert _reacts(outgoing, '1700000000.000401') == []
        assert executed == ['first']
        release.set()
        await async_wait_until(_settled(outgoing, '1700000000.000401', (OK, False)), timeout=20,
                               what='the follow-up settled')
        assert executed == ['first', 'second']
        assert _reacts(outgoing, '1700000000.000400') == [(EYES, False), (EYES, True), (OK, False)]
        assert _reacts(outgoing, '1700000000.000401') == [(EYES, False), (EYES, True), (OK, False)]
        # It is acknowledged once it starts, after the turn ahead of it answered.
        assert _index(outgoing, _is_reply('first done')) < _index(
            outgoing, lambda a: a.get('op') == 'react' and a['message_id'] == '1700000000.000401')


@pytest.mark.asyncio
async def test_a_slash_command_keeps_its_single_adapter_lifecycle(tmp_path, monkeypatch):
    async with _gateway(tmp_path, 'relay-lifecycle-command') as (runner, _authority, send, outgoing, _adapter):
        _stub_model(runner, monkeypatch)
        await send('1700000000.000500', 'D5', '/help')
        await async_wait_until(_settled(outgoing, '1700000000.000500', (OK, False)), timeout=20,
                               what='the command lifecycle')
        assert _reacts(outgoing, '1700000000.000500') == [(EYES, False), (EYES, True), (OK, False)]


@pytest.mark.asyncio
async def test_pre_gateway_dispatch_still_fires_once_and_the_turn_is_acknowledged(tmp_path, monkeypatch):
    from hermes_cli.plugins import get_plugin_manager
    fired = []

    async def hook(event, **_kwargs):
        fired.append(event.message_id)

    manager = get_plugin_manager()
    manager._discovered = True
    manager._hooks.setdefault('pre_gateway_dispatch', []).append(hook)
    async with _gateway(tmp_path, 'relay-lifecycle-hook') as (runner, _authority, send, outgoing, _adapter):
        executed = _stub_model(runner, monkeypatch)
        await send('1700000000.000600', 'D6', 'hooked')
        await async_wait_until(_settled(outgoing, '1700000000.000600', (OK, False)), timeout=20,
                               what='the success reaction')
        assert executed == ['hooked']
        assert fired == ['1700000000.000600']
        assert _reacts(outgoing, '1700000000.000600') == [(EYES, False), (EYES, True), (OK, False)]


@pytest.mark.asyncio
async def test_a_scheduled_wake_on_the_chat_shows_no_reaction_or_typing(tmp_path, monkeypatch):
    from gateway.session_automation import admit_route_wake

    async with _gateway(tmp_path, 'relay-lifecycle-wake') as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        await send('1700000000.000700', 'D7', 'hello')
        await async_wait_until(_settled(outgoing, '1700000000.000700', (OK, False)), timeout=20,
                               what='the human turn settled')
        await async_wait_until(lambda: _typing_cleared_after_last_heartbeat(outgoing, 'D7'), timeout=10,
                               what='the Slack status cleared')
        before_reacts = [a for a in _actions(outgoing) if a.get('op') == 'react']
        before_typing = len(_heartbeats(outgoing, 'D7'))
        entry = next(e for e in runner.session_store._entries.values()
                     if e.origin is not None and e.origin.chat_id == 'D7')
        assert await admit_route_wake(runner, adapter, entry.origin, 'scheduled tick', 'loop') is True
        await async_wait_until(lambda: 'scheduled tick' in executed, timeout=20, what='the wake ran')
        await async_wait_until(lambda: any(_is_reply('reply scheduled tick')(a) for a in _actions(outgoing)),
                               timeout=20, what='the wake answered')
        # A bracket would have reacted and refreshed typing when the wake started, before its reply.
        assert [a for a in _actions(outgoing) if a.get('op') == 'react'] == before_reacts
        assert len(_heartbeats(outgoing, 'D7')) == before_typing


@pytest.mark.asyncio
async def test_a_cancel_while_the_start_hook_runs_leaks_no_typing():
    """A drain cancelled while on_processing_start is awaited stops typing and drops the bracket."""
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.session_producer_lifecycle import producer_turn

    class Adapter(BasePlatformAdapter):
        name = property(lambda self: 'fake')

        def __init__(self):
            self._typing_paused = set()
            self._status_text = {}
            self.config = type('C', (), {'typing_indicator': True})()
            self.started = asyncio.Event()

        async def send_typing(self, chat_id, metadata=None):
            return None

        async def stop_typing(self, chat_id, metadata=None):
            return None

        async def on_processing_start(self, event):
            self.started.set()
            await asyncio.Event().wait()

        async def on_processing_complete(self, event, outcome):
            return None

        async def get_chat_info(self, *a, **k): ...
        async def connect(self): ...
        async def disconnect(self): ...
        async def send(self, *a, **k): ...

    adapter = Adapter()
    source = type('S', (), {'chat_id': 'C1', 'thread_id': None, 'platform': 'slack', 'chat_type': 'dm',
                            'user_id': 'U', 'scope_id': None, 'profile': None})()
    event = type('E', (), {'source': source, 'message_id': 'm1', 'raw_message': None, 'internal': False,
                           'reply_anchor_override': None})()
    runner = type('R', (), {'_adapter_for_source': lambda self, s: adapter})()
    authority = type('A', (), {'runner': runner, 'producer_turns': {'adm': None}})()

    async def drain():
        async with producer_turn(authority, {'admission_id': 'adm'}, event, {}):
            pass

    task = asyncio.create_task(drain())
    await adapter.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await async_wait_until(lambda: not _typing_refreshes(), timeout=2)
    assert authority.producer_turns == {}

