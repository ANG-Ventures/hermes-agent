"""D2 W2: only declared, automatic PR waits can move a blocked card."""
import pytest

from hermes_cli import kanban_db as kb, kanban_db_waits as waits, kanban_pr_gate as gate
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
