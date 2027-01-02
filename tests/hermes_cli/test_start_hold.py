"""A creation hold ends when the operator releases it, not when the card is parked again (t_b4c6350f)."""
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


@pytest.mark.parametrize('mode', MODES)
@pytest.mark.parametrize('written', ['on', 'off'])   # the switch while the card was made and parked again
def test_a_date_does_not_release_the_hold(c, home, mode, written):
    """Live cards t_38910f5c and t_e0d6b443. Off starts the card on its date; on returns it to its hold."""
    due = int(time.time()) + 600
    rec.switch(home, waits=written)
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=due)
    assert kb.set_schedule_wake(c, tid, wake_at=due + 60, actor='op') == (True, None)
    rec.switch(home, waits=mode)
    tick(c)
    assert status(c, tid) == 'scheduled'
    if mode == 'on':
        assert kinds(c, tid) == ['start_hold', 'time']
    tick(c, due + 60)
    said = [r[0] for r in c.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]
    assert said.count('schedule_elapsed') == 1, 'the date is announced either way'
    if mode == 'off':
        assert status(c, tid) == 'ready'
        return
    for _ in range(2):
        tick(c, due + 120)
        assert (status(c, tid), kinds(c, tid)) == ('blocked', ['start_hold'])
    assert kb.get_task(c, tid).next_eligible_at is None
    assert waits.reconcile(c, apply=False) == []
    assert kb.unblock_task(c, tid)
    tick(c)
    assert (status(c, tid), kinds(c, tid)) == ('ready', [])


@pytest.mark.parametrize('mode', MODES)
def test_a_merge_named_by_a_new_reason_does_not_release_the_hold(c, home, monkeypatch, mode):
    """Off starts the card when the PR merges."""
    rec.switch(home, waits=mode)
    tid = held(c)
    assert kb.block_task(c, tid, kind='capability', reason=PR)
    tick(c)
    merge(c, monkeypatch)
    tick(c)
    if mode == 'off':
        assert status(c, tid) == 'ready'
    else:
        assert (status(c, tid), kinds(c, tid)) == ('blocked', ['start_hold'])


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
    due = int(time.time()) + 600
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=due)
    hold, = [w.id for w in waits.open_waits(c, tid) if w.kind == 'start_hold']
    kb.card_records('waits', ['close', str(hold)], conn=c, reason='go on the date', author='op')
    tick(c)
    assert kinds(c, tid) == ['time']
    tick(c, due)
    assert status(c, tid) == 'ready'


def test_a_reconcile_that_withdrew_the_hold_is_repaired(c):
    """The two rows the shadow window closed on the live board."""
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=int(time.time()) + 600)
    c.execute("UPDATE task_waits SET state='withdrawn',closed_by='wait_reconcile' WHERE kind='start_hold'")
    tick(c)
    assert kinds(c, tid) == ['start_hold', 'time']


@pytest.mark.parametrize('moment', ['date', 'merge'])
def test_a_repark_that_withdrew_the_hold_without_a_closer_did_not_release_it(c, home, monkeypatch, moment):
    """How the code before t_b4c6350f closed the hold at shadow, whenever the card was parked again."""
    due = int(time.time()) + 600
    rec.switch(home, waits='shadow')
    tid = held(c)
    if moment == 'date':
        assert kb.schedule_task(c, tid, wake_at=due)
    else:
        assert kb.block_task(c, tid, kind='capability', reason='land it', wait='pr_merged:o/r#1')
    c.execute("UPDATE task_waits SET state='withdrawn',closed_at=opened_at WHERE kind='start_hold'")
    rec.switch(home, waits='on')
    if moment == 'merge':
        merge(c, monkeypatch)
    tick(c, due)
    assert (status(c, tid), kinds(c, tid)) == ('blocked', ['pr_merged'] * (moment == 'merge') + ['start_hold'])
    assert waits.reconcile(c, apply=False) == []


@pytest.mark.parametrize('release', ['merge', 'host', 'sweep'])
def test_no_release_comes_before_the_first_repair(c, home, monkeypatch, release):
    """A card held while the switch was off has no row for its hold until it is repaired."""
    rec.switch(home, waits='off')
    tid = held(c)
    rec.switch(home, waits='on')
    if release == 'host':
        assert kb.block_task(c, tid, kind='transient', reason='out of process slots')
        assert kb.requeue_host_transient_blocks(c, note='ok', now=int(time.time()) + 600) == []
    else:
        assert kb.block_task(c, tid, kind='capability', reason='land it', wait='pr_merged:o/r#1')
        if release == 'merge':
            merge(c, monkeypatch)
        else:
            seen = ','.join(str(w.id) for w in waits.open_waits(c, tid, scope='park') if w.kind != 'start_hold')
            assert not kb.unblock_task(c, tid, expect_waits=seen)
    assert status(c, tid) == 'blocked'
    tick(c)
    assert (status(c, tid), 'start_hold' in kinds(c, tid)) == ('blocked', True)
    assert kb.unblock_task(c, tid)
    assert status(c, tid) == 'ready'


def test_the_hold_outlives_its_event(c):
    tid = held(c)
    assert kb.schedule_task(c, tid, wake_at=int(time.time()) + 600)
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind='blocked'", (tid,))
    tick(c)
    assert kinds(c, tid) == ['start_hold', 'time']


def test_parents_still_release_a_hold_that_had_a_date(c):
    """As for a hold that was never dated: a hold with parents goes when they are done."""
    due = int(time.time()) + 600
    parent = kb.create_task(c, title='parent')
    tid = held(c, parents=[parent])
    assert kb.schedule_task(c, tid, wake_at=due)
    tick(c, due)
    assert (status(c, tid), kinds(c, tid)) == ('blocked', ['start_hold'])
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
    due = int(time.time()) + 600
    parent = kb.create_task(c, title='parent')
    tid = held(c, parents=[parent])
    assert kb.schedule_task(c, tid, wake_at=due)
    assert kb.complete_task(c, parent, summary='done')
    tick(c)
    assert kinds(c, tid) == ['time']
    c.execute("UPDATE tasks SET status='ready', completed_at=NULL WHERE id=?", (parent,))
    tick(c)
    assert kinds(c, tid) == ['start_hold', 'time']
    tick(c, due)
    assert (status(c, tid), kinds(c, tid)) == ('blocked', ['start_hold'])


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
