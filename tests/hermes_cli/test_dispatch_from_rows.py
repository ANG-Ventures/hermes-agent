"""D2 P3: exercise both answers, including the path back to body routing."""

import pytest

from hermes_cli import kanban_attr_backfill as backfill, kanban_db as kb
from hermes_cli import kanban_db_attrs as attrs, kanban_db_dispatch as dispatch
from hermes_cli import kanban_worker_pool as pool, record_switch
from tests.hermes_cli.test_kanban_prose_pins_advisory import home, _plan, _host


@pytest.fixture
def board(home, monkeypatch):
    modes = {'attrs': 'shadow', 'placement': 'on'}
    monkeypatch.setattr(record_switch, 'mode', lambda name, **_: modes.get(name, 'off'))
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


def test_two_boards_and_removed_requirement(board, capsys, monkeypatch):
    conn, _ = board
    tid = card(conn, 'requires: screen -- retain this note\nkeep verbatim')
    attrs.remove_attr(conn, tid, 'requires')
    kb.create_board(slug='second', name='second')
    with kb.connect_closing(board='second') as other:
        second = card(other, 'no header')
        attrs.set_attr(other, second, 'requires', 'docker', source='inherited')
        monkeypatch.delenv('HERMES_KANBAN_SANDBOX', raising=False)  # kanban-sandbox: off — the DB pin must be live to prove --to-body ignores it on two boards; HERMES_HOME is under tmp_path
        monkeypatch.setenv('HERMES_KANBAN_DB', str(kb.kanban_db_path()))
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


def test_unmirrored_body_survives_undo(board, capsys):
    conn, modes = board
    modes['attrs'] = modes['placement'] = 'off'
    tid = card(conn, 'host: ci-a')
    modes['attrs'] = 'shadow'
    assert backfill.main(['--to-body', '--apply']) == 1
    assert 'different=1' in capsys.readouterr().out
    assert pool.card_pin(kb.get_task(conn, tid).body) == 'ci-a'


def test_ignored_header_survives_undo(board):
    conn, _ = board
    tid = card(conn, 'Host: webserver\nhost: ci-a')
    attrs.set_attr(conn, tid, 'host', 'ci-b', source='reroute')
    assert backfill.main(['--to-body', '--apply']) == 0
    body = kb.get_task(conn, tid).body
    assert 'Host: webserver' in body and 'host: ci-a' not in body


def test_shadow_reports_preference_becoming_binding(board, monkeypatch):
    from dataclasses import replace
    conn, modes = board
    modes['placement'] = 'shadow'
    tid = card(conn, 'ssh build-gw true')
    attrs.set_attr(conn, tid, 'reach', 'build-gw', source='flag')
    plan = _plan()
    plan.config = replace(plan.config, reach_aliases=('build-gw',),
                          reach={'ace-ai': {'build-gw': 0}, 'ace-media': {'build-gw': 255}})
    monkeypatch.setattr(type(plan), 'take', lambda *a, **kw: None)
    tick(conn, plan, dry=False)
    event = conn.execute("SELECT payload FROM task_events WHERE kind='placement_diff' AND task_id=?", (tid,)).fetchone()
    assert event and 'preferred' in event[0] and 'ace-ai' in event[0]


def test_footprint_is_not_a_placement_declaration(board):
    from types import SimpleNamespace
    from hermes_cli import kanban_headroom
    conn, _ = board
    tid = card(conn, 'footprint: ram_gb=32 threads=8')
    row = conn.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
    view = dispatch._PlacementRow(row, attrs.requirements(conn, tid))
    plan = _plan()
    plan.signal = SimpleNamespace(placement_table={})
    _, job = dispatch._portable_only(conn, view, 'alpha', plan, None, None, None)
    assert job.footprint is not None and job.footprint == kanban_headroom.job_for_row(conn, row).footprint


def test_admit_checks_live_capability(board, home, monkeypatch):
    from tests.hermes_cli import test_kanban_studio_default_deny as deny
    conn, _ = board
    deny._cfg(home, True, ['studio-state'])
    monkeypatch.setattr(dispatch, '_studio_last_resort', lambda fleet: True)
    monkeypatch.setattr(dispatch, '_capability_tick', lambda cfg: deny._caps())
    tid = card(conn, 'requires: studio-state')
    attrs.remove_attr(conn, tid, 'requires')
    result = dispatch.admit_once(conn, tid, 'studio', spillover=deny._plan(free=2),
                                 spawn_fn=lambda *a, **kw: pytest.fail('unexpected spawn'))
    assert result.placement_waits[tid].startswith('studio_default_deny:operator_admit')


@pytest.mark.parametrize('prose', ['```yaml\nhost: ci-a\n```', '~~~\nhost: ci-a\n~~~', 'İstanbul needs a mirror. '])
def test_preserve_example_or_unicode(board, prose):
    conn, _ = board
    text = 'host: ci-a\n' + prose if prose.endswith(('`', '~')) else prose + 'host: ci-a'
    tid = card(conn, text)
    attrs.set_attr(conn, tid, 'host', 'ci-b', source='reroute')
    assert backfill.main(['--to-body', '--apply']) == 0
    body = kb.get_task(conn, tid).body
    header, rest = body.split('\n\n', 1)
    assert header.startswith('origin:') and rest.startswith('host: ci-b\n') and body.endswith(prose)


def test_planless_header_vs_flag(board, monkeypatch):
    conn, modes = board
    monkeypatch.setattr(pool, 'known_host_ids', lambda *_, **kw: ())
    tid = card(conn, 'Host: example.com\nCheck the response')
    modes['placement'] = 'off'
    assert tid not in tick(conn).placement_waits
    modes['placement'] = 'on'
    assert tid not in tick(conn).placement_waits
    attrs.set_attr(conn, tid, 'host', 'example.com', source='flag')
    assert tick(conn).placement_waits[tid].startswith('pin_unknown_host')


NEEDS = {'a browser word': 'open the page in a headless browser', 'a named skill': 'hosts are in skill ssh-machines'}


@pytest.fixture
def needs(monkeypatch):
    """Only ace-media has the capabilities that the two texts of NEEDS imply; an unpinned card goes to ace-ai first."""
    import re
    from hermes_cli import kanban_host_capabilities as khc
    words = ('browser-public', 'fleet-ssh')
    cmap = khc.CapabilityMap(capabilities=words, sniff=(('browser-public', re.compile('headless browser')),),
                             index={'ssh-machines': ('fleet-ssh',)},
                             hosts={'ace-ai': frozenset(), 'ace-media': frozenset(words)})
    caps = khc.CapabilityTick(cmap, khc.ENFORCE, words, ('ace-ai', 'ace-media'))
    monkeypatch.setattr(dispatch, '_capability_tick', lambda cfg: caps)
    return caps


@pytest.mark.parametrize('said,host', [
    (NEEDS['a browser word'], 'ace-media'), (NEEDS['a named skill'], 'ace-media'), ('plain work', 'ace-ai'),
    ('requires: none\n' + NEEDS['a browser word'], 'ace-ai'), ('host: ace-ai\n' + NEEDS['a browser word'], 'ace-ai')])
def test_rows_keep_a_card_off_a_host_that_lacks_what_its_text_implies(board, needs, monkeypatch, said, host):
    """t_64d5f1e4: no row holds such a need, and with the rows deciding the card could start on any pool host."""
    conn, modes = board
    tid = card(conn, said)
    for modes['placement'] in ('off', 'on'):
        assert tick(conn, _plan()).routes[0]['host'] == host, modes
    modes['placement'] = 'shadow'
    plan = _plan()
    monkeypatch.setattr(type(plan), 'take', lambda *a, **kw: None)
    tick(conn, plan, dry=False)
    assert not conn.execute("SELECT payload FROM task_events WHERE kind='placement_diff'").fetchall()


def test_a_row_card_says_which_word_leaves_a_host_out(board, needs):
    conn, _ = board
    tid = card(conn, NEEDS['a browser word'])
    row = conn.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
    view = dispatch._PlacementRow(row, attrs.requirements(conn, tid))
    (limit,), *_ = dispatch._host_limits(view, 'alpha', _plan(), needs, ('ace-media',), None)
    assert 'browser-public' in limit.why('ace-ai') and 'headless browser' in limit.why('ace-ai')
