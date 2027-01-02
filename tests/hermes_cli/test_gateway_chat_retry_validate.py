"""Classic /retry validates the target turn before rewinding it (dokterdok N92): real authority,
SQLite and AuthorityConnection.dispatch; an image turn is refused with nothing archived, a text-parts
turn is resubmitted as its lossless text, and stays its writer's."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


class _Bridge:
    def __init__(self, connection):
        self.connection, self.events = connection, asyncio.Queue()

    async def rpc(self, method, **params):
        from hermes_cli.gateway_client import GatewayClientError
        reply = await self.connection.dispatch({'id': 1, 'method': method, 'params': params})
        if 'error' in reply:
            raise GatewayClientError(reply['error']['message'])
        return reply['result']


IMAGE = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA=='}}


def _with_task_list(text, writer):
    """The stored row a compaction made of *text* when it folded the live task list into it."""
    from agent.session_persistence import replace_context_note
    from tools.todo_tool import TODO_INJECTION_FOOTER, TODO_INJECTION_HEADER
    row = {'role': 'user', 'content': text, 'origin': writer}
    note = f'{TODO_INJECTION_HEADER}\n- [ ] 1. old step (pending)\n{TODO_INJECTION_FOOTER}'
    replace_context_note(row, text, f'{text}\n\n{note}', note)
    return row


RESUMED = '[System note: Your previous turn was interrupted mid-run. The interrupted request was:]\n\nship X'


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('content, writer, submitted', [
    ([{'type': 'text', 'text': 'what is '}, {'type': 'text', 'text': 'this?'}], 'human', ['what is this?']),
    ([{'type': 'text', 'text': 'what is this?'}, IMAGE], 'human', None),
    ('card t_1 is done', 'wake', ['card t_1 is done']),
    (_with_task_list('card t_1 is done', 'wake'), 'wake', ['card t_1 is done']),
    (_with_task_list('ship X', 'human'), 'human', ['ship X']),
    ({'role': 'user', 'content': RESUMED, 'origin': 'continuation', 'display_kind': 'auto_continue'},
     'continuation', [RESUMED]),
    ({'role': 'user', 'content': 'card t_1 is done', 'origin': 'wake', 'display_kind': 'internal_notification'},
     'wake', {'off': [], 'shadow': [], 'on': ['card t_1 is done']}),  # as a gateway stores its wake
])
async def test_retry_refuses_an_unresendable_turn_before_rewinding(
        tmp_path, monkeypatch, mode, content, writer, submitted):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
    from gateway.written import client_origin
    from session_rules import origin
    from hermes_cli.gateway_chat_commands import run_command
    from hermes_cli.gateway_client import GatewayClientError
    from hermes_cli.gateway_mutations import PreparedMutations

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _evict_cached_agent=lambda route: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='owner')
    db = authority.persistence
    monkeypatch.setattr(origin, '_mode', lambda *_args, **_kwargs: mode)
    try:
        connection = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})
        ref = create_local_session(authority, connection.actor, {
            'request_id': 'cli', 'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
        row = content if isinstance(content, dict) else {'role': 'user', 'content': content, 'origin': writer}
        seed_messages(db, ref.session_id, dict(row),
                      {'role': 'assistant', 'content': 'earlier answer'})
        view = SimpleNamespace(client=_Bridge(connection), session_id=ref.session_id,
                               mutations=PreparedMutations(), submit=AsyncMock(), generation=0)
        active = lambda: len(transcript_rows(db, ref.session_id))
        if isinstance(submitted, dict):
            submitted = submitted[mode]
        if submitted is None:
            with pytest.raises(GatewayClientError, match=r'^/retry: retry does not support media'):
                await run_command(view, '/retry', '')
            assert active() == 2 and not view.submit.called
        else:
            await run_command(view, '/retry', '')
            assert active() == (0 if submitted else 2)
            assert [call.args[0] for call in view.submit.await_args_list] == submitted
            # What the gateway stamps on the text this client now sends.
            for text in submitted:
                assert client_origin(authority.sessions[ref.session_id].host_prompts, text) == writer
    finally:
        store.close_all_db_handles()
