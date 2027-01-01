"""An explicit /yolo OFF on a local session survives a cold owner restore of its creation receipt."""
import asyncio
import json
from datetime import datetime, timedelta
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


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Start a gateway on the same home; its client creates its ``--yolo`` session (same request each time, so same
    id and route). Returns the store, the route and whether approvals are skipped. While ``start.unread`` is true no
    store can read state.db's routing index."""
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
        rows = store._routing_persistence.routing
        read = rows.load_routing_entries

        def load_routing_entries(**kwargs):
            if start.unread:
                raise OSError('state.db cannot be read')
            return read(**kwargs)

        monkeypatch.setattr(rows, 'load_routing_entries', load_routing_entries)
        store._ensure_loaded()  # the index is loaded before the client comes back
        runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
        authority = start.authority = await initialize_session_authority(runner, profile_id='fixture', instance_id=instance)
        await asyncio.gather(*getattr(authority, '_mutation_tasks', None) or ())
        live = authority.sessions[create_local_session(authority, actor, params).session_id]
        routes.add(live.route)
        policy = local_adapter(authority).policies[live.source.chat_id]
        return store, live.route, _session_yolo(authority, live.route, policy)

    start.unread = False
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


def _edit_row(store, route, **changes):
    """Change *route*'s row in state.db; without *changes*, drop it."""
    rows, scope = store._routing_persistence.routing, store._routing_scope()
    kept = rows.load_routing_entries(routing_scope=scope)
    row = json.loads(kept.pop(route))
    if changes:
        kept[route] = json.dumps({**row, **changes})
    rows.replace_routing_entries(kept, routing_scope=scope)


@pytest.mark.asyncio
@pytest.mark.parametrize('outage', [True, False])
async def test_a_row_that_cannot_be_parsed_does_not_bring_a_revoked_launch_yolo_back(start, outage):
    """The row with the `/yolo off` is there, but another field of it is broken. There is no sessions.json."""
    first, route, _ = await start('first')
    assert first.set_session_yolo(route, False)
    _edit_row(first, route, updated_at='invalid')
    first.close_all_db_handles()

    start.unread = outage
    second, again, enabled = await start('second')
    assert again == route
    assert enabled is False, 'a broken row revived a revoked --yolo'
    start.unread = False
    assert second.lookup_by_session_key(route).yolo is False
    second.flush()
    second.close_all_db_handles()

    third, _, enabled = await start('third')
    assert enabled is False, 'the row that replaced the broken one lost the off'
    third.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_clock_set_back_does_not_bring_a_revoked_launch_yolo_back(start, monkeypatch):
    """The receipt's time is later than the outage start, and still no proof that this process made the session."""
    from gateway import session_lifecycle

    now = session_lifecycle._now
    with monkeypatch.context() as clock:
        clock.setattr(session_lifecycle, '_now', lambda: now() + timedelta(hours=1))
        first, route, _ = await start('first')
    assert first.lookup_by_session_key(route).created_at > now()
    assert first.set_session_yolo(route, False)
    first.close_all_db_handles()

    start.unread = True
    second, _, enabled = await start('second')
    assert enabled is False, 'a clock set back revived a revoked --yolo'
    start.unread = False
    assert second.lookup_by_session_key(route).yolo is False
    second.close_all_db_handles()


@pytest.mark.asyncio
async def test_an_idle_session_reopened_in_the_outage_keeps_no_off_nobody_sent(start):
    """The reopening puts a new entry in the place of the receipt's first one. state.db turns out to have no row for
    it, so the launch decides."""
    from gateway.session_local_recovery import restore_local_session

    first, route, _ = await start('first')
    first.flush()
    _edit_row(first, route)
    first.close_all_db_handles()

    start.unread = True
    second, _, enabled = await start('second')
    assert enabled is False
    loaded = second._entries[route]
    del start.authority.sessions[loaded.session_id]
    restore_local_session(start.authority, loaded.session_id)
    assert second._entries[route] is not loaded
    assert second._entries[route].yolo is False
    start.unread = False
    assert second.lookup_by_session_key(route).yolo is None
    second.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('chosen', [None, False, True, 'no row'])
async def test_an_outage_start_with_an_old_file_entry_takes_the_choice_state_db_has(tmp_path, start, chosen):
    """The load prunes the file's entry (over a day old, no turn), so only the receipt is left. 'no row': state.db lost
    the route, which the file still shows, so the off stays."""
    first, route, _ = await start('first', write_sessions_json=True)
    first.flush()
    path = tmp_path / 'sessions' / 'sessions.json'
    old_file = json.loads(path.read_text())
    long_ago = (datetime.fromisoformat(old_file[route]['created_at']) - timedelta(days=2)).isoformat()
    old_file[route].update(created_at=long_ago, updated_at=long_ago)
    if chosen == 'no row':
        _edit_row(first, route)
    else:
        first.set_session_yolo(route, chosen)
    first.close_all_db_handles()
    path.write_text(json.dumps(old_file))

    start.unread = True
    second, _, enabled = await start('second')
    assert enabled is False
    start.unread = False
    assert second.lookup_by_session_key(route).yolo is (False if chosen == 'no row' else chosen)
    second.close_all_db_handles()
