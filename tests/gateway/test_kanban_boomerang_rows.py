"""Exercise the real boomerang state and dispatch against a scratch board."""
# ruff: noqa: F811 -- shared pytest fixture
import asyncio
import json
import sqlite3
import subprocess
import time
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as bw, kanban_wake_rows, session_ask
from gateway.kanban_watchers_notifier import claimant_id
from hermes_cli import kanban_coordinator as co, kanban_wakes as wakes
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401
from tests.hermes_cli import kanban_records_board as rec


def entry(rig, eid=1, state='running'):
    rig.sql(f"UPDATE tasks SET home_kind='conversation', home_conversation_id='{rig.cid}'")
    return dict(key=bw.claim_key(None, rig.tid, eid), board='default', task_id=rig.tid, event_id=eid,
                kind='review_requested', row=bw.ROW_REVIEW_HUMAN, state=state, claimed_at=time.time(),
                delegation_id=f'del-{eid}', status='review', route={}, home_sid='operator:old')


def test_restart_same_row(rig, monkeypatch):
    e = entry(rig)
    ref = wakes.gateway_op('owner', 'default', task_id=rig.tid, recipient=rig.cid,
                           events=[[1, e['kind']]], boot_id=claimant_id())['1']
    state = bw.BoomerangWakeState()
    assert state.claim(e['key'], e)
    wakes.gateway_op('finish', 'default', refs=[ref], state='handled')
    assert rig.states() == [('claimed',)]
    seen = []

    async def child(runner, row, store, run):
        seen.append(row['key'])
        store.update_claim(row['key'], state='terminal', outcome='approve',
                           handback=bw.handback_row(row, {'action': 'approve'}, turn_text='decision'))

    monkeypatch.setattr(bw.wake_queue, 'run_queued', child)

    async def restart():
        await bw._restart_redispatch_or_lost(rig.runner(), e, bw.BoomerangWakeState(), time.time())
        await asyncio.gather(*(bw._INFLIGHT[k] for k in seen or [e['key']]))

    asyncio.run(restart())
    assert seen == [e['key']]
    assert rig.sql('SELECT id, holder, attempts FROM owed_wakes') == [(ref[0], 'boomerang', 2)]
    did, = state.handbacks()
    assert 'decision' in rig.sql('SELECT detail FROM owed_wakes')[0][0]
    assert json.loads(state.path.read_text())['claims'][e['key']]['state'] == 'terminal'
    state.drop_handback(did)
    assert rig.states() == [('handled',)]
    assert json.loads(state.archive_path.read_text())['outcome'] == 'approve'


def test_a_closed_row_keeps_the_childs_text(request):
    # t_bd061fc5: hermes-home's approve gate reads it from the board row, or from the archive file when there is no row
    r = request.getfixturevalue('rig')
    e = entry(r)
    state = bw.BoomerangWakeState()
    assert state.claim(e['key'], e)
    state.update_claim(e['key'], state='terminal', outcome='surfaced', surfaced_text=['whole'], wake_text='x')
    claim = json.loads(r.sql('SELECT detail FROM owed_wakes')[0][0])['claim']
    assert claim['surfaced_text'] == ['whole'] and 'wake_text' not in claim
    assert json.loads(state.archive_path.read_text())['surfaced_text'] == ['whole']


def test_import_once_after_crash(rig):
    state = bw.BoomerangWakeState()
    a, b, c = entry(rig), entry(rig, 2, 'terminal'), entry(rig, 3, 'deferred')
    state.path.parent.mkdir(exist_ok=True)
    data = dict(claims={e['key']: e for e in (a, b, c)}, handbacks={'del-2': dict(claim_key=b['key'], turn='read')},
                dead_letters={'gone': dict(claim_key=bw.claim_key(None, rig.tid, 4), turn='dead')})
    state.path.write_text(json.dumps(data))
    rig.sql("CREATE TRIGGER crash BEFORE INSERT ON owed_wakes WHEN (SELECT count(*) FROM owed_wakes)>0 "
            "BEGIN SELECT RAISE(ABORT, 'crash'); END")
    with pytest.raises(sqlite3.Error, match='crash'):
        state.claims()
    assert not rig.states() and json.loads(state.path.read_text()) == data
    rig.sql('DROP TRIGGER crash')
    assert set(state.claims()) == set(data['claims'])
    assert rig.sql("SELECT not_before > 0 FROM owed_wakes WHERE state='deferred'") == [(1,)]
    before = rig.sql('SELECT id, gen, detail FROM owed_wakes')
    assert len(before) == 4
    state.path.unlink()
    fresh = bw.BoomerangWakeState()
    assert fresh.handbacks()['del-2']['turn'] == 'read'
    assert fresh.dead_letters()['gone']['turn'] == 'dead'
    assert set(fresh.claims()) == set(data['claims'])
    assert before == rig.sql('SELECT id, gen, detail FROM owed_wakes')
    assert type(session_ask.new_state()) is bw.BoomerangWakeState


@pytest.mark.parametrize('has_child', [False, True])
def test_deferred_release_and_conversation_handback(rig, monkeypatch, has_child):
    e = entry(rig, state='deferred')
    if not has_child:
        e.pop('delegation_id')
    e.update(row=bw.ROW_REVIEW_DEADMAN, route={'platform': 'telegram', 'chat_id': 'chat-1'}, home_sid='')
    state = bw.BoomerangWakeState()
    assert state.claim(e['key'], e)
    wid, = rig.sql('SELECT id FROM owed_wakes WHERE not_before IS NOT NULL')
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter

    async def child(runner, row, store, run):
        did, handback = bw.handback_row(row, {'action': 'approve'}, turn_text='review finished')
        handback['parts'] = [bw.PART_TURN]
        store.update_claim(row['key'], state='terminal', outcome='approve', handback=(did, handback))

    monkeypatch.setattr(bw.wake_queue, 'run_queued', child)

    async def release():
        assert await bw._release_deferred(runner, state.claims(), state, time.time()) == 1
        await bw._INFLIGHT[e['key']]
        assert await bw.deliver_handbacks(runner, state) == 1
        assert await bw.deliver_handbacks(runner, bw.BoomerangWakeState()) == 0

    asyncio.run(release())
    assert rig.sql('SELECT id FROM owed_wakes WHERE not_before IS NULL') == [wid]
    assert len(rig.adapter.handled) == 1
    assert 'review finished' in rig.adapter.handled[0].text
    assert not state.handbacks()


def test_legacy_archive_restart_and_no_reread(rig, monkeypatch):
    e = entry(rig, state='terminal')
    state = bw.BoomerangWakeState()
    state.path.parent.mkdir(exist_ok=True)
    state.path.write_text('{}')
    successor = dict(e, key=e['key'] + '#restart1', outcome='surfaced')
    state.archive_path.write_text(''.join(json.dumps(r) + '\n' for r in [successor, dict(e, outcome='redispatched_after_restart')]))
    assert state.get_claim(e['key'])['outcome'] == 'surfaced'
    monkeypatch.setattr(bw, 'read_keyed_jsonl', lambda *args: pytest.fail('archive re-read'))
    assert not bw.BoomerangWakeState().claim(e['key'], e)
    assert rig.sql('SELECT state, attempts FROM owed_wakes') == [('handled', 2)]


def test_old_profile_lock_excludes_import(rig):
    from gateway.runtime_ownership import ProfileOwnership, OwnershipConflict
    other = ProfileOwnership()
    other.reserve([rig.home])
    try:
        with pytest.raises(OwnershipConflict):
            bw.BoomerangWakeState().claims()
    finally:
        other.close()
    assert not rig.states()


def test_no_subscriber_as_blocked_owner(rig, monkeypatch):
    from types import SimpleNamespace
    route = dict(platform='telegram', chat_id='chat-1')
    e = dict(task_id=rig.tid, board='default', kind='blocked', route=route)
    assert bw._entry_home(rig.store, e, '') is None
    monkeypatch.setattr(bw, 'dispatch', lambda *a, **kw: pytest.fail('subscriber claimed as owner'))
    assert not asyncio.run(bw.dispatch_or_warn(rig.runner(), route, task={'id': rig.tid},
                                              disposition=SimpleNamespace(row='blocked_assess'), path='notifier'))
    monkeypatch.setattr(bw, '_conversation', lambda row: SimpleNamespace(state='dead'))
    assert bw._ended_home(rig.store, e) is None


def test_batch_rechecks_all_destinations(rig):
    first = entry(rig)
    other = dict(first, task_id='no-longer-homed')
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter
    assert not asyncio.run(bw.resurface(runner, first, 'both reports', batch=[first, other]))
    assert not rig.adapter.handled


def test_ask_still_resolves_target(rig, monkeypatch):
    agent = object()
    monkeypatch.setattr(bw, '_live_agent', lambda runner, key: (agent, False))
    ask = dict(key='ask-1', home_sid=rig.entry.session_key, target_key=rig.entry.session_key, route={})
    assert asyncio.run(bw.parent_resolver(rig.runner(), ask)) == (agent, 'fork')


def test_shadow_does_not_claim_live_debt(rig):
    from tests.hermes_cli.kanban_records_board import switch
    from hermes_cli import kanban_db_connect as db
    e = entry(rig)
    with db.connect_closing() as conn:
        wakes.owe(conn, task_id=rig.tid, cause_event_id=1, recipient=rig.cid, trigger=e['kind'])
    switch(rig.home, owed_wakes='shadow')
    assert bw.BoomerangWakeState().claim(e['key'], e)
    assert rig.states() == [('owed',)]
    assert bw.BoomerangWakeState().get_claim(e['key'])['state'] == 'running'
    assert rig.sql('SELECT count(*) FROM boomerang_shadow') == [(1,)]


def test_import_respects_settled_notifier(rig):
    e = dict(entry(rig, state='terminal'), outcome='approve')
    ref = wakes.gateway_op('owner', 'default', task_id=rig.tid, recipient=rig.cid,
                           events=[[1, e['kind']]], boot_id=claimant_id())['1']
    wakes.gateway_op('finish', 'default', refs=[ref], state='handled')
    other = entry(rig, 2)
    s = bw.BoomerangWakeState()
    s.path.parent.mkdir(exist_ok=True)
    s.path.write_text(json.dumps({'claims': {r['key']: r for r in (e, other)}}))
    assert other['key'] in s.claims()
    assert other['key'] in bw.BoomerangWakeState().claims()
    archived = json.loads(s.archive_path.read_text())
    assert (archived['key'], archived['outcome'], archived['delegation_id']) == (e['key'], 'approve', 'del-1')
    assert rig.sql('SELECT holder,state FROM owed_wakes WHERE cause_event_id=1') == [('owner_wake', 'handled')]


@pytest.mark.parametrize('partial', [False, True])
def test_deleted_card_preserves_report(rig, partial):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    e = entry(rig)
    s = bw.BoomerangWakeState()
    assert s.claim(e['key'], e)
    s.update_claim(e['key'], state='terminal', handback=('d', dict(claim_key=e['key'], parts=['turn'], turn='report')))
    if partial:
        s.dead_letter('d', dict(claim_key=e['key'], parts=['line'], reasons={'line': 'permanent'},
                                turn='full report'), left=['turn'])
    with db.connect_closing() as conn:
        assert kb.delete_task(conn, rig.tid)
    assert not s.handbacks()
    dead = bw.BoomerangWakeState().dead_letters()['d']
    if not partial:
        assert dead['turn'] == 'report'
        return
    assert dead['parts'] == ['line', 'turn']
    assert dead['reasons'] == {'line': 'permanent', 'turn': 'card or board removed'}
    assert dead['turn'] == 'full report'


def test_archived_board_does_not_block_default(rig):
    from hermes_cli import kanban_db as kb
    e = entry(rig)
    s = bw.BoomerangWakeState()
    assert s.claim(e['key'], e)
    kb.create_board('old')
    rig.sql("UPDATE boomerang_imports SET boards='[\"default\",\"old\"]'")
    kb.remove_board('old')
    assert e['key'] in s.claims()


def test_repair_closure_after_crash(rig, monkeypatch):
    e = entry(rig)
    s = bw.BoomerangWakeState()
    assert s.claim(e['key'], e)
    with monkeypatch.context() as m:
        def crash(records):
            if records:
                raise OSError('crash')
        m.setattr(s, '_append_archive', crash)
        with pytest.raises(OSError, match='crash'):
            s.update_claim(e['key'], state='terminal', outcome='approve')
    assert not bw.BoomerangWakeState().claims()
    assert json.loads(s.archive_path.read_text())['outcome'] == 'approve'


def test_in_place_edit(rig):
    e = entry(rig)
    s = bw.BoomerangWakeState()
    assert s.claim(e['key'], e)
    with bw._LOCK:
        data = s._read()
        data['claims'][e['key']]['status'] = 'changed'
        s._write(data)
    assert s.get_claim(e['key'])['status'] == 'changed'


# --- before records.owed_wakes goes on (t_e7664abd) --------------------------


def files(*claims, **sections):
    state = bw.BoomerangWakeState()
    state.path.parent.mkdir(exist_ok=True)
    state.path.write_text(json.dumps({'claims': {c['key']: c for c in claims}, **sections}))


def owner_settles(rig, eid):  # health: allow F811 -- pytest fixture
    ref = wakes.gateway_op('owner', 'default', task_id=rig.tid, recipient=rig.cid,
                           events=[[eid, 'review_requested']], boot_id=claimant_id())[str(eid)]
    wakes.gateway_op('finish', 'default', refs=[ref], state='delivered')


def report_of(e):
    return {'del-1': dict(claim_key=e['key'], task_id=e['task_id'], parts=['turn'], turn='report')}


@pytest.mark.parametrize('section', ['dead_letters', 'handbacks'])
def test_report_beside_a_settled_owner_wake_is_imported(rig, section):  # health: allow F811 -- pytest fixture
    e, other = dict(entry(rig, state='terminal'), outcome='surfaced'), entry(rig, 2)
    owner_settles(rig, 1)
    files(e, other, **{section: report_of(e)})
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert other['key'] in state.claims()
        assert set(getattr(state, section)()) == {'del-1'}
    assert rig.sql("SELECT count(*) FROM owed_wakes WHERE state='owed'") == [(0,)]


@pytest.mark.parametrize('deferred', [False, True])
def test_deadman_page_of_an_answered_episode_starts_no_second_child(rig, deferred):  # health: allow F811 -- pytest fixture
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    episode, = rig.sql("SELECT id FROM task_events WHERE kind='review_requested'")[0]
    with db.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, 'review_deadman', {'episode': episode, 'cycle': 0})
    page, = rig.sql('SELECT max(id) FROM task_events')[0]
    if deferred:   # the owner's wake waited before it was delivered
        rig.tick(paused=True)
        from gateway import kanban_wake_defer as defer
        assert asyncio.run(defer.tick(rig.runner())) == 1
    else:
        owner_settles(rig, episode)
    settled = rig.sql('SELECT holder, state FROM owed_wakes')
    assert [row[1] for row in settled] == ['delivered']
    files(dict(entry(rig, episode, 'terminal'), outcome='surfaced', resurface_delivered=True))
    for _ in range(2):
        assert bw.review_episode_answered(bw.BoomerangWakeState(), None, rig.tid, page)
    assert rig.sql('SELECT holder, state FROM owed_wakes') == settled


@pytest.mark.parametrize('between', ['off', 'shadow'])
@pytest.mark.parametrize('ended', ['delivered', 'dead', 'pruned', 'rehomed'])
def test_what_ended_while_the_files_ruled_stays_ended(rig, between, ended):  # health: allow F811 -- pytest fixture
    from tests.hermes_cli.kanban_records_board import switch
    e, runs = entry(rig), entry(rig, 2)
    state = bw.BoomerangWakeState()
    assert state.claim(e['key'], e) and state.claim(runs['key'], runs)
    state.update_claim(e['key'], state='terminal', outcome='surfaced', finished_at=1.0,
                       handback=next(iter(report_of(e).items())))
    switch(rig.home, owed_wakes=between)
    state = bw.BoomerangWakeState()
    if ended == 'dead':
        state.dead_letter('del-1', dict(report_of(e)['del-1'], reasons={'turn': 'gone'}), left=[])
    elif ended == 'rehomed':
        rig.sql("UPDATE tasks SET home_conversation_id='another'")
        state.update_claim(runs['key'], status='ready')
    else:
        state.drop_handback('del-1')
    if ended == 'pruned':
        state.update_claim(runs['key'], state='terminal', outcome='surfaced', finished_at=1.0)
        assert state.prune_claims(time.time(), 60) == 2
    switch(rig.home, owed_wakes='on')
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert set(state.handbacks()) == ({'del-1'} if ended == 'rehomed' else set())
        assert set(state.dead_letters()) == ({'del-1'} if ended == 'dead' else set())
        assert [k for k, c in state.claims().items() if c['state'] == 'running'] == (
            [] if ended == 'pruned' else [runs['key']])
    if ended == 'rehomed':
        state.drop_handback('del-1')
        assert not bw.BoomerangWakeState().handbacks()
        assert rig.sql('SELECT count(*) FROM owed_wakes') == [(2,)]


def test_restart_redispatches_each_open_claim_of_a_card(rig, monkeypatch):  # health: allow F811 -- pytest fixture
    first, second = entry(rig, 1), entry(rig, 2)
    state = bw.BoomerangWakeState()
    assert state.claim(first['key'], first) and state.claim(second['key'], second)
    started, lines = [], []

    async def child(runner, row, store, run):
        started.append(row['key'])

    async def line(runner, row, text, **kw):
        lines.append(text)

    monkeypatch.setattr(bw.wake_queue, 'run_queued', child)
    monkeypatch.setattr(bw, 'post_line', line)
    monkeypatch.setattr(bw, '_INFLIGHT', {})

    async def restart():
        await bw.reconcile(rig.runner())
        await asyncio.gather(*bw._INFLIGHT.values())

    asyncio.run(restart())
    assert sorted(started) == [first['key'], second['key']]
    assert not lines and not state.handbacks() and not rig.adapter.handled
    assert rig.sql('SELECT state, attempts FROM owed_wakes') == [('claimed', 2)] * 2


@pytest.mark.parametrize('held', ['claimed', 'deferred', 'delivered', 'dead'])
@pytest.mark.parametrize('waited', [False, True])
def test_no_other_path_takes_a_helpers_row(rig, monkeypatch, held, waited):  # health: allow F811 -- pytest fixture
    """The notifier, the owner's scan and a wake that was deferred with the switch off leave it as it is."""
    from gateway import kanban_owner_wake as owner, kanban_wake_defer as defer
    from tests.hermes_cli.kanban_records_board import switch

    async def none(runner):
        """The helpers' own pass is not one of the other paths."""

    monkeypatch.setattr(bw.wake_queue, 'reconcile_tick', none)
    if waited:
        switch(rig.home, owed_wakes='off')
        rig.tick(paused=True)
        switch(rig.home, owed_wakes='on')
    event, = rig.sql("SELECT id FROM task_events WHERE kind='review_requested'")[0]
    e = entry(rig, event, 'running' if held == 'claimed' else 'deferred' if held == 'deferred' else 'terminal')
    e['claimed_at'] -= 60
    files(e, **({'handbacks': report_of(e)} if held == 'delivered' else
                {'dead_letters': report_of(e)} if held == 'dead' else {}))
    bw.BoomerangWakeState().claims()
    before = rig.sql('SELECT id, gen, state, holder, recipient FROM owed_wakes')
    assert [row[2:4] for row in before] == [(held, 'boomerang')]
    if not waited:
        rig.tick()
    asyncio.run(defer.tick(rig.runner()))
    asyncio.run(owner.tick(rig.runner(), use_default_pr_health=False))
    assert not rig.adapter.handled
    assert rig.sql('SELECT id, gen, state, holder, recipient FROM owed_wakes') == before


def test_check_names_a_running_gateway_with_older_code(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from cron import lanes

    def git(*args):
        return subprocess.run(['git', '-C', str(tmp_path / 'tree'), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                              capture_output=True, text=True, check=True).stdout.strip()

    code = tmp_path / 'tree' / 'hermes_cli' / 'kanban_wakes.py'
    code.parent.mkdir(parents=True)
    git('init', '-q')
    shas = []
    for path, text in ((code, 'old'), (code, 'new'), (code.with_name('other.py'), 'later')):
        path.write_text(text)
        git('add', '.')
        git('commit', '-qm', text)
        shas.append(git('rev-parse', 'HEAD'))
    monkeypatch.setattr(lanes, '_runtime_tree', lambda: tmp_path / 'tree')
    running = [lanes.GatewayEntry(Path(name), 1, None, sha, False)
               for name, sha in (('old', shas[0]), ('new', shas[1]), ('later', shas[2]), ('unnamed', None))]
    monkeypatch.setattr(lanes, 'host_gateways', lambda: running)
    every, older = wakes.older_gateways()
    assert every == running and [g.home.name for g in older] == ['old', 'unnamed']


@pytest.mark.parametrize('held', ['closed', 'running', 'handbacks', 'dead_letters'])
def test_import_goes_on_without_a_removed_board(rig, held):  # health: allow F811 -- pytest fixture
    from hermes_cli import kanban_db as kb
    kb.create_board('old')
    kb.remove_board('old')
    here = entry(rig)
    gone = dict(entry(rig, 5, 'running' if held == 'running' else 'terminal'), board='old', key=f'old|{rig.tid}|5')
    files(here, gone, **({held: report_of(gone)} if held in ('handbacks', 'dead_letters') else {}))
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert set(state.claims()) == {here['key']}
        assert not state.handbacks()
        assert set(state.dead_letters()) == ({'del-1'} if held in ('handbacks', 'dead_letters') else set())


def test_a_renamed_board_is_imported_once_under_both_its_names(rig):  # health: allow F811 -- pytest fixture
    """Two names of one database in the files: neither import ends what the other brought."""
    from tests.hermes_cli.kanban_records_board import switch
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    kb.create_board('current')
    aliases = kb.board_aliases_path()
    aliases.parent.mkdir(exist_ok=True)
    aliases.write_text(json.dumps({'old': 'current'}))
    with db.connect_closing(board='current') as conn:
        tid = kb.create_task(conn, title='renamed', assignee='worker')
    claims, reports = [], {}
    for n, board in enumerate(('old', 'current'), 1):
        e = dict(entry(rig, n, 'terminal'), board=board, task_id=tid, key=f'{board}|{tid}|{n}', outcome='surfaced')
        claims.append(e)
        reports[f'del-{n}'] = report_of(e)['del-1']
    files(*claims, handbacks=reports)
    assert set(bw.BoomerangWakeState().handbacks()) == set(reports)
    switch(rig.home, owed_wakes='off')
    here = entry(rig, 3)
    assert bw.BoomerangWakeState().claim(here['key'], here)
    switch(rig.home, owed_wakes='on')
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert set(state.handbacks()) == set(reports) and not state.dead_letters()
    for did in reports:
        state.drop_handback(did)
    assert not bw.BoomerangWakeState().handbacks()


def test_a_lost_line_names_a_later_open_wake(request):
    # t_14c4efd2, on the board rows
    r = request.getfixturevalue('rig')
    state = bw.BoomerangWakeState()
    mine, later = entry(r, 1), entry(r, 2)
    assert state.claim(mine['key'], mine) and state.claim(later['key'], later)
    state.update_claim(mine['key'], state='terminal', outcome='lost')
    assert bw.wake_queue._later_wake(state, {'claim_key': mine['key']}) == '; a later wake for this card has started'
    state.update_claim(later['key'], state='terminal', outcome='dropped')
    assert bw.wake_queue._later_wake(state, {'claim_key': mine['key']}) == ''


def slow_home(monkeypatch, cost):
    """The board is on another computer, each call takes ``cost[0]`` s: ``(clock, the time limit of each call)``."""
    clock, limits = [1000.0], []

    def home(_pointer, _verb, payload, *, capture, timeout):
        limits.append(timeout)
        clock[0] += min(cost[0], timeout)
        if cost[0] > timeout:
            raise subprocess.TimeoutExpired('ssh', timeout)
        with monkeypatch.context() as m:
            m.setattr(co, 'away', lambda: None)
            answer = wakes.gateway_op(**json.loads(json.dumps(payload['kwargs'])))
        return subprocess.CompletedProcess([], 0, json.dumps(answer), '')

    fake = SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    monkeypatch.setattr(co, 'time', fake)
    monkeypatch.setattr(kanban_wake_rows, 'time', fake)
    monkeypatch.setattr(co, 'away', lambda: co.Pointer(state=co.AWAY, home='b-host', ssh='b'))
    monkeypatch.setattr(co, '_send', home)
    return clock, limits


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_the_board_calls_of_one_hold_share_one_deadline(rig, monkeypatch, mode):
    """t_5d874120: a home that answers each call slowly held the state lock for 600 s times the number of calls."""
    e = entry(rig)
    rec.switch(rig.home, owed_wakes='off')
    assert bw.BoomerangWakeState().claim(e['key'], e)
    rec.switch(rig.home, owed_wakes=mode)
    cost = [250.0]
    clock, limits = slow_home(monkeypatch, cost)
    state = bw.BoomerangWakeState()
    if mode == 'on':
        with pytest.raises(co.KanbanBoardAway):
            state.update_claim(e['key'], reason='slow')
    else:   # the files are the queue: the write lands, only its comparison is cut
        assert state.update_claim(e['key'], reason='slow')['reason'] == 'slow'
    assert limits == [600.0, 350.0, 100.0]
    assert clock[0] == 1000.0 + co.CALL_S

    cost[0], limits[:] = 1.0, []
    assert state.update_claim(e['key'], reason='fast')['reason'] == 'fast'
    assert limits[0] == co.CALL_S   # the next hold has its own


def test_many_leftovers_in_the_file_fit_one_hold_of_a_slow_home(rig, monkeypatch):
    """t_0eb69fa6: a call for each of 70 closed claims at 10 s never fitted the 600 s, and each retry began again."""
    here = entry(rig)
    state = bw.BoomerangWakeState()
    assert state.claim(here['key'], here)
    closed = [dict(entry(rig, n, 'terminal'), outcome='approve') for n in range(100, 170)]
    lost = entry(rig, 200, 'terminal')
    files(here, *closed, lost, rows=True, handbacks=report_of(lost))   # a crash left them; no row has them
    _, limits = slow_home(monkeypatch, [10.0])
    assert set(state.claims()) == {here['key']}
    assert len(limits) == 2     # the open rows, and one call for all the leftovers of the board
    assert set(state.dead_letters()) == {'del-1'}
    archived = {json.loads(line)['key'] for line in state.archive_path.read_text().splitlines()}
    assert archived == {c['key'] for c in (*closed, lost)}
    assert set(json.loads(state.path.read_text())['claims']) == {here['key']}


def test_closed_claims_are_asked_for_in_one_call(rig, monkeypatch):
    state = bw.BoomerangWakeState()
    keys = [entry(rig, n)['key'] for n in range(1, 5)]
    for n, key in enumerate(keys[:3], 1):
        assert state.claim(key, entry(rig, n))
        state.update_claim(key, state='terminal', outcome=f'end-{n}')
    _, limits = slow_home(monkeypatch, [10.0])
    assert {k: c['outcome'] for k, c in state.claims_of(keys).items()} == {k: f'end-{n}' for n, k in enumerate(keys[:3], 1)}
    assert len(limits) == 2


def told(caplog):
    """The claims a mismatch was logged for; the line of a comparison that failed names the profile."""
    return [r.args[0] for r in caplog.records if r.msg == 'record_mismatch name=owed_wakes key=%s boomerang']


@pytest.mark.parametrize('cut', ['write', 'first record', 'second board'])
def test_a_cut_comparison_is_no_mismatch_later(rig, monkeypatch, caplog, cut):
    """t_0eb69fa6: in shadow the row a cut call did not write was reported as a mismatch by the next read."""
    from hermes_cli import kanban_db as kb
    kb.create_board('second')
    first, other = entry(rig), entry(rig, 2)
    away = dict(entry(rig, 3), board='second', key=f'second|{rig.tid}|3')
    rec.switch(rig.home, owed_wakes='shadow')
    monkeypatch.setattr(kanban_wake_rows, '_COMPARED', set())
    cost = [1.0]
    _, limits = slow_home(monkeypatch, cost)
    state = bw.BoomerangWakeState()
    if cut == 'write':
        assert state.claim(first['key'], first) and state.claim(other['key'], other)
        state.claims()
        cost[0] = 400.0     # the read is answered, the record of the write is not
        assert state.update_claim(first['key'], reason='slow')['reason'] == 'slow'
    else:
        files(first, other, *([away] if cut == 'second board' else []))
        cost[0] = 400.0     # cut: the record of what the read found, or the read of the next board before it
        state.claims()
    assert limits[-2:] == [600.0, 200.0]
    cost[0] = 1.0
    for _ in range(2):
        state.claims()
    assert told(caplog) == []

    rig.sql("UPDATE boomerang_shadow SET detail=json_set(detail,'$.claim.status','wrong')")     # these are real
    for _ in range(2):
        state.claims()
    assert sorted(told(caplog)) == [first['key'], other['key']]


def test_a_cut_write_hides_no_mismatch_of_another_card(rig, monkeypatch, caplog):
    first, other = entry(rig), entry(rig, 2)
    rec.switch(rig.home, owed_wakes='shadow')
    cost = [1.0]
    slow_home(monkeypatch, cost)
    state = bw.BoomerangWakeState()
    assert state.claim(first['key'], first) and state.claim(other['key'], other)
    state.claims()
    cost[0] = 400.0
    state.update_claim(first['key'], reason='slow')
    cost[0] = 1.0
    rig.sql("UPDATE boomerang_shadow SET detail=json_set(detail,'$.claim.status','wrong') WHERE event=2")
    state.claims()
    assert told(caplog) == [other['key']]


@pytest.mark.parametrize('end', ['closed', 'removed', 'board gone'])
def test_a_cut_write_of_a_claim_that_left_the_file_is_recorded_later(rig, monkeypatch, caplog, end):
    """Prism 251a49bc0e50: no read compares a closed claim, so its row stayed open and its mark for good."""
    from hermes_cli import kanban_db as kb
    kb.create_board('second')
    e, other = dict(entry(rig), board='second', key=f'second|{rig.tid}|1'), entry(rig, 2)
    rec.switch(rig.home, owed_wakes='shadow')
    monkeypatch.setattr(kanban_wake_rows, '_CUT', set())
    cost = [1.0]
    slow_home(monkeypatch, cost)
    state = bw.BoomerangWakeState()
    assert state.claim(e['key'], e) and state.claim(other['key'], other)
    state.claims()
    cost[0] = 250.0     # two boards are read, the record of the write is cut
    state.update_claim(e['key'], state='terminal', outcome='approve')
    assert {key for _, key in kanban_wake_rows._CUT} == {e['key']}
    if end == 'removed':
        state.archive_path.unlink()
    elif end == 'board gone':
        kb.remove_board('second')
    cost[0] = 1.0
    caplog.clear()
    state.claims()
    assert not kanban_wake_rows._CUT
    assert not [r for r in caplog.records if 'record_mismatch' in r.msg]
    if end != 'board gone':
        row, = wakes.gateway_op('boom_read', 'second', profile=state.profile, events=[[rig.tid, 1]])
        assert (row.get('claim') or {}).get('outcome') == ('approve' if end == 'closed' else None)
        assert (row.get('claim') or {}).get('state') != 'running'


def test_a_cut_on_one_board_hides_no_mismatch_of_a_board_that_answered(rig, monkeypatch, caplog):
    """Prism 64db84284df4: the rows of the first board were written; only those of the second are owed."""
    from hermes_cli import kanban_db as kb
    kb.create_board('second')
    first, away = entry(rig), dict(entry(rig, 3), board='second', key=f'second|{rig.tid}|3')
    rec.switch(rig.home, owed_wakes='shadow')
    monkeypatch.setattr(kanban_wake_rows, '_COMPARED', set())
    monkeypatch.setattr(kanban_wake_rows, '_CUT', set())
    files(first, away)
    cost = [200.0]      # two reads and the record of the first board; the second board's is cut
    slow_home(monkeypatch, cost)
    state = bw.BoomerangWakeState()
    state.claims()
    assert {key for _, key in kanban_wake_rows._CUT} == {away['key']}
    rig.sql("UPDATE boomerang_shadow SET detail=json_set(detail,'$.claim.status','wrong')")
    cost[0] = 1.0
    state.claims()
    assert told(caplog) == [first['key']]


def test_no_call_is_sent_once_the_time_is_used_up(monkeypatch):
    monkeypatch.setattr(co, '_send', lambda *_a, **_k: pytest.fail('sent'))
    away = co.Pointer(state=co.AWAY, home='b-host', ssh='b')
    with co.answer_by(time.monotonic() - 1), pytest.raises(co.KanbanBoardAway, match='was not sent'):
        co.at_home('gateway-wakes', away, action='boom_read')
