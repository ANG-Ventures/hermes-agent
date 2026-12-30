"""A session delete also takes what the API server's own stores hold of that session: the stored responses and
replay records of ``response_store.db``, and the runs of ``runs_idempotency.db``. An exact retry and a chain from it
are refused with ``session_deleted``, and nothing is served while ``state.db`` cannot say what was deleted."""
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
from gateway.config import PlatformConfig
from gateway.platforms import api_server_response_store, api_server_run_idempotency, api_server_runs
from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.api_server_deleted_sessions import mark_scrub_due
from gateway.platforms.api_server_response_store import ResponseStore
from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore, forget_deleted_runs
from gateway.platforms.api_server_runs import _scrub_stores
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence import AuthorityRefusal, StoreContention
from persistence.authority.runtime import SessionGone
from persistence.conversation.sessions import NewSession
from persistence.sqlite.authority.runtime import SQLiteSessionRuntimeRepository
from persistence_assembly import close_stores_under, open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.waiting import async_wait_until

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
    return _routes(api), calls


def _routes(api):
    api._api_key = _API_KEY
    app = web.Application()
    app.router.add_post('/v1/responses', api._handle_responses)
    app.router.add_get('/v1/responses/{response_id}', api._handle_get_response)
    app.router.add_delete('/v1/responses/{response_id}', api._handle_delete_response)
    app.router.add_post('/v1/runs', api._handle_runs)
    app.router.add_get('/v1/runs/{run_id}', api._handle_get_run)
    app.router.add_get('/v1/runs/{run_id}/events', api._handle_run_events)
    app.router.add_delete('/api/sessions/{session_id}', api._handle_delete_session)
    return app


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


async def _run(client, home, text):
    """A keyed run, polled to its end and stored -> its id."""
    accepted = await _post_run(client, text)
    assert accepted.status == 202, await accepted.text()
    run_id = (await accepted.json())['run_id']

    async def completed():
        run = await (await client.get('/v1/runs/' + run_id, headers=_AUTH)).json()
        return run['status'] == 'completed' and _held(home, 'answer ' + text, 'runs_idempotency.db')
    await async_wait_until(completed)
    return run_id


def _post_run(client, text):
    return client.post('/v1/runs', json={'input': text}, headers={**_AUTH, 'Idempotency-Key': 'run-' + text})


async def _run_answers(client, run_id, text):
    """``(status, code)`` of each way to read a run's answer again."""
    asked = [await client.get('/v1/runs/' + run_id, headers=_AUTH),
             await client.get('/v1/runs/' + run_id + '/events', headers=_AUTH), await _post_run(client, text)]
    return [(response.status, (await response.json())['error']['code']) for response in asked]


def _cleanup_never_ran(monkeypatch):
    monkeypatch.setattr(session_retention, '_forget_in_api_stores', lambda *args: True)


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
            _cleanup_never_ran(crashed)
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


@pytest.mark.parametrize('named_by', ['the header', 'the snapshot it answered with'])
def test_a_replay_record_of_an_earlier_release_goes_with_every_session_it_came_from(tmp_path, named_by):
    """The record itself names one session at most: the one in its header, not the one its snapshot was stored for."""
    path = str(tmp_path / 'response_store.db')
    header = {'X-Hermes-Session-Id': 'gone' if named_by == 'the header' else 'kept'}
    with open_persistence(profile_scope(home=tmp_path)) as state:
        for session_id in ('gone', 'kept'):
            state.sessions.create(NewSession(session_id=session_id, source='api_server'))
        store = ResponseStore(db_path=path)
        assert store.bind_request_key('idem:old', 'print')
        store.put('resp_old', {'response': {'id': 'resp_old'}, 'session_id': 'kept' if named_by == 'the header' else 'gone'})
        store.put('idem:old', {'response': {'id': 'resp_old', 'text': 'answer heron'}, 'headers': header})
        store.close()
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute('DROP TABLE response_sessions')
        state.sessions.delete('gone', media_root=str(tmp_path / 'media'))
        ResponseStore(db_path=path).close()
        assert _replay_records(tmp_path) == []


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
        run_id = await _run(client, tmp_path, 'heron')

        async def output():
            return (await (await client.get('/v1/runs/' + run_id, headers=_AUTH)).json())['output']
        assert await output() == 'answer heron'
        assert sessions_cmd._delete(owner.persistence, 'continuation')
        assert await output() == ''
        retry = await _post_run(client, 'heron')
        assert (retry.status, (await retry.json())['error']['code']) == (409, 'session_deleted')
        assert not _held(tmp_path, 'answer heron', 'runs_idempotency.db')
    await _scrubbed(tmp_path, 'answer heron')
    await _scrubbed(tmp_path, '"heron"')


@pytest.mark.asyncio
async def test_a_deleted_continuation_takes_the_history_its_request_brought(served, owner):
    app, _calls = served
    owner.runner._handle_message = _answer_on_a_continuation(owner, [])

    def history():
        payload, = raw_holder(owner.persistence)._read_all('SELECT payload_json FROM session_admissions')
        return json.loads(payload[0])['api_turn_v1']['history']
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', conversation_history=[{'role': 'user', 'content': 'said plover'}])
        assert first.status == 200 and 'said plover' in json.dumps(history()), text
        assert sessions_cmd._delete(owner.persistence, 'continuation')
        assert history() is None


async def _scrubbed(home, text):
    """``state.db`` and its ``-wal`` hold no copy: at once, or after a gateway tick when a read was under way."""
    def gone():
        housekeeping_settled_results()
        return not _held(home, text, 'state.db')
    await async_wait_until(gone)


@pytest.mark.asyncio
@pytest.mark.parametrize('cleanup', [True, False])
async def test_a_keyed_run_goes_with_its_session(served, owner, tmp_path, monkeypatch, cleanup):
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        run_id, kept = await _run(client, tmp_path, 'heron'), await _run(client, tmp_path, 'bittern')
        assert _held(tmp_path, 'answer heron', 'runs_idempotency.db')
        with monkeypatch.context() as crashed:
            if not cleanup:
                _cleanup_never_ran(crashed)
            assert sessions_cmd._delete(owner.persistence, run_id)
        if cleanup:
            assert not _held(tmp_path, 'answer heron', 'runs_idempotency.db')
        assert await _run_answers(client, run_id, 'heron') == [
            (404, 'run_not_found'), (404, 'run_not_found'), (409, 'session_deleted')]
        assert not _held(tmp_path, 'answer heron', 'runs_idempotency.db')
        assert (await (await client.get('/v1/runs/' + kept, headers=_AUTH)).json())['output'] == 'answer bittern'
        assert (await (await _post_run(client, 'bittern')).json())['run_id'] == kept
    assert calls == ['heron', 'bittern']


def test_a_served_profiles_run_leaves_the_store_of_the_gateway_that_ran_it(tmp_path):
    """One gateway keeps the runs of every profile it serves in its own home's store."""
    root, home = tmp_path / 'root', tmp_path / 'root' / 'profiles' / 'other'
    home.mkdir(parents=True)
    runs = RunIdempotencyStore(str(root / 'runs_idempotency.db'))
    with open_persistence(profile_scope(home=home)) as store:
        for session_id in ('gone', 'kept'):
            store.sessions.create(NewSession(session_id=session_id, source='api_server'))
            runs.reserve('scope', session_id, 'print', 'run_' + session_id, {'status': 'queued', 'session_id': session_id}, home=home)
            runs.update_status('run_' + session_id, {'status': 'completed', 'session_id': session_id, 'output': 'said ' + session_id})
        store.sessions.delete('gone', media_root=str(tmp_path / 'media'))
        forget_deleted_runs(home)
        assert not _held(root, 'said gone', 'runs_idempotency.db')
        assert runs.status_for_run('scope', 'run_kept')['status']['output'] == 'said kept'
        # The run's own last write comes after the delete.
        runs.update_status('run_gone', {'status': 'completed', 'session_id': 'gone', 'output': 'said gone'})
        assert not _held(root, 'said gone', 'runs_idempotency.db') and runs.session_deleted('run_gone')
    runs.close()


def test_a_profile_with_a_gateway_of_its_own_loses_the_run_from_its_own_store(tmp_path):
    home = tmp_path / 'root' / 'profiles' / 'other'
    home.mkdir(parents=True)
    runs = RunIdempotencyStore(str(home / 'runs_idempotency.db'))
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id='gone', source='api_server'))
        runs.reserve('scope', 'key', 'print', 'run_gone', {'status': 'completed', 'session_id': 'gone', 'output': 'said gone'})
        store.sessions.delete('gone', media_root=str(tmp_path / 'media'))
        forget_deleted_runs(home)
    assert not _held(home, 'said gone', 'runs_idempotency.db')
    runs.close()


def _delete_through_session_mutate(store, session_id):
    removed = store.sessions.delete(session_id, media_root=str(store.scope.profile_dir / 'media'))
    session_retention.session_gone(store, SessionGone(removed, 'delete'))
    return removed


@pytest.mark.asyncio
@pytest.mark.parametrize('delete', [sessions_cmd._delete, _delete_through_session_mutate], ids=['a verb', 'session.mutate'])
async def test_a_locked_answer_store_is_tried_again_by_every_tick(served, owner, tmp_path, delete):
    """Nobody may ask for the answer again, so the delete stays due until the store could be opened."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        with closing(sqlite3.connect(tmp_path / 'response_store.db', isolation_level=None)) as locker:
            locker.execute('BEGIN IMMEDIATE')
            assert delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
            assert owner.persistence.maintenance.scrub_due()
            for _tick in range(3):
                housekeeping_settled_results()
                assert owner.persistence.maintenance.scrub_due() and _held(tmp_path, 'answer heron')
            assert not _held(tmp_path, 'answer heron', 'state.db-wal')
        housekeeping_settled_results()
        assert not _held(tmp_path, 'answer heron') and not owner.persistence.maintenance.scrub_due()


@pytest.mark.asyncio
@pytest.mark.parametrize('status, code', [('started', 'session_busy'), ('unknown', 'unknown_execution')])
async def test_a_chat_whose_turn_holds_no_lease_yet_is_refused_not_an_error(served, owner, status, code):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        session_id = first.headers['X-Hermes-Session-Id']
        raw_holder(owner.persistence)._execute_write(lambda conn: conn.execute(
            'UPDATE session_admissions SET status=? WHERE target_session_id=?', (status, session_id)))
        refused = await client.delete('/api/sessions/' + session_id, headers=_AUTH)
        assert (refused.status, (await refused.json())['error']['code']) == (409, code)
        assert owner.persistence.sessions.get(session_id) is not None


@pytest.mark.asyncio
async def test_nothing_is_served_while_the_deletions_cannot_be_read(served, owner, tmp_path, monkeypatch):
    app, calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        response_id, = _rows(tmp_path, 'resp_%')
        run_id = await _run(client, tmp_path, 'wren')
        _cleanup_never_ran(monkeypatch)
        for session_id in (first.headers['X-Hermes-Session-Id'], run_id):
            assert sessions_cmd._delete(owner.persistence, session_id)

        def locked(self, session_ids):
            raise StoreContention('database is locked')
        with monkeypatch.context() as contended:
            contended.setattr(SQLiteSessionRuntimeRepository, 'deleted_sessions', locked)
            stored = await client.get('/v1/responses/' + response_id, headers=_AUTH)
            assert (stored.status, (await stored.json())['error']['code']) == (503, 'storage_unavailable')
            for stream in (False, True):
                again, text = await _ask(client, 'heron', stream=stream)
                assert again.status == 503 and _error_code(text, False) == 'storage_unavailable', text
            for path in ('/v1/responses', '/v1/runs'):
                assert await _chain(client, response_id, path) == (503, 'storage_unavailable')
            assert await _run_answers(client, run_id, 'wren') == [(503, 'storage_unavailable')] * 3
        assert (await client.get('/v1/responses/' + response_id, headers=_AUTH)).status == 404
    assert calls == ['heron', 'wren']


@pytest.mark.asyncio
async def test_a_restarted_gateway_serves_no_run_while_the_deletions_cannot_be_read(api, served, owner, tmp_path, monkeypatch):
    """The new process has only the stored row to say which session the run came from."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        run_id = await _run(client, tmp_path, 'wren')
    _cleanup_never_ran(monkeypatch)
    assert sessions_cmd._delete(owner.persistence, run_id)
    restarted = APIServerAdapter(PlatformConfig(enabled=True))
    restarted.gateway_runner, restarted._session_db = owner.runner, owner.persistence
    # Opening the store has dropped the text: put it back, as when state.db could not be read then either.
    restarted._run_idempotency_store._conn.execute(
        'UPDATE run_idempotency SET status_json=?, sessions=?',
        (json.dumps({'status': 'completed', 'session_id': run_id, 'output': 'answer wren'}), json.dumps([run_id])))
    restarted._run_idempotency_store._conn.commit()

    def locked(self, session_ids):
        raise StoreContention('database is locked')
    async with TestClient(TestServer(_routes(restarted))) as client:
        with monkeypatch.context() as contended:
            contended.setattr(SQLiteSessionRuntimeRepository, 'deleted_sessions', locked)
            for response in (await client.get('/v1/runs/' + run_id, headers=_AUTH), await _post_run(client, 'wren')):
                assert (response.status, (await response.json())['error']['code']) == (503, 'storage_unavailable')
        assert (await client.get('/v1/runs/' + run_id, headers=_AUTH)).status == 404
    restarted._response_store.close()
    restarted._run_idempotency_store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_a_request_asks_state_db_once_for_its_answer(served, monkeypatch, stream):
    app, _calls = served
    asked, ask = [], SQLiteSessionRuntimeRepository.deleted_sessions
    monkeypatch.setattr(SQLiteSessionRuntimeRepository, 'deleted_sessions', lambda self, ids: asked.append(ids) or ask(self, ids))
    async with TestClient(TestServer(app)) as client:
        first, text = await _ask(client, 'heron', stream=stream)
        assert first.status == 200 and 'answer heron' in text, text
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_deleted_answer_leaves_the_files_of_a_store_the_gateway_has_open(served, owner, tmp_path):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        assert _held(tmp_path, 'answer heron')
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert not _held(tmp_path, 'answer heron')


@pytest.mark.asyncio
@pytest.mark.parametrize('retry', ['next call', 'timer'])
async def test_a_reader_delays_the_scrub_until_it_is_gone(api, served, owner, tmp_path, caplog, retry):
    """The rows go at once; a ``-wal`` cannot be emptied under a reader, which is logged and made good later."""
    app, _calls = served
    names = ('response_store.db', 'runs_idempotency.db', 'state.db')
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        run_id = await _run(client, tmp_path, 'wren')
        readers = [sqlite3.connect(tmp_path / name, isolation_level=None) for name in names]
        for reader in readers:
            reader.execute('BEGIN')
            reader.execute('SELECT COUNT(*) FROM sqlite_master').fetchone()
        began = time.monotonic()
        with caplog.at_level(logging.WARNING):
            for session_id in (first.headers['X-Hermes-Session-Id'], run_id):
                assert sessions_cmd._delete(owner.persistence, session_id)
        assert time.monotonic() - began < 8  # was the store's whole five-second lock wait, for each of them
        assert _rows(tmp_path) == {}
        for name in names:
            assert name + '-wal still holds the text' in caplog.text
        assert _held(tmp_path, 'answer heron') and _held(tmp_path, 'answer wren', 'runs_idempotency.db')
        for reader in readers:
            reader.close()
        if retry == 'timer':
            await _scrub_stores(api)
        else:
            await client.get('/v1/responses/resp_other', headers=_AUTH)
            await _run(client, tmp_path, 'bittern')
        assert not _held(tmp_path, 'answer heron')
        assert not _held(tmp_path, 'answer wren', 'runs_idempotency.db')
        await _scrubbed(tmp_path, 'answer heron')
        await _scrubbed(tmp_path, 'answer wren')


@pytest.mark.asyncio
@pytest.mark.parametrize('gone_first', ['deleted', 'evicted'])
async def test_a_response_gone_before_its_chat_leaves_the_files_with_it(api, served, owner, tmp_path, gone_first):
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        response_id, = _rows(tmp_path, 'resp_%')
        if gone_first == 'deleted':
            assert (await client.delete('/v1/responses/' + response_id, headers=_AUTH)).status == 200
            assert not _held(tmp_path, 'answer heron')
        else:
            api._response_store._max_size = 1
            await _ask(client, 'bittern')
            assert _held(tmp_path, 'answer heron')
        assert _rows(tmp_path, response_id) == {}
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        assert not _held(tmp_path, 'answer heron')


def test_a_run_that_aged_out_before_its_chat_leaves_the_files_with_it(tmp_path):
    runs = RunIdempotencyStore(str(tmp_path / 'runs_idempotency.db'))
    runs.reserve('scope', 'key', 'print', 'run_old', {'status': 'completed', 'output': 'said heron'})
    runs.forget('scope', 'key')
    assert _held(tmp_path, 'said heron', 'runs_idempotency.db')
    forget_deleted_runs(tmp_path)
    assert not _held(tmp_path, 'said heron', 'runs_idempotency.db')
    runs.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('died', ['after the chat', 'after the rows'])
async def test_a_delete_whose_process_died_is_finished_by_a_timer(api, served, owner, tmp_path, monkeypatch, died):
    """Nobody asks for the answer again; the text goes all the same."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        run_id = await _run(client, tmp_path, 'wren')
        with monkeypatch.context() as killed:
            killed.setattr(session_retention, '_scrub_wal', lambda store, **kwargs: None)
            if died == 'after the chat':
                _cleanup_never_ran(killed)
            else:
                for module in (api_server_response_store, api_server_run_idempotency):
                    killed.setattr(module, 'scrub', lambda *args, **kwargs: None)
            for session_id in (first.headers['X-Hermes-Session-Id'], run_id):
                assert sessions_cmd._delete(owner.persistence, session_id)
        assert _held(tmp_path, 'answer heron') and _held(tmp_path, 'answer wren', 'runs_idempotency.db')
        if died == 'after the chat':
            housekeeping_settled_results()
        else:
            await _scrub_stores(api)
        assert not _held(tmp_path, 'answer heron') and not _held(tmp_path, 'answer wren', 'runs_idempotency.db')
        await _scrubbed(tmp_path, 'answer heron')
        await _scrubbed(tmp_path, 'answer wren')


@pytest.mark.asyncio
@pytest.mark.parametrize('routed', [False, True])
async def test_the_adapters_minute_timer_runs_the_scrub(api, tmp_path, monkeypatch, routed):
    home = tmp_path / 'profiles' / 'other' if routed else tmp_path
    home.mkdir(parents=True, exist_ok=True)
    path, ticks = home / 'response_store.db', []
    if routed:  # the store of another profile this server answers for
        api._response_stores[str(home)] = ResponseStore(db_path=str(path))

    async def tick(seconds):
        ticks.append(seconds)
        if len(ticks) > 1:
            raise asyncio.CancelledError
    (api._response_stores[str(home)] if routed else api._response_store).put('resp_old', {'response': {'text': 'answer heron'}})
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('PRAGMA secure_delete=ON')
        conn.execute('DELETE FROM responses')
        mark_scrub_due(conn)
    assert _held(home, 'answer heron')
    monkeypatch.setattr(api_server_runs.asyncio, 'sleep', tick)
    with pytest.raises(asyncio.CancelledError):
        await api._sweep_orphaned_runs()
    assert ticks == [60, 60] and not _held(home, 'answer heron')
    for store in api._response_stores.values():
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('held_open', [True, False])
async def test_nothing_is_served_without_a_state_db(api, served, owner, tmp_path, monkeypatch, held_open):
    """The gateway's open store still knows; without one a missing ``state.db`` is no permission."""
    app, _calls = served
    async with TestClient(TestServer(app)) as client:
        first, _ = await _ask(client, 'heron')
        response_id, = _rows(tmp_path, 'resp_%')
        _cleanup_never_ran(monkeypatch)
        assert sessions_cmd._delete(owner.persistence, first.headers['X-Hermes-Session-Id'])
        if not held_open:
            close_stores_under(tmp_path)
        (tmp_path / 'state.db').rename(tmp_path / 'moved.db')
        if held_open:
            assert api._response_store.get(response_id) is None
        else:
            with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
                api._response_store.get(response_id)


def test_an_evicted_response_is_zeroed_in_the_file(tmp_path):
    path = tmp_path / 'response_store.db'
    store = ResponseStore(max_size=1, db_path=str(path))
    store.put('resp_old', {'response': {'text': 'the heron walked ' * 2000}})
    store.put('resp_new', {'response': {}})
    store.close()
    assert not _held(tmp_path, 'the heron walked')
