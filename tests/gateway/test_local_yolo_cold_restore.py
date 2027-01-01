"""An explicit /yolo OFF on a local session survives a cold owner restore of its creation receipt."""
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('chosen, kept', [(None, 'file'), (False, 'file'), (True, 'file'),
                                          (None, 'receipt'), (False, 'receipt'), (True, 'receipt'), (None, 'no row')])
async def test_an_outage_start_saves_no_off_over_the_choice_state_db_has(tmp_path, monkeypatch, chosen, kept):
    """The start restores a ``--yolo`` session while state.db's routing index cannot be read: off until it answers,
    then what state.db says, also at the next start. None: nobody switched it, so the launch decides. *kept*: what
    the broken start can read. By default there is no sessions.json, so only the creation receipt; 'no row': state.db
    turns out to have no route either, so no choice is recorded anywhere."""
    mirrored = kept == 'file'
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
              'request_id': 'launched'}

    def unreadable(**_kwargs):
        raise OSError('state.db cannot be read')

    async def start(instance, *, outage=None, **config):
        store = SessionStore(tmp_path / 'sessions', GatewayConfig(**config))
        if outage is not None:
            outage.setattr(store._routing_persistence.routing, 'load_routing_entries', unreadable)
        runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
        return store, await initialize_session_authority(runner, profile_id='fixture', instance_id=instance)

    def enabled(authority, sid, route):
        clear_session(route)  # what a new process starts with
        policy = local_adapter(authority).policies[authority.sessions[sid].source.chat_id]
        assert policy.yolo is True
        return _session_yolo(authority, route, policy)

    first, authority = await start('first', write_sessions_json=mirrored)
    sid = create_local_session(authority, actor, params).session_id
    route = authority.sessions[sid].route
    first.flush()
    first.close_all_db_handles()
    assert (tmp_path / 'sessions' / 'sessions.json').exists() is mirrored
    new_route = None
    try:
        second, _ = await start('second')
        second.set_session_yolo(route, chosen)
        if kept == 'no row':
            assert second.persistence.routing.sweep_routing_entries_for_sessions([sid])
        second.close_all_db_handles()

        with monkeypatch.context() as outage:
            broken, authority = await start('broken', outage=outage)
            assert enabled(authority, sid, route) is False
            # Launched in the outage: nobody can have switched it off before.
            new = create_local_session(authority, actor, {**params, 'request_id': 'new'}).session_id
            new_route = authority.sessions[new].route
            assert enabled(authority, new, new_route) is True
        assert broken.lookup_by_session_key(route).yolo is chosen
        broken.close_all_db_handles()

        again, authority = await start('again')
        assert again.lookup_by_session_key(route).yolo is chosen
        assert enabled(authority, sid, route) is (chosen is not False)
        assert enabled(authority, new, new_route) is True
        again.close_all_db_handles()
    finally:
        clear_session(route)
        clear_session(new_route)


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
