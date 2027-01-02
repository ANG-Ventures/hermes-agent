"""D2 W2: only declared, automatic PR waits can move a blocked card."""
import argparse
import json
import time

import pytest

from hermes_cli import kanban, kanban_db as kb, kanban_db_waits as waits, kanban_pr_gate as gate
from hermes_cli import kanban_wait_backfill
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setenv('HERMES_KANBAN_SANDBOX', '1')
    rec.switch(home, waits='on')
    gate.clear_cache()
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn, home
    gate.clear_cache()


def block(c, reason='unblock_when: pr_merged:o/r#1'):
    tid = kb.create_task(c, title='PR gate')
    assert kb.block_task(c, tid, reason=reason, kind='capability')
    return tid


def merged(repo, number):
    return {'state': 'MERGED', 'mergeCommit': {'oid': 'a' * 40}}


def tick(c, query=merged, live=False, **kw):
    def deploy(tree, sha):
        assert (tree, sha) == ('~/.hermes/runtime/hermes-agent', 'a' * 40)
        return live
    snap = gate.prefetch_pr_gate_states(c, query_fn=query, deploy_fn=deploy, **kw)
    return gate.reevaluate_pr_gates(c, prefetched=snap)


def test_background(board):
    c, _ = board
    tid = block(c, 'background o/r#2')
    waits.close_waits(c, tid, state='withdrawn')
    waits.open_wait(c, tid, scope='park', kind='pr_merged', target='o/r#1')
    seen = []

    def query(repo, n):
        seen.append((repo, n))
        return {'state': 'OPEN'} if n == 1 else merged(repo, n)

    tick(c, query)
    assert seen == [('o/r', 1)]
    assert kb.get_task(c, tid).status == 'blocked'


def test_deployment(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_deployed:ANG-Ventures/hermes-agent#1')
    assert tick(c)[0].action == 'awaiting_deploy'
    assert waits.open_waits(c, tid)
    assert tick(c, live=True, max_lookups=0)[0].action == 'unblocked'
    assert not waits.open_waits(c, tid)


def test_old_park_backfilled(board):
    c, home = board
    rec.switch(home, waits='off')
    tid = block(c)
    assert not waits.open_waits(c, tid)
    rec.switch(home, waits='on')
    assert kanban_wait_backfill.main(['--apply']) == 0
    assert waits.find_open(c, kind='pr_merged', scope='park')[0].target == 'o/r#1'
    assert gate.reevaluate_pr_gates(c, query_fn=merged)[0].action == 'unblocked'
    assert not waits.open_waits(c, tid)


@pytest.mark.parametrize('kind, target, owner', [('unknown', None, 'auto'), ('pr_merged', 'o/r#2', 'operator'),
                                                ('ruling', 'answer', 'auto')])
def test_other_wait_survives(board, kind, target, owner):
    c, _ = board
    tid = block(c)
    wid = waits.open_wait(c, tid, scope='park', kind=kind, target=target, release_by=owner)
    tick(c)
    assert kb.get_task(c, tid).status == 'blocked'
    assert [w.id for w in waits.open_waits(c, tid)] == [wid]


def test_closed_once_and_partial_progress(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_merged:o/r#1\nunblock_when: pr_merged:o/r#2')
    for _ in range(2):
        assert tick(c, lambda r, n: merged(r, n) if n == 2 else {'state': 'CLOSED'})[0].action == 'closed_unmerged'
    assert [w.target for w in waits.open_waits(c, tid)] == ['o/r#1']
    assert c.execute('SELECT count(*) FROM task_comments WHERE task_id=?', (tid,)).fetchone()[0] == 1


def test_read_failure(board):
    c, _ = board
    tid = block(c)
    snap = gate.prefetch_pr_gate_states(c, query_fn=merged)
    c.execute('DROP TABLE task_waits')
    assert not gate.reevaluate_pr_gates(c, prefetched=snap)
    assert kb.get_task(c, tid).status == 'blocked'


def test_shadow(board, caplog):
    c, home = board
    rec.switch(home, waits='shadow')
    tid = block(c, 'background o/r#2')
    assert tick(c)[0].action == 'unblocked'
    assert any('shadow' in r.message and tid in r.message for r in caplog.records)


def shadow_lines(caplog):
    return [r.getMessage() for r in caplog.records if 'shadow' in r.getMessage()]


def test_shadow_names_a_difference_once(board, caplog):
    c, home = board
    rec.switch(home, waits='shadow')
    tid = block(c)
    history = lambda repo, n: {**merged(repo, n), 'mergedAt': '2020-01-01T00:00:00Z'}   # merged before the block
    assert [tick(c, history)[0].action for _ in range(3)] == ['history_only'] * 3
    line, = shadow_lines(caplog)
    assert tid in line and 'history_only' in line and 'unblocked' in line


def test_shadow_two_ways_to_hold_are_no_difference(board, caplog):
    c, home = board
    rec.switch(home, waits='shadow')
    block(c, 'unblock_when: pr_merged:o/r#1\nwaits for the deploy too')
    tick(c)
    gate.clear_cache()
    waits.open_wait(c, block(c), scope='park', kind='unknown')
    tick(c, lambda repo, n: {'state': 'OPEN'})
    assert not shadow_lines(caplog)


def test_names_the_pr_as_the_block_wrote_it(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_merged:Some-Org/Repo#12')
    assert tick(c)[0].prs == ('Some-Org/Repo#12',)
    event = c.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='gate_auto_resolved'", (tid,)).fetchone()[0]
    assert 'Some-Org/Repo#12' in event and 'some-org' not in event


def test_new_wait_during_lookup(board):
    c, _ = board
    tid = block(c)

    def query(repo, n):
        waits.open_wait(c, tid, scope='park', kind='unknown')
        return merged(repo, n)

    gate.reevaluate_pr_gates(c, query_fn=query)
    assert kb.get_task(c, tid).status == 'blocked'
    assert any(w.kind == 'unknown' for w in waits.open_waits(c, tid))


@pytest.mark.parametrize('suffix, expected', [
    ('Do not auto-unblock; Apollo owns the unblock.', ('pr_merged', 'operator')),
    ('Do not resume until this fix is deployed to ~/.hermes/runtime/hermes-agent.', ('pr_deployed', 'auto')),
    ('unblock_when:', ('unknown', 'operator')),
])
@pytest.mark.parametrize('backfill', [False, True])
def test_legacy_constraints(board, suffix, expected, backfill):
    c, home = board
    if backfill:
        rec.switch(home, waits='off')
    tid = kb.create_task(c, title='legacy park')
    reason = 'unblock_when: pr_merged:ANG-Ventures/hermes-agent#1\n' + suffix
    assert kb.block_task(c, tid, kind='needs_input', reason=reason)
    if backfill:
        rec.switch(home, waits='on')
        waits.reconcile(c)
    tick(c)
    assert kb.get_task(c, tid).status == 'blocked'
    assert [(w.kind, w.release_by) for w in waits.open_waits(c, tid)] == [expected]


TREE = 'Evidence: ~/.hermes/var/oneshot/x/RESULT.md'


@pytest.mark.parametrize('written', ['off', 'on'])
@pytest.mark.parametrize('kind, where', [('capability', 'reason'), ('deferred', 'reason'), ('deferred', 'body')])
def test_a_path_in_the_body_does_not_turn_a_merge_into_a_deployment(board, written, kind, where):
    """Live cards t_29eca970 and t_9b8ac36a: the sweep's text path releases on the merge, the row waited for a deploy."""
    c, home = board
    rec.switch(home, waits=written)
    line = 'unblock_when: pr_merged:ANG-Ventures/hermes-agent#1'
    tid = kb.create_task(c, title='merge', body=TREE + ('\n' + line if where == 'body' else ''))
    until = {'until': int(time.time()) + 600} if kind == 'deferred' else {}
    assert kb.block_task(c, tid, kind=kind, reason='builds on it; ' + (line if where == 'reason' else ''), **until)
    rec.switch(home, waits='on')
    waits.reconcile(c)
    assert [(w.kind, w.target) for w in waits.open_waits(c, tid) if w.kind != 'time'] == [
        ('pr_merged', 'ang-ventures/hermes-agent#1')]


def test_a_merge_row_written_as_a_deployment_is_repaired(board):
    c, _ = board
    tid = kb.create_task(c, title='merge', body=TREE)
    assert kb.block_task(c, tid, kind='deferred', until=int(time.time()) + 600, reason='unblock_when: pr_merged:ANG-Ventures/hermes-agent#1')
    c.execute("UPDATE task_waits SET kind='pr_deployed' WHERE kind='pr_merged'")
    assert waits.reconcile(c) == [tid]
    assert sorted(w.kind for w in waits.open_waits(c, tid)) == ['pr_merged', 'time']
    assert waits.reconcile(c, apply=False) == []


@pytest.mark.parametrize('kind', ['needs_input', 'transient', 'capability'])
def test_body_line_releases_nobody(board, kind):
    c, _ = board
    tid = kb.create_task(c, title='edit', body='unblock_when: pr_merged:o/r#1')
    assert kb.block_task(c, tid, kind=kind, reason='pending')
    assert not tick(c)
    assert kb.edit_task(c, tid, body='unblock_when: pr_merged:o/r#2')
    assert not tick(c) and kb.get_task(c, tid).status == 'blocked'


def test_transient_block_is_released_by_its_line(board):
    """The gate's text path leaves a transient block alone, but the unblock_when sweep releases any blocked card on
    its line, so the row may too. A transient block without a line stays."""
    c, _ = board
    tid, other = (kb.create_task(c, title='transient') for _ in range(2))
    assert kb.block_task(c, tid, kind='transient', reason='flaky\nunblock_when: pr_merged:o/r#1')
    assert kb.block_task(c, other, kind='transient', reason='flaky, see o/r#1')
    assert [(o.task_id, o.action) for o in tick(c)] == [(tid, 'unblocked')]
    assert kb.get_task(c, other).status == 'blocked'


def test_edit_survives_a_projection_fault(board, monkeypatch):
    c, _ = board
    tid = block(c)

    def broken(*args, **kwargs):
        raise RuntimeError('bad row')

    monkeypatch.setattr(waits, 'reconcile', broken)
    assert kb.edit_task(c, tid, body='new text')
    assert kb.get_task(c, tid).body.endswith('new text')


def test_missing_sibling_still_settles_merge(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_merged:o/r#1\nunblock_when: pr_merged:o/r#2')
    tick(c, lambda r, n: merged(r, n) if n == 1 else None)
    assert [w.target for w in waits.open_waits(c, tid)] == ['o/r#2']


def test_deploy_rollback_before_last_merge(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_deployed:ANG-Ventures/hermes-agent#1\nunblock_when: pr_merged:o/r#2')
    tick(c, lambda r, n: merged(r, n) if n == 1 else {'state': 'OPEN'}, live=True)
    gate.clear_cache()
    tick(c, live=False)
    assert kb.get_task(c, tid).status == 'blocked'
    assert tick(c, live=True)[0].action == 'unblocked'


@pytest.mark.parametrize('suffix', ['Apollo owns the unblock. Do not auto-unblock.', 'Wait for deploy.'])
def test_first_tick_before_w1_repair(board, suffix):
    c, _ = board
    tid = block(c, 'unblock_when: pr_merged:o/r#1\n' + suffix)
    # W1 wrote an automatic merge even for operator and deployment holds.
    c.execute("UPDATE task_waits SET kind='pr_merged', release_by='auto', opened_by=NULL WHERE task_id=?", (tid,))
    tick(c)
    assert kb.get_task(c, tid).status == 'blocked'
    waits.reconcile(c)
    tick(c)
    assert kb.get_task(c, tid).status == 'blocked'


def test_deploy_in_repo_name(board):
    c, _ = board
    tid = block(c, 'unblock_when: pr_merged:actions/deploy-pages#1')
    assert tick(c)[0].action == 'unblocked'
    assert kb.get_task(c, tid).status == 'ready'

def test_inline_deferred_timer(board):
    c, _ = board
    tid = kb.create_task(c, title='deferred')
    reason = 'check later; unblock_when: time:2099-01-01T00:00:00Z'
    assert kb.block_task(c, tid, kind='deferred', until=4070908800, reason=reason)
    assert [w.kind for w in waits.open_waits(c, tid)] == ['time']


def test_row_the_card_no_longer_declares(board):
    c, _ = board
    tid = kb.create_task(c, title='older build', body='unblock_when: pr_merged:o/r#1')
    assert kb.block_task(c, tid, kind='needs_input', reason='pending')
    event = waits.open_waits(c, tid)[0].opened_event_id
    waits.close_waits(c, tid, state='withdrawn', closed_by='wait_reconcile')
    waits.open_wait(c, tid, scope='park', kind='pr_merged', target='o/r#1', source='event', event_id=event,
                    opened_by=waits._PR_WRITER)   # an older build read the body
    tick(c)
    assert kb.get_task(c, tid).status == 'blocked'
    waits.reconcile(c)
    assert [w.kind for w in waits.open_waits(c, tid)] == ['person_step']


def test_w1_backfill_without_origin(board):
    c, _ = board
    tid = block(c)
    c.execute("UPDATE task_waits SET source='backfill', opened_event_id=NULL, opened_by=NULL WHERE task_id=?", (tid,))
    waits.reconcile(c)
    assert not waits.reconcile(c, apply=False)
    tick(c)
    assert kb.get_task(c, tid).status == 'ready'


@pytest.mark.parametrize('kind, live', [('pr_merged', False), ('pr_deployed', True)])
def test_declared_wait_on_a_timed_card_ends_with_the_pr(board, kind, live):
    c, _ = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.schedule_task(c, tid, wake_at=now + 60, wait=[kind + ':ANG-Ventures/hermes-agent#1'])
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 1, tid))
    assert tick(c, lambda repo, n: {'state': 'OPEN'})[0].action == 'held'
    assert kb.wake_due_scheduled(c) == []
    gate.clear_cache()
    tick(c, live=live)
    assert kb.wake_due_scheduled(c) == [tid]
    assert kb.get_task(c, tid).status == 'ready'


def test_declared_wait_met_early_leaves_the_card_to_its_timer(board):
    c, _ = board
    tid = kb.create_task(c, title='timed')
    due = int(time.time()) + 600
    assert kb.schedule_task(c, tid, wake_at=due, wait=['pr_merged:o/r#1'])
    tick(c)
    assert not waits.open_waits(c, tid) and not waits.pending_repairs(c)
    assert kb.wake_due_scheduled(c, now=due - 1) == []
    assert kb.wake_due_scheduled(c, now=due) == [tid]


def test_overdue_timed_card_is_reported_with_its_wait(board):
    c, home = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.schedule_task(c, tid, wake_at=now + 60, wait=['pr_merged:o/r#1'])
    late = now + 60 + kb.SCHEDULED_UNWOKEN_THRESHOLD_SECONDS
    assert kb.find_unwoken_scheduled(c, now=late - 1) == []
    entry, = kb.find_unwoken_scheduled(c, now=late)
    assert entry == (tid, late - now - 60, 'pr_merged:o/r#1')
    assert 'OVERDUE: ' + tid in kb.format_unwoken_scheduled([entry])
    rec.switch(home, waits='off')
    assert kb.find_unwoken_scheduled(c, now=late) == []


def test_deployment_stays_open_until_the_last_sibling_clears(board):
    c, _ = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.schedule_task(c, tid, wake_at=now + 60, wait=[
        'pr_deployed:ANG-Ventures/hermes-agent#1', 'pr_merged:o/r#2'])
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 1, tid))
    tick(c, lambda repo, n: merged(repo, n) if n == 1 else {'state': 'OPEN'}, live=True)
    assert len(waits.open_waits(c, tid)) == 2
    gate.clear_cache()
    tick(c, live=False)   # rolled back while the sibling merged
    assert [w.kind for w in waits.open_waits(c, tid)] == ['pr_deployed']
    assert kb.wake_due_scheduled(c) == []
    gate.clear_cache()
    tick(c, live=True)
    assert kb.wake_due_scheduled(c) == [tid]


def test_dispatch_json_carries_an_overdue_card(board, capsys):
    c, _ = board
    now = int(time.time())
    held = kb.create_task(c, title='held')
    stranded = kb.create_task(c, title='stranded', body='unblock_when: event:some-day')
    assert kb.schedule_task(c, held, wake_at=now + 60, wait=['pr_merged:o/r#1'])
    assert kb.schedule_task(c, stranded, reason='some day')
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 90000, held))
    c.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='scheduled'", (now - 90000, stranded))
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    kanban.kanban_command(parser.parse_args(['kanban', '--board', 'default', 'dispatch', '--dry-run', '--json']))
    out = capsys.readouterr().out
    doc = json.loads(out[out.index('{'):])
    assert [row['task_id'] for row in doc['unwoken_scheduled']] == [stranded]
    row, = doc['overdue_scheduled']
    assert (row['task_id'], row['waits']) == (held, 'pr_merged:o/r#1') and row['overdue_seconds'] >= 90000


def test_early_exit_does_not_hold_a_deployed_pr_past_the_date(board):
    c, _ = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.block_task(c, tid, kind='deferred', until=now + 60, reason='unblock_when: event:q',
                         wait=['pr_deployed:ANG-Ventures/hermes-agent#1'])
    tick(c, live=True)
    assert {w.kind for w in waits.open_waits(c, tid)} == {'event', 'pr_deployed'}   # not due: a deployment can roll back
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 1, tid))
    gate.clear_cache()
    tick(c, live=True)
    assert kb.wake_due_scheduled(c) == [tid]


@pytest.mark.parametrize('fault', [False, True])
def test_due_card_waits_for_its_declared_wait_after_an_undo(board, monkeypatch, fault):
    c, home = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.schedule_task(c, tid, wake_at=now + 60, wait=['pr_merged:o/r#1'])
    rec.switch(home, waits='off')
    assert kanban_wait_backfill.main(['--undo', '--all']) == 0
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 1, tid))
    rec.switch(home, waits='on')
    if fault:
        monkeypatch.setattr(waits, 'reconcile', lambda *a, **k: 1 / 0)
    assert kb.wake_due_scheduled(c) == []
    assert kb.get_task(c, tid).status == 'scheduled'
    if not fault:
        assert [(w.target, w.source) for w in waits.open_waits(c, tid) if w.kind != 'time'] == [('o/r#1', 'declared')]
        tick(c)
        assert kb.wake_due_scheduled(c) == [tid]


def test_new_date_during_the_gate_keeps_the_deployment_wait(board, monkeypatch):
    c, _ = board
    now = int(time.time())
    tid = kb.create_task(c, title='timed')
    assert kb.schedule_task(c, tid, wake_at=now + 60, wait=['pr_deployed:ANG-Ventures/hermes-agent#1'])
    c.execute('UPDATE tasks SET next_eligible_at=? WHERE id=?', (now - 1, tid))
    write_txn, moved = kb.write_txn, []

    def late(conn, *args, **kwargs):
        if not moved:
            moved.append(1)
            with kb.connect_closing() as other:
                assert kb.set_schedule_wake(other, tid, wake_at=now + 600, actor='test') == (True, None)
        return write_txn(conn, *args, **kwargs)

    snap = gate.prefetch_pr_gate_states(c, query_fn=merged, deploy_fn=lambda tree, sha: True)
    monkeypatch.setattr(kb, 'write_txn', late)
    gate.reevaluate_pr_gates(c, prefetched=snap)
    assert moved and [w.kind for w in waits.open_waits(c, tid) if w.kind != 'time'] == ['pr_deployed']


@pytest.mark.parametrize('tail, action', [('Correction: unblock_when:', None), ('The `unblock_when:` line stays.', 'unblocked'),
    ('See `add unblock_when:`', 'unblocked'), ('See ``add unblock_when:``', 'unblocked'), ('The `key`: unblock_when:', None),
    ('Correction (see ``a`b``): unblock_when:', None), ('A stray ` here: unblock_when:', None), ('See ``a`b unblock_when:``', 'unblocked')])
def test_text_gate_reads_an_empty_correction(board, tail, action):
    c, home = board
    rec.switch(home, waits='off')
    tid = block(c, 'unblock_when: pr_merged:o/r#1\n' + tail)
    assert [o.action for o in tick(c)] == ([action] if action else [])
    assert kb.get_task(c, tid).status == ('ready' if action else 'blocked')


@pytest.mark.parametrize('reason, action', [
    ('unblock_when: pr_merged:o/r#1\n\nSee `add unblock_when:\n`', 'unblocked'),                 # closes on the next line
    ('unblock_when: pr_merged:o/r#1\n\nSee `the\nempty unblock_when:`', 'unblocked'),            # opens on the line before
    ('unblock_when: pr_merged:o/r#1\n- see `add unblock_when:\n  ` there', 'unblocked'),
    ('unblock_when: pr_merged:o/r#1\n\nA stray `\n\nCorrection: unblock_when:\n\nand `', None),  # no span crosses a block
    ('unblock_when: pr_merged:o/r#1\n- a stray `\n- Correction: unblock_when:\n- and `', None),
    ('unblock_when: pr_merged:o/r#1\nSee `x`.\nCorrection: unblock_when:\nSee `y`.', None),
    ('unblock_when: pr_merged:o/r#1\n\nA literal \\` here.\nCorrection: unblock_when:\nSee `y`.', None),   # escaped: opens nothing
    ('unblock_when: pr_merged:o/r#1\n\nA path \\\\`x\nadd unblock_when:\n`', 'unblocked'),   # an escaped backslash, then a span
    ('unblock_when: pr_merged:o/r#1\n\nA path `C:\\` here.\nCorrection: unblock_when:\nSee `y`.', None)])   # no escapes in a span
@pytest.mark.parametrize('switch', ['off', 'on'])
def test_a_quoted_empty_marker_can_wrap_its_line(board, switch, reason, action):
    c, home = board
    rec.switch(home, waits=switch)
    tid = block(c, reason)
    assert [o.action for o in tick(c)] == ([action] if action else [])
    assert kb.get_task(c, tid).status == ('ready' if action else 'blocked')
