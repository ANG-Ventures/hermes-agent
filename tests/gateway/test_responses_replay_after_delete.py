"""A session delete also takes the Responses replay records of that session: an exact retry is refused
409 ``session_deleted`` like the Chat Completions path, never answered from ``response_store.db``."""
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
    app.router.add_delete('/api/sessions/{session_id}', api._handle_delete_session)
    return app, calls


async def _ask(client, text, **body):
    response = await client.post('/v1/responses', json={'input': text, **body},
                                 headers={**_AUTH, 'Idempotency-Key': 'key ' + text})
    return response, await response.text()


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
        assert 'session_deleted' in text and 'answer' not in text, text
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
