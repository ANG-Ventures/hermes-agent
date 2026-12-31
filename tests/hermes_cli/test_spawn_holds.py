"""Ready spawn holds on a scratch board, including migration from event-only holds."""
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_waits as waits
from hermes_cli import kanban_overlap as overlap
from hermes_cli import kanban_pr_owner as owner
from hermes_cli.kanban_db_dispatch import check_respawn_guard as guard
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, waits='on')
    kb.init_db()
    with kb.connect_closing() as c:
        yield c, kb.create_task(c, title='new incident'), kb.create_task(c, title='existing work'), home


def hold(c, t, other):
    now = int(time.time())
    with kb.write_txn(c):
        overlap.record_overlaps(c, t, [dict(id=other, score=9, reasons=['same'])], now=now,
                                append_event=kb._append_event, add_comment=kb.add_comment)
    return now + overlap.OVERLAP_HOLD_SECONDS


def spawn(c, t):
    return waits.open_waits(c, t, scope='spawn')


def requeue(c, t):
    assert kb.requeue_task(c, t, actor='operator', reason='split work') == (True, None)
    assert not spawn(c, t)
    assert guard(c, t) is None


def test_pruned_hold(board):
    c, t, other, _ = board
    end = hold(c, t, other)
    row, = spawn(c, t)
    assert (row.kind, row.target, row.due_at) == ('overlap', other, end)
    assert not spawn(c, other)
    assert c.execute('DELETE FROM task_events WHERE id=? AND kind=?',
                     (row.opened_event_id, overlap.OVERLAP_EVENT)).rowcount == 1
    detail = {}
    assert guard(c, t, detail=detail) == 'overlap_hold'
    assert detail == {'eligible_at': end}
    requeue(c, t)


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
def test_hold_of_a_card_minted_behind_a_parent(board, caplog, mode):
    c, _, parent, home = board
    rec.switch(home, waits=mode)
    child = kb.create_task(c, title='child', parents=[parent])
    end = hold(c, child, parent)
    assert kb.get_task(c, child).status == 'todo' and not spawn(c, child)
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert kb.recompute_ready(c) == 1
    for _ in range(2):
        detail = {}
        assert guard(c, child, detail=detail) == 'overlap_hold'
        assert detail == {'eligible_at': end}
    assert 'shadow overlap' not in caplog.text
    if mode == 'on':
        requeue(c, child)


@pytest.mark.parametrize('hits', [None, [], ['t_1'], [{'score': 9}], 'text'])
def test_hold_without_targets_takes_no_writer(board, hits):
    c, t, _, _ = board
    with kb.write_txn(c):
        kb._append_event(c, t, overlap.OVERLAP_EVENT, {'hold_until': int(time.time()) + 600, 'overlaps': hits})
    trace = []
    c.set_trace_callback(trace.append)
    assert guard(c, t) == 'overlap_hold'
    c.set_trace_callback(None)
    assert not [sql for sql in trace if sql.upper().startswith(('BEGIN', 'SAVEPOINT'))]


def test_pruning_released_hold_does_not_revive_older_event(board):
    c, t, other, home = board
    rec.switch(home, waits='off')
    hold(c, t, other)
    assert not spawn(c, t)
    rec.switch(home, waits='on')
    hold(c, t, other)
    row, = spawn(c, t)
    requeue(c, t)
    c.execute('DELETE FROM task_events WHERE task_id=? AND id>=?', (t, row.opened_event_id))
    assert guard(c, t) is None
    assert not spawn(c, t)


def test_cutover_newest_hold_not_older_released_row(board):
    c, t, other, home = board
    hold(c, t, other)
    requeue(c, t)
    rec.switch(home, waits='off')
    hold(c, t, other)
    event = c.execute('SELECT max(id) FROM task_events WHERE task_id=? AND kind=?',
                      (t, overlap.OVERLAP_EVENT)).fetchone()[0]
    kb._append_event(c, t, overlap.OVERLAP_EVENT, {'newer': other})
    assert guard(c, t) == 'overlap_hold' and not spawn(c, t)
    rec.switch(home, waits='on')
    c.execute('PRAGMA query_only=ON')
    assert guard(c, t) == 'overlap_hold' and not spawn(c, t)
    c.execute('PRAGMA query_only=OFF')
    assert guard(c, t) == 'overlap_hold'
    row, = spawn(c, t)
    assert row.opened_event_id == event
    requeue(c, t)
    c.execute("DELETE FROM task_events WHERE kind='requeued'")
    assert guard(c, t) is None


@pytest.mark.parametrize('outcome,reason', [('rate_limited', 'rate_limit_cooldown'),
                                            ('spawn_failed', 'infrastructure_cooldown')])
def test_cooldown(board, monkeypatch, outcome, reason):
    c, t, _, _ = board
    now = int(time.time())
    run = c.execute('INSERT INTO task_runs(task_id,status,outcome,started_at,ended_at,metadata) '
                    "VALUES (?, 'failed', ?, ?, ?, ?)", (t, outcome, now-5, now, '{"infrastructure":true}')).lastrowid
    monkeypatch.setattr(kb, '_resolve_rate_limit_cooldown_seconds', lambda: 300)
    c.execute('PRAGMA query_only=ON')
    assert guard(c, t) == reason and not spawn(c, t)
    c.execute('PRAGMA query_only=OFF')
    for _ in range(10):
        assert guard(c, t) == reason
    row, = spawn(c, t)
    assert (row.kind, row.target, row.opened_run_id) == ('cooldown', str(run), run)
    assert c.execute('SELECT count(*) FROM task_waits WHERE task_id=?', (t,)).fetchone()[0] == 1
    monkeypatch.setattr(time, 'time', lambda: row.due_at)
    assert guard(c, t) is None and not spawn(c, t)


def test_owner(board, monkeypatch):
    c, t, other, _ = board
    busy = [dict(task_id=other, stale=False, pr='o/r#1', pr_owner='worker')]
    monkeypatch.setattr(owner, 'spawn_owners', lambda *a, **k: busy)
    assert guard(c, t) == 'pr_owner_busy'
    row, = spawn(c, t)
    assert (row.kind, row.target) == ('pr_owner', other)
    busy.clear()
    assert guard(c, t) is None and not spawn(c, t)


def test_block_releases_cooldown(board):
    c, t, _, _ = board
    waits.sync_spawn(c, t, [], dict(kind='cooldown', target='1', due_at=int(time.time()) + 300, run_id=1))
    assert spawn(c, t)
    assert kb.block_task(c, t, kind='capability', reason='unblock_when: after:+6h')
    assert not spawn(c, t)


@pytest.mark.parametrize('mode', ['shadow', 'on'])
@pytest.mark.parametrize('hits', [['legacy'], [{'score': 9}]])
def test_legacy_overlap_without_target(board, mode, hits):
    c, t, _, home = board
    rec.switch(home, waits='off')
    kb._append_event(c, t, overlap.OVERLAP_EVENT,
                     {'hold_until': int(time.time()) + 300, 'overlaps': hits})
    rec.switch(home, waits=mode)
    assert guard(c, t) == 'overlap_hold'
    assert not spawn(c, t)


def test_requeue_before_backfill(board):
    c, t, other, home = board
    rec.switch(home, waits='off')
    hold(c, t, other)
    rec.switch(home, waits='on')
    requeue(c, t)
    c.execute("DELETE FROM task_events WHERE kind='requeued'")
    assert guard(c, t) is None


@pytest.mark.parametrize('initially_fresh', [False, True])
def test_refused_reclaim_keeps_one_owner_wait(board, monkeypatch, initially_fresh):
    from hermes_cli import profiles

    c, t, other, _ = board
    monkeypatch.setattr(profiles, 'profile_exists', lambda name: True)
    kb.assign_task(c, t, 'alice')
    busy = [dict(task_id=other, stale=False, pr='o/r#1', pr_owner='worker')]
    monkeypatch.setattr(owner, 'spawn_owners', lambda *a, **k: busy)
    if initially_fresh:
        assert guard(c, t, detail={}) == 'pr_owner_busy'
        original, = spawn(c, t)
    busy[0]['stale'] = True
    monkeypatch.setattr(kb, 'reclaim_task', lambda *a, **k: False)
    for _ in range(2):
        result = kb.dispatch_once(c, spawn_fn=lambda *a, **k: pytest.fail('duplicate spawn'))
        assert (t, 'pr_owner_busy') in result.respawn_guarded
        row, = spawn(c, t)
        assert (row.kind, row.target) == ('pr_owner', other)
        if initially_fresh:
            assert row.id == original.id
    assert c.execute('SELECT count(*) FROM task_waits WHERE task_id=?', (t,)).fetchone()[0] == 1
    monkeypatch.setattr(kb, 'reclaim_task', lambda *a, **k: True)
    assert kb.dispatch_once(c, spawn_fn=lambda *a, **k: 4242).spawned
    assert not spawn(c, t)


def test_shadow_difference_and_failed_read(board, caplog):
    c, t, other, home = board
    rec.switch(home, waits='shadow')
    hold(c, t, other)
    c.execute('DELETE FROM task_events WHERE kind=?', (overlap.OVERLAP_EVENT,))
    assert guard(c, t) is None
    assert 'overlap' in caplog.text and spawn(c, t)
    c.execute('DROP TABLE task_waits')
    assert guard(c, t) is None
    rec.switch(home, waits='on')
    assert guard(c, t) is not None
