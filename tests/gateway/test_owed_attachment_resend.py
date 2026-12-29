"""A reply's files on a plain (non-relay) chat, cut by a restart after its text went out: what the next boot sends.

Real GatewayRunner, authority, delivery ledger and boot redelivery on both chat queues; the model turn and the
platform are stand-ins, and an upload is held by an event. The relay side is ``relay/test_relay_owed_attachments.py``.
"""
import asyncio
import os
from pathlib import Path

import pytest

from gateway.platforms.base import SendResult
from tests.gateway.test_chat_reply_order import HeldAdapter, _chat, _sending, _stored
from tests.waiting import async_wait_until

DUPLICATE = 'may be a duplicate'


@pytest.fixture(params=['durable', 'in-process'])
def queue(request):
    if request.param == 'durable':
        request.getfixturevalue('durable_chat_queue')
    return request.param


class Files(HeldAdapter):
    """What the chat got, in order. The upload of the file named *held* does not return."""

    def __init__(self, held=None):
        super().__init__()
        self.held, self.uploading, self.posted = held, asyncio.Event(), []

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        result = await super().send(chat_id, content, reply_to, metadata)
        self.posted.append((content,))
        return result

    async def _upload(self, kind, path, caption):
        if Path(path).name == self.held:
            self.uploading.set()
            await asyncio.Event().wait()
        self.posted.append((kind, Path(path).name, caption or '', Path(path).read_bytes()))
        return SendResult(success=True, message_id='file')

    async def send_document(self, chat_id, file_path, caption=None, **_kwargs):
        return await self._upload('document', file_path, caption)

    async def send_image_file(self, chat_id, image_path, caption=None, **_kwargs):
        return await self._upload('image', image_path, caption)


async def _uploading(monkeypatch, tmp_path, files, held):
    """A chat whose reply to 'here' has its text out and is uploading *held*, one of *files*."""
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    for file in files:
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b'the content of ' + str(file.relative_to(tmp_path)).encode())
    chat = await _chat(monkeypatch, adapter=Files(held))
    await chat.say(' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
    await asyncio.wait_for(chat.adapter.uploading.wait(), 15)
    return chat


async def _boot(chat, monkeypatch):
    """What the chat gets from the redelivery of the next gateway process on this home."""
    from gateway import delivery_ledger
    pid, _started = delivery_ledger._owner_stamp()
    monkeypatch.setattr(delivery_ledger, '_owner_stamp', lambda: (pid + 1, 1))
    monkeypatch.setattr(delivery_ledger, '_owner_alive', lambda owner, _started: owner == pid + 1)
    chat.adapter.held, chat.adapter.posted = None, []
    await asyncio.wait_for(chat.runner._redeliver_pending_obligations(), 30)
    return chat.adapter.posted


@pytest.mark.asyncio
@pytest.mark.parametrize('kind, suffix', [('document', 'pdf'), ('image', 'png')])
async def test_the_next_boot_sends_each_missing_file_once(monkeypatch, tmp_path, queue, kind, suffix):
    files = [tmp_path / f'{name}.{suffix}' for name in ('one', 'two', 'three')]
    chat = await _uploading(monkeypatch, tmp_path, files, files[1].name)
    await chat.adapter.cancel_background_tasks()
    assert chat.adapter.posted[1:] == [(kind, files[0].name, '', files[0].read_bytes())]
    begun, waiting = await _boot(chat, monkeypatch)
    assert begun[:2] == (kind, files[1].name) and DUPLICATE in begun[2], 'its send had begun'
    assert waiting == (kind, files[2].name, '', files[2].read_bytes()), 'never started: no duplicate is possible'
    assert await _boot(chat, monkeypatch) == []
    assert set(_stored('delivery_obligations', 'state')) == {'delivered'}


@pytest.mark.asyncio
@pytest.mark.parametrize('now', ['gone', 'another file', 'another file of the same size'])
@pytest.mark.parametrize('suffix', ['pdf', 'png'])
async def test_a_file_that_is_not_the_replys_any_more_is_named_not_sent(monkeypatch, tmp_path, queue, suffix, now):
    file = tmp_path / f'report.{suffix}'
    chat = await _uploading(monkeypatch, tmp_path, [file], file.name)
    await chat.adapter.cancel_background_tasks()
    before = file.stat()
    if now == 'gone':
        file.unlink()
    else:
        file.write_bytes(b'x' * (before.st_size + (now == 'another file')))
        os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    [(notice,)] = await _boot(chat, monkeypatch)
    assert file.name in notice and str(tmp_path) not in notice
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_a_row_names_its_file_but_never_its_path(monkeypatch, tmp_path, queue):
    """A build without attachment rows posts a row's content as text. Two files of one name are still two rows."""
    files = [tmp_path / 'a' / 'report.pdf', tmp_path / 'b' / 'report.pdf']
    chat = await _uploading(monkeypatch, tmp_path, files, 'report.pdf')
    await chat.adapter.cancel_background_tasks()
    _text, *rows = _stored('delivery_obligations', 'content')
    assert len(rows) == 2 and all('report.pdf' in row and str(tmp_path) not in row for row in rows)
    assert [post[3] for post in await _boot(chat, monkeypatch)] == [file.read_bytes() for file in files]


@pytest.mark.asyncio
@pytest.mark.parametrize('sent_by', ['the chat task', 'a follow-up'])
async def test_stop_says_stopping_while_a_replys_file_is_uploading(monkeypatch, tmp_path, queue, sent_by):
    """Also when the cancelled sender has ended before the command answers."""
    file = tmp_path / 'report.pdf'
    reply = f'here MEDIA:{file}'
    if sent_by == 'the chat task':
        chat = await _uploading(monkeypatch, tmp_path, [file], file.name)
    else:
        monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
        file.write_bytes(b'content')
        chat = await _chat(monkeypatch, adapter=Files(file.name))
        await _sending(chat, 'one', ('one', reply))
        chat.adapter.release('reply to one')
        await asyncio.wait_for(chat.adapter.uploading.wait(), 15)
    if queue == 'durable':
        [[(_released, sender, _source)]] = chat.authority.replies_owed.values()
        mark_user_stopped = chat.runner._mark_user_stopped

        async def after_the_sender(key):  # awaited by /stop between the cancel and its answer
            await asyncio.wait({sender})
            return await mark_user_stopped(key)
        monkeypatch.setattr(chat.runner, '_mark_user_stopped', after_the_sender)
    before = len(chat.adapter.posted)
    await chat.say('/stop')
    await async_wait_until(lambda: len(chat.adapter.posted) > before, what='the answer to /stop')
    [(answer,)] = chat.adapter.posted[before:]
    assert 'Stopping' in answer
    await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_stop_after_the_reply_is_out_has_nothing_to_stop(monkeypatch, queue):
    chat = await _chat(monkeypatch)
    await chat.say('one')
    await async_wait_until(lambda: chat.adapter.replies == ['one'] and not chat.adapter._background_tasks,
                           what='the reply')
    await chat.say('/stop')
    await async_wait_until(lambda: len(chat.adapter.sent) > 1, what='the answer to /stop')
    assert 'No active task' in chat.adapter.sent[1]
