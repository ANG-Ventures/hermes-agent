"""A session delete also takes what ``response_store.db`` holds of that session: the stored responses and the
Idempotency-Key replay records. An exact retry and a chain from it are refused with ``session_deleted``."""
import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import session_retention
from hermes_cli import sessions_cmd
from gateway.platforms.api_server_response_store import ResponseStore
from tests.fixtures.storage_holder import raw_holder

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
    app.router.add_post('/v1/runs', api._handle_runs)
    app.router.add_get('/v1/runs/{run_id}', api._handle_get_run)
    app.router.add_delete('/api/sessions/{session_id}', api._handle_delete_session)
    return app, calls


def _answer_on_a_continuation(owner, calls):
    """A turn that compresses its chat, then answers on the new continuation."""
    from gateway.session_results import execution_result
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage

    async def handle(event):
        calls.append(event.text)
        owner.persistence.lineage.publish_compression_child(
            event.source.chat_id, CompressionChild(session_id='continuation', source='api_server'),
            [NewMessage.from_live({'role': 'assistant', 'content': 'summary'})], require_compression_lease=False)
        execution_result.get()['result'] = {'final_response': 'answer heron', 'messages': [], 'session_id': 'continuation'}
        return 'answer heron'
    return handle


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


def _rows(home, like='%'):
    with closing(sqlite3.connect(home / 'response_store.db')) as conn:
        return dict(conn.execute('SELECT response_id, data FROM responses WHERE response_id LIKE ?', (like,)))


def _replay_records(home):
    return list(_rows(home, 'idem:%').values())


def _held(home, text, name='response_store.db'):
    return [path.name for path in home.glob(name + '*') if text.encode() in path.read_bytes()]


async def _chain(client, response_id, path='/v1/responses'):
    refused = await client.post(path, json={'input': 'and then?', 'previous_response_id': response_id}, headers=_AUTH)
    return refused.status, (await refused.json())['error']['code']


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stream', [False, True])
@pytest.mark.parametrize('retry_stream', [False, True])
async def test_an_exact_retry_after_a_delete_is_refused(served, tmp_path, first_stream, retry_stream):
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', stream=first_stream)
        assert first.status == 200 and 'answer heron' in text, text
        response_id, = _rows(tmp_path, 'resp_%')
        kept, kept_text = await _ask(client, 'bittern')
        assert kept.status == 200, kept_text
        stored = {key: data for key, data in _rows(tmp_path).items() if 'bittern' in data}
        assert len(stored) == 2
        deleted = await client.delete('/api/sessions/' + first.headers['X-Hermes-Session-Id'], headers=_AUTH)
        assert deleted.status == 200, await deleted.text()

        assert _rows(tmp_path) == stored, 'the delete must take the deleted session\'s rows, all of them and no other'
        assert (await client.get('/v1/responses/' + response_id, headers=_AUTH)).status == 404
        for path in ('/v1/responses', '/v1/runs'):
            assert await _chain(client, response_id, path) == (409, 'session_deleted')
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
@pytest.mark.parametrize('stream', [False, True])
async def test_a_delete_just_before_the_answer_is_stored_keeps_it_out(served, owner, tmp_path, monkeypatch, stream):
    """The turn has settled, so the delete is allowed; the finishing request then writes its two bodies."""
    app, calls = served
    put, deleted = ResponseStore.put, []

    def put_after_the_delete(self, response_id, data, **kwargs):
        if data['response']['status'] == 'completed' and not deleted:
            deleted.append(data['session_id'])
            assert sessions_cmd._delete(owner.persistence, data['session_id'])
        return put(self, response_id, data, **kwargs)

    monkeypatch.setattr(ResponseStore, 'put', put_after_the_delete)
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', stream=stream, conversation='birds')
        assert first.status == 200 and 'answer heron' in text, text
        assert deleted and _rows(tmp_path) == {}
        for retry_stream in (False, True):
            _again, text = await _ask(client, 'heron', stream=retry_stream, conversation='birds')
            assert _error_code(text, retry_stream) == 'session_deleted', text
        assert _rows(tmp_path) == {}, 'a refused retry stored its own input'
        fresh = await client.post('/v1/responses', json={'input': 'wren', 'conversation': 'birds'}, headers=_AUTH)
        assert fresh.status == 200 and 'heron' not in ''.join(_rows(tmp_path).values())
    assert calls == ['heron', 'wren']


@pytest.mark.asyncio
@pytest.mark.parametrize('retry_stream', [False, True])
async def test_a_delete_whose_cleanup_never_ran_is_made_good(served, owner, tmp_path, monkeypatch, retry_stream):
    """The delete commits in ``state.db``, then the process dies or the store is locked."""
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        response_id, = _rows(tmp_path, 'resp_%')
        with monkeypatch.context() as crashed:
            crashed.setattr(session_retention, '_forget_in_response_store', lambda *args: None)
            assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert len(_rows(tmp_path)) == 2
        _again, text = await _ask(client, 'heron', stream=retry_stream)
        assert _error_code(text, retry_stream) == 'session_deleted', text
        assert (await client.get('/v1/responses/' + response_id, headers=_AUTH)).status == 404
        assert _rows(tmp_path) == {} and not _held(tmp_path, 'answer heron')
    assert calls == ['heron']


@pytest.mark.asyncio
async def test_rows_an_earlier_release_stored_go_with_their_session(served, owner, tmp_path):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        with closing(sqlite3.connect(tmp_path / 'response_store.db')) as conn, conn:
            conn.execute('DROP TABLE response_sessions')
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert _rows(tmp_path) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_a_streamed_chat_refusal_carries_the_code(api, owner, served, stream):
    app, _calls = served
    app.router.add_post('/v1/chat/completions', api._handle_chat_completions)
    async with TestClient(TestServer(app)) as client:
        async def ask(stream):
            return await client.post('/v1/chat/completions', headers={**_AUTH, 'Idempotency-Key': 'once'}, json={
                'model': 'hermes-agent', 'stream': stream, 'messages': [{'role': 'user', 'content': 'heron'}]})
        first = await ask(False)
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        text = await (await ask(stream)).text()
        errors = [json.loads(line[6:]).get('error') for line in text.splitlines() if line.startswith('data: {')] if stream \
            else [json.loads(text)['error']]
        assert [error['code'] for error in errors if error] == ['session_deleted'], text


@pytest.mark.asyncio
@pytest.mark.parametrize('first_stream', [False, True])
@pytest.mark.parametrize('retry_stream', [False, True])
async def test_deleting_only_the_continuation_refuses_the_answer_it_sent(served, owner, tmp_path, first_stream, retry_stream):
    """The request was admitted on the root, which lives on; its answer went with the deleted continuation.
    A stream sends its headers before the turn compresses, so its replay record names the root."""
    app, _calls = served
    calls = []
    owner.runner._handle_message = _answer_on_a_continuation(owner, calls)
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', stream=first_stream)
        assert 'answer heron' in text, text
        assert (first.headers['X-Hermes-Session-Id'] == 'continuation') is not first_stream
        assert sessions_cmd._delete(owner.persistence, 'continuation')
        again, text = await _ask(client, 'heron', stream=retry_stream)
        assert _error_code(text, retry_stream) == 'session_deleted' and 'answer' not in text, text
        assert retry_stream or again.status == 409
    assert _rows(tmp_path) == {}
    assert calls == ['heron']


@pytest.mark.asyncio
async def test_a_deleted_continuation_leaves_no_copy_in_the_roots_admission(served, owner, tmp_path):
    """The root's admission row and its stored result are live rows of ``state.db``; a run is read from them."""
    app, _calls = served
    owner.runner._handle_message = _answer_on_a_continuation(owner, [])
    async with TestClient(TestServer(app)) as client:
        run_id = (await (await client.post('/v1/runs', json={'input': 'heron'}, headers=_AUTH)).json())['run_id']

        async def poll():
            return await (await client.get('/v1/runs/' + run_id, headers=_AUTH)).json()
        for _ in range(200):
            if (run := await poll())['status'] == 'completed':
                break
            await asyncio.sleep(0.02)
        assert run['output'] == 'answer heron'
        assert sessions_cmd._delete(owner.persistence, 'continuation')
        assert (await poll())['output'] == ''
    raw_holder(owner.persistence)._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    assert not _held(tmp_path, 'answer heron', 'state.db')
    assert not _held(tmp_path, '"heron"', 'state.db')


@pytest.mark.asyncio
async def test_a_deleted_answer_leaves_the_files_of_a_store_the_gateway_has_open(served, owner, tmp_path):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        assert _held(tmp_path, 'answer heron')
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert not _held(tmp_path, 'answer heron')


@pytest.mark.asyncio
async def test_a_reader_of_the_store_delays_the_delete_briefly_and_is_named(served, owner, tmp_path, caplog):
    """The rows go; the ``-wal`` cannot be emptied under a reader, which is logged."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        with closing(sqlite3.connect(tmp_path / 'response_store.db', isolation_level=None)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM responses').fetchone()
            began = time.monotonic()
            with caplog.at_level(logging.WARNING):
                assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
            assert time.monotonic() - began < 4  # was the store's whole five-second lock wait
        assert _rows(tmp_path) == {}
        assert 'response_store.db-wal still holds the text' in caplog.text


def test_an_evicted_response_is_zeroed_in_the_file(tmp_path):
    path = tmp_path / 'response_store.db'
    store = ResponseStore(max_size=1, db_path=str(path))
    store.put('resp_old', {'response': {'text': 'the heron walked ' * 2000}})
    store.put('resp_new', {'response': {}})
    store.close()
    assert not _held(tmp_path, 'the heron walked')
