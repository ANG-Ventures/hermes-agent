"""A session delete also takes the Responses replay records of that session: an exact retry is refused
409 ``session_deleted`` like the Chat Completions path, never answered from ``response_store.db``."""
import json
import sqlite3
from contextlib import closing

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from hermes_cli import sessions_cmd

_API_KEY = 'replay-after-delete-key'
_AUTH = {'Authorization': 'Bearer ' + _API_KEY}


@pytest.fixture
def served(api, owner):
    """``(app, calls)``: the Responses and session-delete routes over a turn that answers ``answer <input>``."""
    from gateway.session_results import execution_result
    calls = []

    async def handle(event):
        calls.append(event.text)
        execution_result.get()['result'] = {'final_response': 'answer ' + event.text, 'messages': []}
        return 'answer ' + event.text

    owner.runner._handle_message = handle
    api._api_key = _API_KEY
    app = web.Application()
    app.router.add_post('/v1/responses', api._handle_responses)
    app.router.add_get('/v1/responses/{response_id}', api._handle_get_response)
    app.router.add_delete('/api/sessions/{session_id}', api._handle_delete_session)
    return app, calls


async def _ask(client, text, **body):
    response = await client.post('/v1/responses', json={'input': text, **body},
                                 headers={**_AUTH, 'Idempotency-Key': 'key ' + text})
    return response, await response.text()


def _error_code(text, stream):
    """The refusal's wire code: in the 409 body, or in the ``response.failed`` event of a stream."""
    if not stream:
        return json.loads(text)['error']['code']
    frames = [json.loads(line[6:]) for line in text.splitlines() if line.startswith('data: {')]
    failed, = [frame for frame in frames if frame.get('type') == 'response.failed']
    return failed['response']['error']['code']


def _replay_records(home):
    with closing(sqlite3.connect(home / 'response_store.db')) as conn:
        return [data for (data,) in conn.execute("SELECT data FROM responses WHERE response_id LIKE 'idem:%'")]


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stream', [False, True])
@pytest.mark.parametrize('retry_stream', [False, True])
async def test_an_exact_retry_after_a_delete_is_refused(served, tmp_path, first_stream, retry_stream):
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', stream=first_stream)
        assert first.status == 200 and 'answer heron' in text, text
        kept, kept_text = await _ask(client, 'bittern')
        assert kept.status == 200, kept_text
        deleted = await client.delete('/api/sessions/' + first.headers['X-Hermes-Session-Id'], headers=_AUTH)
        assert deleted.status == 200, await deleted.text()

        assert not [record for record in _replay_records(tmp_path) if 'heron' in record]
        again, text = await _ask(client, 'heron', stream=retry_stream)
        assert _error_code(text, retry_stream) == 'session_deleted' and 'answer' not in text, text
        assert retry_stream or again.status == 409
        same, same_text = await _ask(client, 'bittern')
        assert same.status == 200 and same_text == kept_text, 'a live session lost its replay record'
    assert calls == ['heron', 'bittern']


@pytest.mark.asyncio
async def test_a_delete_from_the_command_line_reaches_the_running_gateways_store(served, owner, tmp_path):
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron', store=False)
        assert _replay_records(tmp_path)
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert _replay_records(tmp_path) == []
        again, text = await _ask(client, 'heron', store=False)
        assert again.status == 409 and 'session_deleted' in text, text
    assert calls == ['heron']


@pytest.mark.asyncio
async def test_a_deleted_compressed_chat_loses_the_answer_its_continuation_sent(served, owner, tmp_path):
    """After a compression the answer goes out under the continuation's id; its request was admitted on the root."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        root = first.headers['X-Hermes-Session-Id']
        with closing(sqlite3.connect(tmp_path / 'response_store.db')) as conn, conn:
            conn.execute("UPDATE responses SET data=replace(data, ?, 'continuation') WHERE response_id LIKE 'idem:%'", (root,))
        assert root not in _replay_records(tmp_path)[0]
        assert sessions_cmd._delete(owner.persistence, root)
        assert _replay_records(tmp_path) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stream', [False, True])
async def test_a_refused_streaming_retry_keeps_the_stored_response(served, owner, api, first_stream):
    """The refusal streams a ``response.failed`` under the response's own id; what is stored there stays."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron', stream=first_stream)
        with closing(sqlite3.connect(owner.persistence.scope.profile_dir / 'response_store.db')) as conn:
            (response_id,), = conn.execute("SELECT response_id FROM responses WHERE response_id LIKE 'resp_%'")
        stored = api._current_response_store().get(response_id)
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        _again, text = await _ask(client, 'heron', stream=True)
        assert _error_code(text, True) == 'session_deleted', text
        kept = await client.get('/v1/responses/' + response_id, headers=_AUTH)
        assert (await kept.json())['status'] == 'completed'
        assert api._current_response_store().get(response_id) == stored


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stream', [False, True])
@pytest.mark.parametrize('retry_stream', [False, True])
async def test_deleting_only_the_continuation_refuses_the_answer_it_sent(served, owner, tmp_path, first_stream, retry_stream):
    """The request was admitted on the root, which lives on; its answer went with the deleted continuation.
    A stream sends its headers before the turn compresses, so its replay record names the root."""
    from gateway.session_results import execution_result
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage
    app, _calls = served
    calls = []

    async def handle(event):
        calls.append(event.text)
        root = event.source.chat_id
        owner.persistence.lineage.publish_compression_child(
            root, CompressionChild(session_id='continuation', source='api_server'),
            [NewMessage.from_live({'role': 'assistant', 'content': 'summary'})], require_compression_lease=False)
        execution_result.get()['result'] = {'final_response': 'answer heron', 'messages': [], 'session_id': 'continuation'}
        return 'answer heron'

    owner.runner._handle_message = handle
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', store=False, stream=first_stream)
        assert 'answer heron' in text, text
        assert (first.headers['X-Hermes-Session-Id'] == 'continuation') is not first_stream
        assert sessions_cmd._delete(owner.persistence, 'continuation')
        again, text = await _ask(client, 'heron', store=False, stream=retry_stream)
        assert _error_code(text, retry_stream) == 'session_deleted' and 'answer' not in text, text
        assert retry_stream or again.status == 409
    assert _replay_records(tmp_path) == []
    assert calls == ['heron']


@pytest.mark.asyncio
async def test_a_deleted_answer_leaves_the_files_of_a_store_the_gateway_has_open(served, owner, tmp_path):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron', store=False)

        def held():
            return any(b'answer heron' in path.read_bytes() for path in tmp_path.glob('response_store.db*'))

        assert held()
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert not held()
