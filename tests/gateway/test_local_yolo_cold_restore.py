"""An explicit /yolo OFF on a local session survives a cold owner restore of its creation receipt."""
import asyncio
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import gateway.session_persistence as session_persistence
from approval.yolo import off_status, switch_gateway_yolo
from gateway.session_persistence import routing_file_key
from gateway.session_routing_state import file_version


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

    def enabled(authority, sid, route, *, started=True):
        if started:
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
        if chosen is False:  # the older file and the receipt have no choice, and the launch said --yolo
            assert enabled(authority, sid, route, started=False) is False
            assert enabled(authority, sid, route) is False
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
    id and route). Returns the store, the route and whether approvals are skipped. ``client=False``: the gateway is
    killed as soon as it has started, before any background work and before a client is back. While ``start.unread``
    is true no store can read state.db's routing index, while ``start.record_unread`` is true not its record of the
    routes it lost."""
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

    async def start(instance, client=True, **config):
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
        meta = store._routing_persistence.state_meta
        read_meta = meta.get

        def get(key):
            if start.record_unread and 'sessions_json_only_routes' in key:
                raise sqlite3.OperationalError('disk I/O error')
            return read_meta(key)

        monkeypatch.setattr(meta, 'get', get)
        store._ensure_loaded()  # the index is loaded before the client comes back
        runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)
        authority = start.authority = await initialize_session_authority(runner, profile_id='fixture', instance_id=instance)
        if not client:
            for task in getattr(authority, '_mutation_tasks', None) or ():
                task.cancel()
            store.close_all_db_handles()
            return
        await asyncio.gather(*getattr(authority, '_mutation_tasks', None) or ())
        live = authority.sessions[create_local_session(authority, actor, params).session_id]
        routes.add(live.route)
        policy = local_adapter(authority).policies[live.source.chat_id]
        return store, live.route, _session_yolo(authority, live.route, policy)

    start.unread = start.record_unread = False
    yield start
    for route in routes:
        clear_session(route)


@pytest.mark.asyncio
@pytest.mark.parametrize('mirrored', [False, True])
@pytest.mark.parametrize('client_waits', [False, True])
@pytest.mark.parametrize('shape', ['plain', 'compacted', 'never used'])
async def test_a_new_state_db_does_not_bring_a_revoked_launch_yolo_back(tmp_path, start, shape, client_waits, mirrored):
    """sessions.json is older than the `/yolo off`; state.db, which had it, was moved away. The client creates its
    session again with ``--yolo``. *compacted*: the file names a compression child, which the new state.db does not
    know. *never used*: the file's entry is over a day old and had no turn, so the load prunes it. *mirrored*: that
    prune also takes the route out of sessions.json. *client_waits*: the gateway starts once more before the client is
    back."""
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

    if client_waits:
        await start('unvisited', client=False, write_sessions_json=mirrored)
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
@pytest.mark.parametrize('killed', [False, True])
@pytest.mark.parametrize('mirrored', [False, True])
async def test_a_lost_route_does_not_bring_a_revoked_launch_yolo_back(start, mirrored, killed):
    """A repair of state.db kept the session, its receipt and the record that sessions.json is finished, and lost the
    route with its `/yolo off`. The finished file is not imported, but it still shows that there was a route. *killed*:
    the first start after the repair dies right after it has restored the session."""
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

    if killed:
        await start('killed', client=False, write_sessions_json=mirrored)
    for instance in ('third', 'fourth'):
        store, again, enabled = await start(instance, write_sessions_json=mirrored)
        assert again == route
        assert enabled is False, f'a lost route revived a revoked --yolo at the {instance} start'
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('kept', [True, False])
async def test_an_off_that_is_only_noted_revokes_the_launch_yolo(tmp_path, monkeypatch, start, kept):
    """Nobody had switched the session before, so no row says ON. state.db and sessions.json take no write. *kept*:
    sessions.json outlives the outage. Until a later /new: then the launch decides again."""
    first, route, enabled = await start('first', write_sessions_json=True)
    assert enabled is True
    first.flush()
    first.close_all_db_handles()

    def refuse(*_args, **_kwargs):
        raise OSError('no space left on device')
    start.unread = True
    second, _, _ = await start('second')
    with monkeypatch.context() as full_disk:
        for name in ('replace_routing_entries', 'upsert_routing_entry'):
            full_disk.setattr(second._routing_persistence.routing, name, refuse)
        full_disk.setattr(session_persistence, 'write_routing_file', refuse)
        assert switch_gateway_yolo(route, False, second) == 'disabled' and off_status(route, second) == 'status_off'
        second.close_all_db_handles()
    start.unread = False
    if not kept:
        (tmp_path / 'sessions' / 'sessions.json').unlink()
    for instance in ('third', 'fourth', 'fifth'):
        store, _, enabled = await start(instance)
        assert enabled is False, f'the {instance} start revived a revoked --yolo'
        assert off_status(route, store) == 'status_off'
        if instance != 'fifth':
            store.close_all_db_handles()
    assert store.set_session_yolo(route, None)
    store.close_all_db_handles()
    sixth, _, enabled = await start('sixth')
    assert enabled is True
    sixth.close_all_db_handles()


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


@pytest.mark.asyncio
async def test_an_outage_start_that_prunes_a_lost_route_does_not_bring_a_revoked_launch_yolo_back(
        tmp_path, start, monkeypatch):
    """The start that prunes the route from a mirrored sessions.json cannot read state.db's index yet; once it can, the
    index has no such route."""
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from hermes_constants import get_hermes_home

    first, route, _ = await start('first', write_sessions_json=True)
    first.flush()
    path = tmp_path / 'sessions' / 'sessions.json'
    file = json.loads(path.read_text())
    long_ago = (datetime.now() - timedelta(days=2)).isoformat()
    file[route].update(created_at=long_ago, updated_at=long_ago)
    first.close_all_db_handles()
    path.write_text(json.dumps(file))
    for part in get_hermes_home().glob('state.db*'):
        part.rename(tmp_path / part.name)

    store = SessionStore(tmp_path / 'sessions', GatewayConfig(write_sessions_json=True))

    def unreadable(**_):
        raise sqlite3.OperationalError('disk I/O error')

    with monkeypatch.context() as outage:
        outage.setattr(store._routing_persistence.routing, 'load_routing_entries', unreadable)
        store._ensure_loaded()
        assert store._state.awaits_db_reconcile
    store._ensure_loaded()
    assert not store._state.awaits_db_reconcile
    store.drain_sessions_json_writes()
    assert route not in json.loads(path.read_text())
    store.close_all_db_handles()

    second, again, enabled = await start('second', write_sessions_json=True)
    assert again == route
    assert enabled is False, 'the next start revived a revoked --yolo'
    second.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('record', ['read', 'unreadable'])
async def test_an_outage_start_does_not_bring_back_a_yolo_revoked_on_a_recorded_lost_route(
        tmp_path, start, monkeypatch, record):
    """state.db lost the route with its `/yolo off`; only the record an earlier start made of it is left, and the outage
    start cannot read that either. *record*: whether it can be read once the routing index can; if not, off wins."""
    first, route, _ = await start('first', write_sessions_json=True)
    first.flush()
    assert first.set_session_yolo(route, False)
    _edit_row(first, route)
    first.close_all_db_handles()
    await start('killed', client=False)
    (tmp_path / 'sessions' / 'sessions.json').unlink()

    start.unread = True
    second, again, enabled = await start('second')
    assert again == route
    assert enabled is False
    if record == 'unreadable':
        def unreadable(_key):
            raise sqlite3.OperationalError('disk I/O error')

        monkeypatch.setattr(second._routing_persistence.state_meta, 'get', unreadable)
    start.unread = False
    assert second.lookup_by_session_key(route).yolo is False, 'the end of the outage revived a revoked --yolo'
    second.close_all_db_handles()

    third, _, enabled = await start('third')
    assert enabled is False, 'the next start revived a revoked --yolo'
    third.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_start_that_cannot_read_the_lost_routes_does_not_bring_a_revoked_launch_yolo_back(tmp_path, start):
    """state.db answers with its routes, without the revoked session's, and only its record of the lost ones cannot be
    read. A ``--yolo`` session that this process creates is not in doubt."""
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session

    first, route, _ = await start('first', write_sessions_json=True)
    first.flush()
    assert first.set_session_yolo(route, False)
    _edit_row(first, route)
    first.close_all_db_handles()
    await start('killed', client=False)
    (tmp_path / 'sessions' / 'sessions.json').unlink()

    start.record_unread = True
    second, again, enabled = await start('second')
    assert again == route
    assert second._routing_db_loaded
    assert enabled is False, 'an unread record revived a revoked --yolo'
    new = create_local_session(
        start.authority, SessionActor('owner', 'fixture', frozenset({'session:create', 'session:read'}), 'socket'),
        {'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': [], 'yolo': True, 'request_id': 'new'})
    assert second.lookup_by_session_key(start.authority.sessions[new.session_id].route).yolo is None
    second.close_all_db_handles()

    start.record_unread = False
    third, _, enabled = await start('third')
    assert enabled is False, 'the next start revived a revoked --yolo'
    third.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('chosen', [None, False])
async def test_a_resume_in_the_outage_of_a_session_known_by_its_receipt_keeps_no_off_nobody_sent(start, chosen):
    """/resume puts a new entry in the place of the receipt's, and state.db turns out to have no row for the route. An
    off the user sent in the outage stays. A local route only takes a session of its own receipt: an earlier part of the
    compacted conversation."""
    from persistence.conversation.sessions import NewSession

    first, route, _ = await start('first')
    parent = first.lookup_by_session_key(route).session_id
    first.persistence.sessions.end(parent, 'compression')
    first.persistence.sessions.create(NewSession(session_id='child', source='local', parent_session_id=parent))
    first.flush()
    _edit_row(first, route)
    first.close_all_db_handles()

    start.unread = True
    second, _, enabled = await start('second')
    assert enabled is False
    loaded = second._entries[route]
    if chosen is False:
        second.set_session_yolo(route, False)
    assert loaded.session_id == 'child'
    resumed = second.switch_session(route, parent)
    assert resumed is second._entries[route] is not loaded
    assert resumed.yolo is False
    start.unread = False
    entry = second.lookup_by_session_key(route)
    assert (entry.session_id, entry.yolo) == (parent, chosen)
    second.close_all_db_handles()


@pytest.fixture
def lost_routes(tmp_path, monkeypatch):
    """``lost_routes(n)``: a home whose sessions.json has the routes of *n* local sessions and whose state.db has only
    their receipts. Returns a runner on it, with the routing index loaded, and the sessions' ids."""
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session

    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    actor = SessionActor('owner', 'fixture', frozenset({'session:create', 'session:read'}), 'socket')

    def runner(home):
        store = SessionStore(home, GatewayConfig())
        return SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False)

    async def lost_routes(count):
        home = tmp_path / f'sessions-{count}'
        before = runner(home)
        store = before.session_store
        authority = await initialize_session_authority(before, profile_id='fixture', instance_id=f'before-{count}')
        ids = [create_local_session(authority, actor, {
            'source': 'cli', 'cwd': str(tmp_path), 'model': 'frozen', 'toolsets': [], 'yolo': True,
            'request_id': f'{count}-{n}'}).session_id for n in range(count)]
        routes = {authority.sessions[sid].route: store.lookup_by_session_key(authority.sessions[sid].route).to_dict()
                  for sid in ids}
        store.flush()
        (home / 'sessions.json').write_text(json.dumps(routes))
        store._routing_persistence.state_meta.set(
            routing_file_key(home), file_version((home / 'sessions.json').read_bytes()))
        store._routing_persistence.routing.replace_routing_entries({}, routing_scope=store._routing_scope())
        store.close_all_db_handles()
        after = runner(home)
        after.session_store._ensure_loaded()
        return after, ids

    return lost_routes


@pytest.mark.asyncio
async def test_a_restore_on_the_loop_does_not_wait_for_another_writer(lost_routes):
    """A client's restore runs on the gateway's event loop, so it may not wait while another process writes."""
    from hermes_constants import get_hermes_home
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local_recovery import restore_local_session

    runner, (sid,) = await lost_routes(1)
    authority = await initialize_session_authority(runner, profile_id='fixture', instance_id='after')
    await asyncio.gather(*getattr(authority, '_mutation_tasks', None) or ())
    store, route = runner.session_store, authority.sessions[sid].route
    del authority.sessions[sid], store._entries[route]  # retired from memory: the next touch restores it
    writer = sqlite3.connect(get_hermes_home() / 'state.db', isolation_level=None, check_same_thread=False)
    writer.execute('BEGIN IMMEDIATE')
    gave_up = threading.Event()
    timer = threading.Timer(8, lambda: (gave_up.set(), writer.rollback()))
    timer.start()
    try:
        restore_local_session(authority, sid)
        assert not gave_up.is_set(), 'the restore waited for the other writer'
    finally:
        timer.cancel()
        timer.join()
        writer.close()
    assert store.lookup_by_session_key(route).yolo is False
    store.close_all_db_handles()


@pytest.mark.asyncio
async def test_startup_does_not_scan_the_index_for_each_session_it_restores(lost_routes, monkeypatch):
    from gateway.session_authority import initialize_session_authority

    async def scans(count):
        runner, ids = await lost_routes(count)
        store, seen = runner.session_store, []
        scan = store._assert_unique_session_routes
        monkeypatch.setattr(store, '_assert_unique_session_routes', lambda *a, **k: (seen.append(1), scan(*a, **k))[1])
        authority = await initialize_session_authority(runner, profile_id='fixture', instance_id=f'after-{count}')
        await asyncio.gather(*getattr(authority, '_mutation_tasks', None) or ())
        assert all(store.lookup_by_session_key(authority.sessions[sid].route).yolo is False for sid in ids)
        store.close_all_db_handles()
        return len(seen)

    assert await scans(2) == await scans(6)
