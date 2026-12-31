"""D2 W1: projection must not drive lifecycle decisions."""
import sqlite3
import time

import pytest

from hermes_cli import kanban_db as kb
from tests.hermes_cli import kanban_records_board as rec

PR = 'unblock_when: pr_merged:o/r#1'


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
    return kb.create_task(c, title='park test', **kw)


def rows(c):
    return [tuple(r) for r in c.execute("SELECT kind,target,opened_event_id FROM task_waits WHERE state='open' ORDER BY id")]


def event(c):
    return c.execute("SELECT max(id) FROM task_events WHERE kind IN ('blocked','scheduled','gave_up')").fetchone()[0]


@pytest.mark.parametrize('kind', ['ruling', 'person_step', 'external', 'capability'])
def test_human_release(c, recover, kind):
    assert kb.block_task(c, card(c), kind='needs_input', reason=f'unblock_when: {kind}:t_123-colour')
    query = "SELECT release_by FROM task_waits WHERE state='open'"
    assert c.execute(query).fetchone()[0] == 'operator'
    c.execute('DELETE FROM task_waits')
    recover()
    assert c.execute(query).fetchone()[0] == 'operator'


def test_ruling_with_prose(c, recover):
    reason = 'unblock_when: ruling:t_123-host. The operator has the details.'
    assert kb.block_task(c, card(c), kind='capability', reason=reason)
    expected = [('ruling', 't_123-host', event(c))]
    assert rows(c) == expected
    c.execute('DELETE FROM task_waits')
    recover()
    assert rows(c) == expected


def test_deferred_predicate(c, recover):
    from hermes_cli import kanban_wait_backfill as bf
    due = int(time.time()) + 86400
    assert kb.block_task(c, card(c), kind='deferred', until=due, reason=PR)
    expected = [('time', None, event(c)), ('pr_merged', 'o/r#1', event(c))]
    assert rows(c) == expected
    c.execute("DELETE FROM task_waits WHERE kind='pr_merged'")
    assert bf.main(['--check']) == 1
    recover()
    assert rows(c) == expected
    assert bf.main(['--check']) == 0


def test_block(c):
    t = card(c, body='unblock_when: ruling:other')
    assert kb.block_task(c, t, reason=PR)
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]
    assert kb.unblock_task(c, t)
    assert not rows(c)


def test_clean_shadow_tick_never_takes_lock(c, home):
    rec.switch(home, waits='shadow')
    card(c, initial_status='blocked')
    trace = []
    c.set_trace_callback(trace.append)
    assert kb.recompute_ready(c, repair_waits=True) == 0
    c.set_trace_callback(None)
    assert not [sql for sql in trace if sql.upper().startswith(('BEGIN', 'SAVEPOINT'))]


def test_recheck_after_lock(c, home, monkeypatch):
    from hermes_cli import kanban_db_connect as kbc
    rec.switch(home, waits='off')
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    rec.switch(home, waits='shadow')
    boundary = kbc._execute_boundary_with_retry
    trace = []
    c.set_trace_callback(trace.append)

    def change(conn, sql, *args, **kwargs):
        if sql == 'BEGIN IMMEDIATE':
            assert any('FROM task_waits' in stmt for stmt in trace)
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (t,))
        return boundary(conn, sql, *args, **kwargs)

    monkeypatch.setattr(kbc, '_execute_boundary_with_retry', change)
    assert kb.recompute_ready(c, repair_waits=True) == 0
    c.set_trace_callback(None)
    assert kb.get_task(c, t).status == 'ready' and not rows(c)


def test_undo_tick(c, home):
    from hermes_cli import kanban_wait_backfill as bf
    rec.switch(home, waits='off')
    assert kb.block_task(c, card(c), reason=PR)
    rec.switch(home, waits='shadow')
    assert kb.recompute_ready(c, repair_waits=True) == 0
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]
    live = card(c, initial_status='blocked')
    rec.switch(home, waits='off')
    assert bf.main(['--undo']) == 0
    assert [tuple(r) for r in c.execute('SELECT task_id,source FROM task_waits')] == [(live, 'event')]


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_undo_all(c, home, capsys, mode):
    """The rollout's undo leaves no row behind, whoever wrote it, and only once nothing writes them any more."""
    from hermes_cli import kanban_db_waits as waits, kanban_wait_backfill as bf
    rec.switch(home, waits='off')
    assert kb.block_task(c, card(c), reason=PR)
    rec.switch(home, waits=mode)
    kb.recompute_ready(c, repair_waits=True)
    live = card(c, initial_status='blocked')
    waits.open_wait(c, live, scope='spawn', kind='overlap', target='t_1', source='trigger')
    released = card(c, initial_status='blocked')
    assert kb.unblock_task(c, released)
    for args in (['--undo'], ['--undo', '--all']):
        with pytest.raises(SystemExit):
            bf.main(args)
    assert c.execute('SELECT count(*) FROM task_waits').fetchone()[0] == 4
    rec.switch(home, waits='off')
    capsys.readouterr()
    assert bf.main(['--undo', '--all']) == 0
    assert capsys.readouterr().out.splitlines() == [
        'park backfill: 1', 'park event: 2', 'spawn trigger: 1', 'deleted 4 rows']
    assert not c.execute('SELECT count(*) FROM task_waits').fetchone()[0]


def test_undo_keeps_manual_close(c, home):
    from hermes_cli import kanban_db_waits as waits, kanban_wait_backfill as bf
    rec.switch(home, waits='off')
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    rec.switch(home, waits='shadow')
    assert bf.main(['--apply']) == 0
    wid = waits.open_waits(c, t)[0].id
    assert waits.close_waits(c, t, ids=[wid], state='withdrawn', evidence='superseded') == 1
    rec.switch(home, waits='off')
    assert bf.main(['--undo']) == 0
    rec.switch(home, waits='shadow')
    assert bf.main(['--apply']) == 0 and not rows(c)
    assert c.execute('SELECT evidence FROM task_waits WHERE id=?', (wid,)).fetchone()[0] == 'superseded'


def test_raw(c):
    # An unsatisfied parent keeps the existing promotion rule from releasing the raw park.
    t = card(c, parents=[card(c)])
    c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (t,))
    kb.recompute_ready(c, repair_waits=True)
    assert rows(c) == [('unknown', None, None)]


def test_off_exit(c, home):
    t = card(c, initial_status='blocked')
    assert rows(c) == [('start_hold', None, event(c))]
    rec.switch(home, waits='off')
    assert kb.unblock_task(c, t)
    assert rows(c)
    rec.switch(home, waits='shadow')
    kb.recompute_ready(c, repair_waits=True)
    assert not rows(c)


@pytest.fixture(params=['tick', 'apply'])
def recover(request, c):
    def run():
        if request.param == 'tick':
            kb.recompute_ready(c, repair_waits=True)
        else:
            from hermes_cli import kanban_wait_backfill as bf
            assert bf.main(['--apply']) == 0
    return run


def test_missing(c, home, recover):
    rec.switch(home, waits='off')
    assert kb.block_task(c, card(c), reason=PR)
    assert not rows(c)
    rec.switch(home, waits='shadow')
    recover()
    recover()
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]


@pytest.mark.parametrize('exit_kind', ['api', 'raw', 'legacy'])
@pytest.mark.parametrize('existing', [True, False])
def test_repark(c, home, recover, exit_kind, existing):
    t = card(c)
    if not existing:
        rec.switch(home, waits='off')
    assert kb.block_task(c, t, reason=PR)
    assert bool(rows(c)) == existing
    rec.switch(home, waits='off')
    if exit_kind != 'raw':
        assert kb.unblock_task(c, t)
    with sqlite3.connect(kb.kanban_db_path()) as raw:
        if exit_kind == 'raw':
            raw.execute("UPDATE tasks SET status='ready' WHERE id=?", (t,))
        raw.execute("UPDATE tasks SET status='blocked', consecutive_failures=100 WHERE id=?", (t,))
        raw.execute("UPDATE task_events SET created_at=(SELECT max(changed_at) FROM task_status_audit)")
        if exit_kind == 'legacy':
            raw.execute('DELETE FROM task_status_audit')
            raw.execute("UPDATE task_events SET payload=NULL WHERE kind='unblocked'")
    rec.switch(home, waits='shadow')
    recover()
    assert rows(c) == [('unknown', None, None)]
    from hermes_cli import kanban_wait_backfill as bf
    assert bf.main(['--check']) == 0


def test_manual_close(c, recover):
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    from hermes_cli import kanban_db_waits as w
    wait, = w.open_waits(c, t)
    assert w.close_waits(c, t, ids=[wait.id], state='withdrawn', evidence='superseded') == 1
    recover()
    assert not rows(c)


def test_typed(c):
    t = card(c)
    with kb.write_txn(c):
        c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (t,))
        kb._append_event(c, t, 'blocked', {'waits': [['pr_merged', 'o/r#1']]})
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]


def test_guard_and_idempotence(c):
    from hermes_cli import kanban_db_waits as w
    t = card(c)
    for _ in range(2):
        w.open_wait(c, t, scope='park', kind='unknown')
    assert rows(c) == [('unknown', None, None)]
    seen = []
    c.set_trace_callback(seen.append)
    with pytest.raises(w.WaitRefused):
        w.close_waits(c, None, state='released')
    assert not any('UPDATE' in x.upper() for x in seen)
    assert kb.delete_task(c, t)
    assert not c.execute('SELECT * FROM task_waits').fetchall()


def test_replace_unknown(c, home, capsys):
    rec.switch(home, waits='off')
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    c.execute("INSERT INTO task_waits(task_id,scope,kind,release_by,source,opened_at) VALUES (?,'park','unknown','auto','event',?)", (t, int(time.time())))
    rec.switch(home, waits='shadow')
    from hermes_cli import kanban_wait_backfill as bf
    assert bf.main(['--check']) == 1 and t in capsys.readouterr().out
    assert bf.main([]) == 0 and rows(c) == [('unknown', None, None)]
    assert bf.main(['--apply']) == bf.main(['--check']) == 0
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]
    card(c, initial_status='blocked')
    rec.switch(home, waits='off')
    assert bf.main(['--undo']) == 0
    assert rows(c) == [('start_hold', None, event(c))]


def test_relative(c, home, recover):
    rec.switch(home, waits='off')
    assert kb.block_task(c, card(c), reason='unblock_when: after:+6h')
    c.execute('UPDATE task_events SET created_at=100')
    c.execute('UPDATE task_status_audit SET changed_at=100')
    rec.switch(home, waits='shadow')
    recover()
    assert tuple(c.execute('SELECT kind,due_at FROM task_waits').fetchone()) == ('time', 21700)


def test_linear(home, monkeypatch):
    from tests.hermes_cli.test_kanban_records_prs import _linear, _poll_all, wire, lo
    monkeypatch.setattr(wire.lt, 'READ_DELAYS', (0.0,))
    fake = wire.FakeLinear()
    a, transport, _ = _linear(home, 'a.db', fake)
    t = kb.create_task(a, title='alpha card', body='synthetic fixture note')
    assert kb.block_task(a, t, reason=PR)
    result = lo.flush(a, t, transport)
    assert result.status == lo.CONFIRMED, result
    fake.person_edit(wire._rid(a, 'card', t))
    b, transport, enr = _linear(home, 'b.db', fake)
    new = _poll_all(b, enr, transport)
    assert new != t
    assert (rows(a), rows(b)) == ([('pr_merged', 'o/r#1', event(a))], [('start_hold', None, event(b))])


@pytest.mark.parametrize('mode', ['on', 'shadow'])
def test_failure_boundary(c, home, mode, caplog):
    rec.switch(home, waits=mode)
    t = card(c)
    c.execute("CREATE TEMP TRIGGER fail_wait AFTER INSERT ON task_waits BEGIN SELECT RAISE(FAIL, 'no wait'); END")
    if mode == 'shadow':
        assert kb.block_task(c, t, reason=PR)
        assert kb.get_task(c, t).status == 'blocked' and 'no wait' in caplog.text
    else:
        with pytest.raises(sqlite3.IntegrityError, match='no wait'):
            kb.block_task(c, t, reason=PR)
        assert kb.get_task(c, t).status == 'ready' and event(c) is None
    assert not rows(c)


def test_schedule_and_exit_before_update(c):
    t = card(c)
    due = int(time.time()) + 300
    assert kb.schedule_task(c, t, wake_at=due)
    assert tuple(c.execute('SELECT kind,due_at FROM task_waits').fetchone()) == ('time', due)
    with kb.write_txn(c):
        kb._append_event(c, t, 'unblocked', _status_after='ready')
        assert not rows(c)
        c.execute("UPDATE tasks SET status='ready' WHERE id=?", (t,))


def test_reason_and_breaker(c):
    t = card(c)
    assert kb.block_task(c, t, reason='unblock_when: event:answer', kind='transient')
    assert rows(c) == [('event', 'answer', event(c))]
    with kb.write_txn(c):
        kb._append_event(c, t, 'gave_up', {'trigger_outcome': 'crashed'})
    assert rows(c) == [('breaker', 'crashed', event(c))]


def test_iso_and_multiple(c):
    assert kb.block_task(c, card(c), reason=PR + '\nunblock_when: time:2030-01-01T00:00:00Z')
    assert rows(c) == [('pr_merged', 'o/r#1', event(c)), ('time', None, event(c))]
    assert c.execute("SELECT due_at FROM task_waits WHERE kind='time'").fetchone()[0] == 1893456000

def test_schedule_precedence(c, home, recover):
    t = card(c, body=PR)
    wake = int(time.time()) + 3600
    assert kb.schedule_task(c, t, reason=PR, wake_at=wake)
    assert rows(c) == [('time', None, event(c))]
    c.execute('DELETE FROM task_waits')
    recover()
    assert c.execute("SELECT due_at FROM task_waits WHERE state='open'").fetchone()[0] == wake


@pytest.mark.parametrize('enabled', ['off', 'on'])
def test_reschedule(c, home, recover, enabled):
    t = card(c)
    wake = int(time.time()) + 3600
    assert kb.schedule_task(c, t, wake_at=wake)
    rec.switch(home, waits=enabled)
    assert kb.set_schedule_wake(c, t, wake_at=wake + 60, actor='test') == (True, None)
    eid = c.execute("SELECT id FROM task_events WHERE kind='schedule_wake_set'").fetchone()[0]
    if enabled == 'on':
        assert rows(c) == [('time', None, eid)]
    rec.switch(home, waits='shadow')
    recover()
    assert rows(c) == [('time', None, eid)]
    assert c.execute("SELECT due_at FROM task_waits WHERE state='open'").fetchone()[0] == wake + 60


def test_typed_breaker(c, recover):
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    t = card(c)
    assert _record_task_failure(c, t, 'provider denied access', outcome='provider_rejected',
                                force_trip=True, block_kind='capability')
    assert rows(c) == [('breaker', 'provider_rejected', event(c))]
    c.execute('DELETE FROM task_waits')
    recover()
    assert rows(c) == [('breaker', 'provider_rejected', event(c))]


@pytest.mark.parametrize('reason', [f'`{PR}`', '- **unblock_when:** `pr_merged:o/r#1`',
                                    'Wait here: unblock_when: PR_MERGED:o/r#1.'])
def test_markdown_gate(c, reason):
    from hermes_cli.kanban_pr_gate import _gate_ref_text
    assert _gate_ref_text(reason) == 'o/r#1'
    assert kb.block_task(c, card(c), kind='needs_input', reason=reason)
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]


def test_body_event_changes_in_same_park(c, recover):
    from hermes_cli import kanban_wait_backfill as bf
    t = card(c, body='unblock_when: event:foo')
    assert kb.schedule_task(c, t)
    eid = event(c)
    assert rows(c) == [('event', 'foo', eid)]
    for target in ('bar', 'foo'):
        assert kb.edit_task(c, t, body='unblock_when: event:' + target)
        recover()
        assert ('event', target, eid) in rows(c)
        assert bf.main(['--check']) == 0


@pytest.mark.parametrize('kind, own', [('capability', ('unknown', None)), ('needs_input', ('person_step', 'needs_input')),
                                       ('transient', ('unknown', None))])
def test_body_of_a_blocked_card_declares_nothing(c, recover, kind, own):
    """No reader releases a blocked card on its body: a line there is work to do, not what the block asks."""
    t = card(c, body=PR)
    assert kb.block_task(c, t, kind=kind, reason='pending')
    assert rows(c) == [(*own, event(c))]
    c.execute('DELETE FROM task_waits')
    recover()
    assert rows(c) == [(*own, event(c))]


def test_undo_replacement(c, home, recover):
    from hermes_cli import kanban_wait_backfill as bf
    rec.switch(home, waits='off')
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    c.execute("INSERT INTO task_waits(task_id,scope,kind,release_by,source,opened_at) VALUES (?,'park','unknown','auto','event',?)", (t, int(time.time())))
    rec.switch(home, waits='on')
    assert bf.main(['--apply']) == 0
    rec.switch(home, waits='off')
    assert bf.main(['--undo']) == 0
    assert not rows(c)
    rec.switch(home, waits='on')
    assert bf.main(['--check']) == 1
    recover()
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]


READ_BY_MAIN = [   # predicate -> the row, for a block reason whose gate stands after a sentence, or alone on its line
    ('pr_merged:o/r#1', ('pr_merged', 'o/r#1')), ('card_done:t_0123abcd', ('card_done', 't_0123abcd')),
    ('card_done:default:t_0123abcd', ('card_done', 'default:t_0123abcd')), ('event:entry-filled', ('event', 'entry-filled')),
    ('ruling:t_1-colour', ('ruling', 't_1-colour')), ('host_up:ci-box', ('host_up', 'ci-box')),
    ('episode_closed:pager:key', ('episode_closed', 'pager:key')), ('router_health:pool.hosts[0]=up', ('router_health', 'pool.hosts[0]=up')),
    ('after:+7d', ('time', None)), ('after:2030-01-01T00:00:00Z', ('time', None)), ('after:1893456000', ('time', None)),
    ('time:2030-01-01T00:00:00Z', ('time', None))]


@pytest.mark.parametrize('text', ['Wait for it.\n{}', 'Wait for it. unblock_when: {}', 'Wait; `unblock_when: {}`',
                                  '**unblock_when:** {}', 'unblock_when: card_done:t_99999999\nNo: unblock_when: {}'])
@pytest.mark.parametrize('spec, row', READ_BY_MAIN)
def test_reads_what_the_sweep_reads(c, text, spec, row):
    reason = text.format(spec if 'unblock_when' in text else f'unblock_when: {spec}')
    assert kb.block_task(c, card(c), kind='capability', reason=reason)
    assert rows(c) == [(*row, event(c))]


@pytest.mark.parametrize('reason', [
    'For example:\n> unblock_when: pr_merged:o/r#9', '```\nunblock_when: pr_merged:o/r#9\n```',
    'Example only:\n\n    unblock_when: pr_merged:o/r#9', '- ```\n  unblock_when: pr_merged:o/r#9\n  ```',
    '1. see\n\n       unblock_when: pr_merged:o/r#9', '- > unblock_when: pr_merged:o/r#9',
    'add an unblock_when: line', 'unblock_when: pr_merged:', PR + '\nunblock_when:', 'unblock_when: nonsense:x',
    'Wait. unblock_when: episode_closed:pager:key.', '## Example\n    unblock_when: pr_merged:o/r#9',
    PR + '\nCorrection: unblock_when:', PR + '\nCorrection: **unblock_when:**'])
def test_unread_line_stays_unknown(c, reason):
    assert kb.block_task(c, card(c), kind='capability', reason=reason)
    assert rows(c) == [('unknown', None, event(c))]


@pytest.mark.parametrize('reason', ['> unblock_when: pr_merged:o/r#9\n' + PR, PR + '\n~~~\nunblock_when: pr_merged:o/r#9\n~~~'])
def test_example_beside_the_declaration(c, reason):
    assert kb.block_task(c, card(c), kind='capability', reason=reason)
    assert rows(c) == [('pr_merged', 'o/r#1', event(c))]


@pytest.mark.parametrize('where', ['reason', 'body'])
def test_deferral_keeps_its_early_exit_over_a_new_date(c, recover, where):
    line = 'unblock_when: card_done:t_0123abcd'
    due = int(time.time()) + 86400
    t = card(c, body=line if where == 'body' else None)
    assert kb.block_task(c, t, kind='deferred', until=due, reason='later' if where == 'body' else line)
    assert kb.set_schedule_wake(c, t, wake_at=due + 60, actor='test') == (True, None)
    eid = c.execute("SELECT id FROM task_events WHERE kind='schedule_wake_set'").fetchone()[0]
    want = [('time', None, eid), ('card_done', 't_0123abcd', eid)]
    assert rows(c) == want
    c.execute('DELETE FROM task_waits')
    recover()
    assert rows(c) == want


@pytest.mark.parametrize('line', ['unblock_when: after:+1h', 'unblock_when: pr_merged:<parent PR>'])
def test_deferral_waits_for_its_date(c, line):
    due = int(time.time()) + 86400
    assert kb.block_task(c, card(c), kind='deferred', until=due, reason=line)
    assert rows(c) == [('time', None, event(c))]
    assert kb.block_task(c, card(c, body='unblock_when: ruling:<this card>-x'), kind='deferred', until=due, reason='later')
    assert [kind for kind, _, _ in rows(c)] == ['time', 'time']


@pytest.mark.parametrize('kind, reason', [('needs_input', 'Which?'), ('capability', 'unblock_when: ruling:q')])
def test_question_names_who_is_asked(c, recover, kind, reason):
    query = "SELECT on_actor FROM task_waits WHERE state='open'"
    assert kb.block_task(c, card(c), kind=kind, reason=reason)
    assert c.execute(query).fetchone()[0] == 'operator'
    c.execute('DELETE FROM task_waits')
    recover()
    assert c.execute(query).fetchone()[0] == 'operator'


def test_preview_stale_exit(c, home, capsys):
    from hermes_cli import kanban_wait_backfill as bf
    t = card(c, initial_status='blocked')
    rec.switch(home, waits='off')
    assert kb.unblock_task(c, t)
    rec.switch(home, waits='shadow')
    assert bf.main([]) == 0 and t in capsys.readouterr().out and rows(c)
    assert bf.main(['--check']) == 1
    assert bf.main(['--apply']) == bf.main(['--check']) == 0
    assert not rows(c)

def test_multiple_gate_lines(c, recover):
    assert kb.block_task(c, card(c), reason=PR + '\n`unblock_when: pr_merged:o/r#2`')
    recover()
    assert rows(c) == [('pr_merged', 'o/r#1', event(c)), ('pr_merged', 'o/r#2', event(c))]


def test_unblock_compares_the_open_park_waits_in_its_own_transaction(c):
    from hermes_cli import kanban_db_waits as waits
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    first, = waits.open_waits(c, t)
    second = waits.open_wait(c, t, scope='park', kind='event', target='late')
    assert not kb.unblock_task(c, t, expect_waits=str(first.id))
    assert kb.get_task(c, t).status == 'blocked'
    assert kb.unblock_task(c, t, expect_waits=f'{second},{first.id}')


def test_old_deferral_does_not_make_a_later_timed_park_one(c, recover):
    """tasks.block_kind outlives the park it named; the sweep reads the kind off the park's own event."""
    due = int(time.time()) + 86400
    t = card(c, body='unblock_when: card_done:t_0123abcd')
    assert kb.block_task(c, t, kind='deferred', until=due, reason='later')
    assert kb.unblock_task(c, t)
    assert kb.schedule_task(c, t, wake_at=due)
    assert kb.set_schedule_wake(c, t, wake_at=due + 60, actor='test') == (True, None)
    assert [kind for kind, _, _ in rows(c)] == ['time']
    c.execute('DELETE FROM task_waits')
    recover()
    assert [kind for kind, _, _ in rows(c)] == ['time']


def test_body_event_leaves_a_dated_park_alone(c, recover):
    due = int(time.time()) + 86400
    t = card(c, body='unblock_when: event:other')
    assert kb.block_task(c, t, kind='deferred', until=due, reason=PR, wait=['card_done:t_0123abcd'])
    said = sorted(kind for kind, _, _ in rows(c))
    assert 'event' not in said and {'card_done', 'pr_merged'} <= set(said)
    assert kb.edit_task(c, t, body='unblock_when: event:another')
    recover()
    assert sorted(kind for kind, _, _ in rows(c)) == said


@pytest.mark.parametrize('reason, targets', [
    ('unblock_when: pr_merged:o/r#1\nreplaced, wait for the new one:\nunblock_when: pr_merged:o/r#2', ['o/r#2']),
    ('unblock_when: pr_merged:o/r#1\n\nunblock_when: pr_merged:o/r#2', ['o/r#1', 'o/r#2']),
    ('unblock_when: pr_merged:o/r#1\nthe words after it', ['o/r#1']),
    ('```notes```\nunblock_when: pr_merged:o/r#42', ['o/r#42']),
    ('Wait for\n    unblock_when: pr_merged:o/r#42', ['o/r#42']),
    ('    Wait for:\n\n    unblock_when: pr_merged:o/r#42', ['o/r#42']),
    ('- the gate:\n\n    unblock_when: pr_merged:o/r#42', ['o/r#42']),
    ('- ```\n  unblock_when: pr_merged:o/r#1\n  ```\nunblock_when: pr_merged:o/r#2', ['o/r#2']),
    ('**unblock_when: pr_merged:o/r#1**', ['o/r#1']), ('- **unblock_when: pr_merged:o/r#1.**', ['o/r#1']),
    ('**unblock_when: pr_merged:o/r#1**.', ['o/r#1']), ('Wait. *unblock_when: pr_merged:o/r#1*', ['o/r#1']),
    ('* unblock_when: pr_merged:o/r#1', ['o/r#1']), ('**Gate: unblock_when: pr_merged:o/r#1**', ['o/r#1']),
    (PR + '\n\n## Example\n    unblock_when: pr_merged:o/r#9', ['o/r#1']),
    (PR + '\n\n---\n    unblock_when: pr_merged:o/r#9', ['o/r#1']),
    (PR + '\n\n* * *\n    unblock_when: pr_merged:o/r#9', ['o/r#1']),
    (PR + '\n\n- - -\n    unblock_when: pr_merged:o/r#9', ['o/r#1']),
    (PR + '\n\n```\nlog\n```\n    unblock_when: pr_merged:o/r#9', ['o/r#1']),
    (PR + '\nThe `unblock_when:` line stays.', ['o/r#1']), (PR + '\nKeep the line `unblock_when:`', ['o/r#1']),
    ('```text\nunblock_when: pr_merged:o/r#1\n```\nunblock_when: pr_merged:o/r#2', ['o/r#2'])])
def test_lines_in_force(c, reason, targets):
    assert kb.block_task(c, card(c), kind='capability', reason=reason)
    assert [target for _, target, _ in rows(c)] == targets


def test_undo_all_is_not_for_a_worker(c, home, monkeypatch):
    from hermes_cli import kanban_wait_backfill as bf
    assert kb.block_task(c, card(c), reason=PR)
    rec.switch(home, waits='off')
    monkeypatch.setattr(bf, 'inherited_card', lambda: 't_0123abcd')
    for args in (['--undo'], ['--undo', '--all'], ['--apply']):
        with pytest.raises(SystemExit):
            bf.main(args)
    assert len(rows(c)) == 1


def test_repair_names_who_is_asked_on_an_old_row(c, recover):
    assert kb.block_task(c, card(c), kind='needs_input', reason='unblock_when: card_done:t_0123abcd')
    c.execute('UPDATE task_waits SET on_actor=NULL')
    recover()
    assert [tuple(r) for r in c.execute("SELECT kind,on_actor FROM task_waits WHERE state='open'")] == [
        ('card_done', 'operator')]


@pytest.mark.parametrize('where', ['reason', 'body'])
def test_new_date_keeps_the_early_exit_beside_a_declared_wait(c, recover, where):
    line = 'unblock_when: card_done:t_0123abcd'
    due = int(time.time()) + 86400
    t = card(c, body=line if where == 'body' else None)
    assert kb.block_task(c, t, kind='deferred', until=due, reason='later' if where == 'body' else line,
                         wait=['pr_merged:o/r#1'])
    query = "SELECT kind,source FROM task_waits WHERE state='open' ORDER BY kind"
    want = [('card_done', 'event'), ('pr_merged', 'declared')]
    for later in (60, 120):
        assert kb.set_schedule_wake(c, t, wake_at=due + later, actor='test') == (True, None)
        assert [tuple(r) for r in c.execute(query) if r[0] != 'time'] == want
    recover()
    assert [tuple(r) for r in c.execute(query) if r[0] != 'time'] == want


def test_declaring_what_the_text_already_says_is_a_declaration(c):
    t = card(c)
    assert kb.block_task(c, t, reason=PR)
    wid, = kb.card_records('waits', ['open', t, 'pr_merged:o/r#1'], conn=c)
    assert [tuple(r) for r in c.execute("SELECT id,source FROM task_waits WHERE state='open'")] == [(wid, 'declared')]


def test_new_date_after_an_undo_keeps_the_declared_wait(c, home):
    """The rows are gone, the park's own event still names the PR, and the re-date comes before the first tick."""
    from hermes_cli import kanban_wait_backfill as bf
    due = int(time.time()) + 600
    t = card(c)
    assert kb.schedule_task(c, t, wake_at=due, wait=['pr_merged:o/r#1'])
    rec.switch(home, waits='off')
    assert bf.main(['--undo', '--all']) == 0
    rec.switch(home, waits='on')
    assert kb.set_schedule_wake(c, t, wake_at=due + 60, actor='test') == (True, None)
    assert kb.wake_due_scheduled(c, now=due + 60) == []
    assert [tuple(r) for r in c.execute("SELECT target,source FROM task_waits WHERE state='open' AND kind!='time'")] == [
        ('o/r#1', 'declared')]


@pytest.mark.parametrize('undone', [False, True])
@pytest.mark.parametrize('switch', ['off', 'shadow'])
def test_new_date_while_the_switch_is_down_keeps_the_declared_wait(c, home, switch, undone):
    from hermes_cli import kanban_wait_backfill as bf
    due = int(time.time()) + 600
    t = card(c)
    assert kb.schedule_task(c, t, wake_at=due, wait=['pr_merged:o/r#1', 'card_done:t_0123abcd'])
    c.execute("UPDATE task_waits SET state='released',closed_at=1,closed_by='operator' WHERE kind='card_done'")
    rec.switch(home, waits='off')
    if undone:
        assert bf.main(['--undo', '--all']) == 0
    rec.switch(home, waits=switch)
    table = 'SELECT * FROM task_waits ORDER BY id'
    before = [tuple(r) for r in c.execute(table)]
    for later in (60, 120):
        assert kb.set_schedule_wake(c, t, wake_at=due + later, actor='test') == (True, None)
    if switch == 'off':
        assert [tuple(r) for r in c.execute(table)] == before
    rec.switch(home, waits='on')
    assert kb.wake_due_scheduled(c, now=due + 120) == []
    assert [tuple(r) for r in c.execute(
        "SELECT target,source FROM task_waits WHERE state='open' AND kind='pr_merged'")] == [('o/r#1', 'declared')]
    if not undone:   # what the operator released stays released
        assert not c.execute("SELECT 1 FROM task_waits WHERE state='open' AND kind='card_done'").fetchone()


@pytest.mark.parametrize('switch', ['off', 'shadow'])
def test_new_date_survives_unreadable_waits_while_the_switch_is_down(c, home, monkeypatch, switch):
    from hermes_cli import kanban_db_waits as waits
    due = int(time.time()) + 600
    t = card(c)
    assert kb.schedule_task(c, t, wake_at=due, wait=['pr_merged:o/r#1'])
    rec.switch(home, waits=switch)

    def broken(*_, **__):
        raise sqlite3.OperationalError('broken')
    monkeypatch.setattr(waits, 'reconcile', broken)
    assert kb.set_schedule_wake(c, t, wake_at=due + 60, actor='test') == (True, None)
    assert kb.get_task(c, t).next_eligible_at == due + 60
