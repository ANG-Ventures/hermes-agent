"""Classic /retry keeps its prepared rewind until the post-rewind refresh lands: real authority,
SQLite and AuthorityConnection.dispatch; the one session.resume after the rewind is dropped, so the
user's repeat must replay the same rewind (one turn removed, the second question resent), never
re-derive a target from the already-shortened transcript."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")  # symbolic profile ids are relative homes


class _DropRefreshOnce:
    def __init__(self, connection):
        self.connection, self.events = connection, asyncio.Queue()
        self.mutated, self.dropped = False, False

    async def rpc(self, method, **params):
        from hermes_cli.gateway_client import GatewayClientError
        if method == 'session.resume' and self.mutated and not self.dropped:
            self.dropped = True
            raise GatewayClientError('connection lost')
        reply = await self.connection.dispatch({'id': 1, 'method': method, 'params': params})
        if 'error' in reply:
            raise GatewayClientError(reply['error']['message'])
        if method == 'session.mutate':
            self.mutated = True
        return reply['result']


@pytest.mark.asyncio
async def test_retry_after_a_lost_refresh_replays_the_same_rewind(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session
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
    try:
        connection = AuthorityConnection(authority, object(), {'user_id': 'human', 'profile_id': 'fixture'})
        ref = create_local_session(authority, connection.actor, {
            'request_id': 'cli', 'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
        for role, text in [('user', 'first question'), ('assistant', 'first answer'),
                           ('user', 'second question'), ('assistant', 'second answer')]:
            seed_messages(db, ref.session_id, {'role': role, 'content': text})
        client = _DropRefreshOnce(connection)
        view = SimpleNamespace(client=client, session_id=ref.session_id,
                               mutations=PreparedMutations(), submit=AsyncMock(), generation=0)
        with pytest.raises(GatewayClientError, match='connection lost'):
            await run_command(view, '/retry', '')
        await run_command(view, '/retry', '')
        remaining = [row['content'] for row in transcript_rows(db, ref.session_id)]
        assert remaining == ['first question', 'first answer']
        assert [call.args[0] for call in view.submit.await_args_list] == ['second question']
        # Fork /redo: the replayed rewind was banked once, so one operation puts everything back.
        assert len(view.mutations.undone[ref.session_id]) == 1
        await run_command(view, '/redo', '2')
        assert [row['content'] for row in transcript_rows(db, ref.session_id)] == [
            'first question', 'first answer', 'second question', 'second answer']
        assert view.mutations.undone[ref.session_id] == []
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_undo_repeated_after_a_lost_refresh_replays_although_the_session_is_already_empty(monkeypatch):
    """The first /undo emptied the session and lost its refresh: the repeat must not stop at "no messages"."""
    from hermes_cli import gateway_chat_confirm
    from hermes_cli.gateway_chat_commands import run_command
    from hermes_cli.gateway_client import GatewayClientError
    from hermes_cli.gateway_mutations import PreparedMutations

    rows, asked, sent = [{'row_id': 7, 'role': 'user', 'content': 'only question'}], [], []

    async def rpc(method, **params):
        if method == 'session.mutate':
            sent.append(params['request_id'])
            rows.clear()
            return {'rewound_count': 1, 'rewound_ids': [7], 'target_message': {'content': 'only question'}}
        if len(sent) == 1 and not rows and len(asked) == 1:
            raise GatewayClientError('connection lost')
        return {'messages': list(rows), 'revision': 1, 'execution_generation': 1}

    async def confirm(view, count, typed):
        asked.append((count, typed))
        return True

    monkeypatch.setattr(gateway_chat_confirm, 'confirm_undo', confirm)
    view = SimpleNamespace(client=SimpleNamespace(rpc=rpc), session_id='s', mutations=PreparedMutations(),
                           generation=0, prefill='')
    with pytest.raises(GatewayClientError, match='connection lost'):
        await run_command(view, '/undo', '')
    await run_command(view, '/undo', '')
    assert view.prefill == 'only question' and view.mutations.undone['s'] == [[7]]
    assert len(sent) == 1
    await run_command(view, '/undo', '')  # now it really is empty: said without asking
    assert len(asked) == 2
