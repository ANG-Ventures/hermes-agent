"""A reply's files on a plain (non-relay) chat, cut by a restart after its text went out: what the next boot sends.

Real GatewayRunner, authority, delivery ledger and boot redelivery on both chat queues; the model turn and the
platform are stand-ins, and an upload is held by an event. The relay side is ``relay/test_relay_owed_attachments.py``.
"""
import asyncio
import os
import threading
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


@pytest.mark.asyncio
@pytest.mark.parametrize('cut_by', ['a teardown', 'the user'])
async def test_a_cut_while_a_file_is_read_for_its_row_still_names_every_file(monkeypatch, tmp_path, queue, cut_by):
    """Reading a large file takes seconds, and the text's own row is already saved by then."""
    from gateway.platforms import base_attachment_ledger
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    files = [tmp_path / 'one.pdf', tmp_path / 'two.pdf']
    for file in files:
        file.write_bytes(b'content')
    loop, reading, read_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()

    def held(_path):
        loop.call_soon_threadsafe(reading.set)
        read_on.wait(30)
    monkeypatch.setattr(base_attachment_ledger, '_pin_of_sent', held)
    chat = await _chat(monkeypatch, adapter=Files())
    try:
        await chat.say(' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
        await asyncio.wait_for(reading.wait(), 15)
        if cut_by == 'the user':
            await chat.say('/stop')
        await chat.adapter.cancel_background_tasks()
    finally:
        read_on.set()
    posts = [post for (post,) in await _boot(chat, monkeypatch)]
    if cut_by == 'the user':
        assert posts == []
        return
    text, *notices = posts
    assert 'here' in text
    assert [file.name in notice for file, notice in zip(files, notices, strict=True)] == [True, True]
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('settling', ['the text', 'the files'])
async def test_a_teardown_right_behind_a_stop_leaves_nothing_owed(monkeypatch, tmp_path, queue, settling):
    """The stopped reply's rows are being settled when the teardown cancels its sender a second time."""
    from gateway import delivery_ledger
    files = [tmp_path / 'one.pdf', tmp_path / 'two.pdf']
    if settling == 'the files':
        chat = await _uploading(monkeypatch, tmp_path, files, 'one.pdf')
    else:  # its text is still being sent, so the text's own row is settled first
        monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
        for file in files:
            file.write_bytes(b'content')
        chat = await _chat(monkeypatch, adapter=Files())
        sending, send = asyncio.Event(), chat.adapter.send

        async def held_send(chat_id, content, reply_to=None, metadata=None):
            if 'here' in content:
                sending.set()
                await asyncio.Event().wait()
            return await send(chat_id, content, reply_to, metadata)
        monkeypatch.setattr(chat.adapter, 'send', held_send)
        await chat.say(' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
        await asyncio.wait_for(sending.wait(), 15)
        monkeypatch.setattr(chat.adapter, 'send', send)
    loop, writing, write_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
    mark_delivered = delivery_ledger.mark_delivered

    def held(obligation_id):
        loop.call_soon_threadsafe(writing.set)
        write_on.wait(30)
        mark_delivered(obligation_id)
    monkeypatch.setattr(delivery_ledger, 'mark_delivered', held)
    senders = [task for task in chat.adapter._background_tasks if not task.done()]
    stop = asyncio.create_task(chat.say('/stop'))
    try:
        await asyncio.wait_for(writing.wait(), 15)
        teardown = asyncio.create_task(chat.adapter.cancel_background_tasks())
        for _ in range(100):  # loop turns, in which a sender that gives up on the write would end
            await asyncio.sleep(0)
        ended = [task for task in senders if task.done()]
    finally:
        write_on.set()
    await asyncio.gather(stop, teardown)
    assert await _boot(chat, monkeypatch) == []
    assert senders and not ended, 'the sender ends when its rows are settled'


@pytest.mark.asyncio
@pytest.mark.parametrize('write', ['its first', 'the one with its pin'])
async def test_a_stop_while_a_files_row_is_written_leaves_nothing_owed(monkeypatch, tmp_path, queue, write):
    """A cancel does not end the thread that writes the row: a write that lands after the settle is owed again."""
    from gateway import delivery_ledger
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    file = tmp_path / 'report.pdf'
    file.write_bytes(b'content')
    loop, writing, write_on = asyncio.get_running_loop(), asyncio.Event(), threading.Event()
    settled, written = asyncio.Event(), asyncio.Event()
    record, mark_delivered = delivery_ledger.record_obligation, delivery_ledger.mark_delivered

    def held(**row):
        item = (row.get('routing_metadata') or {}).get('attachment')
        if not item or bool(item['pin']) != (write == 'the one with its pin'):
            return record(**row)
        loop.call_soon_threadsafe(writing.set)
        write_on.wait(30)
        record(**row)
        loop.call_soon_threadsafe(written.set)

    def settle(obligation_id):
        mark_delivered(obligation_id)
        if obligation_id in _stored('delivery_obligations', 'obligation_id')[1:]:
            loop.call_soon_threadsafe(settled.set)
    monkeypatch.setattr(delivery_ledger, 'record_obligation', held)
    monkeypatch.setattr(delivery_ledger, 'mark_delivered', settle)
    chat = await _chat(monkeypatch, adapter=Files())
    await chat.say(f'here MEDIA:{file}')
    await asyncio.wait_for(writing.wait(), 15)
    stop = asyncio.create_task(chat.say('/stop'))
    try:
        await asyncio.wait({early := asyncio.create_task(settled.wait())}, timeout=1)  # the wrong order, if it can be
        early.cancel()
    finally:
        write_on.set()
    await asyncio.wait_for(written.wait(), 15)
    await stop
    await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('cut_by', ['the user', 'the user, then a teardown', 'a teardown'])
@pytest.mark.parametrize('write', ['record_obligation', 'mark_attempting'])
async def test_a_cut_while_the_texts_row_is_written(monkeypatch, queue, write, cut_by):
    """A stopped reply is not owed to the next boot, though the thread that writes its row outlives the cancel. A
    reply cut by a teardown still is, marked as a possible duplicate only if its row says its send had begun."""
    from gateway import delivery_ledger
    loop, writing, write_on, written = asyncio.get_running_loop(), asyncio.Event(), threading.Event(), asyncio.Event()
    update, held_once = getattr(delivery_ledger, write), []

    def held(*args, **row):
        if held_once:
            return update(*args, **row)
        held_once.append(True)
        loop.call_soon_threadsafe(writing.set)
        write_on.wait(30)
        update(*args, **row)
        loop.call_soon_threadsafe(written.set)
    monkeypatch.setattr(delivery_ledger, write, held)
    chat = await _chat(monkeypatch, adapter=Files())
    cuts = []
    try:
        await chat.say('here')
        await asyncio.wait_for(writing.wait(), 15)
        senders = [task for task in chat.adapter._background_tasks if not task.done()]
        if 'the user' in cut_by:
            cuts.append(asyncio.create_task(chat.say('/stop')))
            await async_wait_until(lambda: any(task.cancelling() for task in senders), what='the cancel of /stop')
        if 'a teardown' in cut_by:
            cuts.append(asyncio.create_task(chat.adapter.cancel_background_tasks()))
        for _ in range(100):  # loop turns, in which a sender that gives up on the write ends
            await asyncio.sleep(0)
    finally:
        write_on.set()
    await asyncio.wait_for(written.wait(), 15)
    await asyncio.gather(*cuts)
    await async_wait_until(lambda: not chat.adapter._background_tasks, what='every sender to end')
    assert 'reply to here' not in chat.adapter.sent
    posts = [post for (post,) in await _boot(chat, monkeypatch)]
    if 'the user' in cut_by:
        assert posts == []
        return
    [post] = posts
    assert 'reply to here' in post and (DUPLICATE in post) == (write == 'mark_attempting')
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_no_file_is_read_for_a_reply_without_rows(monkeypatch, tmp_path, queue):
    from gateway import delivery_ledger
    from gateway.platforms import base_attachment_ledger
    monkeypatch.setattr(delivery_ledger, 'ledger_enabled', lambda: False)
    read = []
    monkeypatch.setattr(base_attachment_ledger, '_pin_of_sent', read.append)
    await _uploading(monkeypatch, tmp_path, [tmp_path / 'report.pdf'], 'report.pdf')
    assert read == []


@pytest.mark.asyncio
@pytest.mark.platforms('linux')
async def test_a_sandbox_file_is_checked_as_the_profile_of_its_chat_opens_it(monkeypatch, tmp_path, queue):
    """The launch profile is local, the chat's profile uses Docker, and the container took the file's ownership
    back: only Docker's hand-back can open it."""
    from terminal_backends import docker, docker_ownership
    file = tmp_path / 'report.pdf'
    chat = await _uploading(monkeypatch, tmp_path, [file], file.name)
    await chat.adapter.cancel_background_tasks()
    content, home = file.read_bytes(), tmp_path / 'profiles' / 'coder'
    home.mkdir(parents=True)
    (home / 'config.yaml').write_text('terminal:\n  backend: docker\n', encoding='utf-8')
    monkeypatch.setattr(chat.runner.config, 'multiplex_profiles', True)
    monkeypatch.setattr(chat.runner, '_resolve_profile_home_for_source', lambda _source: home)
    handed_back = tmp_path / 'handed-back'
    handed_back.write_bytes(content)
    access = os.access
    monkeypatch.setattr(os, 'access', lambda path, *a, **k: str(path) != str(file) and access(path, *a, **k))
    file.chmod(0)
    monkeypatch.setattr(docker, 'find_docker', lambda: 'docker')
    monkeypatch.setattr(docker_ownership, '_hand_back_media_file', lambda _docker, _path: handed_back.open('rb'))
    [(kind, name, caption, sent)] = await _boot(chat, monkeypatch)
    assert (kind, name, sent) == ('document', file.name, content) and DUPLICATE in caption
