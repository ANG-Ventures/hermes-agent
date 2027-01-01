"""An explicit /yolo OFF on a local session survives a cold owner restore of its creation receipt."""
import asyncio
import json
from datetime import datetime, timedelta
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


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Start a gateway on the same home; its client creates its ``--yolo`` session (same request each time, so same
    id and route). Returns the store, the route and whether approvals are skipped."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from gateway.session_local_recovery import local_adapter
    from gateway.session_managed_worker import _session_yolo
    from approval.gate import clear_session

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    actor = SessionActor('owner', 'fixture', frozenset({'session:create', 'session:read'}), 'socket')
    params = {'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': [], 'yolo': True,
              'request_id': 'revoked'}
    routes = set()

    async def start(instance, **config):
        for route in routes:
            clear_session(route)  # a new process
        store = SessionStore(tmp_path / 'sessions', GatewayConfig(**config))
        store._ensure_loaded()  # the index is loaded before the client comes back
        runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
        authority = await initialize_session_authority(runner, profile_id='fixture', instance_id=instance)
        await asyncio.gather(*getattr(authority, '_mutation_tasks', None) or ())
        live = authority.sessions[create_local_session(authority, actor, params).session_id]
        routes.add(live.route)
        policy = local_adapter(authority).policies[live.source.chat_id]
        return store, live.route, _session_yolo(authority, live.route, policy)

    yield start
    for route in routes:
        clear_session(route)


@pytest.mark.asyncio
@pytest.mark.parametrize('mirrored', [False, True])
@pytest.mark.parametrize('shape', ['plain', 'compacted', 'never used'])
async def test_a_new_state_db_does_not_bring_a_revoked_launch_yolo_back(tmp_path, start, shape, mirrored):
    """sessions.json is older than the `/yolo off`; state.db, which had it, was moved away. The client creates its
    session again with ``--yolo``. *compacted*: the file names a compression child, which the new state.db does not
    know. *never used*: the file's entry is over a day old and had no turn, so the load prunes it. *mirrored*: that
    prune also takes the route out of sessions.json."""
    from hermes_constants import get_hermes_home

    first, route, enabled = await start('first', write_sessions_json=True)
    assert enabled is True
    first.flush()
    old_file = json.loads((tmp_path / 'sessions' / 'sessions.json').read_text())
    if shape == 'compacted':
        old_file[route]['session_id'] = 'child'
    if shape == 'never used':
        long_ago = (datetime.fromisoformat(old_file[route]['created_at']) - timedelta(days=2)).isoformat()
        old_file[route].update(created_at=long_ago, updated_at=long_ago)
    assert first.set_session_yolo(route, False)
    first.close_all_db_handles()
    (tmp_path / 'sessions' / 'sessions.json').write_text(json.dumps(old_file))
    for part in get_hermes_home().glob('state.db*'):
        part.rename(tmp_path / part.name)

    second, again, enabled = await start('second', write_sessions_json=mirrored)
    assert again == route
    assert enabled is False, 'a new state.db revived a revoked --yolo'
    target = second.lookup_by_session_key(route).session_id
    second.close_all_db_handles()  # killed: no save of the whole index

    third, _, enabled = await start('third', write_sessions_json=mirrored)
    assert enabled is False, 'the next start revived a revoked --yolo'
    assert third.lookup_by_session_key(route).session_id == target != 'child'
    third.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('mirrored', [False, True])
async def test_a_lost_route_does_not_bring_a_revoked_launch_yolo_back(start, mirrored):
    """A repair of state.db kept the session, its receipt and the record that sessions.json is finished, and lost the
    route with its `/yolo off`. The finished file is not imported, but it still shows that there was a route."""
    first, route, enabled = await start('first', write_sessions_json=True)
    assert enabled is True
    first.flush()
    first.close_all_db_handles()
    second, _, enabled = await start('second')
    assert enabled is True, 'nobody switched it off yet'
    assert second.set_session_yolo(route, False)
    assert second._routing_file.finished == second._routing_file.on_disk
    rows = second._routing_persistence.routing
    scope = second._routing_scope()
    kept = {key: row for key, row in rows.load_routing_entries(routing_scope=scope).items() if key != route}
    long_ago = (datetime.now() - timedelta(days=2)).isoformat()
    stub = {**second.lookup_by_session_key(route).to_dict(), 'session_key': 'agent:main:telegram:dm:1',
            'session_id': 'never-saved', 'platform': 'telegram', 'origin': None,
            'created_at': long_ago, 'updated_at': long_ago}
    kept[stub['session_key']] = json.dumps(stub)  # the load prunes it, and that save rewrites a mirrored file
    rows.replace_routing_entries(kept, routing_scope=scope)
    second.close_all_db_handles()

    for instance in ('third', 'fourth'):
        store, again, enabled = await start(instance, write_sessions_json=mirrored)
        assert again == route
        assert enabled is False, f'a lost route revived a revoked --yolo at the {instance} start'
        store.close_all_db_handles()
