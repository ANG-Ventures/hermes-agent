"""The gateway's own delete takes the session's SQLite file with it (card t_9efd679a): the reader undid the hook in
``gateway/session_mutations.py`` and every gateway delete test stayed green."""
import pytest

from persistence_assembly import close_stores_under, open_profile_repair, store_location
from tests.fixtures.storage_read import session_row
from tests.gateway.test_session_authorities_multiplex import _reserve_homes, _runner


@pytest.mark.asyncio
async def test_a_delete_through_the_gateway_moves_the_file_a_fold_left_to_the_trash(tmp_path, monkeypatch):
    from gateway import run
    from gateway.run import _profile_runtime_scope
    from gateway.run_runtime import initialize_gateway_runtime
    from gateway.runtime_ownership import process_ownership
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from gateway.session_mutations import mutate_session

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    root, homes = _reserve_homes(tmp_path, monkeypatch, names=('alpha',))
    process_ownership.reserve([home for _, home in homes])
    runner = None
    try:
        runner = _runner(root, homes)
        await initialize_gateway_runtime(runner)
        _name, home = homes[1]
        authority = runner.session_authorities.for_home(home)
        actor = SessionActor('owner', authority.profile_id,
                             frozenset({'session:create', 'session:read', 'session:control'}), 'socket')
        with _profile_runtime_scope(home, {}):
            ref = create_local_session(authority, actor, {'request_id': 'r', 'source': 'gui',
                                                          'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []})
            (home / 'config.yaml').write_text('persistence:\n  provider: sqlite-sessions\n', encoding='utf-8')  # a heat asks it
            door = open_profile_repair(authority.persistence.scope, read_only=False)
            door.prepare_session_files()
            assert door.heat_session(ref.session_id).status == 'heated'
            assert door.fold_session(ref.session_id).status == 'folded'
            sessions = home / 'sessions'
            assert [path.name for path in sessions.glob('??/*.db')] == [f'{ref.session_id}.db']
            row = session_row(authority.persistence, ref.session_id)
            result = await mutate_session(authority, actor, ref, dict(
                session_id=ref.session_id, request_id='delete', expected_revision=row['runtime_revision'],
                expected_generation=row['runtime_generation'], operation='delete', payload={}))
        assert result.get('deleted_ids') == [ref.session_id]
        assert not list(sessions.glob('??/*.db'))
        assert [entry.name.split('.')[0] for entry in (sessions / '.trash').iterdir()
                if not entry.name.endswith(('-wal', '-shm'))] == [ref.session_id]
    finally:
        for a in list(getattr(runner, 'session_authorities', None) or []):
            close_stores_under(store_location(a.persistence.scope))
        for _, home in homes:
            process_ownership.release(home)
