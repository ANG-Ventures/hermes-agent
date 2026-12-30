"""A reply's files on a relay chat of the durable queue, cut by a restart after its text went out.

Real GatewayRunner, authority, RelayAdapter, WebSocket transport, ledger and boot redelivery; the model turn and the
connector's media route are stand-ins.
"""
import asyncio
from pathlib import Path

import pytest

from gateway.session_results import execution_result
from tests.gateway.relay.test_relay_native_turn_lifecycle import _gateway, _stub_model
from tests.gateway.test_chat_reply_order import _stopped, _stored
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures('durable_chat_queue')
DUPLICATE = 'may be a duplicate'


class Connector:
    """What the chat got. The file named *hold* waits in its upload, or (*wire*) in the connector's own send."""

    def __init__(self, hold=None, wire=False):
        self.posted, self.held, self.hold, self.wire = [], asyncio.Event(), hold, wire

    async def _wait(self, name, wire):
        if self.hold == name and self.wire is wire:
            self.held.set()
            await asyncio.Event().wait()

    async def upload_with_error(self, path, **_kwargs):
        await self._wait(Path(path).name, False)
        return 'https://connector/' + Path(path).name, ''

    async def post(self, action):
        if action.get('op') == 'send_media':
            name = action['source_url'].rpartition('/')[2]
            await self._wait(name, True)
            self.posted.append((name, action['content'], action['metadata'].get('user_id')))
        elif action.get('op') == 'send':
            self.posted.append((action['content'],))

    def gateway(self, tmp_path, instance):
        return _gateway(tmp_path, instance, post=self.post, ops=('send_media',))


def _reply_with(runner, monkeypatch, *files):
    for file in files:
        file.write_bytes(b'content')
    text = '\n'.join(['here you are', *(f'MEDIA:{file}' for file in files)])

    async def answer(_event):
        execution_result.get()['result'] = {'final_response': text, 'messages': []}
        return text
    _stub_model(runner, monkeypatch, {'files please': answer})


async def _next_boot(tmp_path, monkeypatch):
    """What the chat gets from the next gateway process on this home."""
    from gateway import delivery_ledger
    pid, _started = delivery_ledger._owner_stamp()
    monkeypatch.setattr(delivery_ledger, '_owner_stamp', lambda: (pid + 1, 1))
    monkeypatch.setattr(delivery_ledger, '_owner_alive', lambda owner, _started: owner == pid + 1)
    connector = Connector()
    async with connector.gateway(tmp_path, 'relay-next') as (runner, _authority, _send, _outgoing, adapter):
        adapter._media_client = connector
        await asyncio.wait_for(
            runner._await_startup_boot_sends(planned_restart_notification_pending=False), 30)
        assert await runner._redeliver_pending_obligations() == 0, 'still owed after the boot sent it'
    return connector.posted


async def _cut(tmp_path, monkeypatch, connector, files, end):
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    async with connector.gateway(tmp_path, 'relay-cut') as (runner, _authority, send, _outgoing, adapter):
        adapter._media_client = connector
        _reply_with(runner, monkeypatch, *files)
        await send('1.1', 'D1', 'files please', thread_id='T1')
        await asyncio.wait_for(connector.held.wait(), 15)
        await end(runner, send)


async def _restart(runner, _send):
    await _stopped(runner)


@pytest.mark.asyncio
@pytest.mark.parametrize('wire', [False, True], ids=['uploading', 'on-the-wire'])
@pytest.mark.parametrize('kind', ['pdf', 'png'])
async def test_a_restart_after_the_text_sends_each_missing_file_once_at_the_next_boot(
        tmp_path, monkeypatch, kind, wire):
    names = [f'{n}.{kind}' for n in ('one', 'two', 'three')]
    connector = Connector(hold=names[1], wire=wire)
    await _cut(tmp_path, monkeypatch, connector, [tmp_path / name for name in names], _restart)
    assert connector.posted == [('here you are',), (names[0], '', 'U-D1')]
    begun, waiting = await _next_boot(tmp_path, monkeypatch)
    assert (begun[0], begun[2]) == (names[1], 'U-D1') and DUPLICATE in begun[1], 'its send had begun'
    assert waiting == (names[2], '', 'U-D1'), 'never started: no duplicate is possible'


@pytest.mark.asyncio
async def test_a_stopped_reply_owes_no_file_to_the_next_boot(tmp_path, monkeypatch):
    connector = Connector(hold='one.pdf')

    async def stop(_runner, send):
        await send('1.2', 'D1', '/stop', thread_id='T1')
        await async_wait_until(lambda: set(_stored('delivery_obligations', 'state')) == {'delivered'},
                               timeout=15, what='nothing owed')
    await _cut(tmp_path, monkeypatch, connector, [tmp_path / 'one.pdf', tmp_path / 'two.pdf'], stop)
    assert await _next_boot(tmp_path, monkeypatch) == []


@pytest.mark.asyncio
async def test_an_owed_file_that_is_gone_is_named_in_the_chat(tmp_path, monkeypatch):
    file = tmp_path / 'one.pdf'
    await _cut(tmp_path, monkeypatch, Connector(hold='one.pdf'), [file], _restart)
    file.unlink()
    [(notice,)] = await _next_boot(tmp_path, monkeypatch)
    assert 'one.pdf' in notice and str(tmp_path) not in notice
