"""D2 P4: dispatcher recovery, inheritance and P3 rollback on a scratch board."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_attr_backfill as backfill, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_create_placement as preview, kanban_requires_words as words
from hermes_cli import kanban_placement_block as blocks, kanban_placement_failfast as failfast
from hermes_cli import kanban_worker_pool as pool, kanban_worker_hosts as hosts
from tests.hermes_cli import test_dispatch_from_rows as dispatch_rows
from tests.hermes_cli.test_dispatch_from_rows import card, tick, _host
from tests.hermes_cli.test_kanban_placement_block import _placed_block

home = dispatch_rows.home
board = dispatch_rows.board


@pytest.fixture
def cfg(monkeypatch):
    config = pool.PoolConfig(hosts=('ci-a', 'ci-b'), profiles=('alpha',),
                             pool_hosts=(_host('ci-a'), _host('ci-b')))
    monkeypatch.setattr(preview, '_pool_config', lambda: config)
    return config


def routes(conn, cfg):
    plan = pool.plan(cfg.pool_hosts, {}, probe=lambda h: (1., 16), config=cfg)
    plan.band, plan.spill_reason = 'spilling', 'load'
    return {r['task_id']: r['host'] for r in tick(conn, plan).routes}


def test_reroute_and_child_rollback(board, cfg, monkeypatch):
    conn, modes = board
    body = 'keep this\r\nverbatim  \n'
    tid = _placed_block(conn, body, 'needs host: ci-b', host='ci-a')
    assert blocks.reroute_placement_blocks(conn, cfg) == ([(tid, 'ci-b')], [])
    assert kb.get_task(conn, tid).body == body
    pin, = attrs.read_attrs(conn, tid, 'host')
    assert pin.source == 'reroute' and pin.reason
    assert 'kanban attr rm' in kb.list_comments(conn, tid)[-1].body
    assert routes(conn, cfg) == {tid: 'ci-b'}
    assert 'decided by: `host: ci-b`' in preview.preview_line(conn, tid)
    attrs.set_attr(conn, tid, 'requires', 'docker', source='flag')
    child = kb.create_task(conn, title='child', body='child prose', assignee='alpha', parents=[tid])
    assert 'requires:' not in kb.get_task(conn, child).body
    req, = attrs.read_attrs(conn, child, 'requires')
    assert (req.value, req.source) == ('docker', 'inherited') and tid in req.reason
    from tests.hermes_cli.test_kanban_studio_capability_only import _caps
    from hermes_cli import kanban_db_dispatch as dispatch
    caps = _caps()
    cmap = replace(caps.cmap, hosts={'studio': frozenset(), 'ci-a': frozenset(), 'ci-b': frozenset({'docker'})},
                   identity_only=frozenset({'docker'}))
    monkeypatch.setattr(dispatch, '_capability_tick', lambda cfg: replace(caps, cmap=cmap, pool_hosts=cfg.hosts))
    # Make both eligible on this scratch board and check both dispatcher decisions by id.
    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
    assert routes(conn, cfg) == {tid: 'ci-b', child: 'ci-b'}
    assert backfill.main(['--to-body', '--apply', '--db', str(kb.kanban_db_path())]) == 0
    modes['placement'] = 'off'
    assert pool.card_pin(kb.get_task(conn, tid).body) == 'ci-b'
    assert 'requires: docker' in kb.get_task(conn, child).body
    assert routes(conn, cfg) == {tid: 'ci-b', child: 'ci-b'}


def test_failed_unblock_keeps_edit(board, cfg, monkeypatch):
    conn, _ = board
    tid = _placed_block(conn, 'before', 'needs host: ci-b', host='ci-a')

    def fail(*args, **kwargs):
        assert attrs.requirements(conn, tid).host == 'ci-b'
        assert kb.edit_task(conn, tid, body='person edit')
        return False

    monkeypatch.setattr(kb, 'unblock_task', fail)
    assert blocks.reroute_placement_blocks(conn, cfg) == ([], [])
    assert not attrs.read_attrs(conn, tid)
    assert kb.get_task(conn, tid).body == 'person edit'


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_failfast_and_inherit(board, monkeypatch, mode):
    conn, modes = board
    modes['placement'] = mode
    monkeypatch.setattr(hosts, 'remote_workspace_has_content', lambda raw: False)
    tid = card(conn, 'cart')
    before = kb.get_task(conn, tid).body
    kb.claim_task(conn, tid, claimer='alpha')
    run = kb.get_task(conn, tid).current_run_id
    assert failfast.reroute_or_park(conn, tid, run, failfast.absent_line('docker', 'ci-a'),
                                    placed_host='ci-a') == 'rerouted'
    assert failfast.prior_reroutes(conn, tid) == 1
    assert (kb.get_task(conn, tid).body == before) == (mode == 'on')
    assert ('kanban attr rm' in kb.list_comments(conn, tid)[-1].body) == (mode == 'on')
    child = kb.create_task(conn, title='child', body='details', parents=[tid])
    for task, source in [(tid, 'reroute'), (child, 'inherited')]:
        row, = attrs.read_attrs(conn, task, 'requires')
        assert row.source == source and row.reason and row.value == 'docker'
        assert ('requires: docker' in kb.get_task(conn, task).body) == (mode == 'shadow')


def test_flag_refusal(board, monkeypatch):
    conn, _ = board
    tid = card(conn, 'cart')
    attrs.set_attr(conn, tid, 'requires', 'typo', source='flag')
    monkeypatch.setattr(words, 'enabled', lambda: True)
    monkeypatch.setattr(words, '_load', lambda _: SimpleNamespace(valid=True, capabilities=['docker']))
    expected = words.refusal('requires: typo')
    assert expected and words.refusal('cart', conn=conn, task_id=tid) == expected


def test_studio_edit(board, monkeypatch):
    conn, _ = board
    monkeypatch.setattr('hermes_cli.kanban_studio_capability.create_reasons', lambda _: {'studio-state'})
    tid = card(conn, 'original')
    body = 'host: studio\nlaunchctl print gui/501'
    assert kb.edit_task(conn, tid, body=body)
    # t_37b5a355 owns edit_task; unlike creation, edits still insert the line.
    assert kb.get_task(conn, tid).body == (
        'host: studio\nrequires: studio-state (auto: card names studio_launchd)\n'
        'launchctl print gui/501'
    )


def test_studio_create(board, monkeypatch):
    conn, _ = board
    monkeypatch.setattr('hermes_cli.kanban_studio_capability.create_reasons', lambda _: {'studio-state'})
    tid = card(conn, 'host: studio\nlaunchctl print gui/501')
    assert 'requires:' not in kb.get_task(conn, tid).body
    row, = attrs.read_attrs(conn, tid, 'requires')
    assert row.value == 'studio-state' and row.source == 'reroute' and 'studio_launchd' in row.reason

@pytest.mark.parametrize('replace_again', [False, True])
def test_failed_studio_restores_only_displaced_row(board, cfg, monkeypatch, replace_again):
    conn, _ = board
    tid = _placed_block(conn, 'before', 'launchd missing; re-run on the Studio', host='ci-a')
    attrs.set_attr(conn, tid, 'requires', 'studio-state', strength='soft', source='operator', reason='prefer')
    before = attrs.read_attrs(conn, tid)

    def fail(*args, **kwargs):
        assert attrs.requirements(conn, tid).hard == ('studio-state',)
        if replace_again:
            attrs.set_attr(conn, tid, 'requires', 'studio-state', source='operator', reason='changed')
        return False

    monkeypatch.setattr(kb, 'unblock_task', fail)
    assert blocks.reroute_placement_blocks(conn, cfg, studio_reasons={'studio-state'}) == ([], [])
    if replace_again:
        current, = attrs.read_attrs(conn, tid)
        assert current.reason == 'changed' and current.strength == 'hard'
    else:
        assert attrs.read_attrs(conn, tid) == before


def test_boot_rechecks_row_even_with_fresh_body_stamp(board):
    import json
    from hermes_cli import kanban_host_capabilities as caps
    from tests.hermes_cli.test_kanban_placement_failfast import FIXTURES, ENFORCE_BROWSER
    conn, _ = board
    tid = card(conn, 'cart')
    record = failfast.placement_record(kb.get_task(conn, tid), FIXTURES)
    env = {hosts.PLACEMENT_ENV: json.dumps({'host': 'ace-ai', **record}), caps.CAPS_ENV: ENFORCE_BROWSER}
    attrs.set_attr(conn, tid, 'requires', 'browser-session', source='reroute')
    assert failfast.boot_check(tid, env, conn=conn, fleet_dir=FIXTURES).startswith('BROWSER_RAIL_ABSENT')


def test_boot_preserves_access_requirement(board, tmp_path):
    import json
    from hermes_cli import kanban_host_capabilities as caps
    from tests.hermes_cli.test_kanban_access_bound import NAS, NAS_MAP
    conn, modes = board
    (tmp_path / caps.MAP_FILE).write_text(json.dumps(NAS_MAP))
    (tmp_path / caps.INDEX_FILE).write_text('{}')
    tid = card(conn, NAS)
    record = failfast.placement_record(kb.get_task(conn, tid), tmp_path)
    env = {hosts.PLACEMENT_ENV: json.dumps({'host': 'ace-ai', **record}),
           caps.CAPS_ENV: json.dumps({'nas-admin': 'enforce'})}
    for mode in ('off', 'on'):
        modes['placement'] = mode
        assert failfast.boot_check(tid, env, conn=conn, fleet_dir=tmp_path) == failfast.absent_line('nas-admin', 'ace-ai')


def test_inherited_provenance(board):
    conn, _ = board
    one, two = card(conn, 'requires: docker'), card(conn, 'requires: screen')
    with pytest.raises(ValueError, match='cannot be combined with different explicit parents'):
        kb.create_task(conn, title='invalid', parents=[one, two], continues=one)
    child = kb.create_task(conn, title='child', parents=[one, two])
    assert {r.value: r.reason for r in attrs.read_attrs(conn, child, 'requires')} == {
        'docker': f'inherited from {one}', 'screen': f'inherited from {two}'}


def test_shadow_legacy_word(board):
    conn, modes = board
    modes['placement'] = 'shadow'
    parent = card(conn, 'requires: odd/word')
    child = kb.create_task(conn, title='child', parents=[parent])
    assert 'requires: odd/word' in kb.get_task(conn, child).body
    assert attrs.requirements(conn, child).hard == ('odd/word',)
