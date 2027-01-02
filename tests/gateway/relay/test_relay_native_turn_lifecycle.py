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
from contextlib import asynccontextmanager, suppress

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.session_results import execution_result, record_unexecuted_failure
from persistence.core.errors import AuthorityRefusal
from tests.waiting import async_wait_until

websockets = pytest.importorskip('websockets')

EYES, OK, FAIL = '👀', '✅', '❌'


@asynccontextmanager
async def _relay(runner, *, refusing_chats=(), reconnect=False, post=None, ops=()):
    """A real relay transport + adapter fronting Slack (``react`` advertised) against a fixture
    connector that answers every outbound frame; every ``send`` to a chat in ``refusing_chats`` is
    refused. With *reconnect* the transport dials again when its link ends, and the connector writes
    again, in order, what it sent with a ``bufferId`` and has no ACK for (``send.links`` counts the
    links). *post* (async, gets the action) is the connector's platform send: each frame then runs in its own
    task, as the real connector's do, and is answered once *post* returns. *ops* are advertised too. Yields ``(send, outgoing, adapter)``."""
    from gateway.relay.adapter import RelayAdapter
    from gateway.relay.descriptor import CapabilityDescriptor
    from gateway.relay.ws_transport import WebSocketRelayTransport

    outgoing, ready, links, owed, described = [], asyncio.Queue(), [], {}, asyncio.Event()
    described.set()  # cleared by a test: the next link is up and its descriptor waits
    descriptor = CapabilityDescriptor(1, 'slack', 'Fixture', 4096, False, True, True, 'plain', 'chars',
                                      supported_ops=('send', 'edit', 'typing', 'react', *ops))

    posting = set()

    async def posted(ws, action, answer):
        await post(action)
        with suppress(websockets.ConnectionClosed):
            await ws.send(answer)

    async def connector(ws):
        await ws.recv()  # hello
        await described.wait()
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
                answer = json.dumps({'type': 'outbound_result', 'requestId': frame['requestId'], 'result': result}) + '\n'
                if post is None:
                    await ws.send(answer)
                else:
                    posting.add(asyncio.create_task(posted(ws, frame['action'], answer)))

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

            send.links, send.owed, send.described = links, owed, described
            yield send, outgoing, adapter
        finally:
            described.set()  # else the server waits for its connector for ever, and hides why the test failed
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
    A frame that came with no bufferId cannot come again: it is not given up on, and runs once the adapter is
    registered, as on main (the fifth reader's D1)."""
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
        await async_wait_until(lambda: len(executed) >= 3, timeout=20, what='their turns')
        assert [text for text in executed if text != 'not buffered'] == ['first', 'second']
        assert sorted(executed) == ['first', 'not buffered', 'second']
        assert 'that came with no bufferId' not in caplog.text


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


def _behind_a_holder(monkeypatch):
    from gateway.relay import holder_switch, inbound_admission
    holder = holder_switch.Holder('http://127.0.0.1:1', '999', 'fixture-gateway')
    for module in (holder_switch, inbound_admission):
        monkeypatch.setattr(module, 'discord_holder', lambda **_kwargs: holder)


#: Ends of an admission that leave its frame unacknowledged with the link up, and what a holder is told of each
#: (the fifth reader's exit table). A refusal for now is among them: unreported, its message was offered for ever.
_UNACKNOWLEDGED_ENDS = {
    'an error': (lambda: RuntimeError('admission exploded'), 'RuntimeError: admission exploded'),
    'cancelled': (asyncio.CancelledError, 'CancelledError: its admission was cancelled'),
    **{reason: ((lambda reason=reason: __import__('persistence.core.errors', fromlist=['x']).AuthorityRefusal(reason)),
                f'AuthorityRefusal: {reason}')
       for reason in ('storage_unavailable', 'runtime_draining', 'queue_full', 'session_busy',
                      'runtime_coordination_required', 'model_resolution_failed', 'unsupported_producer',
                      'unknown_execution')},
}


@pytest.mark.asyncio
@pytest.mark.parametrize('holder', [True, False], ids=['holder', 'ordinary'])
async def test_a_holder_is_told_of_every_end_that_leaves_a_frame_unacknowledged(tmp_path, monkeypatch, holder):
    """The 16:3x ruling, point 2, the gateway's half, and the fifth reader's H4: a holder counts the failed offers
    of a message, so it is told of each with its reason, whatever the reason. A connector that is no holder is
    told nothing, as on main."""
    if holder:
        _behind_a_holder(monkeypatch)
    async with _gateway(tmp_path, 'relay-holder-told', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        tries = _admission_failing(monkeypatch, {end: raises for end, (raises, _said) in _UNACKNOWLEDGED_ENDS.items()})
        for number, end in enumerate(_UNACKNOWLEDGED_ENDS):
            await send(f'1700000000.0060{number:02d}', f'D-{number}', end)
        await send('1700000000.006200', 'D-c', 'hello')
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.006200'], timeout=20, what='the ACK')
        await async_wait_until(lambda: len(tries) == len(_UNACKNOWLEDGED_ENDS) + 1, timeout=20, what='every try')
        await async_wait_until(lambda: not adapter._admission_lanes, timeout=10, what='all of them are over')
        await async_wait_until(lambda: executed == ['hello'], timeout=20, what='its turn')
        told = {f'buf-1700000000.0060{number:02d}': said
                for number, (_raises, said) in enumerate(_UNACKNOWLEDGED_ENDS.values())}
        if holder:
            await async_wait_until(lambda: len(_failed(outgoing)) == len(told), timeout=20, what='the reports')
        else:
            await send('1700000000.006300', 'D-c', 'after them')   # what the gateway wrote before this ACK is in
            await async_wait_until(lambda: len(_acked(outgoing)) == 2, timeout=20, what='the last ACK')
        assert dict(_failed(outgoing)) == (told if holder else {})
        assert (len(_failed(outgoing)), len(send.links), set(tries.values())) == (len(told) if holder else 0, 1, {1})


@pytest.mark.asyncio
async def test_a_holder_is_told_of_a_frame_no_handler_took_and_of_one_given_up_on(tmp_path, monkeypatch):
    """The fifth reader's H4, the exits before admission: a frame that comes when no handler is set, and one
    whose adapter is not registered in time. The second drops the link too, after its report is written."""
    _behind_a_holder(monkeypatch)
    async with _gateway(tmp_path, 'relay-holder-exits', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        transport = adapter._transport
        handler = transport._inbound
        transport.set_inbound_handler(None)
        await send('1700000000.008000', 'D-n', 'no handler')
        await async_wait_until(lambda: _failed(outgoing), timeout=20, what='the report')
        assert _failed(outgoing) == [('buf-1700000000.008000', 'no inbound handler is set')]

        transport.set_inbound_handler(handler)
        send.owed.clear()
        outgoing.clear()
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')
        del runner.adapters[Platform.RELAY]
        await send('1700000000.008100', 'D-u', 'unregistered')
        await async_wait_until(lambda: len(send.links) > 1, timeout=20, what='the link dialled again')
        (buffer_id, said), = _failed(outgoing)[:1]
        assert buffer_id == 'buf-1700000000.008100'
        assert said.startswith('RedeliveryNeeded: the relay adapter was not registered')
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: executed == ['unregistered'], timeout=20, what='its turn')


@pytest.mark.asyncio
async def test_a_failure_that_ends_after_its_link_went_is_not_reported_on_the_next(tmp_path, monkeypatch):
    """The fifth reader's H1: the holder has offered the frame again on the new link by the time the first try
    fails. A report now would be counted against the offer being admitted: at the fifth such the holder set down,
    and paged "Nobody read it" for, a message that ran."""
    from gateway.platforms import webhook_ingress
    _behind_a_holder(monkeypatch)
    async with _gateway(tmp_path, 'relay-late-report', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        real, tries, gates = webhook_ingress.admit_producer, [], [asyncio.Event(), asyncio.Event()]

        async def admit(adapter, event):
            tries.append(event.text)
            mine = len(tries)
            await gates[mine - 1].wait()
            if mine == 1:
                raise RuntimeError('the store was locked')
            return await real(adapter, event)
        monkeypatch.setattr(webhook_ingress, 'admit_producer', admit)
        await send('1700000000.009000', 'D-late', 'kept')
        await async_wait_until(lambda: len(tries) == 1, timeout=10, what='the first try')
        await send.links[-1].close()
        await async_wait_until(lambda: len(send.links) == 2, timeout=20, what='the next link')
        await async_wait_until(lambda: len(adapter._admission_lanes) == 1 and len(adapter._background_tasks) >= 2,
                               timeout=20, what='the frame given again waits behind the first try')
        gates[0].set()
        await async_wait_until(lambda: len(tries) == 2, timeout=20, what='the try of the frame given again')
        gates[1].set()
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.009000'], timeout=20, what='its ACK')
        await async_wait_until(lambda: executed == ['kept'], timeout=20, what='its turn')
        assert _failed(outgoing) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('text, failing', [('with a file', '_localize_inbound_media'), ('/help', 'handle_message')])
async def test_behind_a_holder_a_frame_whose_handler_raised_is_reported_and_handled_when_it_comes_again(
        tmp_path, monkeypatch, text, failing):
    """Through the adapter's own wiring and the transport's reader: the handler raises before admission (the
    frame's media cannot be fetched) or in a slash command. The holder is told, the frame stays unacknowledged,
    and when it comes again it is handled, not dropped as seen and acknowledged for a holder to forget."""
    _behind_a_holder(monkeypatch)
    async with _gateway(tmp_path, 'relay-reader-part', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        _stub_model(runner, monkeypatch)
        working, raising, handled = getattr(adapter, failing), [OSError('no room')], []

        async def once(event):
            if raising:
                raise raising.pop()
            handled.append(event.text)
            return await working(event)
        monkeypatch.setattr(adapter, failing, once)
        await send('1700000000.009500', 'D-m', text)
        await async_wait_until(lambda: _failed(outgoing), timeout=20, what='the report')
        assert _failed(outgoing) == [('buf-1700000000.009500', 'OSError: no room')]
        assert (_acked(outgoing), handled) == ([], [])
        await send.links[-1].close()
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.009500'], timeout=20, what='its ACK')
        assert handled == [text]


@pytest.mark.asyncio
@pytest.mark.parametrize('holder', [True, False], ids=['holder', 'ordinary'])
async def test_behind_a_holder_a_frame_that_cannot_be_decoded_stops_ending_the_link_at_the_third_dial(
        tmp_path, monkeypatch, holder):
    """The fifth reader's H5: such a frame ends the reader, the link is dialled again, the connector gives the
    frame again, without end. Behind a holder the third dial on it keeps its reader and reports a failed offer, as
    does every dial after it, and the messages behind the frame are read. Any other connector: as on main."""
    if holder:
        _behind_a_holder(monkeypatch)
    async with _gateway(tmp_path, 'relay-undecodable', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        bad = json.dumps({'type': 'inbound', 'bufferId': 'buf-bad', 'event': {
            'text': 'x', 'message_id': '1', 'source': ['not', 'a', 'source']}}) + '\n'
        send.owed['buf-bad'] = bad
        await send.links[-1].send(bad)
        if not holder:
            await async_wait_until(lambda: len(send.links) >= 6, timeout=30, what='dial after dial')
            assert _failed(outgoing) == []
            del send.owed['buf-bad']
            return
        await async_wait_until(lambda: _failed(outgoing), timeout=30, what='the report')
        await send('1700000000.009900', 'D-after', 'behind it')
        await async_wait_until(lambda: executed == ['behind it'], timeout=20, what='the turn of the one behind it')
        (buffer_id, said), = _failed(outgoing)
        assert (buffer_id, len(send.links)) == ('buf-bad', 3) and said
        await send.links[-1].close()                                # a fourth dial: reported at once
        await async_wait_until(lambda: len(_failed(outgoing)) == 2, timeout=20, what='the next report')
        assert len(send.links) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize('link_goes', ['before its claim', 'after its claim', 'before its claim, back at the refusal'])
async def test_a_turn_that_starts_while_the_link_is_down_waits_for_the_next_link(tmp_path, monkeypatch, link_goes):
    """The fifth reader's H3: a message stored and acknowledged behind a running turn. When its own turn started
    between two links the start was refused (``permission_denied``: no link to ask who the connector is), the
    row ended failed, and the connector, which has its ACK, never gave it again. Prism 5055ba05c646: also when the
    next link is ready by the time the refusal is looked at."""
    from gateway import session_finite
    async with _gateway(tmp_path, 'relay-start-linkless', reconnect=True) as (runner, authority, send, outgoing, adapter):
        running, finish, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow(_event):
            running.set()
            await finish.wait()
            execution_result.get()['result'] = {'final_response': 'reply first', 'messages': []}
            return 'reply first'
        executed = _stub_model(runner, monkeypatch, {'first': slow})
        transport = adapter._transport
        wait_platform_ready, execute = transport.wait_platform_ready, session_finite.execute_finite_admission

        async def wait_for_link(*args):
            waiting.set()
            await wait_platform_ready(*args)
        monkeypatch.setattr(transport, 'wait_platform_ready', wait_for_link)

        async def link_goes_down():
            send.described.clear()
            transport._outbound_timeout_s = 0.05  # the first turn's reply gives up on this link, so the second is due
            old = transport._ws
            await send.links[-1].close()
            await async_wait_until(lambda: transport._ws not in (None, old), timeout=10, what='the next link, not ready')

        async def execute_claimed(*args):
            if executed and link_goes == 'after its claim':
                await link_goes_down()
            return await execute(*args)
        monkeypatch.setattr(session_finite, 'execute_finite_admission', execute_claimed)
        claim, refused = authority._claim_next, []

        async def claim_next(*args):
            try:
                return await claim(*args)
            except AuthorityRefusal as exc:
                refused.append(exc.reason)
                if link_goes == 'before its claim, back at the refusal':
                    send.described.set()
                    await async_wait_until(lambda: transport.is_platform_ready('slack'), timeout=10, what='the next link')
                raise
        monkeypatch.setattr(authority, '_claim_next', claim_next)
        await send('1700000000.010000', 'D-q', 'first')
        await asyncio.wait_for(running.wait(), timeout=20)
        # In the first message's thread, so in its session: a new top-level message would run beside it.
        await send('1700000000.010100', 'D-q', 'second', thread_id='1700000000.010000')
        await async_wait_until(lambda: 'buf-1700000000.010100' in _acked(outgoing), timeout=20, what='its ACK')
        if link_goes != 'after its claim':
            await link_goes_down()
        assert not waiting.is_set()
        finish.set()
        if link_goes != 'before its claim, back at the refusal':
            await asyncio.wait_for(waiting.wait(), timeout=20)  # its turn is due, and waits
            assert executed == ['first']
            send.described.set()
        await async_wait_until(lambda: executed == ['first', 'second'], timeout=20, what='the second turn')
        assert refused == ([] if link_goes == 'after its claim' else ['permission_denied'])


@pytest.mark.asyncio
@pytest.mark.parametrize('link_goes', ['before its claim', 'after its claim'])
async def test_a_turn_due_while_the_link_stays_down_runs_when_it_is_back_however_long(tmp_path, monkeypatch, link_goes):
    """The sixth reader's g: the wait above ended after ``RELAY_LINK_WAIT_S`` and the turn then failed for good
    (7 of 120 in four outages; a holder restart alone kept the link down 18.5 s). The connector has the row's
    ACK, so nothing gives it again: the turn waits as long as its transport may still get a link."""
    from gateway import session_finite, session_ingress_context
    monkeypatch.setattr(session_ingress_context, 'RELAY_LINK_WAIT_S', 0.05)
    async with _gateway(tmp_path, 'relay-start-long-outage', reconnect=True) as (runner, authority, send, outgoing, adapter):
        running, finish = asyncio.Event(), asyncio.Event()

        async def slow(_event):
            running.set()
            await finish.wait()
            execution_result.get()['result'] = {'final_response': 'reply first', 'messages': []}
            return 'reply first'
        executed = _stub_model(runner, monkeypatch, {'first': slow})
        transport = adapter._transport
        wait_platform_ready, execute, waits = transport.wait_platform_ready, session_finite.execute_finite_admission, []

        async def wait_for_link(*args):
            waits.append(args)
            await wait_platform_ready(*args)
        monkeypatch.setattr(transport, 'wait_platform_ready', wait_for_link)

        async def link_goes_down():
            send.described.clear()
            transport._outbound_timeout_s = 0.05
            old = transport._ws
            await send.links[-1].close()
            await async_wait_until(lambda: transport._ws not in (None, old), timeout=10, what='the next link, not ready')

        async def execute_claimed(*args):
            if executed and link_goes == 'after its claim':
                await link_goes_down()
            return await execute(*args)
        monkeypatch.setattr(session_finite, 'execute_finite_admission', execute_claimed)
        await send('1700000000.020000', 'D-long', 'first')
        await asyncio.wait_for(running.wait(), timeout=20)
        await send('1700000000.020100', 'D-long', 'second', thread_id='1700000000.020000')
        await async_wait_until(lambda: 'buf-1700000000.020100' in _acked(outgoing), timeout=20, what='its ACK')
        if link_goes != 'after its claim':
            await link_goes_down()
        finish.set()
        await async_wait_until(lambda: len(waits) >= 4, timeout=20, what='four waits run out with no link')
        assert executed == ['first']
        send.described.set()
        await async_wait_until(lambda: executed == ['first', 'second'], timeout=20, what='the second turn')


@pytest.mark.asyncio
@pytest.mark.parametrize('link_goes', ['before its claim', 'after its claim'])
@pytest.mark.parametrize('ends', ['the gateway stops', 'the bound passes'])
async def test_the_wait_for_a_link_ends_at_a_stop_and_at_its_bound_and_the_turn_stays_queued(
        tmp_path, monkeypatch, ends, link_goes):
    """The reader of PR 2381, A4: the wait above had no end, and a gateway told to stop while a turn waited took
    46 and 49 s to stop (base: 1 s). A stop ends the wait within ``_STOP_CHECK_S``; a link that stays away ends
    it after ``RELAY_LINK_MAX_WAIT_S``. Prism c182797515e6 and b2da3ef24668: the end of the wait is not the end
    of the turn. The connector has its ACK and never gives it again, so the row stays queued (a claim whose turn
    had not started goes back to the queue, and execution is never entered without a link), and it runs once at
    the next link, with no new message to wake it."""
    from gateway import session_finite, session_ingress_context
    from gateway.session_ingress import resume_paused_drains
    from gateway.session_persistence import authority_persistence
    monkeypatch.setattr(session_ingress_context, '_STOP_CHECK_S', 0.05)
    if ends == 'the bound passes':
        monkeypatch.setattr(session_ingress_context, 'RELAY_LINK_MAX_WAIT_S', 0.3)
    async with _gateway(tmp_path, 'relay-wait-ends', reconnect=True) as (runner, authority, send, outgoing, adapter):
        running, finish = asyncio.Event(), asyncio.Event()

        async def slow(_event):
            running.set()
            await finish.wait()
            execution_result.get()['result'] = {'final_response': 'reply first', 'messages': []}
            return 'reply first'
        executed = _stub_model(runner, monkeypatch, {'first': slow})
        transport = adapter._transport
        wait_platform_ready, execute, waits = transport.wait_platform_ready, session_finite.execute_finite_admission, []

        async def wait_for_link(*args):
            waits.append(args)
            await wait_platform_ready(*args)
        monkeypatch.setattr(transport, 'wait_platform_ready', wait_for_link)

        async def link_goes_down():
            send.described.clear()
            transport._outbound_timeout_s = 0.05
            old = transport._ws
            await send.links[-1].close()
            await async_wait_until(lambda: transport._ws not in (None, old), timeout=10, what='the next link, not ready')

        async def execute_claimed(*args):
            if executed and link_goes == 'after its claim' and not waits:
                await link_goes_down()
            return await execute(*args)
        monkeypatch.setattr(session_finite, 'execute_finite_admission', execute_claimed)
        await send('1700000000.030000', 'D-end', 'first')
        await asyncio.wait_for(running.wait(), timeout=20)
        await send('1700000000.030100', 'D-end', 'second', thread_id='1700000000.030000')
        await async_wait_until(lambda: 'buf-1700000000.030100' in _acked(outgoing), timeout=20, what='its ACK')
        if link_goes != 'after its claim':
            await link_goes_down()
        finish.set()
        await async_wait_until(lambda: len(waits) >= 2, timeout=20, what='the second turn waits for its link')
        if ends == 'the gateway stops':
            monkeypatch.setattr(runner, '_draining', True)

        def second():
            return [row.status for row in authority_persistence(authority).admissions.list(
                session_id=next(iter(authority.sessions))) if row.status != 'terminal']

        async def waits_no_more():
            seen = len(waits)
            await asyncio.sleep(0.3)  # the bound, and a stop check, several times over
            return len(waits) == seen
        await async_wait_until(waits_no_more, timeout=10, what='the end of the wait')
        assert executed == ['first'] and second() == ['queued']
        if ends == 'the gateway stops':  # as a start after the stop finds it
            monkeypatch.setattr(runner, '_draining', False)
            resume_paused_drains(runner)
        send.described.set()
        await async_wait_until(lambda: executed == ['first', 'second'], timeout=20, what='the second turn, at the next link')
        await async_wait_until(lambda: second() == [], timeout=20, what='its settlement')
        assert executed == ['first', 'second']


@pytest.mark.asyncio
async def test_a_buffered_frame_handled_with_no_socket_reaches_the_handler():
    """The fifth reader's D4: a transport with no socket has dropped no link, so the frame is not one of a link
    being dropped. It was dropped with no word; main calls the handler."""
    from gateway.relay.ws_transport import WebSocketRelayTransport
    transport = WebSocketRelayTransport('ws://127.0.0.1:1/relay', 'slack', 'fixture-bot', gateway_id='fixture-gateway',
                                        upgrade_secret='fixture-secret')
    handled = []

    async def handler(event):
        handled.append(event.text)
    transport.set_inbound_handler(handler)
    for buffer_id in (None, 'buf-1'):
        frame = {'type': 'inbound', 'event': {'text': str(buffer_id), 'message_id': '1',
                                              'source': {'platform': 'slack', 'chat_id': 'D1'}}}
        await transport._on_inbound(frame | ({'bufferId': buffer_id} if buffer_id else {}))
    assert handled == ['None', 'buf-1']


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
async def test_a_frame_that_cannot_come_again_waits_for_the_registration_as_long_as_it_takes(
        tmp_path, monkeypatch, caplog):
    """The fifth reader's D1: a frame with no bufferId names no link and cannot come again. Given up on after the
    wait a buffered frame gets, it was lost; main waits for the adapter and runs it. It does not drop the link."""
    async with _gateway(tmp_path, 'relay-live-frame', reconnect=True) as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        monkeypatch.setenv('HERMES_GATEWAY_PLATFORM_CONNECT_TIMEOUT', '0.01')   # a buffered frame's wait: 0.2 s
        del runner.adapters[Platform.RELAY]
        await send('1700000000.000850', 'D9', 'not buffered', buffered=False)
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the delivery waits')
        waiting, = adapter._admission_lanes.values()
        assert not (await asyncio.wait([waiting], timeout=1.5))[0]
        runner.adapters[Platform.RELAY] = adapter
        await async_wait_until(lambda: executed == ['not buffered'], timeout=20, what='its turn')
        assert len(send.links) == 1 and 'that came with no bufferId' not in caplog.text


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


def _answering_commands(adapter, monkeypatch, gates=None):
    """A slash command answers its chat and waits for the answer's result, as one does while another command of its
    chat still runs. Returns the commands in the order they ended; *gates* holds one back before its answer."""
    handled, messages = [], adapter.handle_message

    async def handle(event):
        if not event.get_command():
            return await messages(event)
        if event.text in (gates or {}):
            await gates[event.text].wait()
        sent = await adapter.send(event.source.chat_id, 'answer to ' + event.text)
        handled.append((event.text, sent.success))
    monkeypatch.setattr(adapter, 'handle_message', handle)
    return handled


@pytest.mark.asyncio
async def test_a_command_that_waits_for_its_answers_result_does_not_stop_the_reader(tmp_path, monkeypatch):
    """Handled on the socket reader, the command waited for a result only that reader could read: behind a holder the
    gateway read nothing for 240 s, for any chat."""
    async with _gateway(tmp_path, 'relay-command-reader') as (runner, _authority, send, outgoing, adapter):
        executed, handled = _stub_model(runner, monkeypatch), _answering_commands(adapter, monkeypatch)
        await send('1700000000.000510', 'D5', '/help')
        await send('1700000000.000520', 'D5', '/status')
        await send('1700000000.000530', 'D6', 'another chat')
        await async_wait_until(lambda: executed == ['another chat'] and len(handled) == 2, timeout=10, what='all three')
        assert handled == [('/help', True), ('/status', True)]
        await async_wait_until(lambda: len(_acked(outgoing)) == 3, timeout=10, what='the ACKs')


@pytest.mark.asyncio
async def test_commands_and_messages_of_a_chat_keep_their_order_and_stop_goes_first(tmp_path, monkeypatch):
    """/stop waits neither for a message still being taken in (a slow plugin hook) nor for a command."""
    from gateway.platforms import webhook_ingress
    real, gates = webhook_ingress.admit_producer, {text: asyncio.Event() for text in ('before them', '/help')}

    async def admit(to, event):
        if event.text in gates:
            await gates[event.text].wait()
        return await real(to, event)
    monkeypatch.setattr(webhook_ingress, 'admit_producer', admit)
    async with _gateway(tmp_path, 'relay-command-order') as (runner, _authority, send, outgoing, adapter):
        executed, handled = _stub_model(runner, monkeypatch), _answering_commands(adapter, monkeypatch, gates)
        for n, text in enumerate(('before them', '/help', '/stop now', '/status', 'after them')):
            await send(f'1700000000.0006{n}0', 'D5', text)
        await async_wait_until(lambda: handled == [('/stop now', True)], timeout=10, what='/stop, ahead of both')
        await async_wait_until(lambda: _acked(outgoing) == ['buf-1700000000.000620'], timeout=10, what='its ACK')
        await send('1700000000.000650', 'D6', 'another chat')
        await async_wait_until(lambda: executed == ['another chat'], timeout=10, what='the other chat')
        gates['before them'].set()
        await async_wait_until(lambda: 'before them' in executed, timeout=10, what='the message before the commands')
        assert [text for text, _ in handled] == ['/stop now']
        gates['/help'].set()
        await async_wait_until(lambda: 'after them' in executed, timeout=10, what='the message behind the commands')
        assert [text for text, _ in handled] == ['/stop now', '/help', '/status']


@pytest.mark.asyncio
async def test_a_message_sent_after_stop_waits_for_the_stop(tmp_path, monkeypatch):
    """Else it is admitted first, and the stop it was sent after ends it."""
    gates = {'/stop': asyncio.Event()}
    async with _gateway(tmp_path, 'relay-after-stop') as (runner, _authority, send, _outgoing, adapter):
        executed, handled = _stub_model(runner, monkeypatch), _answering_commands(adapter, monkeypatch, gates)
        await send('1700000000.000710', 'D5', '/stop')
        await send('1700000000.000720', 'D5', 'after it')
        await send('1700000000.000730', 'D6', 'another chat')
        await async_wait_until(lambda: executed == ['another chat'], timeout=10, what='the other chat')
        gates['/stop'].set()
        await async_wait_until(lambda: executed == ['another chat', 'after it'], timeout=10, what='the one after it')
        assert handled == [('/stop', True)]


@pytest.mark.asyncio
async def test_a_command_that_hangs_holds_its_chat_no_longer_than_an_admission_may(tmp_path, monkeypatch):
    monkeypatch.setattr('gateway.relay.inbound_admission.ADMIT_WAIT_S', 0.3)
    async with _gateway(tmp_path, 'relay-command-hangs') as (runner, _authority, send, outgoing, adapter):
        executed = _stub_model(runner, monkeypatch)
        _answering_commands(adapter, monkeypatch, {'/help': asyncio.Event()})
        await send('1700000000.000810', 'D5', '/help')
        await send('1700000000.000820', 'D5', 'behind it')
        await async_wait_until(lambda: executed == ['behind it'], timeout=10, what='the message behind it')
        assert 'buf-1700000000.000810' not in _acked(outgoing)


@pytest.mark.asyncio
async def test_a_command_ended_before_its_turn_is_handled_when_it_comes_again(tmp_path, monkeypatch):
    """Cancelled while it waited for its turn, it was not handled: its frame, given again, is no duplicate."""
    async with _gateway(tmp_path, 'relay-command-again') as (runner, _authority, send, outgoing, adapter):
        _stub_model(runner, monkeypatch)
        gate = asyncio.Event()
        handled = _answering_commands(adapter, monkeypatch, {'/help': gate})
        await send('1700000000.000910', 'D5', '/help')
        await async_wait_until(lambda: adapter._admission_lanes, timeout=10, what='the first')
        before = set(adapter._background_tasks)
        await send('1700000000.000920', 'D5', '/status')
        await async_wait_until(lambda: len(adapter._background_tasks) > len(before), timeout=10, what='the second')
        for task in adapter._background_tasks - before:
            task.cancel()
        await async_wait_until(lambda: adapter._background_tasks <= before, timeout=10, what='its end')
        gate.set()
        await send('1700000000.000920', 'D5', '/status')
        await async_wait_until(lambda: [text for text, _ in handled] == ['/help', '/status'], timeout=10, what='both')
        await async_wait_until(lambda: len(_acked(outgoing)) == 2, timeout=10, what='both ACKs')


@pytest.mark.asyncio
async def test_a_command_given_again_while_it_waits_is_acknowledged_when_it_was_handled(tmp_path, monkeypatch):
    """The link goes while the command waits for its turn, and the connector gives it again on the next. Acknowledged
    there as a repeat, it was lost when the gateway stopped before its turn: the connector had forgotten it."""
    async with _gateway(tmp_path, 'relay-command-replay', reconnect=True) as (runner, _a, send, outgoing, adapter):
        _stub_model(runner, monkeypatch)
        gate = asyncio.Event()
        handled = _answering_commands(adapter, monkeypatch, {'/help': gate})
        await send('1700000000.000930', 'D5', '/help')
        await send('1700000000.000940', 'D5', '/status')
        await async_wait_until(lambda: len(adapter._seen_inbound) == 2, timeout=10, what='both')
        await send.links[-1].close()
        await async_wait_until(lambda: len(send.links) == 2, timeout=10, what='the next link')
        await send('1700000000.000950', 'D6', '/help me')  # read after the repeats, so they were read too
        await async_wait_until(lambda: 'buf-1700000000.000950' in _acked(outgoing), timeout=10, what='the marker')
        assert _acked(outgoing) == ['buf-1700000000.000950'] and len(send.owed) == 2
        gate.set()
        await async_wait_until(lambda: not send.owed, timeout=10, what='the ACKs of both')
        assert [text for text, _ in handled] == ['/help me', '/help', '/status']


@pytest.mark.asyncio
async def test_a_waiting_command_runs_once_however_many_newer_ones_came_before_it_is_given_again(tmp_path, monkeypatch):
    """Prism a29c25fbdc9e: 512 newer commands pushed its key out of the memory of what was seen, and the same frame on
    the next link started it a second time. The same after it ran: its ACK can be lost with the link."""
    async with _gateway(tmp_path, 'relay-command-many') as (runner, _authority, send, outgoing, adapter):
        _stub_model(runner, monkeypatch)
        monkeypatch.setattr(adapter, '_SEEN_INBOUND_MAX', 8)
        gate = asyncio.Event()
        handled = _answering_commands(adapter, monkeypatch, {'/help': gate})

        async def newer(start):
            for n in range(start, start + 10):
                await send(f'1700000000.01{n:04d}', 'D6', f'/status {n}')
            await async_wait_until(lambda: len(handled) >= start + 10 - 1000, timeout=10, what='the newer ones')
        await send('1700000000.000955', 'D5', '/help')
        await newer(1000)
        await send('1700000000.000955', 'D5', '/help')
        await send('1700000000.000956', 'D7', '/status last')  # read after the repeat
        await async_wait_until(lambda: ('/status last', True) in handled, timeout=10, what='the marker')
        gate.set()
        await async_wait_until(lambda: _acked(outgoing).count('buf-1700000000.000955') == 2, timeout=10, what='its ACKs')
        await send('1700000000.000955', 'D5', '/help')
        await async_wait_until(lambda: _acked(outgoing).count('buf-1700000000.000955') == 3, timeout=10, what='a third')
        assert [text for text, _ in handled].count('/help') == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('ends, text, message_id', [
    ('runs', '/once', '1700000000.002010'), ('cancelled', '/once', '1700000000.002010'),
    ('runs', 'Approve', '1700000000.002010'), ('cancelled', 'Approve', '1700000000.002010'), ('runs', '/once', None)])
async def test_an_approved_new_does_not_stop_the_reader_and_keeps_its_place(
        tmp_path, monkeypatch, ends, text, message_id):
    """Prism 2646ab891755: the press on /new's card ran the reset on the socket reader. Every other chat waited for it,
    and a send inside it waited for a result only that reader could read. dd4df62de2a4: a press whose text is no slash
    command was acknowledged, and the same press given again too, while the reset still waited.
    49772ad657f6: a press from a Discord holder has no message id."""
    from approval import slash_confirm
    async with _gateway(tmp_path, 'relay-confirm') as (runner, _authority, send, outgoing, adapter):
        executed, gate, began, sent = _stub_model(runner, monkeypatch), asyncio.Event(), asyncio.Event(), []

        async def reset(_choice):
            began.set()
            await gate.wait()
            sent.append((await adapter.send('D5', 'reset')).success)
            return 'a new conversation'
        slash_confirm.register('the session', 'confirm', 'new', reset)
        prompt_id = adapter._mint_prompt('slash_confirm', {
            'session_key': 'the session', 'confirm_id': 'confirm', 'chat_id': 'D5'}, timeout_s=60)

        async def press():
            await send.links[-1].send(json.dumps({'type': 'inbound', 'bufferId': 'buf-press', 'event': {
                'text': text, 'message_id': message_id,
                'source': {'platform': 'slack', 'chat_type': 'dm', 'chat_id': 'D5', 'user_id': 'U-D5'},
                'prompt_response': {'prompt_id': prompt_id, 'option_id': 'once'}}}) + '\n')
        if ends == 'cancelled':  # before its turn: it was not answered, and comes again
            ahead = adapter._admission_lanes[('slack', 'D5')] = asyncio.create_task(asyncio.Event().wait())
            await press()
            await async_wait_until(lambda: adapter._admission_lanes.commands, timeout=10, what='the press')
            for task in adapter._admission_lanes.commands.values():
                task.cancel()
            await async_wait_until(lambda: not adapter._admission_lanes.commands, timeout=10, what='its end')
            ahead.cancel()
            assert prompt_id in adapter._pending_prompts and 'buf-press' not in _acked(outgoing)
        await press()
        await asyncio.wait_for(began.wait(), 10)
        await press()  # the connector gives it again on its next link
        await send('1700000000.002020', 'D5', 'behind it')
        await send('1700000000.002030', 'D6', 'another chat')
        await async_wait_until(lambda: executed == ['another chat'], timeout=10, what='the other chat')
        assert 'buf-press' not in _acked(outgoing)
        gate.set()
        await async_wait_until(lambda: executed == ['another chat', 'behind it'], timeout=10, what='the one behind it')
        await async_wait_until(lambda: _acked(outgoing).count('buf-press') == 2, timeout=10, what='its ACKs')
        assert sent == [True]


@pytest.mark.asyncio
async def test_a_forwarded_discord_command_does_not_stop_the_reader(tmp_path, monkeypatch):
    """Prism a5fb8f6a9558: a slash command that comes as a forwarded interaction was handled on the socket reader, and
    its answer waited there for a result only that reader could read: 30 s for each send."""
    import base64
    from gateway.relay import admitted_authors
    monkeypatch.setattr(admitted_authors, 'interaction_admitted', lambda *_args, **_kwargs: True)
    async with _gateway(tmp_path, 'relay-forwarded') as (runner, _authority, send, _outgoing, adapter):
        executed, handled = _stub_model(runner, monkeypatch), _answering_commands(adapter, monkeypatch)
        body = {'id': 'i1', 'type': 2, 'channel_id': 'D5', 'guild_id': 'g1', 'data': {'name': 'help'},
                'member': {'user': {'id': 'u1', 'username': 'ben'}}}
        await send.links[-1].send(json.dumps({'type': 'passthrough_forward', 'forward': {
            'platform': 'discord', 'botId': 'app', 'method': 'POST', 'path': '/interactions', 'headers': [],
            'bodyB64': base64.b64encode(json.dumps(body).encode()).decode()}}) + '\n')
        await send('1700000000.002110', 'D6', 'another chat')
        await async_wait_until(lambda: executed == ['another chat'] and handled, timeout=10, what='both')
        assert [text for text, _ in handled] == ['/help']


@pytest.mark.asyncio
async def test_a_message_sent_after_new_goes_to_the_new_conversation(tmp_path, monkeypatch):
    """In an idle chat ``handle_message`` only starts /new: the message behind it was committed to the old one."""
    from gateway.session_persistence import authority_persistence
    async with _gateway(tmp_path, 'relay-after-new') as (runner, authority, send, outgoing, _adapter):
        executed, gate, cleaning = _stub_model(runner, monkeypatch), asyncio.Event(), asyncio.Event()
        await send('1700000000.000960', 'D5', 'before', thread_id='1700000000.000960')
        await async_wait_until(lambda: executed == ['before'] and len(_acked(outgoing)) == 1, timeout=10, what='a turn')
        old, = authority.sessions

        async def cleanup(_session_key):
            cleaning.set()
            await gate.wait()
        monkeypatch.setattr(runner, '_cleanup_old_agent_for_reset', cleanup)
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        await send('1700000000.000970', 'D5', '/new', thread_id='1700000000.000960')
        await asyncio.wait_for(cleaning.wait(), 10)
        await send('1700000000.000980', 'D5', 'after', thread_id='1700000000.000960')
        await send('1700000000.000990', 'D6', 'another chat')
        await async_wait_until(lambda: 'another chat' in executed, timeout=10, what='the other chat')
        gate.set()
        await async_wait_until(lambda: 'after' in executed, timeout=10, what='the message after it')
        admissions = authority_persistence(authority).admissions
        assert not [row for row in admissions.list(session_id=old, pending_only=False) if row.request_id == '1700000000.000980']


@pytest.mark.asyncio
async def test_a_message_sent_after_resume_goes_to_the_resumed_conversation(tmp_path, monkeypatch):
    """As after /new: admitted while an idle chat's /resume still looked for its target, it went to the old one."""
    from gateway.session_persistence import authority_persistence
    async with _gateway(tmp_path, 'relay-after-resume') as (runner, authority, send, outgoing, adapter):
        executed, gate, switching = _stub_model(runner, monkeypatch), asyncio.Event(), asyncio.Event()
        thread = {'thread_id': '1700000000.001010'}
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        await send('1700000000.001010', 'D5', 'first', **thread)
        await async_wait_until(lambda: executed == ['first'] and len(_acked(outgoing)) == 1, timeout=10, what='a turn')
        first, = authority.sessions
        await send('1700000000.001020', 'D5', '/new', **thread)
        await send('1700000000.001030', 'D5', 'second', **thread)
        await async_wait_until(lambda: 'second' in executed and len(_acked(outgoing)) == 3, timeout=10, what='/new')
        second, = set(authority.sessions) - {first}
        switch = runner.session_store.switch_session

        async def held(*args, **kwargs):
            switching.set()
            await gate.wait()
            return await asyncio.to_thread(switch, *args, **kwargs)
        monkeypatch.setattr(runner.async_session_store, 'switch_session', held, raising=False)
        # a turn is acknowledged when it starts, and a busy chat refuses /resume
        await async_wait_until(lambda: not adapter._active_sessions and not any(
            s.task and not s.task.done() for s in authority.sessions.values()), timeout=10, what='the turn of second to end')
        await send('1700000000.001040', 'D5', '/resume ' + first, **thread)
        await asyncio.wait_for(switching.wait(), 10)
        await send('1700000000.001050', 'D5', 'after', **thread)
        await send('1700000000.001060', 'D6', 'another chat')
        await async_wait_until(lambda: 'another chat' in executed, timeout=10, what='the other chat')
        gate.set()
        await async_wait_until(lambda: 'after' in executed, timeout=10, what='the message after it')
        admissions = authority_persistence(authority).admissions
        assert [sid for sid in (first, second) for row in admissions.list(session_id=sid, pending_only=False)
                if row.request_id == '1700000000.001050'] == [first]


@pytest.mark.asyncio
@pytest.mark.parametrize('stopped', [False, True], ids=['it ends', 'the gateway stops'])
async def test_new_in_an_idle_chat_is_acknowledged_when_the_reset_is_done(tmp_path, monkeypatch, stopped):
    """Acknowledged when it was only started, a /new that a gateway stop cut was lost: the connector had forgotten it."""
    async with _gateway(tmp_path, 'relay-new-ack') as (runner, _authority, send, outgoing, adapter):
        _stub_model(runner, monkeypatch)
        gate, cleaning = asyncio.Event(), asyncio.Event()

        async def cleanup(_session_key):
            cleaning.set()
            await gate.wait()
        monkeypatch.setattr(runner, '_cleanup_old_agent_for_reset', cleanup)
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        await send('1700000000.001110', 'D5', '/new')
        await asyncio.wait_for(cleaning.wait(), 10)
        await send('1700000000.001120', 'D6', 'another chat')
        await async_wait_until(lambda: 'buf-1700000000.001120' in _acked(outgoing), timeout=10, what='the marker')
        assert _acked(outgoing) == ['buf-1700000000.001120']
        if stopped:
            await adapter.cancel_background_tasks()
            await send('1700000000.001130', 'D7', 'a marker')
            await async_wait_until(lambda: 'buf-1700000000.001130' in _acked(outgoing), timeout=10, what='the marker')
            assert 'buf-1700000000.001110' not in _acked(outgoing)
        else:
            gate.set()
            await async_wait_until(lambda: 'buf-1700000000.001110' in _acked(outgoing), timeout=10, what='its ACK')


@pytest.mark.asyncio
@pytest.mark.parametrize('in_process', [False, True], ids=['the durable queue', 'the in-process queue'])
@pytest.mark.parametrize('ahead, command', [
    ('/new', '/probeskill go'), ('slow', '/probeskill go'), ('/new', '/plan go'), ('/new', '/queue do it')])
async def test_stop_ends_a_command_whose_turn_still_waits_behind_what_runs(
        tmp_path, monkeypatch, ahead, command, in_process):
    """/stop passes the commands that wait for their turn. A skill command's model turn then ran after the /stop."""
    from hermes_constants import get_hermes_home
    from gateway.platforms import webhook_ingress
    skill = get_hermes_home() / 'skills' / 'probeskill'
    skill.mkdir(parents=True)
    (skill / 'SKILL.md').write_text('---\nname: probeskill\ndescription: A probe.\n---\nDo the probe.\n')
    gate, held, real = asyncio.Event(), asyncio.Event(), webhook_ingress.admit_producer

    async def hold(*_args):
        held.set()
        await gate.wait()

    async def admit(to, event):
        if event.text == 'slow':
            await hold()
        return await real(to, event)
    monkeypatch.setattr(webhook_ingress, 'admit_producer', admit)
    async with _gateway(tmp_path, 'relay-stop-skill') as (runner, _authority, send, outgoing, adapter):
        runner.chat_queue_in_process = in_process
        executed, thread = [], {'thread_id': '1700000000.001200'}

        async def turn(event, *_args, **_kwargs):
            executed.append(event.text)
            return 'done'
        monkeypatch.setattr(runner, '_handle_message_with_agent', turn)
        monkeypatch.setattr(runner, '_cleanup_old_agent_for_reset', hold)
        monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
        await send('1700000000.001210', 'D5', ahead, **thread)
        await asyncio.wait_for(held.wait(), 10)
        await send('1700000000.001220', 'D5', command, **thread)
        await send('1700000000.001230', 'D5', '/help', **thread)
        await send('1700000000.001240', 'D5', '/stop', **thread)
        await async_wait_until(lambda: 'buf-1700000000.001240' in _acked(outgoing), timeout=10, what='the stop')
        gate.set()
        await send('1700000000.001250', 'D5', '/probeskill again', **thread)
        await async_wait_until(lambda: len(_acked(outgoing)) == 5 and executed, timeout=20, what='all five')
        await async_wait_until(lambda: not adapter._session_tasks, timeout=10, what='the end of all work')
        assert len(executed) == 1 and 'again' in executed[0], executed
        assert any('/status' in a.get('content', '') for a in _actions(outgoing)), 'the /help before it is answered'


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



def _hooked(monkeypatch, hook):
    from hermes_cli.plugins import get_plugin_manager
    manager = get_plugin_manager()
    monkeypatch.setattr(manager, '_discovered', True)
    monkeypatch.setitem(manager._hooks, 'pre_gateway_dispatch', [hook])


def _given_up_lines(outgoing):
    from gateway.relay.inbound_admission import GIVEN_UP_LINE
    return [frame['action']['chat_id'] for frame in outgoing if frame['type'] == 'outbound'
            and frame['action']['op'] == 'send' and frame['action']['content'] == GIVEN_UP_LINE]


@pytest.mark.asyncio
async def test_behind_a_holder_an_admission_that_hangs_is_given_up_and_its_chat_told(tmp_path, monkeypatch):
    """M9 of card t_d639a3d8: a plugin hook that never ended held every later message of its chat for good, and
    nobody was told. Given up is for good: the message is acknowledged, and a repeat of it does not run."""
    from gateway.relay import inbound_admission
    _behind_a_holder(monkeypatch)
    monkeypatch.setattr(inbound_admission, 'ADMIT_WAIT_S', 1.0)
    offered = []

    async def hook(event, **_kwargs):
        offered.append(event.text)
        if event.text == 'hangs':
            await asyncio.Event().wait()
    _hooked(monkeypatch, hook)
    async with _gateway(tmp_path, 'relay-hung') as (runner, _authority, send, outgoing, _adapter):
        executed = _stub_model(runner, monkeypatch)
        await send('1700000000.009000', 'D-h', 'hangs')
        await send('1700000000.009100', 'D-h', 'next')
        await async_wait_until(lambda: executed == ['next'], timeout=20, what='the next message')
        assert _acked(outgoing) == ['buf-1700000000.009000', 'buf-1700000000.009100']
        assert _given_up_lines(outgoing) == ['D-h']
        await send('1700000000.009000', 'D-h', 'hangs')  # its ACK was lost: the holder gives it again
        await async_wait_until(lambda: len(_acked(outgoing)) == 3, timeout=20, what='the ACK of the repeat')
        assert (offered, executed, _given_up_lines(outgoing)) == (['hangs', 'next'], ['next'], ['D-h'])


@pytest.mark.asyncio
async def test_an_admission_given_up_with_nobody_told_stays_the_holders(tmp_path, monkeypatch):
    from gateway.relay import inbound_admission
    _behind_a_holder(monkeypatch)
    monkeypatch.setattr(inbound_admission, 'ADMIT_WAIT_S', 0.3)

    async def hook(event, **_kwargs):
        await asyncio.Event().wait()
    _hooked(monkeypatch, hook)
    async with _gateway(tmp_path, 'relay-hung-untold', refusing_chats=('D-u',)) as (runner, _a, send, outgoing, _):
        _stub_model(runner, monkeypatch)
        await send('1700000000.009500', 'D-u', 'hangs')
        await async_wait_until(lambda: _failed(outgoing), timeout=30, what='the report')
        assert _acked(outgoing) == [] and 'could not be told' in _failed(outgoing)[0][1]


@pytest.mark.asyncio
@pytest.mark.parametrize('slow', ['the hook', 'the write'])
async def test_behind_a_holder_a_slow_admission_keeps_its_place_and_is_not_said_to_be_lost(tmp_path, monkeypatch, slow):
    """The second reader's N4: after 30 s the chat was told the message "may never be read", the next one went ahead
    of it, and it was read. A row that is being written cannot be taken back: past the bound it is waited for."""
    import threading
    from gateway.relay import inbound_admission
    _behind_a_holder(monkeypatch)
    monkeypatch.setattr(inbound_admission, 'ADMIT_WAIT_S', 0.3 if slow == 'the write' else 30.0)
    go = threading.Event()

    async def hook(event, **_kwargs):
        if slow == 'the hook' and event.text == 'first':
            await asyncio.to_thread(go.wait)
    _hooked(monkeypatch, hook)
    async with _gateway(tmp_path, 'relay-slow') as (runner, authority, send, outgoing, _adapter):
        executed = _stub_model(runner, monkeypatch)
        write = authority._admit_native_write

        def written(**row):
            if slow == 'the write':
                go.wait()
            return write(**row)
        monkeypatch.setattr(authority, '_admit_native_write', written)
        try:
            await send('1700000000.009600', 'D-s', 'first')
            await send('1700000000.009700', 'D-s', 'second')
            with pytest.raises(AssertionError, match='any end of it'):  # well past the bound of the write's case
                await async_wait_until(lambda: _acked(outgoing) or executed or _given_up_lines(outgoing), timeout=1.5,
                                       what='any end of it')
        finally:
            go.set()
        await async_wait_until(lambda: executed == ['first', 'second'], timeout=20, what='both, in order')
        assert _given_up_lines(outgoing) == []
