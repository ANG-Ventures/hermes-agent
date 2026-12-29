"""D2 P3: exercise both answers, including the path back to body routing."""

import pytest

from hermes_cli import kanban_attr_backfill as backfill, kanban_db as kb
from hermes_cli import kanban_db_attrs as attrs, kanban_db_dispatch as dispatch
from hermes_cli import kanban_worker_pool as pool, record_switch
from tests.hermes_cli.test_kanban_prose_pins_advisory import home, _plan, _host


@pytest.fixture
def board(home, monkeypatch):
    modes = {'attrs': 'shadow', 'placement': 'on'}
    monkeypatch.setattr(record_switch, 'mode', lambda name: modes.get(name, 'off'))
    monkeypatch.setattr(pool, 'known_host_ids', lambda *_, **kw: ('ci-a', 'ci-b'))
    with kb.connect_closing() as conn:
        yield conn, modes


def tick(conn, plan=None, dry=True):
    return dispatch.dispatch_once(conn, dry_run=dry, spawn_limit=0 if plan else None, spillover=plan, reconcile_orphans=False,
                                  spawn_fn=lambda *a, **kw: pytest.fail('unexpected spawn'))


def card(conn, body):
    return kb.create_task(conn, title='route', assignee='alpha', body=body)


def test_quoted_and_missing_table(board):
    conn, _ = board
    tid = card(conn, 'Example:\n```\nhost: studio\n```')
    attrs.remove_attr(conn, tid, 'host')
    statements = []
    conn.set_trace_callback(statements.append)
    result = tick(conn, _plan())
    assert result.routes[0]['route'] == dispatch._ROUTE_REMOTE_POLICY
    assert len([q for q in statements if 'FROM task_attrs' in q]) == 1
    conn.execute('DROP TABLE task_attrs')
    for plan in (None, _plan()):
        assert tick(conn, plan).placement_waits[tid] == 'attrs_unreadable'


@pytest.mark.parametrize('old,new', [('ci-a', 'ci-b'), (None, 'ci-b'), ('ci-a', None)])
def test_b32437862a55(board, capsys, old, new):
    conn, modes = board
    text = 'keep this.\n' + (f'host: {old}\n' if old else '') + 'other prose'
    tid = card(conn, text)
    text = kb.get_task(conn, tid).body
    if new:
        attrs.set_attr(conn, tid, 'host', new, source='reroute')
    else:
        attrs.remove_attr(conn, tid, 'host')
    hosts = [_host('ci-a'), _host('ci-b')]
    cfg = pool.PoolConfig(hosts=('ci-a', 'ci-b'), profiles=('alpha',), pool_hosts=tuple(hosts))

    def answer():
        plan = pool.plan(hosts, {}, probe=lambda h: (1.0, 16), config=cfg)
        plan.band, plan.spill_reason = 'spilling', 'load'
        route = tick(conn, plan).routes[0]
        if new:
            assert route['host'] == new
        return route['route'], route['host']

    routed = answer()
    before = attrs.requirements(conn, tid)
    args = ['--to-body', '--db', str(kb.kanban_db_path())]
    backfill.main(args)
    assert kb.get_task(conn, tid).body == text
    assert capsys.readouterr().out.rstrip().endswith('1')
    backfill.main([*args, '--apply'])
    assert capsys.readouterr().out.rstrip().endswith('0')
    assert attrs.requirements(conn, tid) == before
    modes['placement'] = 'off'
    body = kb.get_task(conn, tid).body
    assert 'keep this.' in body and 'other prose' in body
    assert pool.card_pin(body) == new
    assert answer() == routed
    assert tick(conn).placement_waits.get(tid) == ('pool_unavailable' if new else None)


def test_shadow_once(board):
    conn, modes = board
    modes['placement'] = 'shadow'
    tid = card(conn, 'host: ci-a')
    attrs.remove_attr(conn, tid, 'host')
    for _ in range(2):
        assert tick(conn, dry=False).placement_waits[tid] == 'pool_unavailable'
    assert conn.execute("SELECT count(*) FROM task_events WHERE kind='placement_diff' AND task_id=?", (tid,)).fetchone()[0] == 1


def test_hook_fails_write(board):
    conn, _ = board
    conn.execute('DROP TABLE task_attrs')
    with pytest.raises(Exception, match='task_attrs'):
        card(conn, 'host: ci-b')
    assert not conn.execute("SELECT id FROM tasks WHERE title='route'").fetchone()


def test_two_boards_and_removed_requirement(board, capsys):
    conn, _ = board
    tid = card(conn, 'requires: screen -- retain this note\nkeep verbatim')
    attrs.remove_attr(conn, tid, 'requires')
    kb.create_board(slug='second', name='second')
    with kb.connect_closing(board='second') as other:
        second = card(other, 'no header')
        attrs.set_attr(other, second, 'requires', 'docker', source='inherited')
        assert backfill.main(['--to-body', '--apply']) == 0
        output = capsys.readouterr().out
        assert tid in output and second in output and output.endswith('different=0\n')
        assert 'requires:' not in kb.get_task(conn, tid).body
        assert ' -- retain this note\nkeep verbatim' in kb.get_task(conn, tid).body
        assert 'requires: docker' in kb.get_task(other, second).body


def test_planned_shadow_does_not_replace_actual_answer(board):
    conn, modes = board
    modes['placement'] = 'shadow'
    tid = card(conn, 'host: ace-ai')
    attrs.set_attr(conn, tid, 'host', 'ace-media', source='reroute')
    assert tick(conn, _plan()).routes[0]['host'] == 'ace-ai'
    modes['placement'] = 'on'
    assert tick(conn, _plan()).routes[0]['host'] == 'ace-media'


def test_dependent_switch():
    assert record_switch._parse({'placement': 'on'})['placement'] == 'off'
    assert record_switch._parse({'attrs': 'shadow', 'placement': 'on'})['placement'] == 'on'
