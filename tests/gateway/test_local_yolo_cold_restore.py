"""An explicit /yolo OFF on a local session survives a cold owner restore of its creation receipt."""
import json
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_cold_restore_keeps_the_persisted_yolo_toggle_and_untoggled_follows_launch(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from gateway.session_managed_worker import _session_yolo
    from approval.gate import clear_session

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    def runner():
        store = SessionStore(tmp_path / 'sessions', GatewayConfig())
        return SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
    first = runner()
    authority = await initialize_session_authority(first, profile_id='fixture', instance_id='first')
    actor = SessionActor('owner', 'fixture', frozenset({'session:create', 'session:read'}), 'socket')
    params = {'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': []}
    revoked = create_local_session(authority, actor, {**params, 'request_id': 'revoked'})
    untouched = create_local_session(authority, actor, {**params, 'request_id': 'untouched'})
    revoked_route = authority.sessions[revoked.session_id].route
    untouched_route = authority.sessions[untouched.session_id].route
    assert first.session_store.set_session_yolo(revoked_route, False)  # owner `/yolo off` on a --yolo launch

    second = runner()  # idle exit, then `hermes -c`: a fresh owner over the same state.db
    cold = await initialize_session_authority(second, profile_id='fixture', instance_id='second')
    assert {revoked.session_id, untouched.session_id} <= set(cold.sessions)
    launch = SimpleNamespace(yolo=True)
    try:
        assert second.session_store.lookup_by_session_key(revoked_route).yolo is False
        assert _session_yolo(cold, revoked_route, launch) is False, 'cold restore revived a revoked --yolo'
        assert second.session_store.lookup_by_session_key(untouched_route).yolo is None
        assert _session_yolo(cold, untouched_route, launch) is True, 'an untoggled entry lost the launch --yolo'
    finally:
        clear_session(revoked_route)
        clear_session(untouched_route)


@pytest.mark.asyncio
@pytest.mark.parametrize('compacted', [False, True])
async def test_a_new_state_db_does_not_bring_a_revoked_launch_yolo_back(tmp_path, monkeypatch, compacted):
    """sessions.json is older than the `/yolo off`; state.db, which had it, was moved away. The client creates its
    session again (same request, so same id and route) with ``--yolo``. *compacted*: the file names a compression
    child, which the new state.db does not know."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from gateway.session_local_recovery import local_adapter
    from gateway.session_managed_worker import _session_yolo
    from approval.gate import clear_session
    from hermes_constants import get_hermes_home

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    actor = SessionActor('owner', 'fixture', frozenset({'session:create', 'session:read'}), 'socket')
    params = {'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': [], 'yolo': True,
              'request_id': 'revoked'}

    async def start(instance, **config):
        store = SessionStore(tmp_path / 'sessions', GatewayConfig(**config))
        runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
        authority = await initialize_session_authority(runner, profile_id='fixture', instance_id=instance)
        live = authority.sessions[create_local_session(authority, actor, params).session_id]
        policy = local_adapter(authority).policies[live.source.chat_id]
        return store, live.route, _session_yolo(authority, live.route, policy)

    first, route, enabled = await start('first', write_sessions_json=True)
    try:
        assert enabled is True
        first.flush()
        old_file = json.loads((tmp_path / 'sessions' / 'sessions.json').read_text())
        if compacted:
            old_file[route]['session_id'] = 'child'
        assert first.set_session_yolo(route, False)
        first.close_all_db_handles()
        (tmp_path / 'sessions' / 'sessions.json').write_text(json.dumps(old_file))
        for part in get_hermes_home().glob('state.db*'):
            part.rename(tmp_path / part.name)
        clear_session(route)

        second, again, enabled = await start('second')
        assert again == route
        assert enabled is False, 'a new state.db revived a revoked --yolo'
        second.close_all_db_handles()
    finally:
        clear_session(route)
