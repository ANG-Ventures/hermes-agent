"""D2 K1: park decisions survive retention and fail closed."""
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as kbd, kanban_db_waits as waits, kanban_pr_gate as gate
from hermes_cli.kanban_status_move import _set_status_direct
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
    assert kb.recompute_ready(c, repair_waits=True) == 0
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert kb.recompute_ready(c, repair_waits=True) == 1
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
    assert kb.recompute_ready(c, repair_waits=True) == 0
    assert kb.get_task(c, t).status == 'blocked'
    assert not kb.needs_input_page_candidates(c)
    assert not kb.requeue_host_transient_blocks(c, note='ok')


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_failed_repair_does_not_stop_the_tick(c, home, caplog, monkeypatch, mode):
    parent = card(c)
    due = card(c, parents=[parent])
    held = card(c)
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (held,))   # a raw park: no event, no wait row
    rec.switch(home, waits=mode)

    def broken(*args, **kwargs):
        raise RuntimeError('bad row')

    monkeypatch.setattr(waits, 'reconcile', broken)
    kb.recompute_ready(c, repair_waits=True)
    assert kb.get_task(c, due).status == 'ready'
    # In `on` a parked card moves on its rows only, and nobody could judge them.
    assert kb.get_task(c, held).status == ('blocked' if mode == 'on' else 'ready')
    assert caplog.text.count(f'waits failed in {mode}') == 1


def test_only_the_tick_reads_the_whole_board(c, monkeypatch):
    """The preview costs more than the rest of `complete`; a verb repairs the blocked cards it would promote."""
    seen = []
    repair = waits.reconcile
    monkeypatch.setattr(waits, 'reconcile', lambda conn, cards=None, **kw: seen.append(cards) or repair(conn, cards, **kw))
    parent, held = card(c), card(c)
    assert kb.block_task(c, held, kind='capability', reason='keep')
    raw = card(c)
    c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (raw,))
    assert kb.complete_task(c, parent, summary='done')
    assert seen == [[raw]] and kb.get_task(c, raw).status == 'blocked'
    assert waits.open_waits(c, raw)
    seen.clear()
    kbd.dispatch_once(c, dry_run=True)
    assert None in seen


def test_shadow(c, home, caplog):
    t = card(c, initial_status='blocked')
    rec.switch(home, waits='shadow')
    prune(c)
    assert kb.recompute_ready(c, repair_waits=True) == 1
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
    kb.recompute_ready(c, repair_waits=True)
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
    assert kb.recompute_ready(c, repair_waits=True) == 1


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
    assert not kb.recompute_ready(c, repair_waits=True)
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED yes')
    assert not kb.needs_input_page_candidates(c)


def test_breaker(c):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert _record_task_failure(c, t, 'failure', outcome='crashed', force_trip=True)
    prune(c)
    assert not kb.recompute_ready(c, failure_limit=100)
    assert kb.assign_task(c, t, 'coder')
    assert kb.recompute_ready(c, repair_waits=True) == 1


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
    assert not kb.recompute_ready(c, repair_waits=True)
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
    assert not kb.recompute_ready(c, repair_waits=True)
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
    assert not kb.recompute_ready(c, repair_waits=True)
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
    assert kb.recompute_ready(c, repair_waits=True) == 1


def paged(c):
    return [r['task_id'] for r in kb.needs_input_page_candidates(c)]


@pytest.mark.parametrize('release', [
    lambda c, t: kb.requeue_host_transient_blocks(c, note='ok', min_blocked_seconds=0),
    lambda c, t: kb.unblock_task(c, t)])
def test_pruned_review_block_resumes_in_review(c, release):
    t = card(c, assignee='coder')
    assert kb.request_review(c, t, summary='ready', reviewer='argus', force=True)
    assert kb.block_task(c, t, kind='transient', reason='EAGAIN')
    prune(c)
    assert release(c, t)
    assert kb.get_task(c, t).status == 'review'


@pytest.mark.parametrize('pruned', [False, True])
@pytest.mark.parametrize('kind, reason', [
    ('needs_input', 'unblock_when: ruling:choice'), ('needs_input', 'Which colour?'),
    ('needs_input', 'Which colour?\nunblock_when: card_done:t_1'), ('capability', 'unblock_when: ruling:choice')])
def test_question_survives_a_move_to_triage(c, kind, reason, pruned):
    t = card(c)
    assert kb.block_task(c, t, kind=kind, reason=reason)
    assert _set_status_direct(c, t, 'triage')
    if pruned:
        prune(c)
    for _ in range(2):
        kb.recompute_ready(c, repair_waits=True)
        assert paged(c) == [t]
    assert not waits.pending_repairs(c)
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED yes')
    assert not paged(c)


def test_released_question_does_not_return_in_triage(c):
    t = card(c)
    assert kb.block_task(c, t, kind='needs_input', reason='unblock_when: ruling:choice')
    assert kb.unblock_task(c, t)
    assert _set_status_direct(c, t, 'triage')
    kb.recompute_ready(c, repair_waits=True)
    assert not paged(c)


@pytest.mark.parametrize('declared', [False, True])
def test_raw_move_cannot_take_the_wait_of_the_block(c, declared):
    t = card(c)
    assert kb.block_task(c, t, kind='capability', reason='x' if declared else 'unblock_when: event:build.done')
    if declared:
        waits.open_wait(c, t, scope='park', kind='event', target='build.done')
    with sqlite3.connect(kb.kanban_db_path()) as raw, pytest.raises(sqlite3.IntegrityError, match='wake time'):
        raw.execute("UPDATE tasks SET status='scheduled', next_eligible_at=NULL WHERE id=?", (t,))
    assert kb.schedule_task(c, t)
    waits.reconcile(c)
    assert [(w.kind, w.target) for w in waits.park(c, t)] == [('event', 'build.done')]


def test_event_of_a_left_park_gates_nothing(c):
    t = card(c)
    assert kb.schedule_task(c, t, event='build.done')
    assert _set_status_direct(c, t, 'todo')
    with pytest.raises(ValueError, match='wake time'):
        kb.schedule_task(c, t)
    assert kb.schedule_task(c, t, event='build.done')
    wait, = waits.park(c, t)
    assert wait.opened_event_id == c.execute("SELECT MAX(id) FROM task_events WHERE kind='scheduled'").fetchone()[0]


def test_question_with_a_machine_release(c, monkeypatch):
    monkeypatch.setenv('HERMES_KANBAN_SANDBOX', '1')
    gate.clear_cache()
    t = card(c)
    assert kb.block_task(c, t, kind='needs_input', reason='Merge it?\nunblock_when: pr_merged:o/r#1')
    for _ in range(2):
        assert paged(c) == [t]
        c.execute('DELETE FROM task_waits')
        waits.reconcile(c)
    # Asking does not hold the card: the merge still releases it.
    merged = {'state': 'MERGED', 'mergeCommit': {'oid': 'a' * 40}}
    assert [o.action for o in gate.reevaluate_pr_gates(c, query_fn=lambda *_: merged)] == ['unblocked']
    gate.clear_cache()


def test_answered_question_with_a_machine_release(c):
    t = card(c)
    assert kb.block_task(c, t, kind='needs_input', reason='Merge it?\nunblock_when: card_done:t_1')
    kb.add_comment(c, t, 'apollo', 'APOLLO RULED yes')
    assert kb._ruled_since_block(c, t) and not paged(c)


def test_first_shadow_tick_logs_no_difference(c, home, caplog):
    rec.switch(home, waits='off')
    for kw in ({'initial_status': 'blocked'}, {'initial_status': 'blocked', 'parents': [card(c)]}):
        card(c, **kw)
    assert kb.block_task(c, card(c), kind='needs_input', reason='Which?\nunblock_when: card_done:t_1')
    rec.switch(home, waits='shadow')
    kb.recompute_ready(c, repair_waits=True)
    assert len(paged(c)) == 1
    assert 'shadow difference' not in caplog.text


def test_pager_reads_only_its_cards_events(c):
    assert kb.block_task(c, card(c), kind='needs_input', reason='Which?')
    seen = []
    c.set_trace_callback(seen.append)
    assert paged(c)
    c.set_trace_callback(None)
    plans = [row[3] for sql in seen if 'task_events' in sql for row in c.execute('EXPLAIN QUERY PLAN ' + sql)]
    assert plans and not [p for p in plans if 'task_events' in p and 'task_id=?' not in p]


def test_cli_parks_on_an_event_wait_without_a_body_line(c):
    from tests.hermes_cli.test_kanban_records_prs import _cli

    t = card(c)
    assert kb.block_task(c, t, kind='capability', reason='unblock_when: event:deploy')
    assert _cli('schedule', t) == 0
    assert kb.get_task(c, t).status == 'scheduled'
    assert [(w.kind, w.target) for w in waits.open_waits(c, t)] == [('event', 'deploy')]


def test_lifecycle_repair_leaves_a_card_parked_on_an_event_wait(c):
    from hermes_cli.kanban_lifecycle_repair import plan

    t = card(c)
    assert kb.schedule_task(c, t, event='deploy')
    assert not [change for change in plan(c) if change['id'] == t]


def test_shadow_names_a_question_again_when_it_differs_again(c, home, caplog):
    """Per board and card: a pass over another board, or another card's difference, neither repeats nor hides it."""
    rec.switch(home, waits='shadow')
    kb.create_board('other')
    first, second = card(c), card(c)
    for t in (first, second):
        assert kb.block_task(c, t, kind='needs_input', reason='Which?')
    lost = dict(c.execute("SELECT task_id,id FROM task_waits WHERE state='open'").fetchall())

    def state(tid, value):
        c.execute('UPDATE task_waits SET state=? WHERE id=?', (value, lost[tid]))

    def named():
        caplog.clear()
        kb.needs_input_page_candidates(c)
        with kb.connect_closing(board='other') as other:
            kb.needs_input_page_candidates(other)
        return [t for r in caplog.records if 'shadow difference: questions' in r.getMessage()
                for t in (first, second) if t in r.getMessage()]

    state(first, 'released')
    assert (named(), named()) == ([first], [])
    state(second, 'released')
    assert named() == [second]
    state(first, 'open')
    assert named() == []
    state(first, 'released')
    assert (named(), named()) == ([first], [])
    assert kb.unblock_task(c, first)
    assert named() == []   # neither side asks
    c.execute('UPDATE tasks SET block_recurrences=0')
    assert kb.block_task(c, first, kind='needs_input', reason='Which?')
    c.execute("UPDATE task_waits SET state='released' WHERE task_id=?", (first,))
    assert named() == [first]


def test_cli_schedules_on_an_event_no_tick_has_read_yet(c, home, capsys):
    import argparse
    from hermes_cli import kanban

    rec.switch(home, waits='off')
    gated, bare = card(c), card(c)
    assert kb.block_task(c, gated, kind='capability', reason='unblock_when: event:deploy')
    assert kb.block_task(c, bare, kind='capability', reason='nothing to wake it')
    rec.switch(home, waits='on')
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    assert kanban.kanban_command(parser.parse_args(['kanban', 'schedule', gated, '--ids', bare])) == 1
    assert [kb.get_task(c, t).status for t in (gated, bare)] == ['scheduled', 'blocked']
    assert f'cannot schedule {bare}: needs --at' in capsys.readouterr().err
    assert [(w.kind, w.target) for w in waits.park(c, gated)] == [('event', 'deploy')]
