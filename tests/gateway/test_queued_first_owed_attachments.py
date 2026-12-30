"""The files of a reply that had a message queued behind it, cut by a restart: what the next boot sends.

That reply is sent inside its turn, by ``_deliver_queued_first_response``, before the follow-up runs. Real
GatewayRunner, authority, delivery ledger and boot redelivery on both chat queues, as in
``test_owed_attachment_resend.py``; only the model part of the turn is a stand-in.
"""
import asyncio
import threading

import pytest

from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.session import SessionSource
from tests.gateway.test_chat_reply_order import _chat, _stored
from tests.gateway.test_owed_attachment_resend import DUPLICATE, Files, _boot
from tests.waiting import async_wait_until


@pytest.fixture(params=['durable', 'in-process'])
def queue(request):
    if request.param == 'durable':
        request.getfixturevalue('durable_chat_queue')
    return request.param


def _files(monkeypatch, tmp_path, *names):
    monkeypatch.setenv('HERMES_MEDIA_ALLOW_DIRS', str(tmp_path))
    files = [tmp_path / name for name in names]
    for file in files:
        file.write_bytes(b'the content of ' + file.name.encode())
    return files


class Closing(Files):
    """Once its transport has *closed*, a send in flight and every later one return a failure, as Relay's do."""

    def __init__(self, held=None):
        super().__init__(held)
        self.closed = asyncio.Event()

    async def _upload(self, kind, path, caption):
        if path.endswith(self.held or '\0'):
            self.uploading.set()
            await self.closed.wait()
        if self.closed.is_set():
            return SendResult(success=False, error='the transport is closed')
        return await super()._upload(kind, path, caption)


async def _queued_first(monkeypatch, adapter, reply, metadata=None):
    """A chat whose turn sends *reply* on the queued-first lane, then answers its follow-up."""
    chat = await _chat(monkeypatch, adapter=adapter)
    chat.returned, chat.follow_up = [], asyncio.Event()
    chat.follow_up.set()

    async def turn(event, source, quick_key, run_generation):
        await chat.runner._mark_durable_active_turn(event, quick_key)
        chat.returned.append(await chat.runner._deliver_queued_first_response(
            reply, source=source, adapter=adapter, metadata=metadata, event_message_id=event.message_id,
            session_key=quick_key, inbound_message_id=event.message_id))
        await chat.follow_up.wait()
        return 'the follow-up'
    monkeypatch.setattr(chat.runner, '_handle_message_with_agent', turn)
    await chat.say('one')
    return chat


async def _cut(chat, queue):
    """The gateway goes down: the adapter ends its own tasks, then its transport closes. A durable turn is none of
    those tasks. It goes on, here into its follow-up, until the process exits."""
    chat.follow_up.clear()
    await chat.adapter.cancel_background_tasks()
    chat.adapter.closed.set()
    if queue == 'durable':
        await async_wait_until(lambda: chat.returned == [True], what='the turn to go on')
        for live in chat.authority.sessions.values():
            live.task.cancel()
            await asyncio.wait({live.task})
    chat.adapter.closed.clear()  # the next boot has a new transport


@pytest.mark.asyncio
@pytest.mark.parametrize('kind, suffix', [('document', 'pdf'), ('image', 'png')])
async def test_the_next_boot_sends_each_missing_file_once(monkeypatch, tmp_path, queue, kind, suffix):
    files = _files(monkeypatch, tmp_path, *(f'{name}.{suffix}' for name in ('one', 'two', 'three')))
    adapter = Closing(files[1].name)
    chat = await _queued_first(monkeypatch, adapter, ' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
    await asyncio.wait_for(adapter.uploading.wait(), 15)
    await _cut(chat, queue)
    assert adapter.posted == [('here',), (kind, files[0].name, '', files[0].read_bytes())]
    begun, waiting = await _boot(chat, monkeypatch)
    assert begun[:2] == (kind, files[1].name) and DUPLICATE in begun[2], 'its send had begun'
    assert waiting == (kind, files[2].name, '', files[2].read_bytes()), 'never started: no duplicate is possible'
    assert await _boot(chat, monkeypatch) == []
    assert set(_stored('delivery_obligations', 'state')) == {'delivered'}


@pytest.mark.asyncio
@pytest.mark.parametrize('held', ['the text', 'the file'])
async def test_the_next_boot_sends_into_the_thread_the_reply_went_to(monkeypatch, tmp_path, queue, held):
    """A top-level Slack DM without a session per thread, a top-level Mattermost or Buzz post: the reply goes into a
    thread under the message, and the message's own source has no thread."""
    from gateway.run import GatewayRunner
    root = '1700000000.000100'
    source = SessionSource(platform=Platform.SLACK, chat_id='D1', chat_type='dm', user_id='U1', message_id=root)
    with monkeypatch.context() as patched:
        patched.setattr(GatewayRunner, '_delivery_adapter_for', lambda self, source: None)
        metadata = GatewayRunner.__new__(GatewayRunner)._run_agent_progress_threading(source, root, False)[2]
    [file] = _files(monkeypatch, tmp_path, 'report.pdf')
    threads = []

    class Threads(Closing):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            threads.append(('text', (metadata or {}).get('thread_id')))
            return await super().send(chat_id, content, reply_to, metadata)

        async def send_document(self, chat_id, file_path, caption=None, metadata=None, **kwargs):
            threads.append(('file', (metadata or {}).get('thread_id')))
            return await super().send_document(chat_id, file_path, caption, **kwargs)
    adapter = Threads('report.pdf' if held == 'the file' else None)
    if held == 'the text':
        adapter.hold('here')
    chat = await _queued_first(monkeypatch, adapter, f'here MEDIA:{file}', metadata)
    await asyncio.wait_for((adapter.uploading if held == 'the file' else adapter.entered['here']).wait(), 15)
    await _cut(chat, queue)
    if held == 'the text':
        adapter.release('here')
    live, threads[:] = list(threads), []
    await _boot(chat, monkeypatch)
    assert {thread for _kind, thread in live} == {root}
    assert threads == [(kind, root) for kind in (['file'] if held == 'the file' else ['text', 'file'])]


@pytest.mark.asyncio
@pytest.mark.parametrize('stopped', [False, True])
async def test_a_teardown_while_the_files_are_read_still_owes_the_reply(
        monkeypatch, tmp_path, queue, stopped):
    """Nothing is in the ledger yet. The durable queue's turn goes on as if the reply was delivered, the other's ends
    and clears its crash marker, so neither boot recovery would bring the reply back."""
    [file] = _files(monkeypatch, tmp_path, 'report.pdf')
    reading, read = threading.Event(), threading.Event()

    class SlowRead(Closing):
        def extract_media(self, content):
            reading.set()
            assert read.wait(30)
            return super().extract_media(content)
    chat = await _queued_first(monkeypatch, SlowRead(), f'here MEDIA:{file}')
    chat.follow_up.clear()
    await async_wait_until(reading.is_set, what='the read')
    try:
        if stopped:
            await chat.say('/stop')
            if queue == 'durable':
                await async_wait_until(lambda: chat.returned == [True], what='the turn to go on')
        teardown = asyncio.create_task(chat.adapter.cancel_background_tasks())
        await asyncio.sleep(0)
        chat.adapter.closed.set()  # the read may outlast the teardown's patience
    finally:
        read.set()
    await teardown
    await _cut(chat, queue)
    assert not [post for post in chat.adapter.posted if 'here' in post[0] or len(post) > 1]
    posts = await _boot(chat, monkeypatch)
    if stopped:
        assert posts == []
        return
    text, sent = posts
    assert 'here' in text[0] and sent == ('document', 'report.pdf', '', file.read_bytes())
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_a_teardown_ends_the_turn_when_the_read_is_followed_by_an_error(monkeypatch):
    """In-process queue: the turn is the adapter's own task. A cut that waited for the reply's rows still ends it."""
    from gateway.run import GatewayRunner
    reading, read = threading.Event(), threading.Event()

    class SlowRead(Closing):
        def extract_media(self, content):
            reading.set()
            assert read.wait(30)
            return [], ''
    monkeypatch.setattr(GatewayRunner, '_queued_ledger_event', None)
    chat = await _queued_first(monkeypatch, SlowRead(), 'MEDIA:/gone.pdf')
    await async_wait_until(reading.is_set, what='the read')
    [turn] = chat.adapter._session_tasks.values()
    teardown = asyncio.create_task(chat.adapter.cancel_background_tasks())
    await asyncio.sleep(0)
    read.set()
    await teardown
    await asyncio.wait({turn}, timeout=15)
    assert turn.cancelled() and chat.returned == []
    assert not [post for post in chat.adapter.posted if post[0] == 'the follow-up']


@pytest.mark.asyncio
@pytest.mark.parametrize('sending', ['the text', 'a file'])
async def test_a_stop_leaves_nothing_owed(monkeypatch, tmp_path, queue, sending):
    files = _files(monkeypatch, tmp_path, 'one.pdf', 'two.pdf', 'three.pdf')
    adapter = Closing('two.pdf')
    if sending == 'the text':
        adapter.hold('here')
    chat = await _queued_first(monkeypatch, adapter, ' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
    await asyncio.wait_for((adapter.entered['here'] if sending == 'the text' else adapter.uploading).wait(), 15)
    sent = len(adapter.posted)
    await chat.say('/stop')
    await async_wait_until(lambda: len(adapter.posted) > sent, what='the answer to /stop')
    assert 'Stopping' in adapter.posted[sent][0]
    if queue == 'durable':  # its turn goes on, as after any delivered reply; the other queue cancels the turn
        await async_wait_until(lambda: chat.returned == [True], what='the turn to go on')
    await _cut(chat, queue)
    assert [post[1] for post in adapter.posted if len(post) > 1] == (['one.pdf'] if sending == 'a file' else [])
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_a_cut_batch_is_owed_whole(monkeypatch, tmp_path, queue):
    """An adapter that sends its photos in one call (Discord, Telegram) cannot say which of them arrived."""
    files = _files(monkeypatch, tmp_path, 'one.png', 'two.png')
    batch = asyncio.Event()

    class Batching(Closing):
        async def send_multiple_images(self, chat_id, images, metadata=None, human_delay=0.0):
            batch.set()
            await self.closed.wait()
            return SendResult(success=False, error='the transport is closed')
    chat = await _queued_first(monkeypatch, Batching(), ' '.join(['here', *(f'MEDIA:{file}' for file in files)]))
    await asyncio.wait_for(batch.wait(), 15)
    await _cut(chat, queue)
    posts = await _boot(chat, monkeypatch)
    assert [post[1] for post in posts] == ['one.png', 'two.png'] and all(DUPLICATE in post[2] for post in posts)
    assert await _boot(chat, monkeypatch) == []


@pytest.mark.asyncio
async def test_the_files_of_a_refused_text_are_left_to_the_send_that_replaces_it(monkeypatch, tmp_path, queue):
    [file] = _files(monkeypatch, tmp_path, 'report.pdf')

    class Refusing(Files):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            if 'here' in content:
                return SendResult(success=False, error='Forbidden: bot was blocked')
            return await super().send(chat_id, content, reply_to, metadata)
    adapter = Refusing()
    chat = await _queued_first(monkeypatch, adapter, f'here MEDIA:{file}')
    await async_wait_until(lambda: chat.returned == [False], what='the refusal')
    assert not [post for post in adapter.posted if len(post) > 1]
    owed = [content for content, state in zip(_stored('delivery_obligations', 'content'),
                                              _stored('delivery_obligations', 'state')) if state != 'delivered']
    assert not [content for content in owed if file.name in content]


@pytest.mark.asyncio
@pytest.mark.parametrize('as_document', [False, True])
async def test_a_complete_reply_makes_these_platform_calls(monkeypatch, tmp_path, queue, as_document):
    """In this order, with these arguments, and leaves nothing owed."""
    names = ['a.pdf', 'b.png', 'c.mp4', 'd.mp3', 'e.jpg']
    files = dict(zip(names, _files(monkeypatch, tmp_path, *names)))
    calls = []

    class Recording(Files):
        async def send(self, chat_id, content, reply_to=None, metadata=None):
            calls.append(('send', content, reply_to, metadata))
            return await super().send(chat_id, content, reply_to, metadata)

        async def send_multiple_images(self, chat_id, images, metadata=None, **kwargs):
            calls.append(('send_multiple_images', images, metadata, kwargs))
            return SendResult(success=True)

    for method in ('send_document', 'send_video', 'send_voice'):
        async def record(self, _method=method, **kwargs):
            calls.append((_method, {key: value for key, value in kwargs.items() if key != 'chat_id'}))
            return SendResult(success=True)
        setattr(Recording, method, record)
    reply = ' '.join(['here', *(f'MEDIA:{file}' for file in files.values()), '![alt](https://example.com/f.png)'])
    chat = await _queued_first(monkeypatch, Recording(), reply + (' [[as_document]]' if as_document else ''))
    await async_wait_until(lambda: chat.returned == [True] and len(calls) >= (8 if as_document else 6),
                           what='the reply and the follow-up')

    def document(name):
        return ('send_document', {'file_path': str(files[name]), 'metadata': None})
    photos = [] if as_document else [(f'file://{files[name]}', '') for name in ('b.png', 'e.jpg')]
    text, images, *others, follow_up = calls
    assert text[0::2] == ('send', 'chat-a-one') and text[1].startswith('here')
    assert images == ('send_multiple_images', [*photos, ('https://example.com/f.png', 'alt')], None, {})
    assert others == [
        document('a.pdf'), *([document('b.png')] if as_document else []),
        ('send_video', {'video_path': str(files['c.mp4']), 'metadata': None}),
        ('send_voice', {'audio_path': str(files['d.mp3']), 'metadata': None, 'is_voice': False}),
        *([document('e.jpg')] if as_document else [])]
    assert follow_up[1] == 'the follow-up'
    await async_wait_until(lambda: set(_stored('delivery_obligations', 'state')) == {'delivered'}, what='the ledger')
