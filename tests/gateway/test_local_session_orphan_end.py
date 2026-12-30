"""Local sessions nobody closed end on the gateway, and only open ones come back at boot (#143547).

LC-35: a killed terminal or dropped socket detached with no ``end_reason``, and nothing ever ended
the row. LC-37: a gateway stop with a viewer attached left the row open for good. LC-36: every
receipt, ended or not, was restored into the live registry on each boot. The turn itself keeps
running (fork: a person's turn with no client is stopped once idle for ``dashboard.ws_orphan_activity_stale_s``,
last tests here); the row ends once it settles, through the epoch-fenced viewer-close path.
"""
import asyncio
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.waiting import async_wait_until


async def _owner(tmp_path, monkeypatch):
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'platform_toolsets': {'cli': []}})
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    finalized = []

    async def finalize(**kwargs):
        finalized.append(kwargs['reason'])
        return []

    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None,
                             _finalize_session_off_loop=finalize)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id='owner')
    return authority, finalized


def _viewer(authority):
    from gateway.session_controls import AuthorityConnection
    return AuthorityConnection(authority, SimpleNamespace(write=lambda frame: None), {'user_id': 'owner'})


async def _attach(authority, sid):
    viewer = _viewer(authority)
    reply = await viewer.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': sid}})
    assert 'result' in reply, reply
    return viewer, reply['result']


def _create(authority, text='earlier turn'):
    from gateway.session_local import create_local_session
    ref = create_local_session(authority, _viewer(authority).actor, {
        'request_id': text, 'source': 'gui', 'cwd': str(authority.persistence.scope.profile_dir), 'model': 'm',
        'toolsets': []})
    seed_messages(authority.persistence, ref.session_id, {'role': 'user', 'content': text})
    return ref


def _capture_timers(monkeypatch):
    """The grace timer's (delay, callback), fired by the test instead of after a real wait."""
    import gateway.session_viewer_close as viewer_close
    armed = []

    def call_later(loop, delay, callback):
        armed.append((delay, callback))
        return loop.call_later(3600, callback)
    monkeypatch.setattr(viewer_close, '_call_later', call_later, raising=False)
    return armed


def _stale_rows(monkeypatch):
    """Every restored row already idle past the legacy TTL, so the startup arm uses the plain grace."""
    import gateway.session_viewer_close as viewer_close
    monkeypatch.setattr(viewer_close, 'STARTUP_IDLE_S', 0.0, raising=False)


def _stored_close(db, sid):
    return db.state_meta.get('gateway.viewer_close.v1:' + sid)


@pytest.mark.asyncio
async def test_a_dropped_viewer_ends_the_session_after_its_turn_settles(tmp_path, monkeypatch):
    import gateway.session_finite as finite
    import agent.subagents.background as delegation

    armed = _capture_timers(monkeypatch)
    authority, finalized = await _owner(tmp_path, monkeypatch)
    db, ref = authority.persistence, _create(authority)
    sid, user = ref.session_id, authority.sessions[ref.session_id].source.user_id
    viewer, _ = await _attach(authority, sid)
    started, release, executed, refused = asyncio.Event(), asyncio.Event(), [], []

    async def execute(authority, ref, row):
        started.set()
        await release.wait()
        executed.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(delegation, 'refuse_for_session', lambda *a, **k: refused.append(a))
    monkeypatch.setattr(delegation, 'interrupt_for_session', lambda *a, **k: refused.append(k))
    db.admissions.admit(epoch=authority.epoch, principal_id=user, session_id=sid,
                        request_id='r1', payload={'text': 'long turn'})
    authority._schedule(ref)
    await asyncio.wait_for(started.wait(), 10)

    await viewer.close()  # the terminal is killed: no end_reason
    assert [delay for delay, _ in armed] == [300.0]
    armed[0][1]()
    await async_wait_until(lambda: _stored_close(db, sid) is not None)
    # The turn keeps running and nothing it started is refused; the row stays open meanwhile.
    assert session_row(db, sid)['ended_at'] is None and executed == [] and refused == []

    release.set()
    await async_wait_until(lambda: finalized == ['ws_orphan_reap'])  # the end hooks run after the stamp
    assert session_row(db, sid)['end_reason'] == 'ws_orphan_reap'
    assert executed == ['long turn'] and _stored_close(db, sid) is None

    db.admissions.admit(epoch=authority.epoch, principal_id=user, session_id=sid,
                        request_id='r2', payload={'text': 'next turn'})
    authority._schedule(ref)
    await async_wait_until(lambda: executed == ['long turn', 'next turn'])
    await async_wait_until(lambda: not db.admissions.list(session_id=sid))
    assert session_row(db, sid)['ended_at'] is None  # reopened on the same id


@pytest.mark.asyncio
async def test_a_viewer_back_within_the_grace_keeps_the_session_open(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority, finalized = await _owner(tmp_path, monkeypatch)
    sid = _create(authority).session_id
    viewer, _ = await _attach(authority, sid)
    await viewer.close()
    await _attach(authority, sid)
    assert authority.orphan_closes == {}

    armed[0][1]()  # a timer that fired anyway finds the viewer back
    await asyncio.sleep(0)
    assert authority.pending_closes == {} and _stored_close(authority.persistence, sid) is None
    assert session_row(authority.persistence, sid)['ended_at'] is None and finalized == []


@pytest.mark.asyncio
async def test_an_orphan_end_leaves_an_unknown_turn_for_its_user(tmp_path, monkeypatch):
    """Nobody closed the session, so nobody decided to drop the turn a hard-killed owner lost."""
    armed = _capture_timers(monkeypatch)
    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    first.persistence.admissions.admit(epoch=first.epoch, principal_id=first.sessions[sid].source.user_id,
                                       session_id=sid, request_id='r1', payload={'text': 'mid-turn'})
    row = first.persistence.admissions.claim(epoch=first.epoch, session_id=sid)
    authority, finalized = await _owner(tmp_path, monkeypatch)  # SIGKILL, then the next owner
    assert authority.persistence.admissions.get(admission_id=row.admission_id).status == 'unknown'

    viewer, _ = await _attach(authority, sid)
    await viewer.close()
    armed[-1][1]()
    from gateway.session_runtime_workers import mutation_tasks
    await asyncio.gather(*mutation_tasks(authority))  # the close is stored and its settle has run
    assert _stored_close(authority.persistence, sid) is not None
    assert authority.persistence.admissions.get(admission_id=row.admission_id).status == 'unknown'
    assert session_row(authority.persistence, sid)['ended_at'] is None and finalized == []


@pytest.mark.asyncio
async def test_boot_restores_only_open_sessions_and_an_ended_one_on_first_touch(tmp_path, monkeypatch):
    first, _ = await _owner(tmp_path, monkeypatch)
    ended, live = _create(first, 'finished').session_id, _create(first, 'ongoing').session_id
    assert first.persistence.bindings.end_idle(epoch=first.epoch, session_id=ended, target_id=ended, reason='cli_close')

    authority, _ = await _owner(tmp_path, monkeypatch)
    assert live in authority.sessions and ended not in authority.sessions
    _, resumed = await _attach(authority, ended)
    assert [message['content'] for message in resumed['messages']] == ['finished']
    assert ended in authority.sessions


@pytest.mark.asyncio
@pytest.mark.parametrize('queued', [False, True])
async def test_boot_drops_a_stored_close_whose_session_already_ended(tmp_path, monkeypatch, queued):
    """A close stored for a row something else ended first has nothing left to do. Boot used to
    restore every such session before anything settled; 27k of them (the state.db sweep ending a
    backlog of cron rows under their pending closes) tripped the watchdog on every start."""
    from gateway.session_viewer_close import _PendingClose, _persist_close

    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    _persist_close(first, sid, _PendingClose('startup_orphan_reap').record)
    assert first.persistence.bindings.end_idle(epoch=first.epoch, session_id=sid, target_id=sid,
                                               reason='startup_orphan_reap')
    if queued:  # input still waiting on it: its own drain and settle decide
        first.persistence.admissions.admit(epoch=first.epoch, principal_id=first.sessions[sid].source.user_id,
                                           session_id=sid, request_id='r1', payload={'text': 'queued'})

    authority, _ = await _owner(tmp_path, monkeypatch)
    assert (sid in authority.sessions) is queued
    assert (_stored_close(authority.persistence, sid) is not None) is queued
    assert session_row(authority.persistence, sid)['end_reason'] == 'startup_orphan_reap'


@pytest.mark.asyncio
@pytest.mark.parametrize('producer', ['delegation', 'process'])
async def test_work_finishing_after_close_and_restart_is_noted_on_the_ended_session(tmp_path, monkeypatch, producer):
    """Boot leaves ended sessions unrestored, but not one whose background work has not reported yet."""
    from tests.gateway.test_completion_admission import pending
    from tests.gateway.test_session_end_delegations import _local
    from tests.gateway.test_unviewed_completion_notes import _delegation_note, _process_event, _restart, _target
    import agent.subagents.background as delegation

    delegation._reset_for_tests()
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    route, target = authority.sessions[ref.session_id].route, _target(runner, authority, ref)
    if producer == 'delegation':
        evt = dict(pending(route, 'deleg_late'), parent_session_id=target)
    else:
        evt = _process_event(authority, ref, target, 'proc_late')
    assert authority.persistence.bindings.end_idle(epoch=authority.epoch, session_id=ref.session_id,
                                                  target_id=target, reason='cli_close')
    runner, authority = await _restart(tmp_path, monkeypatch, authority)
    try:
        if producer == 'delegation':
            assert await runner._deliver_async_delegation_group([evt]) is True
        else:
            assert await runner._deliver_completion_notification('[finished] RESULT_proc_late', evt) is True
        await authority._drain(ref)
        assert len(_delegation_note(authority, target, evt.get('delegation_id', 'proc_late'))) == 1
        assert session_row(authority.persistence, target)['end_reason'] == 'cli_close'
    finally:
        authority.persistence.close()
        delegation._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize('viewer_returns', [False, True])
async def test_a_session_open_when_the_gateway_stopped_ends_after_boot(tmp_path, monkeypatch, viewer_returns):
    from gateway.session_local_recovery import recover_local_sessions

    armed = _capture_timers(monkeypatch)
    _stale_rows(monkeypatch)
    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    await _attach(first, sid)  # the gateway stops with this viewer attached: no detach ever runs

    authority, finalized = await _owner(tmp_path, monkeypatch)
    recover_local_sessions(authority, schedule=True)
    assert [delay for delay, _ in armed] == [300.0]
    if viewer_returns:
        await _attach(authority, sid)
    armed[0][1]()
    if viewer_returns:
        await asyncio.sleep(0)
        assert session_row(authority.persistence, sid)['ended_at'] is None and finalized == []
    else:
        await async_wait_until(lambda: finalized == ['startup_orphan_reap'])
        assert session_row(authority.persistence, sid)['end_reason'] == 'startup_orphan_reap'


@pytest.mark.asyncio
async def test_a_session_active_before_the_restart_is_kept_for_its_idle_classic_cli(tmp_path, monkeypatch):
    """An idle classic CLI redials only on its next call: boot must not end its session in minutes."""
    from gateway.session_local_recovery import recover_local_sessions
    from gateway.session_viewer_close import STARTUP_IDLE_S

    armed = _capture_timers(monkeypatch)
    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    await _attach(first, sid)

    authority, _ = await _owner(tmp_path, monkeypatch)
    recover_local_sessions(authority, schedule=True)
    [(delay, _)] = armed
    assert STARTUP_IDLE_S - 60 < delay <= STARTUP_IDLE_S


def test_the_startup_idle_probe_does_not_nest_its_read_context(tmp_path, monkeypatch):
    """``_idle_s`` runs on the boot thread, and a store read must not open inside another.

    A read that lands on the degraded path (no WAL: DELETE journal / NFS fallback) waits on the
    writer's non-reentrant lock. Resolving the session id inside ``_idle_s``'s own read context
    re-entered ``_read_ctx`` and waited on the lock this thread already held, so boot never
    reached the control socket and the liveness watchdog killed the gateway on every restart.
    Re-entry fails here instead of wedging the runner on that deadlock.
    """
    from contextlib import contextmanager
    from gateway.session_viewer_close import _idle_s
    from persistence_assembly import open_persistence, profile_scope

    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, 's1', 'cli', model='m')
    holder = raw_holder(db)
    original = holder._read_ctx
    depth = 0

    @contextmanager
    def guarded_read_ctx(*args, **kwargs):
        nonlocal depth
        assert depth == 0, '_idle_s opened a read context inside another read context'
        depth += 1
        try:
            with original(*args, **kwargs) as conn:
                yield conn
        finally:
            depth -= 1

    monkeypatch.setattr(holder, '_read_ctx', guarded_read_ctx)
    try:
        assert _idle_s(SimpleNamespace(persistence=db), 's1') >= 0
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('config, startup, detach', [
    ('dashboard:\n  ws_orphan_reap_grace_s: 0\n', [], []),
    ('dashboard:\n  startup_orphan_sweep: false\n', [], [300.0]),
    ('dashboard:\n  ws_orphan_reap_grace_s: 0\n  startup_orphan_sweep: false\n'
     'sessions:\n  orphan_end_grace_s: 60\n', [60.0], [60.0]),
])
async def test_the_legacy_reap_opt_outs_hold_until_the_new_key_is_set(tmp_path, monkeypatch, config, startup, detach):
    from gateway.session_local_recovery import recover_local_sessions

    armed = _capture_timers(monkeypatch)
    _stale_rows(monkeypatch)
    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    await _attach(first, sid)
    (first.persistence.scope.profile_dir / 'config.yaml').write_text(config)

    authority, _ = await _owner(tmp_path, monkeypatch)
    recover_local_sessions(authority, schedule=True)
    assert [delay for delay, _ in armed] == startup
    viewer, _ = await _attach(authority, sid)
    await viewer.close()
    assert [delay for delay, _ in armed[len(startup):]] == detach


@pytest.mark.asyncio
async def test_a_session_left_with_queued_input_ends_after_boot_once_it_drains(tmp_path, monkeypatch):
    import gateway.session_finite as finite
    from gateway.session_local_recovery import recover_local_sessions

    armed = _capture_timers(monkeypatch)
    _stale_rows(monkeypatch)
    first, _ = await _owner(tmp_path, monkeypatch)
    sid = _create(first).session_id
    first.persistence.admissions.admit(epoch=first.epoch, principal_id=first.sessions[sid].source.user_id,
                                       session_id=sid, request_id='r1', payload={'text': 'queued'})
    executed = []

    async def execute(authority, ref, row):
        executed.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(finite, 'execute_finite_admission', execute)

    authority, finalized = await _owner(tmp_path, monkeypatch)  # the gateway stopped before running it
    recover_local_sessions(authority, schedule=True)
    await async_wait_until(lambda: executed == ['queued']
                           and not authority.persistence.admissions.list(session_id=sid))
    assert [delay for delay, _ in armed] == [300.0]
    armed[0][1]()
    await async_wait_until(lambda: finalized == ['startup_orphan_reap'])
    assert session_row(authority.persistence, sid)['end_reason'] == 'startup_orphan_reap'


@pytest.mark.asyncio
async def test_a_dropped_viewer_expands_the_grace_against_its_own_profile(tmp_path, monkeypatch):
    """The socket's close detaches outside the RPC's owner scope; the launch env must not answer."""
    armed = _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    home = authority.persistence.scope.profile_dir
    (home / 'config.yaml').write_text('sessions:\n  orphan_end_grace_s: ${ORPHAN_GRACE}\n')
    (home / '.env').write_text('ORPHAN_GRACE=7\n')
    monkeypatch.setenv('ORPHAN_GRACE', '900')
    viewer, _ = await _attach(authority, _create(authority).session_id)
    await viewer.close()
    assert [delay for delay, _ in armed] == [7.0]


@pytest.mark.asyncio
async def test_a_sibling_torn_down_with_the_shared_socket_reads_its_own_grace(tmp_path, monkeypatch):
    """A shared socket's close tears its sibling connections down under the primary profile's scope;
    each still detaches as its own owner, so the sibling's grace expands against its own ``.env``."""
    from agent.secret_scope import build_profile_secret_scope, reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home

    armed = _capture_timers(monkeypatch)
    home, primary = get_hermes_home(), tmp_path / 'primary'
    primary.mkdir()
    (home / 'config.yaml').write_text('sessions:\n  orphan_end_grace_s: ${ORPHAN_GRACE}\n')
    (home / '.env').write_text('ORPHAN_GRACE=900\n')
    (primary / '.env').write_text('ORPHAN_GRACE=1\n')
    sibling, _ = await _owner(home, monkeypatch)  # profile id, store and config share one home
    sibling.runner.config = SimpleNamespace(multiplex_profiles=True)
    viewer, _ = await _attach(sibling, _create(sibling).session_id)

    token = set_secret_scope(build_profile_secret_scope(primary), profile_home=str(primary))
    try:
        await viewer.close()  # reached from the primary connection's close: its scope is bound
    finally:
        reset_secret_scope(token)
    assert [delay for delay, _ in armed] == [900.0]


@pytest.mark.asyncio
async def test_a_zero_grace_never_ends_a_detached_session(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    (authority.persistence.scope.profile_dir / 'config.yaml').write_text('sessions:\n  orphan_end_grace_s: 0\n')
    sid = _create(authority).session_id
    viewer, _ = await _attach(authority, sid)
    await viewer.close()
    assert armed == [] and authority.orphan_closes == {}
    assert session_row(authority.persistence, sid)['ended_at'] is None


@pytest.mark.asyncio
async def test_a_session_the_tui_keeps_live_is_only_orphaned_when_its_connection_drops(tmp_path, monkeypatch):
    armed = _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    kept, front = _create(authority, 'kept live').session_id, _create(authority, 'in front').session_id
    tui = _viewer(authority)
    held = await tui.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': kept}})
    await tui.dispatch({'id': 2, 'method': 'session.resume', 'params': {'session_id': front}})
    # `/sessions new` or the live switcher: the previous session is handed back with a plain detach.
    out = await tui.dispatch({'id': 3, 'method': 'session.detach', 'params': {
        'session_id': kept, 'subscription_id': held['result']['subscription_id']}})
    assert out['result']['detached'] is True
    assert armed == [] and authority.orphan_closes == {}
    listed = await tui.dispatch({'id': 4, 'method': 'session.list', 'params': {}})
    assert {row['id'] for row in listed['result']['sessions']} == {kept, front}

    await tui.close()  # the terminal is killed while it keeps `kept` in the background
    assert sorted(authority.orphan_closes) == sorted([kept, front])
    assert [delay for delay, _ in armed] == [300.0, 300.0]


@pytest.mark.asyncio
async def test_a_watch_match_after_close_and_restart_is_noted_on_the_ended_session(tmp_path, monkeypatch):
    import queue
    from tests.gateway.test_session_end_delegations import _local
    from tests.gateway.test_unviewed_completion_notes import _delegation_note, _restart, _target

    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    route, target = authority.sessions[ref.session_id].route, _target(runner, authority, ref)
    evt = {'type': 'watch_match', 'session_id': 'proc_watch', 'event_id': 'evt-1', 'command': 'serve',
           'pattern': 'READY', 'output': 'READY_proc_watch', 'session_key': route, 'parent_session_id': target}
    assert authority.persistence.bindings.end_idle(epoch=authority.epoch, session_id=ref.session_id,
                                                  target_id=target, reason='cli_close')
    runner, authority = await _restart(tmp_path, monkeypatch, authority)
    try:
        completion_queue = queue.Queue()
        completion_queue.put(evt)
        await runner._drain_watch_notifications(completion_queue)
        assert completion_queue.empty()  # admitted, not requeued
        await authority._drain(ref)
        assert len(_delegation_note(authority, target, 'READY_proc_watch')) == 1
        assert session_row(authority.persistence, target)['end_reason'] == 'cli_close'
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('source, finished, stopped', [('oneshot', False, True), ('oneshot', True, False), ('gui', False, False)])
async def test_a_killed_oneshot_client_stops_its_running_turn(tmp_path, monkeypatch, source, finished, stopped):
    """A one-shot client killed without a Stop never reattaches: its running turn is interrupted. A finished
    one-shot turn is left alone, and an interactive one runs on through the reconnect grace."""
    import gateway.session_finite as finite
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session

    _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    ref = create_local_session(authority, _viewer(authority).actor, {
        'request_id': source, 'source': source, 'cwd': str(authority.persistence.scope.profile_dir),
        'model': 'm', 'toolsets': []})
    sid = ref.session_id
    viewer, _ = await _attach(authority, sid)
    started, release, stops = asyncio.Event(), asyncio.Event(), []

    async def execute(authority, ref, row):
        started.set()
        await release.wait()
        return 'done'

    async def interrupt(self, ref, params, *, cause):
        stops.append(params['execution_generation'])
        release.set()
    monkeypatch.setattr(finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(AuthorityConnection, 'interrupt', interrupt)
    authority.persistence.admissions.admit(epoch=authority.epoch, principal_id=authority.sessions[sid].source.user_id,
                                           session_id=sid, request_id='r1', payload={'text': 'long turn'})
    authority._schedule(ref)
    await asyncio.wait_for(started.wait(), 10)
    generation = authority._handle(ref).execution_generation
    if finished:
        release.set()
        await async_wait_until(lambda: authority._handle(ref).execution_state == 'idle')

    await viewer.close()  # killed client: no Stop, no end_reason
    assert stops == ([generation] if stopped else [])
    release.set()


@pytest.mark.asyncio
async def test_a_new_viewer_attaching_during_oneshot_teardown_keeps_the_turn_running(tmp_path, monkeypatch):
    """If another viewer attaches while the receipt read awaits, the oneshot turn must not be interrupted."""
    import gateway.session_finite as finite
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session

    _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    ref = create_local_session(authority, _viewer(authority).actor, {
        'request_id': 'oneshot-race', 'source': 'oneshot', 'cwd': str(authority.persistence.scope.profile_dir),
        'model': 'm', 'toolsets': []})
    sid = ref.session_id
    viewer, _ = await _attach(authority, sid)
    started, release, stops = asyncio.Event(), asyncio.Event(), []

    async def execute(authority, ref, row):
        started.set()
        await release.wait()
        return 'done'

    async def interrupt(self, ref, params, *, cause):
        stops.append(params['execution_generation'])
        release.set()

    orig_receipt = authority.persistence.bindings.receipt
    second_viewer = object()

    def receipt_while_second_attaches(session_id):
        authority.sessions[sid].subscribers[second_viewer] = SimpleNamespace(capabilities=frozenset())
        return orig_receipt(session_id)

    monkeypatch.setattr(finite, 'execute_finite_admission', execute)
    monkeypatch.setattr(AuthorityConnection, 'interrupt', interrupt)
    monkeypatch.setattr(authority.persistence.bindings, 'receipt', receipt_while_second_attaches)
    authority.persistence.admissions.admit(epoch=authority.epoch, principal_id=authority.sessions[sid].source.user_id,
                                           session_id=sid, request_id='r1', payload={'text': 'long turn'})
    authority._schedule(ref)
    await asyncio.wait_for(started.wait(), 10)
    await viewer.close()
    assert stops == []
    release.set()


async def _claimed_turn(tmp_path, monkeypatch, source='gui', payload=None, principal=None, request_id='r1', stale=0):
    """A session *source* created with a turn running, one viewer, and the Stops the owner sent it."""
    from gateway.session_controls import AuthorityConnection
    from gateway.session_local import create_local_session

    _capture_timers(monkeypatch)
    authority, _ = await _owner(tmp_path, monkeypatch)
    (authority.persistence.scope.profile_dir / 'config.yaml').write_text(
        f'dashboard:\n  ws_orphan_reap_grace_s: 0.05\n  ws_orphan_activity_stale_s: {stale}\n')
    sid = create_local_session(authority, _viewer(authority).actor, {
        'request_id': 'new', 'source': source, 'cwd': str(authority.persistence.scope.profile_dir),
        'model': 'm', 'toolsets': []}).session_id
    viewer, _ = await _attach(authority, sid)
    store = authority.persistence.admissions
    store.admit(epoch=authority.epoch, principal_id=principal or authority.sessions[sid].source.user_id,
                session_id=sid, request_id=request_id, payload=payload or {'text': 'long turn'})
    generation, stops = store.claim(epoch=authority.epoch, session_id=sid).generation, []

    async def interrupt(self, ref, params):
        stops.append((ref.session_id, params))
    monkeypatch.setattr(AuthorityConnection, 'interrupt', interrupt)
    return authority, viewer, sid, [(sid, {'execution_generation': generation, 'hold_queue': True})], stops


async def _grace_over(authority):
    from gateway.session_runtime_workers import mutation_tasks
    await async_wait_until(lambda: not authority.client_gone_stops)
    await asyncio.gather(*mutation_tasks(authority))


@pytest.mark.asyncio
@pytest.mark.parametrize('source, stopped', [
    ('gui', True), ('tui', True), ('cli', True), ('acp', True), ('voice-hub', True), ('tool', False)])
async def test_the_last_client_vanishing_stops_the_turn_after_the_grace(tmp_path, monkeypatch, source, stopped):
    authority, viewer, _sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch, source)
    await viewer.close()
    assert stops == [] and bool(authority.client_gone_stops) is stopped  # never at once: a page reload reattaches
    await _grace_over(authority)
    assert stops == (stop if stopped else [])


class _Agent:
    """The turn's adopted agent, with the activity clock the turn-liveness watchdog reads."""

    def __init__(self, idle):
        self.idle, self.reads = idle, 0

    def get_activity_summary(self):
        self.reads += 1
        return {'seconds_since_activity': self.idle}


class _Worker:
    """A managed worker: its agent's clock is mirrored by the frames it sends."""

    def __init__(self, idle):
        self.idle, self.reads = idle, 0

    @property
    def last_frame_at(self):
        import time
        self.reads += 1
        return time.monotonic() - self.idle


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [_Agent, _Worker])
async def test_a_busy_turn_outlives_its_client_and_an_idle_one_is_stopped(tmp_path, monkeypatch, kind):
    authority, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch, stale=600)
    agent = kind(idle=5)
    authority.adopted[sid] = (stop[0][1]['execution_generation'], agent)
    await viewer.close()
    await async_wait_until(lambda: agent.reads > 3)  # one read a grace: three graces over, and it runs on
    assert stops == []
    agent.idle = 601
    await async_wait_until(lambda: stops)
    await _grace_over(authority)
    assert stops == stop


def test_a_turn_with_no_clock_yet_counts_from_its_own_first_check(monkeypatch):
    """A queued turn claimed long after the client left is new, not idle since the departure."""
    from gateway import session_viewer_close

    now = [1000.0]
    monkeypatch.setattr(session_viewer_close, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    authority = SimpleNamespace(adopted={}, _runs_own_agent=lambda ref: False)
    watch, ref = session_viewer_close._ClientGoneWatch(20, 600), SimpleNamespace(session_id='s')

    def idle(generation, at):
        now[0] = at
        return session_viewer_close._turn_idle_s(authority, ref, generation, watch)
    assert [idle(1, 1000.0), idle(1, 1700.0), idle(2, 1720.0), idle(2, 1740.0)] == [0, 700, 0, 20]


@pytest.mark.asyncio
async def test_live_delegations_keep_an_idle_turn(tmp_path, monkeypatch):
    import agent.subagents.background as delegation

    _authority, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch)  # stale 0: nothing else defers it
    live, asked = [True], []

    def has_live(**owner):
        asked.append(owner)
        return live[0]
    monkeypatch.setattr(delegation, 'has_live_for_session', has_live)
    await viewer.close()
    await async_wait_until(lambda: len(asked) > 3)
    assert stops == [] and asked[0]['parent_session_id'] == sid
    live[0] = False
    await async_wait_until(lambda: stops)
    assert stops == stop


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['_stop_task', '_stopping', 'retiring'])
@pytest.mark.parametrize('when', ['before the drop', 'inside the grace'])
async def test_a_stopping_gateway_never_stops_a_clientless_turn(tmp_path, monkeypatch, flag, when):
    """A stop drops every client at once; the turns it waits for or hands on are not Stopped."""
    authority, viewer, _sid, _stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    owner = authority if hasattr(authority, flag) else authority.runner
    if when == 'before the drop':
        setattr(owner, flag, True)
    await viewer.close()
    assert bool(authority.client_gone_stops) is (when == 'inside the grace')
    setattr(owner, flag, True)
    await _grace_over(authority)
    assert stops == [] and authority.client_gone_stops == {}


@pytest.mark.asyncio
@pytest.mark.parametrize('when', ['before the drop', 'inside the grace'])
async def test_a_restart_that_is_called_off_leaves_no_turn_unwatched(tmp_path, monkeypatch, when):
    """While a restart waits for idle no turn is Stopped; once it is withdrawn, the turns whose clients
    dropped meanwhile are checked again."""
    from gateway import session_viewer_close
    from gateway.restart_when_idle import cancel_update_pause

    authority, viewer, _sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    runner, fired, fire = authority.runner, [], session_viewer_close._fire_client_gone_stop
    monkeypatch.setattr(session_viewer_close, '_fire_client_gone_stop', lambda *a: (fired.append(1), fire(*a)))
    runner._serving_state, runner._scale_to_zero_status = lambda: 'running', lambda *a: None
    if when == 'inside the grace':
        await viewer.close()
    runner._draining = runner._restart_requested = True  # request_restart
    if when == 'before the drop':
        await viewer.close()
    assert authority.client_gone_stops
    await async_wait_until(lambda: len(fired) > 2)  # graces run out while the restart waits
    assert stops == []
    assert cancel_update_pause(runner)['cancelled']
    await async_wait_until(lambda: stops)
    await _grace_over(authority)
    assert stops == stop


@pytest.mark.asyncio
async def test_a_turn_busy_through_a_called_off_restart_is_not_stopped(tmp_path, monkeypatch):
    """The graces that ran out while the restart waited are not idle time: the turn is judged by its own clock."""
    from gateway import session_viewer_close
    from gateway.restart_when_idle import cancel_update_pause

    authority, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch, stale=600)
    agent = _Agent(idle=5)
    authority.adopted[sid] = (stop[0][1]['execution_generation'], agent)
    runner, fired, fire = authority.runner, [], session_viewer_close._fire_client_gone_stop
    monkeypatch.setattr(session_viewer_close, '_fire_client_gone_stop', lambda *a: (fired.append(1), fire(*a)))
    runner._serving_state, runner._scale_to_zero_status = lambda: 'running', lambda *a: None
    await viewer.close()
    await async_wait_until(lambda: agent.reads > 1)  # seen busy before the request
    runner._draining = runner._restart_requested = True  # request_restart
    waited = len(fired)
    await async_wait_until(lambda: len(fired) > waited + 2)
    assert cancel_update_pause(runner)['cancelled']
    withdrawn = agent.reads
    await async_wait_until(lambda: agent.reads > withdrawn + 3)
    assert stops == []
    agent.idle = 601  # still watched
    await async_wait_until(lambda: stops)
    await _grace_over(authority)
    assert stops == stop


@pytest.mark.asyncio
@pytest.mark.parametrize('failures, stopped', [(1, True), (2, True), (3, False)])
async def test_a_failed_check_is_tried_again_a_bounded_number_of_times(tmp_path, monkeypatch, failures, stopped):
    from gateway import session_viewer_close

    monkeypatch.setattr(session_viewer_close, 'CLIENT_GONE_TRIES', 3, raising=False)
    authority, viewer, _sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    store, tried = authority.persistence.admissions, []
    read = store.list

    def failing(self, **kw):
        tried.append(1)
        if len(tried) <= failures:
            raise OSError('disk I/O error')
        return read(**kw)
    monkeypatch.setattr(type(store), 'list', failing)
    await viewer.close()
    await async_wait_until(lambda: stops or len(tried) == 3)
    await _grace_over(authority)
    assert stops == (stop if stopped else []) and (stopped or len(tried) == 3)


@pytest.mark.asyncio
async def test_a_stop_that_keeps_failing_is_given_up(tmp_path, monkeypatch):
    from gateway import session_viewer_close
    from gateway.session_controls import AuthorityConnection

    monkeypatch.setattr(session_viewer_close, 'CLIENT_GONE_TRIES', 3)
    authority, viewer, _sid, _stop, _stops = await _claimed_turn(tmp_path, monkeypatch)
    tried = []

    async def refused(self, ref, params):
        tried.append(1)
        raise RuntimeError('stop refused')
    monkeypatch.setattr(AuthorityConnection, 'interrupt', refused)
    await viewer.close()
    await async_wait_until(lambda: len(tried) == 3)
    await _grace_over(authority)
    assert len(tried) == 3 and authority.client_gone_turns == set()


@pytest.mark.asyncio
async def test_a_failed_check_leaves_a_returned_client_alone(tmp_path, monkeypatch):
    authority, viewer, sid, _stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    live, store = authority.sessions[sid], authority.persistence.admissions

    def failing(self, **kw):  # a client came and left during the read: its own detach arms the next check
        live.viewer_revision += 1
        raise OSError('disk I/O error')
    monkeypatch.setattr(type(store), 'list', failing)
    await viewer.close()
    await _grace_over(authority)
    assert authority.client_gone_stops == {} and stops == []


@pytest.mark.asyncio
async def test_the_gateway_takes_its_grace_from_config_as_documented(tmp_path, monkeypatch):
    """``HERMES_TUI_WS_ORPHAN_REAP_GRACE_S`` is the launch environment's: it cannot answer for the profile that
    owns the session, so the gateway ignores it, and the docs must not offer it for the gateway."""
    from pathlib import Path
    from gateway.session_viewer_close import client_gone_limits

    authority, _viewer_conn, sid, _stop, _stops = await _claimed_turn(tmp_path, monkeypatch, stale=7)
    monkeypatch.setenv('HERMES_TUI_WS_ORPHAN_REAP_GRACE_S', '99')
    assert client_gone_limits(authority, sid) == (0.05, 7)
    root = Path(__file__).resolve().parents[2]
    for name in ('apps/docs/content/en/user-guide/configuration.mdx', 'hermes_cli/config_defaults.py'):
        text = ' '.join((root / name).read_text(encoding='utf-8').replace('#', ' ').split())
        _, _, after = text.partition('HERMES_TUI_WS_ORPHAN_REAP_GRACE_S')
        assert 'the gateway ignores it' in after[:160], name


@pytest.mark.asyncio
@pytest.mark.parametrize('person_stopped_first, cause', [(False, 'client_gone'), (True, None)])
async def test_the_turn_record_names_the_vanished_client(tmp_path, monkeypatch, person_stopped_first, cause):
    from gateway.session_authority import admission_row
    from gateway.session_contract import SessionRef
    from gateway.session_settlement_recovery import commit_and_publish

    authority, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    if person_stopped_first:
        authority.delivered_stops[sid] = stop[0][1]['execution_generation']
    await viewer.close()
    await _grace_over(authority)
    assert stops == stop
    store = authority.persistence.admissions
    row = admission_row(store.list(session_id=sid)[0])
    commit_and_publish(authority, authority.sessions[sid], SessionRef(authority.profile_id, sid), row, '', 'interrupted',
                       {'result': {'final_response': '', 'messages': [], 'interrupted': True}}, {})
    stored = store.settled_result(admission_id=row['admission_id'])
    assert stored.record.outcome == 'interrupted' and stored.result['result'].get('interrupt_message') == cause
    assert authority.client_gone_turns == set()


@pytest.mark.asyncio
@pytest.mark.parametrize('person_stopped_first, cause', [(False, 'client_gone'), (True, None)])
@pytest.mark.parametrize('ending', ['settled by the next owner', 'discarded as unknown'])
async def test_the_cause_outlives_the_gateway_that_sent_the_stop(tmp_path, monkeypatch, person_stopped_first, cause, ending):
    """The gateway exits between the Stop and the settlement: a turn the next owner settles (its worker lived
    on) or its user discards still names the vanished client."""
    from gateway.session_authority import admission_row
    from gateway.session_contract import SessionRef
    from gateway.session_settlement_recovery import commit_and_publish

    first, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    generation = stop[0][1]['execution_generation']
    if person_stopped_first:
        first.delivered_stops[sid] = generation
    await viewer.close()
    await _grace_over(first)
    assert stops == stop
    row = admission_row(first.persistence.admissions.list(session_id=sid)[0])

    if ending == 'settled by the next owner':
        first.client_gone_turns.clear()  # what the exit loses; the ledger row is adopted as it stands
        authority = first
        commit_and_publish(authority, authority.sessions[sid], SessionRef(authority.profile_id, sid), row, '', 'interrupted',
                           {'result': {'final_response': '', 'messages': [], 'interrupted': True}}, {})
    else:
        authority, _ = await _owner(tmp_path, monkeypatch)
        assert authority.persistence.admissions.get(admission_id=row['admission_id']).status == 'unknown'
        await authority.resolve_unknown_as_owner(SessionRef(authority.profile_id, sid), row['admission_id'], generation)
    store = authority.persistence.admissions
    assert store.get(admission_id=row['admission_id']).outcome == 'interrupted'
    stored = store.settled_result(admission_id=row['admission_id'])
    assert (stored.result['result'].get('interrupt_message') if stored else None) == cause


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    {'payload': {'text': 'wake', 'local_automation_v1': {'identity': '["completion"]'}}},
    {'payload': {'text': 'card', 'kanban_card_v1': {}}},
    {'payload': {'text': 'script', 'finite': True, 'unattended': True}},
    {'payload': {'text': 'script', 'finite': True, 'hermes_launched': True}},
    {'principal': 'cron'}, {'principal': 'automation:route'}, {'request_id': 'hosted:1'},
], ids=['wake', 'kanban', 'unattended', 'hermes-launched', 'cron', 'automation', 'hosted'])
async def test_a_background_turn_in_a_client_session_outlives_the_client(tmp_path, monkeypatch, case):
    if case.get('principal') == 'cron':
        from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
        case = {'principal': CRON_PRINCIPAL_ID}
    authority, viewer, _sid, _stop, stops = await _claimed_turn(tmp_path, monkeypatch, **case)
    await viewer.close()
    assert authority.client_gone_stops
    await _grace_over(authority)
    assert stops == []


@pytest.mark.asyncio
async def test_a_person_turn_queued_behind_a_background_one_is_still_checked(tmp_path, monkeypatch):
    wake = {'text': 'wake', 'local_automation_v1': {'identity': '["completion"]'}}
    authority, viewer, sid, stop, stops = await _claimed_turn(tmp_path, monkeypatch, payload=wake)
    store, live, drained = authority.persistence.admissions, authority.sessions[sid], asyncio.Event()
    live.task = asyncio.create_task(drained.wait())  # the drain, busy with the wake
    store.admit(epoch=authority.epoch, principal_id=live.source.user_id, session_id=sid, request_id='r2',
                payload={'text': 'person'})
    listed, read = [], store.list
    monkeypatch.setattr(type(store), 'list', lambda self, **kw: listed.append(1) or read(**kw))
    await viewer.close()
    await async_wait_until(lambda: len(listed) > 3)
    assert stops == []
    store.settle(epoch=authority.epoch, admission_id=read(session_id=sid)[0].admission_id,
                 generation=stop[0][1]['execution_generation'], outcome='completed')
    generation = store.claim(epoch=authority.epoch, session_id=sid).generation
    await async_wait_until(lambda: stops)
    assert stops == [(sid, {'execution_generation': generation, 'hold_queue': True})]
    drained.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('platform', ['discord', 'telegram', 'matrix', 'api_server', 'webhook'])
async def test_a_client_that_only_watched_a_chat_never_arms_the_stop(tmp_path, monkeypatch, platform):
    from gateway.config import Platform

    authority, viewer, sid, _stop, _stops = await _claimed_turn(tmp_path, monkeypatch)
    from gateway.session_viewer_close import arm_client_gone_stop
    live = authority.sessions[sid]
    live.subscribers.clear()
    live.source = SimpleNamespace(platform=Platform(platform), user_id=live.source.user_id)
    await arm_client_gone_stop(viewer, sid)
    assert authority.client_gone_stops == {}


@pytest.mark.parametrize('source', ['kanban', 'cron', 'a2a', 'bot_room', 'oneshot', 'tool', 'subagent', None])
def test_no_background_label_has_a_client_gone_grace(monkeypatch, source):
    from gateway import session_viewer_close
    receipt = SimpleNamespace(policy={'source': source})
    monkeypatch.setattr(session_viewer_close, 'authority_persistence', lambda _authority: SimpleNamespace(
        bindings=SimpleNamespace(receipt=lambda _sid: receipt)))
    assert session_viewer_close.client_gone_limits(None, 's') == (0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['other client', 'back in time', 'grace off'])
async def test_a_client_still_there_or_back_in_time_keeps_the_turn(tmp_path, monkeypatch, case):
    authority, viewer, sid, _stop, stops = await _claimed_turn(tmp_path, monkeypatch)
    if case == 'other client':
        await _attach(authority, sid)
    if case == 'grace off':
        (authority.persistence.scope.profile_dir / 'config.yaml').write_text('dashboard:\n  ws_orphan_reap_grace_s: 0\n')
    await viewer.close()
    assert bool(authority.client_gone_stops) is (case == 'back in time')
    if case == 'back in time':
        await _attach(authority, sid)
        assert authority.client_gone_stops == {}
    await _grace_over(authority)
    assert stops == []
