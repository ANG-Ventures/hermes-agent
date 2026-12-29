"""An exact streaming Chat retry after its session was deleted says so, without the answer, a rerun or a 500."""
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.session_ingress_media import native_inputs_root
from session_retention import after_sessions_removed


@pytest.mark.asyncio
async def test_streaming_retry_after_delete_is_refused_without_the_answer(api, owner):
    calls = []

    async def handle(event):
        from gateway.session_results import execution_result
        calls.append(event.text)
        execution_result.get()['result'] = {'final_response': 'answer', 'messages': []}
        return 'answer'
    owner.runner._handle_message = handle
    app = web.Application()
    app.router.add_post('/v1/chat/completions', api._handle_chat_completions)
    body = {'messages': [{'role': 'user', 'content': 'work'}], 'stream': True}
    headers = {'Idempotency-Key': 'deleted-stream'}
    async with TestClient(TestServer(app)) as client:
        first = await client.post('/v1/chat/completions', json=body, headers=headers)
        assert first.status == 200, await first.text()
        assert 'answer' in await first.text()
        sid = first.headers['X-Hermes-Session-Id']
        removed = owner.persistence.sessions.delete(sid, media_root=str(native_inputs_root()))
        after_sessions_removed(owner.persistence, owner.persistence.scope.profile_dir, removed, reason='delete',
                               primary=sid)
        assert removed
        owner.sessions.pop(sid, None)  # the owner's prune drops the live session with the row
        retry = await client.post('/v1/chat/completions', json=body, headers=headers)
        text = await retry.text()
    assert retry.status == 200, text
    assert 'session_deleted' in text and 'answer' not in text, text
    assert calls == ['work']
