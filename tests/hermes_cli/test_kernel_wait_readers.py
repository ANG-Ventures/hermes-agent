"""D2 K1: park decisions survive retention and fail closed."""
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_waits as waits
from tests.hermes_cli import kanban_records_board as rec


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


def card(c, **kw):
    return kb.create_task(c, title='wait reader', priority=100, **kw)


def prune(c):
    c.execute("DELETE FROM task_events WHERE kind IN ('blocked','gave_up','scheduled')")


def test_pruned(c):
    parent = card(c)
    child = card(c, initial_status='blocked', parents=[parent])
    held = card(c, initial_status='blocked')
    explicit = card(c)
    assert kb.block_task(c, explicit, kind='capability', reason='created with initial_status=blocked')
    kb.link_tasks(c, parent, explicit)
    prune(c)
    assert kb.recompute_ready(c) == 0
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert kb.recompute_ready(c) == 1
    assert [kb.get_task(c, t).status for t in (child, held, explicit)] == ['ready', 'blocked', 'blocked']


def test_dependency_reclassify(c):
    t = card(c, initial_status='blocked', parents=[card(c)])
    prune(c)
    assert kb.block_task(c, t, kind='dependency', reason='parent')
    assert kb.get_task(c, t).status == 'todo'


def test_unreadable(c):
    t = card(c, initial_status='blocked')
    prune(c)
    c.execute('DROP TABLE task_waits')
    assert kb.recompute_ready(c) == 0
    assert kb.get_task(c, t).status == 'blocked'
    assert not kb.needs_input_page_candidates(c)
    assert not kb.requeue_host_transient_blocks(c, note='ok')


def test_shadow(c, home, caplog):
    t = card(c, initial_status='blocked')
    rec.switch(home, waits='shadow')
    prune(c)
    assert kb.recompute_ready(c) == 1
    assert 'shadow' in caplog.text and t in caplog.text


def test_pre_tag_creation(c):
    parent = card(c)
    child = card(c, initial_status='blocked', parents=[parent])
    explicit = card(c)
    reason = 'created with initial_status=blocked'
    assert kb.block_task(c, explicit, kind='capability', reason=reason)
    kb.link_tasks(c, parent, explicit)
    c.execute("UPDATE task_events SET payload=json_object('reason',?) WHERE task_id=? AND kind='blocked'",
              (reason, child))
    c.execute('DELETE FROM task_waits')
    waits.reconcile(c)
    prune(c)
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    kb.recompute_ready(c)
    assert kb.get_task(c, child).status == 'ready'
    assert kb.get_task(c, explicit).status == 'blocked'


def test_reassign_after_old_label(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert kb.block_task(c, t, kind='capability', reason='old')
    assert kb.unblock_task(c, t)
    assert _record_task_failure(c, t, 'crash', outcome='crashed', force_trip=True)
    # Existing W1 projections marked every breaker as operator-only.
    c.execute("UPDATE task_waits SET release_by='operator' WHERE kind='breaker'")
    waits.reconcile(c)
    prune(c)
    assert kb.assign_task(c, t, 'coder')
    assert kb.recompute_ready(c) == 1


def test_automatic_question(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    reason = 'Choose a valid model pin'
    assert _record_task_failure(c, t, reason, outcome='spawn_failed', force_trip=True, block_kind='needs_input')
    for _ in range(2):
        assert [(r['task_id'], r['reason']) for r in kb.needs_input_page_candidates(c)] == [(t, reason)]
        c.execute('DELETE FROM task_waits')
        waits.reconcile(c)
    prune(c)
    assert kb.assign_task(c, t, 'coder')
    assert not kb.recompute_ready(c)
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED yes')
    assert not kb.needs_input_page_candidates(c)


def test_breaker(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert _record_task_failure(c, t, 'failure', outcome='crashed', force_trip=True)
    prune(c)
    assert not kb.recompute_ready(c, failure_limit=100)
    assert kb.assign_task(c, t, 'coder')
    assert kb.recompute_ready(c) == 1


@pytest.mark.parametrize('kind', ['person_step', 'ruling'])
def test_question(c, kind):
    t = card(c)
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED before')
    assert kb.block_task(c, t, kind='capability', reason=f'unblock_when: {kind}:choice')
    prune(c)
    kb.add_comment(c, t, 'worker', 'APOLLO RULED')
    kb.add_comment(c, t, 'default', 'APOLLO RULED', run_id=1)
    assert [r['task_id'] for r in kb.needs_input_page_candidates(c)] == [t]
    kb.add_comment(c, t, 'apollo', 'APOLLO ANSWERED')
    assert kb._ruled_since_block(c, t)
    assert not kb.needs_input_page_candidates(c)


def test_host(c):
    t = card(c)
    assert kb.block_task(c, t, kind='transient', reason='EAGAIN')
    prune(c)
    assert not kb.requeue_host_transient_blocks(c, note='early')
    assert kb.requeue_host_transient_blocks(c, note='ok', now=int(time.time()) + 121) == [t]


def test_old_park_not_released(c):
    p = card(c)
    t = card(c, initial_status='blocked', parents=[p])
    with sqlite3.connect(kb.kanban_db_path()) as raw:
        raw.execute("UPDATE tasks SET status='done' WHERE id=?", (p,))
        raw.execute("UPDATE tasks SET status='ready' WHERE id=?", (t,))
        raw.execute("UPDATE tasks SET status='blocked' WHERE id=?", (t,))
    assert not kb.recompute_ready(c)
    assert [w.kind for w in waits.open_waits(c, t)] == ['unknown']


def test_schedule(c):
    t = card(c)
    assert kb.schedule_task(c, t, event='build.ready')
    wait, = waits.open_waits(c, t)
    assert wait.opened_event_id == c.execute("SELECT id FROM task_events WHERE kind='scheduled'").fetchone()[0]
    assert wait.target == 'build.ready' and not waits.pending_repairs(c)
    c.execute("UPDATE tasks SET body='' WHERE id=?", (t,))
    waits.close_waits(c, t, state='released')
    with pytest.raises(sqlite3.IntegrityError, match='wake time'):
        c.execute("UPDATE tasks SET body='' WHERE id=?", (t,))


def test_existing_event(c):
    t = card(c)
    waits.open_wait(c, t, scope='park', kind='event', target='answer')
    assert kb.schedule_task(c, t)
    assert not waits.pending_repairs(c)


def test_loop_question_survives_triage_and_backfill(c):
    t = card(c)
    for i in range(kb.BLOCK_RECURRENCE_LIMIT):
        if i:
            assert kb.unblock_task(c, t)
        assert kb.block_task(c, t, kind='needs_input', reason='unblock_when: ruling:choice')
    assert kb.get_task(c, t).status == 'triage'
    assert [r['task_id'] for r in kb.needs_input_page_candidates(c)] == [t]
    c.execute('DELETE FROM task_waits')
    waits.reconcile(c)
    assert [r['task_id'] for r in kb.needs_input_page_candidates(c)] == [t]


def test_schedule_preopens_body_event(c):
    t = card(c, body='unblock_when: event:ready')
    c.execute("""CREATE TEMP TRIGGER check_order BEFORE UPDATE OF status ON tasks
                 WHEN NEW.status='scheduled' AND NOT EXISTS (
                     SELECT 1 FROM task_waits WHERE task_id=NEW.id AND kind='event' AND state='open')
                 BEGIN SELECT RAISE(ABORT, 'wait is late'); END""")
    assert not kb.schedule_task(c, t, expected_run_id=999)
    assert not waits.park(c, t)
    assert kb.schedule_task(c, t)
    assert waits.park(c, t)[0].opened_event_id is not None


@pytest.mark.parametrize('mode', ['off', 'shadow'])
def test_bodyless_gate_rollout(c, home, mode):
    rec.switch(home, waits=mode)
    t = card(c)
    waits.open_wait(c, t, scope='park', kind='event', target='answer')
    with pytest.raises(ValueError, match='wake'):
        kb.schedule_task(c, t)
    with kb.connect_closing() as other, pytest.raises(sqlite3.IntegrityError, match='wake'):
        other.execute("UPDATE tasks SET status='scheduled' WHERE id=?", (t,))


@pytest.mark.parametrize('spec', ['start_hold', 'host_load'])
def test_prose_cannot_declare_internal_release(c, spec):
    t = card(c)
    assert kb.block_task(c, t, kind='transient', reason='unblock_when: ' + spec)
    assert waits.park(c, t)[0].kind == 'unknown'


def test_host_old_park(c):
    t = card(c)
    assert kb.block_task(c, t, kind='transient', reason='EAGAIN')
    with sqlite3.connect(kb.kanban_db_path()) as raw:
        raw.execute("UPDATE tasks SET status='ready' WHERE id=?", (t,))
        raw.execute("UPDATE tasks SET status='blocked' WHERE id=?", (t,))
    assert not kb.requeue_host_transient_blocks(c, note='ok', min_blocked_seconds=0)


def test_other_park_prevents_creation_release(c):
    p = card(c)
    t = card(c, initial_status='blocked', parents=[p])
    waits.open_wait(c, t, scope='park', kind='breaker', target='budget')
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (p,))
    assert not kb.recompute_ready(c)
    assert not kb.requeue_host_transient_blocks(c, note='ok')


@pytest.mark.parametrize('count', [1, kb.BLOCK_RECURRENCE_LIMIT])
def test_plain_question(c, count):
    t = card(c)
    for i in range(count):
        if i:
            assert kb.unblock_task(c, t)
        assert kb.block_task(c, t, kind='needs_input', reason='Waiting on deployment')
    for _ in range(2):
        assert [r['task_id'] for r in kb.needs_input_page_candidates(c)] == [t]
        c.execute('DELETE FROM task_waits')
        waits.reconcile(c)
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED yes')
    assert not kb.needs_input_page_candidates(c)


def test_budget_uses_current_limit(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert _record_task_failure(c, t, 'crash', outcome='crashed', failure_limit=1)
    assert not kb.recompute_ready(c, failure_limit=1)
    prune(c)
    assert kb.recompute_ready(c, failure_limit=2) == 1


def test_typed_failure_requires_unblock(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert _record_task_failure(c, t, 'provider denied access', outcome='provider_rejected',
                                force_trip=True, block_kind='capability')
    prune(c)
    assert kb.assign_task(c, t, 'coder')
    assert not kb.recompute_ready(c)
    assert kb.unblock_task(c, t)


def test_host_with_event(c):
    t = card(c)
    assert kb.block_task(c, t, kind='transient', reason='EAGAIN\nunblock_when: event:build.done')
    assert not kb.requeue_host_transient_blocks(c, note='ok', min_blocked_seconds=0)
    assert {w.kind for w in waits.park(c, t)} == {'host_load', 'event'}


@pytest.mark.parametrize('body', ['unblock_when: event:new', ''])
def test_event_edit_before_schedule(c, body):
    t = card(c, body='unblock_when: event:old')
    assert kb.block_task(c, t, kind='transient', reason='waiting')
    assert kb.edit_task(c, t, body=body)
    if not body:
        with pytest.raises(ValueError, match='wake'):
            kb.schedule_task(c, t)
        return
    assert kb.schedule_task(c, t)
    assert [w.target for w in waits.park(c, t)] == ['new']
    assert not waits.pending_repairs(c)


def test_shadow_unreadable_promotes(c, home):
    parent = card(c)
    card(c, parents=[parent])
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    rec.switch(home, waits='shadow')
    c.execute('DROP TABLE task_waits')
    assert kb.recompute_ready(c) == 1
