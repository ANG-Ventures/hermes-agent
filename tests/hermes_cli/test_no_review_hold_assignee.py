"""K3: review ownership is not permission to spawn."""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_db_waits as waits
from hermes_cli import kanban_open_pr, kanban_pr_acceptance as acceptance, kanban_pr_acceptance_store as store
from hermes_cli import kanban_task_actors, profiles
from tests.hermes_cli import kanban_records_board as rec

URL = 'https://github.com/ANG-Ventures/example-home/pull/670'
TARGET = 'ang-ventures/example-home#670'
OP = 'human:apollo'
HOLD = '_review-hold'


@pytest.fixture
def c(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, waits='on', reviews='on', prs='shadow')
    monkeypatch.setattr(kb, 'configured_review_hold_assignee', lambda: HOLD)
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: OP)
    monkeypatch.setattr(kanban_open_pr, '_default_query', lambda: lambda repo, n: {'state': 'OPEN'})
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


def handback(c):
    tid = kb.create_task(c, title='slice', assignee='worker')
    run = kb.claim_task(c, tid)
    assert kb.complete_task(c, tid, summary=URL, metadata={'pr_url': URL}, expected_run_id=run.current_run_id)
    return tid


def parked(c, kind='checks', assignee='worker', actor=None):
    tid = handback(c)
    c.execute('UPDATE tasks SET assignee=? WHERE id=?', (assignee, tid))
    waits.close_waits(c, tid, scope='review', state='released')
    waits.open_wait(c, tid, scope='review', kind=kind, target=TARGET, on_actor=actor)
    return tid


def test_handback_and_sendback(c):
    tid = handback(c)
    task = kb.get_task(c, tid)
    assert (task.status, task.assignee) == ('review', 'worker')
    assert waits.card_turn(c, tid).kind == 'checks'
    assert kb._last_cycle(c, tid)['implementer'] == 'worker'
    coverage = dict(lenses=dict.fromkeys(('contract', 'execution', 'mutation'), 'done'),
                    findings=1, items=['fix'], review_minutes=1, batch_id='n/a: one reader', head_sha='a' * 40)
    ok, why = kb.request_changes(c, tid, reason='fix', claimer='reviewer', coverage=json.dumps(coverage))
    assert ok, why
    assert kb.get_task(c, tid).assignee == 'worker'
    assert waits.card_turn(c, tid) is None


def test_sendback_checks_cycle_and_releases_declared_verdict(c):
    tid = parked(c, 'verdict', 'worker', OP)
    payload = dict(source='ci-red', reason='red', summary='retry')
    c.execute("UPDATE review_cycles SET implementer='other' WHERE task_id=?", (tid,))
    assert not kb.request_sendback(c, tid, payload=payload)[0]
    c.execute("UPDATE review_cycles SET implementer='worker' WHERE task_id=?", (tid,))
    assert kb.request_sendback(c, tid, payload=payload) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'worker'
    assert waits.card_turn(c, tid) is None


def test_factory_and_legacy(c, monkeypatch):
    monkeypatch.setattr(profiles, 'profile_exists', lambda name: name == 'worker')
    tid = kb.create_task(c, title='factory', assignee=HOLD)
    assert kb.get_task(c, tid).assignee == HOLD
    for mode in ('off', 'shadow'):
        monkeypatch.setattr(waits, 'mode', lambda: mode)
        assert kb.get_task(c, handback(c)).assignee == HOLD


def test_without_pr_records(c, monkeypatch):
    original = kb.record_switch.mode
    monkeypatch.setattr(kb.record_switch, 'mode', lambda name: 'off' if name == 'prs' else original(name))
    tid = handback(c)
    turn = waits.card_turn(c, tid)
    assert (turn.kind, turn.target) == ('checks', TARGET)
    assert not waits.reconcile(c, [tid])


def test_completion_event_preserves_checks(c):
    tid = parked(c)
    before = waits.card_turn(c, tid)
    kb._append_event(c, tid, 'completion_routed_to_review', {'open_prs': [TARGET]})
    assert waits.card_turn(c, tid) == before


def test_dispatch_and_claim(c, monkeypatch):
    tid = parked(c)
    monkeypatch.setattr(profiles, 'profile_exists', lambda name: name == 'worker')
    assert tid not in [s[0] for s in dispatch.dispatch_once(c, dry_run=True).spawned]
    assert not dispatch.has_spawnable_review(c)
    assert not kb.claim_review_task(c, tid)
    waits.open_wait(c, tid, scope='review', kind='verdict', target=TARGET, on_actor=OP)
    waits.close_waits(c, tid, kind='checks', state='released')
    assert not kb.claim_review_task(c, tid)
    waits.close_waits(c, tid, scope='review', state='released')
    assert not kb.claim_review_task(c, tid)
    waits.open_wait(c, tid, scope='review', kind='verdict', target=TARGET, on_actor='worker')
    assert dispatch.has_spawnable_review(c)
    assert kb.claim_review_task(c, tid)


def test_merge_only(c, monkeypatch):
    tid = parked(c)
    c.execute('UPDATE tasks SET completion_contract=? WHERE id=?', (URL, tid))
    pr = dict(headRefOid='a' * 40, baseRefName='main', state='OPEN')
    monkeypatch.setattr(acceptance, '_api', lambda *a, **kw: {'data': {'repository': {'pullRequest': pr}}})
    receipt = store.prepare_acceptance(c, tid, None, {})[1]
    assert receipt['classification'] == 'pending' and 'not merged' in receipt['detail']


def test_notifier(c):
    from gateway.kanban_watchers_notifier import _WakeNoise
    tid = parked(c)
    noise = SimpleNamespace(ask={'home_sid': 'home'}, operator_home=False, kb=kb, conn=c,
                            s5_home=False, s5=False, home_echo=set())
    ev = SimpleNamespace(kind='review_requested', task_id=tid, id=1, payload={'reviewer': 'worker'})
    assert _WakeNoise._echo_or_route(noise, ev) == 'review-hold'


def test_owner(c, monkeypatch):
    from gateway import kanban_owner_wake as owner
    tid = parked(c)
    monkeypatch.setattr(owner, 'handback_pr_verdict', lambda *a: dict(state='red', keys=['ci']))
    row = dict(task_id=tid, home_sid='home', run_id=None, result=None)
    item = dict(payload={'reviewer': 'worker'}, actor_profile='worker')
    assert owner._classify_handback(kb, c, row, item, None, {}) is None


def test_undo_before_shadow(c, monkeypatch):
    ids = [parked(c), parked(c, 'verdict', OP, OP), parked(c, 'verdict', 'worker', OP),
           parked(c, 'land'), parked(c, 'live_evidence'), parked(c, 'verdict', 'reader', 'reader')]
    def owners():
        return [kb.get_task(c, tid).assignee for tid in ids]
    before = c.total_changes
    assert len(kb.undo_worker_review(c)) == 4
    assert c.total_changes == before
    kb.undo_worker_review(c, apply=True)
    assert c.total_changes == before + 4
    assert owners() == [HOLD, OP, OP, OP, OP, 'reader']
    monkeypatch.setattr(waits, 'mode', lambda: 'shadow')
    monkeypatch.setattr(profiles, 'profile_exists', lambda name: name == 'worker')
    assert not kb.undo_worker_review(c)
    assert not dispatch.has_spawnable_review(c)
    assert not dispatch.dispatch_once(c, dry_run=True).spawned


def test_undo_owners_verb(c, capsys, monkeypatch):
    from gateway.kanban_watchers_common import _acquire_singleton_lock, _release_singleton_lock
    from hermes_cli import kanban_wait_backfill as backfill

    monkeypatch.setattr(profiles, 'profile_exists', lambda name: name == 'worker')
    tid = parked(c, 'verdict', 'worker', OP)
    assert backfill.main(['--undo-owners']) == 0
    assert f'{tid}: worker -> {OP}' in capsys.readouterr().out
    assert kb.get_task(c, tid).assignee == 'worker'
    lock, state = _acquire_singleton_lock(kb.kanban_home() / 'kanban' / '.dispatcher.lock')
    assert state == 'held'
    try:
        assert backfill.main(['--undo-owners-apply']) == 1
        assert 'stop the dispatcher' in capsys.readouterr().err
        assert kb.get_task(c, tid).assignee == 'worker'
    finally:
        _release_singleton_lock(lock)
    assert backfill.main(['--undo-owners-apply']) == 0
    assert kb.get_task(c, tid).assignee == OP


@pytest.mark.parametrize('assignee, held', [('worker', True), (OP, False)])
def test_approved_card_on_the_machine_lane_is_on_hold(c, assignee, held):
    tid = parked(c, 'land', assignee)
    assert kb.review_on_hold(c, tid, assignee) is held


@pytest.mark.parametrize('delegate', [False, True])
def test_an_attachment_read_moves_no_wait(c, delegate):
    """Reading a file is no evidence about the review: an operator's land hold stands (t_4948f32a)."""
    from contextlib import nullcontext

    from agent.delegation_context import delegated_child_context
    tid = parked(c, 'land')
    att = kb.add_attachment(c, tid, filename='a', stored_path='/a')
    waits.close_waits(c, tid, scope='review', state='released')     # attaching is a card event and may project
    waits.open_wait(c, tid, scope='review', kind='land', target=TARGET)
    before = c.execute('SELECT * FROM task_waits ORDER BY id').fetchall()
    with delegated_child_context('child') if delegate else nullcontext():
        kanban_task_actors.record_attachment_read(c, tid, att, by='worker')
    assert [e.kind for e in kb.list_events(c, tid)][-1] == 'attachment_read'
    assert c.execute('SELECT * FROM task_waits ORDER BY id').fetchall() == before
    assert kb.review_on_hold(c, tid, 'worker')
