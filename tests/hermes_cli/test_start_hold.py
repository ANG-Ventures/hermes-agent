"""A creation hold ends when the operator releases it or says when the card starts: a date, or a condition that is met
without a person (t_6688a0d1). Another reason to wait leaves it on (t_b4c6350f)."""
import sqlite3
import time

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb, kanban_db_waits as waits

PR = 'unblock_when: pr_merged:o/r#1'
MODES = ['off', 'on']


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, waits='on')
    kb.init_db()
    return home


@pytest.fixture
def c(home):
    with kb.connect_closing() as conn:
        yield conn


def held(c, **kw):
    return kb.create_task(c, title='held', assignee='worker', initial_status='blocked', **kw)


def tick(c, now=None):
    """What the dispatcher does to parked cards each tick."""
    kb.wake_due_scheduled(c, now=now)
    kb.recompute_ready(c, repair_waits=True)


def merge(c, monkeypatch):
    """The PR gate of one tick, with every PR merged. It runs before the tick repairs the waits."""
    from hermes_cli import kanban_pr_gate as gate
    monkeypatch.setenv('HERMES_KANBAN_SANDBOX', '1')
    gate.clear_cache()
    seen = gate.prefetch_pr_gate_states(
        c, query_fn=lambda repo, n: {'state': 'MERGED', 'mergeCommit': {'oid': 'a' * 40}}, deploy_fn=lambda *_: False)
    gate.reevaluate_pr_gates(c, prefetched=seen)
    gate.clear_cache()


def kinds(c, tid):
    return sorted(w.kind for w in waits.open_waits(c, tid, scope='park'))


def status(c, tid):
    return kb.get_task(c, tid).status


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('written', ['on', 'off'])   # the switch while the card was made and parked again
def test_a_date_replaces_the_hold(c, home, mode, written):
    """Live card t_20d4bb82: created blocked, then dated by its operator. It starts on that date in every mode."""
    due = int(time.time()) + 600
    rec.switch(home, waits=written)
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=due)
    assert kb.set_schedule_wake(c, tid, wake_at=due + 60, actor='op') == (True, None)
    rec.switch(home, waits=mode)
    tick(c)
    assert status(c, tid) == 'scheduled'
    if mode != 'off':
        assert kinds(c, tid) == ['time']
        assert waits.reconcile(c, apply=False) == []
    tick(c, due + 60)
    said = [r[0] for r in c.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]
    assert said.count('schedule_elapsed') == 1
    assert status(c, tid) == 'ready'


def test_a_hold_row_kept_beside_a_date_is_repaired(c):
    """How t_b4c6350f wrote the dated cards at shadow: the hold stayed open beside the date."""
    due = int(time.time()) + 600
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=due)
    c.execute("UPDATE task_waits SET state='open',closed_at=NULL,closed_by=NULL WHERE kind='start_hold'")
    assert waits.reconcile(c, apply=False) == [tid]
    tick(c)
    assert kinds(c, tid) == ['time']
    assert waits.reconcile(c, apply=False) == []
    tick(c, due)
    assert status(c, tid) == 'ready'


def test_a_hold_declared_beside_the_date_outlives_it(c):
    due = int(time.time()) + 600
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=due, wait='start_hold')
    tick(c)
    assert kinds(c, tid) == ['start_hold']
    for _ in range(2):
        tick(c, due)
        assert (status(c, tid), kinds(c, tid)) == ('blocked', ['start_hold'])
    assert kb.get_task(c, tid).next_eligible_at is None
    assert waits.reconcile(c, apply=False) == []
    assert kb.unblock_task(c, tid)
    assert (status(c, tid), kinds(c, tid)) == ('ready', [])


@pytest.mark.parametrize('mode', MODES)
def test_a_merge_named_by_a_new_reason_replaces_the_hold(c, home, monkeypatch, mode):
    rec.switch(home, waits=mode)
    tid = held(c)
    assert kb.block_task(c, tid, kind='capability', reason=PR)
    tick(c)
    assert status(c, tid) == 'blocked'
    merge(c, monkeypatch)
    assert status(c, tid) == 'ready'


@pytest.mark.parametrize('written', ['on', 'off'])
def test_an_event_named_by_a_new_reason_replaces_the_hold(c, home, written):
    """Live card t_eda13c8d. The unblock_when sweep releases a card once every open wait is met."""
    rec.switch(home, waits=written)
    tid = held(c)
    assert kb.block_task(c, tid, kind='capability', reason='Real wait: it fills. unblock_when: event:filled')
    rec.switch(home, waits='on')
    tick(c)
    assert (status(c, tid), kinds(c, tid)) == ('blocked', ['event'])


@pytest.mark.parametrize('reason', ['which colour?', 'unblock_when: ruling:colour'])
def test_a_question_does_not_release_the_hold(c, reason):
    tid = held(c)
    assert kb.block_task(c, tid, kind='needs_input', reason=reason)
    tick(c)
    assert status(c, tid) == 'blocked' and 'start_hold' in kinds(c, tid)
    assert waits.reconcile(c, apply=False) == []


@pytest.mark.parametrize('way', ['api', 'raw'])
@pytest.mark.parametrize('switch', ['off', 'shadow'])
def test_a_released_hold_does_not_come_back(c, home, way, switch):
    """Live cards t_9558630e, t_75aa14a0, t_91e6fea2 and t_de0f6886: released and parked again before a tick saw it."""
    tid = held(c)
    rec.switch(home, waits=switch)
    if way == 'api':
        assert kb.unblock_task(c, tid)
    else:
        with sqlite3.connect(kb.kanban_db_path()) as raw:
            raw.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.block_task(c, tid, kind='capability', reason=PR)
    rec.switch(home, waits='on')
    tick(c)
    assert kinds(c, tid) == ['pr_merged']
    assert waits.reconcile(c, apply=False) == []


def test_a_hold_the_operator_closed_stays_closed(c):
    tid = held(c)
    assert kb.block_task(c, tid, kind='needs_input', reason='which colour?')
    hold, = [w.id for w in waits.open_waits(c, tid) if w.kind == 'start_hold']
    kb.card_records('waits', ['close', str(hold)], conn=c, reason='go on the answer', author='op')
    tick(c)
    assert kinds(c, tid) == ['person_step']


@pytest.mark.parametrize('closer', ['wait_reconcile', None])   # None: how the code before t_b4c6350f closed it at shadow
def test_a_hold_withdrawn_by_a_question_is_repaired(c, closer):
    tid = held(c)
    assert kb.block_task(c, tid, kind='needs_input', reason='which colour?')
    c.execute("UPDATE task_waits SET state='withdrawn',closed_by=? WHERE kind='start_hold'", (closer,))
    tick(c)
    assert kinds(c, tid) == ['person_step', 'start_hold']
    assert waits.reconcile(c, apply=False) == []


def test_a_recovered_host_does_not_release_the_hold_before_its_first_repair(c, home):
    """A card held while the switch was off has no row for its hold until it is repaired."""
    rec.switch(home, waits='off')
    tid = held(c)
    rec.switch(home, waits='on')
    assert kb.block_task(c, tid, kind='transient', reason='out of process slots')
    assert kb.requeue_host_transient_blocks(c, note='ok', now=int(time.time()) + 600) == []
    tick(c)
    assert (status(c, tid), 'start_hold' in kinds(c, tid)) == ('blocked', True)
    assert kb.unblock_task(c, tid)
    assert status(c, tid) == 'ready'


def test_the_hold_outlives_its_event(c):
    tid = held(c)
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind='blocked'", (tid,))
    assert kb.block_task(c, tid, kind='needs_input', reason='which colour?')
    tick(c)
    assert kinds(c, tid) == ['person_step', 'start_hold']


def test_a_date_does_not_start_a_held_card_before_its_parents(c):
    due = int(time.time()) + 600
    parent = kb.create_task(c, title='parent')
    tid = held(c, parents=[parent])
    assert kb.schedule_task(c, tid, wake_at=due)
    tick(c, due)
    assert (status(c, tid), kinds(c, tid)) == ('todo', [])
    assert kb.complete_task(c, parent, summary='done')
    tick(c, due)
    assert status(c, tid) == 'ready'


@pytest.mark.parametrize('assignee', ['worker', 'human:apollo'])
@pytest.mark.parametrize('moment', ['date', 'merge', 'host'])
@pytest.mark.parametrize('written', ['on', 'off'])   # the switch while the card was made and parked again
def test_done_parents_released_the_hold_before_the_card_moves(c, home, monkeypatch, moment, assignee, written):
    """Prism 5a3961e75e40: a hold its parents released holds nothing back and asks the operator for nothing."""
    due = int(time.time()) + 600
    rec.switch(home, waits=written)
    parent = kb.create_task(c, title='parent')
    tid = kb.create_task(c, title='held', assignee=assignee, initial_status='blocked', parents=[parent])
    if moment == 'date':
        assert kb.schedule_task(c, tid, wake_at=due)
    elif moment == 'merge':
        assert kb.block_task(c, tid, kind='capability', reason=PR)
    else:
        assert kb.block_task(c, tid, kind='transient', reason='out of process slots')
    rec.switch(home, waits='on')
    assert kb.complete_task(c, parent, summary='done')
    if moment != 'date':
        tick(c)   # the tick repairs the waits after these two gates
        assert status(c, tid) == 'blocked'
    if moment == 'merge':
        merge(c, monkeypatch)
    elif moment == 'host':
        assert kb.requeue_host_transient_blocks(c, note='ok', now=due) == [tid]
    else:
        assert kb.wake_due_scheduled(c, now=due) == [tid]
    assert (status(c, tid), kinds(c, tid)) == ('ready' if assignee == 'worker' else 'todo', [])
    tick(c, due)
    assert waits.reconcile(c, apply=False) == []
    assert not c.execute("SELECT 1 FROM task_events WHERE task_id=? AND payload LIKE '%\"asks\"%'", (tid,)).fetchall()


def test_a_parent_opened_again_puts_the_hold_back(c):
    parent = kb.create_task(c, title='parent')
    tid = held(c, parents=[parent])
    assert kb.block_task(c, tid, kind='needs_input', reason='which colour?')
    assert kb.complete_task(c, parent, summary='done')
    tick(c)
    assert kinds(c, tid) == ['person_step']
    c.execute("UPDATE tasks SET status='ready', completed_at=NULL WHERE id=?", (parent,))
    tick(c)
    assert kinds(c, tid) == ['person_step', 'start_hold']


@pytest.mark.parametrize('assignee', ['worker', 'human:apollo'])
@pytest.mark.parametrize('edge', ['blocks', 'after-merge', 'none'])
def test_every_switch_gives_one_answer_for_a_hold_with_done_parents(c, home, caplog, edge, assignee):
    """Live cards t_4b82d24a and t_d6ff3a71: the text called a hold sticky that its parents had released, then let the
    card go all the same. A person's card stays blocked because of its assignee, not because of the hold."""
    parent = kb.create_task(c, title='parent')
    tid = kb.create_task(c, title='held', assignee=assignee, initial_status='blocked')
    if edge != 'none':
        kb.link_tasks(c, parent, tid, kind=edge)
    kb.add_comment(c, tid, 'apollo', 'not before the other two land')

    def sticky():
        answers = set()
        for mode in ('off', 'shadow', 'on'):
            rec.switch(home, waits=mode)
            assert waits.record_switch.mode('waits', fresh=True) == mode
            answers.add(kb._has_sticky_block(c, tid))
        return answers

    assert sticky() == {True}
    # complete_task promotes at once: read the answers between the parent's end and the tick.
    c.execute("UPDATE tasks SET status='done', completed_at=1 WHERE id=?", (parent,))
    if edge == 'after-merge':
        kb._append_event(c, tid, 'after_merge_released', {'parent': parent})
        c.execute("UPDATE task_links SET kind='derived-from' WHERE child_id=?", (tid,))
    assert sticky() == {edge == 'none'}
    rec.switch(home, waits='shadow')
    assert waits.record_switch.mode('waits', fresh=True) == 'shadow'
    tick(c)
    assert status(c, tid) == ('ready' if edge != 'none' and assignee == 'worker' else 'blocked')
    assert 'shadow difference' not in caplog.text
