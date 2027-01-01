"""D1 A6: exercise the CLI, the hold reader and the actual snapshot restore."""
import json
import re
import sqlite3
import time
from contextlib import closing

import pytest

from hermes_cli import kanban_after_merge, kanban_db as kb, kanban_event_status, kanban_journal, kanban_open_pr
from hermes_cli import kanban_journal_replay, kanban_records_pr_state as state
from tests.hermes_cli import kanban_records_board as boards
from tests.hermes_cli.test_kanban_records_pr_state import A, B, PR, held, stamp
from tests.hermes_cli.test_kanban_records_prs import _cli


@pytest.fixture
def board(tmp_path, monkeypatch):
    boards.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'MERGED'})
    with boards.older_writers(), kb.connect_closing() as c:   # what a rebuild is for: history no writer recorded
        yield c, kb.create_task(c, title='old')


def post(c, tid, body, author='apollo'):
    c.execute('INSERT INTO task_comments(task_id,body,author,created_at,actor_proof) VALUES(?,?,?,10,?)', (tid, body, author, 'gateway' if author == 'apollo' else None))


def rebuild(*args):
    return _cli('--board', 'default', 'records', 'rebuild', *args)


def test_head_hold_without_approval_then_release(board, capsys):
    c, tid = board
    post(c, tid, stamp(hold=True))
    post(c, tid, stamp(B))
    assert rebuild('--open-cards') == 0
    assert 'pr_holds' in capsys.readouterr().out and not held()
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [(h.held_head, h.set_proof) for h in held()] == [(A, 'rebuilt')]
        assert not held(B) and held(B, carried=A)
        assert not c.execute('SELECT * FROM pr_verdicts').fetchall()
    post(c, tid, stamp(release=True))
    assert rebuild('--apply') == 0
    assert not held()
    assert c.execute('SELECT count(*) FROM pr_holds').fetchone()[0] == 1


def test_into_isolated_and_live_target_default(board, tmp_path):
    c, tid = board
    post(c, tid, f'lands-after: {PR} ANG-Ventures/hermes-agent#12\n' + stamp())
    path = tmp_path / 'copy.db'
    with closing(sqlite3.connect(path)) as copy:
        c.backup(copy)
        for _ in range(2):
            assert rebuild('--into', str(path), '--apply') == 0
        assert copy.execute('SELECT proof FROM pr_verdicts').fetchall() == [('operator',)]
        assert copy.execute('SELECT to_number FROM pr_links').fetchall() == [(12,)]
        assert not c.execute('SELECT * FROM pr_links').fetchall()
        state._comment_links(copy, tid, f'lands-after: {PR} ANG-Ventures/hermes-agent#13', 'apollo', 'operator')
        copy.commit()
        assert c.execute('SELECT to_number FROM pr_links').fetchone()[0] == 13
    alias = tmp_path / 'alias'
    alias.hardlink_to(kb.kanban_db_path())
    for target in (kb.kanban_db_path(), alias):
        assert rebuild('--into', str(target), '--apply') != 0
    assert not c.execute('SELECT * FROM pr_verdicts').fetchall()


def test_copy_preserves_grant_and_run_not_rebuilder(board, tmp_path):
    from tests.hermes_cli import test_kanban_sign_grants as grants

    c, tid = board
    (kb.kanban_home() / 'config.yaml').write_text("kanban: {sign_grants: 'on'}\n")
    gid = grants._mint(tid)['grant_id']
    grants._child_comment(tid, stamp(), gid)
    post(c, tid, stamp(B), 'worker')
    c.execute("UPDATE task_comments SET run_id=9 WHERE author='worker'")
    post(c, tid, stamp(), 'unverified:apollo')
    path = tmp_path / 'offline'
    with closing(sqlite3.connect(path)) as copy:
        c.backup(copy)
        assert rebuild('--into', str(path), '--apply') == 0
        assert copy.execute('SELECT proof,grant_id,run_id FROM pr_verdicts ORDER BY id').fetchall() == [
            ('grant', gid, None), ('worker_run', None, 9), ('unverified', None, None)]


def test_named_links_are_counted_on_default(board, capsys):
    c, _ = board
    kb.create_board('other')
    with kb.connect_closing(board='other') as other:
        tid = kb.create_task(other, title='other', board='other')
        post(other, tid, f'lands-after: {PR} ANG-Ventures/hermes-agent#17')
        args = ('--board', 'other', 'records', 'rebuild')
        assert _cli(*args) == 0 and not c.execute('SELECT * FROM pr_links').fetchall()
        for delta in (1, 0):
            capsys.readouterr()
            assert _cli(*args, '--apply') == 0
            assert f'pr_links: {1-delta} -> 1 (+{delta})' in capsys.readouterr().out
            assert c.execute('SELECT proof FROM pr_links').fetchone()[0] == 'rebuilt'
            assert not other.execute('SELECT * FROM pr_links').fetchall()


def test_closed_approval_cannot_permit(board):
    c, tid = board
    post(c, tid, stamp())
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert rebuild('--open-cards', '--apply') == 0
    assert not c.execute('SELECT * FROM pr_verdicts').fetchall()
    assert rebuild('--apply') == 0
    assert tuple(c.execute('SELECT verdict,proof,head_sha FROM pr_verdicts').fetchone()) == ('approve', 'rebuilt', None)


@pytest.mark.parametrize('mode', ['off', 'shadow'])
def test_writer_proof_survives_restore(board, tmp_path, monkeypatch, mode):
    from hermes_cli import kanban_identity as ident

    c, tid = board
    boards.switch(tmp_path / '.hermes', actors=mode)
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL_DIR', str(tmp_path / 'journal'))
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL', '1')
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'absent')
    snapshot = tmp_path / 'before'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
    kb.add_comment(c, tid, 'apollo', 'close-on: merged')
    kb.add_comment(c, tid, 'apollo', 'close-on: manual: later', unproven_author=True)
    entries = [e['payload'] for e in kanban_journal.read_entries(None) if e['kind'] == 'comment_body']
    assert [e.get('actor_proof') for e in entries] == ['gateway', None]
    target = tmp_path / 'after'
    assert kanban_journal_replay.replay_into(None, snapshot, target, since=0).comments_restored == 2
    with closing(sqlite3.connect(target)) as restored:
        assert restored.execute('SELECT kind,proof FROM close_conditions').fetchall() == [('merge', 'rebuilt')]


def test_sendback_journals_operator_proof(board, tmp_path, monkeypatch):
    from hermes_cli import kanban_identity as ident
    from tests.hermes_cli import test_kanban_records_reviews as reviews

    c, _ = board
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL_DIR', str(tmp_path / 'journal'))
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL', '1')
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    tid = reviews._in_review(c)
    ok, why = kb.request_changes(c, tid, reason='fix', claimer='default',
                                 coverage=json.dumps(reviews.LENSES), session_ref=kb.derive_session_ref('s'))
    assert ok, why
    entries = [e for e in kanban_journal.read_entries(None) if e['kind'] == 'comment_body' and e['task_id'] == tid]
    assert entries[-1]['payload']['actor_proof'] == 'token'


def test_restore_partial_snapshot(board, tmp_path, monkeypatch):
    from hermes_cli import kanban_records_rebuild as records

    c, tid = board
    snapshot, target = tmp_path / 'snapshot', tmp_path / 'target'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
        dest.execute('DROP TABLE close_conditions')
    entry = dict(ts=42, task_id=tid, kind='comment_body',
                 payload=dict(author='apollo', actor_proof='gateway', body='close-on: merged'))
    monkeypatch.setattr(kanban_journal, 'read_entries', lambda board: [entry])
    result = kanban_journal_replay.replay_into(None, snapshot, target, since=0)
    assert result.comments_restored == 1
    assert result.comment_record_failures == 0
    with closing(sqlite3.connect(target)) as db:
        assert db.execute('SELECT body FROM task_comments').fetchall() == [('close-on: merged',)]
        for table in records._TABLES:
            if table != 'close_conditions':
                assert not db.execute(f'SELECT 1 FROM {table}').fetchall()


def test_restore_parser_failure(board, tmp_path, monkeypatch, caplog):
    from hermes_cli import kanban_records_decisions as decisions

    c, tid = board
    snapshot, target = tmp_path / 'snapshot', tmp_path / 'target'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
    entries = [dict(ts=i, task_id=tid, kind='comment_body', payload=dict(
        author='apollo', actor_proof='gateway', body=f'OPERATOR OVERRIDE: round cap {i}')) for i in (1, 2, 3)]
    monkeypatch.setattr(kanban_journal, 'read_entries', lambda board: entries)
    write = decisions.record_comment

    def fail_second(conn, task, decision, cid, at):
        write(conn, task, decision, cid, at)
        if at == 2:
            raise ValueError('second parser failed')

    monkeypatch.setattr(decisions, 'record_comment', fail_second)
    result = kanban_journal_replay.replay_into(None, snapshot, target, since=0)
    assert result.comments_restored == 3
    assert result.as_dict()['comment_record_failures'] == 1
    assert sum(tid in msg and 'second parser failed' in msg for msg in caplog.messages) == 1
    with closing(sqlite3.connect(target)) as db:
        assert db.execute('SELECT count(*) FROM task_comments').fetchone()[0] == 3
        assert db.execute('SELECT created_at FROM task_comments WHERE id IN '
                          '(SELECT comment_id FROM decisions) ORDER BY id').fetchall() == [(1,), (3,)]


def test_restore(board, tmp_path, monkeypatch):
    c, tid = board
    snapshot = tmp_path / 'snapshot'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
    body = stamp(hold=True) + '\nOPERATOR OVERRIDE: round cap\nclose-on: merged'
    entry = dict(ts=42, task_id=tid, kind='comment_body', payload=dict(author='apollo', actor_proof='gateway', body=body))
    monkeypatch.setattr(kanban_journal, 'read_entries', lambda board: [entry, entry])
    target = tmp_path / 'restored'
    assert kanban_journal_replay.replay_into(None, snapshot, target, since=0).comments_restored == 1
    with closing(sqlite3.connect(target)) as restored:
        assert restored.execute('SELECT held_head,set_proof FROM pr_holds').fetchall() == [(A, 'rebuilt')]
        assert restored.execute('SELECT proof FROM decisions').fetchall() == [('rebuilt',)]
        assert restored.execute('SELECT kind,proof FROM close_conditions').fetchall() == [('merge', 'rebuilt')]
        assert not restored.execute("SELECT 1 FROM pr_verdicts WHERE proof='operator'").fetchall()


def test_run_cycle_and_source_preservation(board):
    c, tid = board
    c.execute('INSERT INTO task_runs(task_id,profile,status,started_at,metadata) VALUES(?,?,?,?,?)',
              (tid, 'builder', 'done', 1, json.dumps({'own_prs': [PR], 'pr_url': 'ANG-Ventures/hermes-agent#12'})))
    c.execute("UPDATE tasks SET status='review',assignee='last' WHERE id=?", (tid,))
    at = c.execute('SELECT max(changed_at) FROM task_status_audit WHERE task_id=?', (tid,)).fetchone()[0]
    for kind, payload in [('changes_requested', {}), ('review_requested', dict(implementer='builder', reviewer='first')),
                          ('assigned', dict(assignee='last'))]:
        c.execute('INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,?,?,?)',
                  (tid, kind, json.dumps(payload), at))
    post(c, tid, 'CHANGES REQUESTED\nmerge-hold: wait')
    def sources():
        return [c.execute(f'SELECT * FROM {t}').fetchall() for t in ('tasks','task_comments','task_runs','task_events')]
    before = sources()
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert sources() == before
        assert [tuple(x) for x in c.execute('SELECT number,source,end_reason,ended_at IS NOT NULL FROM card_prs')] == [
            (11, 'rebuilt', 'merged', 1)]
        assert [tuple(x) for x in c.execute('SELECT implementer,reviewer FROM review_cycles')] == [('builder','last')]
        assert [tuple(x) for x in c.execute('SELECT verdict,proof FROM pr_verdicts')] == [('changes_requested','rebuilt')]

def test_partial_verdict_then_closed(board):
    c, tid = board
    post(c, tid, stamp() + '\nreview_coverage: ' + json.dumps(dict(pr=PR[:-2]+'12', verdict='reject')))
    assert rebuild('--open-cards', '--apply') == 0
    assert c.execute('SELECT number FROM pr_verdicts').fetchone()[0] == 12
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert [r[0] for r in c.execute('SELECT number FROM pr_verdicts ORDER BY number')] == [11, 12]


def test_owner_history(board, monkeypatch):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'CLOSED' if number == 12 else 'OPEN'})
    old = PR[:-2] + '12'
    for ref in (old, PR):
        c.execute("INSERT INTO task_runs(task_id,profile,status,started_at,ended_at,metadata) VALUES(?,'builder','done',1,2,?)",
                  (tid, json.dumps({'own_prs': [ref]})))
    c.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,'routed_pr_superseded',?,2)",
              (tid, json.dumps(dict(targets=[dict(closed=old, successor=PR)]))))
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
              "VALUES(?,'ang-ventures/hermes-agent',11,'works_on','stamp',3)", (tid,))
    post(c, tid, 'merge-hold: wait\nlands-after: #13')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT number,end_reason FROM card_prs ORDER BY number')] == [
            (11, None), (12, 'superseded')]
        assert held() and c.execute('SELECT to_number FROM pr_links').fetchone()[0] == 13


def test_claimed_review(board):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review
    c, _ = board
    tid = _in_review(c)
    assert kb.claim_review_task(c, tid)
    post(c, tid, stamp(hold=True).replace('approve', 'reject'))
    c.execute('UPDATE task_comments SET created_at=? WHERE task_id=?', (int(time.time()) + 1, tid))
    assert rebuild('--open-cards', '--apply') == 0
    assert c.execute('SELECT 1 FROM pr_verdicts v JOIN review_cycles r ON r.id=v.cycle_id '
                     'WHERE r.closed_at IS NULL AND r.task_id=?', (tid,)).fetchone()


def _park(c, how):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    tid = _in_review(c, reviewer='reviewer-a')
    if how in ('dependency', 'demoted', 'unblocked'):
        kb.link_tasks(c, kb.create_task(c, title='parent', assignee='worker'), tid)
    if how == 'demoted':
        assert not kb.claim_review_task(c, tid)
    elif how == 'breaker':
        assert kb.claim_review_task(c, tid)
        assert kb._record_task_failure(c, tid, 'boom', outcome='crashed', failure_limit=1, release_claim=True, end_run=True)
    else:
        until = {'until': int(time.time()) + 3600} if how == 'deferred' else {}
        assert kb.block_task(c, tid, kind='needs_input' if how == 'unblocked' else how, reason='x', **until)
    if how == 'unblocked':
        assert kb.unblock_task(c, tid)
    return tid


@pytest.mark.parametrize('how,status', [('needs_input', 'blocked'), ('breaker', 'blocked'), ('deferred', 'scheduled'),
                                        ('dependency', 'todo'), ('demoted', 'todo'), ('unblocked', 'todo')])
def test_parked_review_is_seeded_and_goes_on(board, tmp_path, capsys, how, status):
    c, _ = board
    tid = _park(c, how)
    assert kb.get_task(c, tid).status == status
    assert not c.execute('SELECT 1 FROM review_cycles').fetchone()
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT implementer,reviewer FROM review_cycles')] == [('worker', 'reviewer-a')]
        assert [tuple(r) for r in c.execute('SELECT a.task_id,a.in_review FROM review_assignments a '
                                            'JOIN review_cycles r ON r.id=a.cycle_id')] == [(tid, 1)]
        out = capsys.readouterr().out
        assert 'unblock them first: 0' in out and '"<reason>"): 0' in out
    boards.switch(tmp_path / '.hermes', reviews='on')
    if status == 'todo':
        assert kb.request_sendback(c, tid, payload={'source': 'ci-red', 'reason': 'red', 'summary': 'x'})[0]
        assert kb.get_task(c, tid).assignee == 'worker'
    else:
        assert kb.unblock_task(c, tid)
        assert kb.get_task(c, tid).status == 'review'
        assert [tuple(r) for r in c.execute('SELECT implementer,reviewer,outcome FROM review_cycles')] == [
            ('worker', 'reviewer-a', None)]


RED = {'source': 'ci-red', 'reason': 'red', 'summary': 'x'}


def _behind_a_parent(c, tid):
    parent = kb.create_task(c, title='parent', assignee='worker')
    kb.link_tasks(c, parent, tid)
    return parent


@pytest.mark.parametrize('how', ['needs_input', 'demoted'])
@pytest.mark.parametrize('to,builder', [('ready', 'builder-b'), ('review', 'worker')])
def test_a_reopened_card_is_seeded_with_who_built_this_round(board, tmp_path, how, to, builder):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review, _review

    c, _ = board
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.complete_task(c, tid, summary='done')
    assert kb.reopen_task(c, tid, actor='apollo', reason='more', to_status=to)[0]
    if to == 'ready':
        assert kb.assign_task(c, tid, 'builder-b')
        assert kb.claim_task(c, tid)
        _review(c, tid, reviewer='reviewer-a')
    if how == 'demoted':
        _behind_a_parent(c, tid)
        assert not kb.claim_review_task(c, tid)
    else:
        assert kb.block_task(c, tid, kind=how, reason='x')
        _behind_a_parent(c, tid)
        assert kb.unblock_task(c, tid)
    assert kb.get_task(c, tid).status == 'todo'
    assert rebuild('--open-cards', '--apply') == 0
    assert [r[0] for r in c.execute('SELECT implementer FROM review_cycles')] == [builder]
    if to == 'ready':
        boards.switch(tmp_path / '.hermes', reviews='on')
        assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
        assert kb.get_task(c, tid).assignee == builder


@pytest.mark.parametrize('mode', ['off', 'on'])
def test_a_worker_named_during_a_scheduled_park_stands(board, tmp_path, mode):
    c, _ = board
    tid = _park(c, 'deferred')
    assert kb.assign_task(c, tid, 'builder-b')
    _behind_a_parent(c, tid)
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'todo'
    assert rebuild('--open-cards', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT implementer,reviewer FROM review_cycles')] == [('worker', 'reviewer-a')]
    boards.switch(tmp_path / '.hermes', reviews=mode)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'
    if mode == 'on':
        assert [tuple(r) for r in c.execute('SELECT reviewer,outcome FROM review_cycles')] == [('reviewer-a', 'changes_requested')]


def test_a_second_rebuild_follows_a_reviewer_change(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    tid = _in_review(c, reviewer='reviewer-a')
    assert rebuild('--open-cards', '--apply') == 0
    assert kb.assign_task(c, tid, 'reviewer-b')
    _behind_a_parent(c, tid)
    assert not kb.claim_review_task(c, tid)
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT implementer,reviewer FROM review_cycles')] == [('worker', 'reviewer-b')]
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'worker'


def test_a_worker_named_in_triage_stands(board, tmp_path):
    c, _ = board
    tid = _park(c, 'needs_input')
    assert kb.unblock_task(c, tid)
    assert kb.block_task(c, tid, kind='needs_input', reason='again')
    assert kb.get_task(c, tid).status == 'triage'
    assert kb.assign_task(c, tid, 'builder-b')
    _behind_a_parent(c, tid)
    assert kb.triage_resolve_task(c, tid, to='todo', actor='apollo', reason='go on')[0]
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


@pytest.mark.parametrize('pruned', [False, True])
def test_a_review_blocked_by_the_old_stall_handler_is_seeded_or_listed(board, tmp_path, capsys, pruned):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, working = board
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.assign_task(c, working, 'worker')
    for card, claim in ((tid, kb.claim_review_task), (working, kb.claim_task)):   # the second is no review
        assert claim(c, card)
        run = kb.get_task(c, card).current_run_id
        c.execute("UPDATE tasks SET status='blocked',block_kind='capability',claim_lock=NULL,current_run_id=NULL WHERE id=?", (card,))
        c.execute("UPDATE task_runs SET status='stalled',outcome='stalled',ended_at=1 WHERE id=?", (run,))
        kb._append_event(c, card, 'blocked', {'reason': 'worker progress stalled'}, run_id=run)
    if pruned:
        c.execute('DELETE FROM task_status_audit WHERE task_id=?', (tid,))
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        listed = f'unblock them first: 1 {tid}\n' if pruned else 'unblock them first: 0'
        assert listed in capsys.readouterr().out
        assert [r[0] for r in c.execute('SELECT task_id FROM review_cycles')] == ([] if pruned else [tid])
    if not pruned:
        boards.switch(tmp_path / '.hermes', reviews='on')
        assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
        assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
        assert kb.get_task(c, tid).assignee == 'worker'


@pytest.mark.parametrize('how', ['deferred', 'needs_input'])
def test_a_second_rebuild_ends_a_review_sent_back_since(board, tmp_path, how):
    c, _ = board
    tid = _park(c, how)
    assert rebuild('--open-cards', '--apply') == 0
    parent = _behind_a_parent(c, tid)
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'todo'
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT implementer,outcome FROM review_cycles')] == [('worker', 'changes_requested')]
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.complete_task(c, parent, summary='done')
    kb.recompute_ready(c)
    task = kb.get_task(c, tid)
    assert (task.status, task.assignee) == ('ready', 'worker')


def test_a_second_rebuild_seeds_the_round_parked_since(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import _review

    c, _ = board
    tid = _park(c, 'needs_input')
    assert rebuild('--open-cards', '--apply') == 0
    assert kb.unblock_task(c, tid)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.assign_task(c, tid, 'builder-b') and kb.claim_task(c, tid)
    _review(c, tid, reviewer='reviewer-a')
    assert kb.block_task(c, tid, kind='capability', reason='again')   # the same kind twice is a loop, for triage
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT implementer,outcome FROM review_cycles ORDER BY id')] == [
            ('worker', 'changes_requested'), ('builder-b', 'withdrawn')]
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


def test_reviews_the_records_cannot_place_are_listed(board, capsys):
    from tests.hermes_cli.test_kanban_records_reviews import _raw

    c, plain = board
    lost, unnamed = _park(c, 'needs_input'), kb.create_task(c, title='raw', assignee='someone')
    c.execute('DELETE FROM task_status_audit WHERE task_id=?', (lost,))   # as an old gc_status_audit left it
    _raw(c, unnamed, 'review')
    c.execute("DELETE FROM task_events WHERE task_id=?", (unnamed,))
    assert kb.block_task(c, plain, kind='needs_input', reason='x')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        out = capsys.readouterr().out
        assert f'unblock them first: 1 {lost}\n' in out and f'"<reason>"): 1 {unnamed}\n' in out
        assert [r[0] for r in c.execute('SELECT task_id FROM review_cycles')] == [unnamed]


def test_unproven_dashboard(board):
    c, tid = board
    kb.add_comment(c, tid, 'default', 'close-on: manual: pending', unproven_author=True)
    assert rebuild('--apply') == 0
    assert not c.execute('SELECT * FROM close_conditions').fetchall()


def test_hold_occurrences(board):
    c, tid = board
    for at, body in enumerate([stamp(hold=True), stamp(release=True), stamp(hold=True)], 10):
        post(c, tid, body)
        c.execute('UPDATE task_comments SET created_at=? WHERE id=last_insert_rowid()', (at,))
    state._holds(c, tid, stamp(hold=True), 'apollo', 'operator', None)
    c.execute('UPDATE pr_holds SET set_at=12')
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT set_at,lifted_head FROM pr_holds ORDER BY set_at')] == [
            (10, A), (12, None)]


def test_restore_release_before_newer_hold(board):
    from hermes_cli.kanban_records_rebuild import restored
    c, tid = board
    state._holds(c, tid, stamp(hold=True), 'apollo', 'operator', None)
    post(c, tid, stamp(release=True))
    restored(c, c.execute('SELECT max(id) FROM task_comments').fetchone()[0])
    assert held()


def test_restore_new_gate(board):
    from hermes_cli.kanban_records_rebuild import restored
    c, tid = board
    c.execute("INSERT INTO close_conditions(task_id,kind,state,set_by,proof,set_at) "
              "VALUES(?,'merge','open','apollo','operator',1)", (tid,))
    post(c, tid, 'close-on: manual: sign-off pending')
    restored(c, c.execute('SELECT max(id) FROM task_comments').fetchone()[0])
    assert c.execute('SELECT kind FROM close_conditions').fetchone()[0] == 'manual'


def test_named_without_default(tmp_path, monkeypatch):
    boards.isolate(tmp_path, monkeypatch)
    kb.create_board('other')
    with kb.connect_closing(board='other') as c:
        tid = kb.create_task(c, title='other', board='other')
        post(c, tid, stamp(hold=True))
        args = ('--board', 'other', 'records', 'rebuild')
        assert not kb.kanban_db_path(board='default').exists()
        assert _cli(*args) == _cli(*args, '--apply') == 0
        assert c.execute('SELECT held_head FROM pr_holds').fetchone()[0] == A
        assert not kb.kanban_db_path(board='default').exists()


# --- the GitHub lookups: pace, retry, resume, --since -------------------------------------------------

class GitHub:
    """The stub lookup: ``answer(number)`` gives the state, None for a failed lookup."""

    def __init__(self, monkeypatch, answer=lambda number: 'MERGED'):
        self.asked, self.answer = [], answer
        monkeypatch.setattr(kanban_open_pr, 'query_pr_state', self.query)

    def query(self, repo, number):
        self.asked.append(number)
        state = self.answer(number)
        return state and {'state': state, **({'merged_at': '1970-01-01T00:00:09Z'} if state == 'MERGED' else {})}


def owned(c, numbers, status='done', closed=None):
    """One card per PR number, each with a run that handed that PR back."""
    out = []
    for number in numbers:
        tid = kb.create_task(c, title=f'card {number}')
        c.execute("INSERT INTO task_runs(task_id,profile,status,started_at,metadata) VALUES(?,'builder','done',1,?)",
                  (tid, json.dumps({'own_prs': [f'{PR[:-2]}{number}']})))
        c.execute('UPDATE tasks SET status=?,completed_at=? WHERE id=?', (status, closed, tid))
        out.append(tid)
    return out


def recorded(c):
    return sorted(r[0] for r in c.execute('SELECT number FROM card_prs'))


@pytest.fixture
def quick(monkeypatch):
    from hermes_cli import kanban_records_rebuild as records
    monkeypatch.setattr(records, '_BACKOFF_S', 0.001)


def test_lookups_keep_to_the_rate(board, monkeypatch):
    c, _ = board
    owned(c, range(20, 31))
    github = GitHub(monkeypatch)
    begun = time.monotonic()
    assert rebuild('--apply', '--rate', '600') == 0
    assert time.monotonic() - begun >= 1.0 and len(github.asked) == 11   # ten gaps of 0.1 s


@pytest.mark.parametrize('rate', ['0', '-1', 'nan', 'inf', 'fast'])
def test_rate_must_be_positive(board, rate):
    with pytest.raises(SystemExit):
        rebuild('--rate', rate)


def test_failed_lookup_is_retried(board, monkeypatch, quick, capsys):
    c, _ = board
    owned(c, range(20, 25))
    github = GitHub(monkeypatch, lambda n: None if n == 22 and github.asked.count(22) < 3 else 'MERGED')
    assert rebuild('--apply', '--rate', '60000') == 0
    assert 'asked 5, reused 0, failed 0, not reached 0 (7 requests' in capsys.readouterr().out
    assert recorded(c) == [20, 21, 22, 23, 24]


def test_unanswered_pr_writes_nothing_and_the_next_run_asks_only_for_it(board, monkeypatch, quick, capsys):
    c, _ = board
    owned(c, range(20, 25))
    github = GitHub(monkeypatch, lambda n: None if n == 22 else 'MERGED')
    assert rebuild('--apply', '--rate', '60000') == 1
    said = capsys.readouterr()
    assert 'asked 5, reused 0, failed 1, not reached 0' in said.out and '#22' in said.err
    assert not recorded(c)
    github.asked, github.answer = [], lambda n: 'MERGED'
    assert rebuild('--apply', '--rate', '60000') == 0
    assert github.asked == [22] and recorded(c) == [20, 21, 22, 23, 24]
    assert 'asked 1, reused 4, failed 0' in capsys.readouterr().out


def test_outage_stops_asking(board, monkeypatch, quick, capsys):
    c, _ = board
    owned(c, range(20, 80))
    github = GitHub(monkeypatch, lambda n: None)
    assert rebuild('--rate', '60000') == 1
    assert 8 <= len(github.asked) < 60
    assert 'reused 0' in capsys.readouterr().out


def test_interrupted_run_on_a_copy_resumes(board, tmp_path, monkeypatch, capsys):
    c, _ = board
    owned(c, range(20, 40))
    path = tmp_path / 'copy.db'
    with closing(sqlite3.connect(path)) as copy:
        c.backup(copy)

    def stop(number):
        if number == 30:
            raise KeyboardInterrupt
        return 'MERGED'

    github = GitHub(monkeypatch, stop)
    args = ('--into', str(path), '--apply', '--rate', '6000')
    assert rebuild(*args) == 130
    kept = tmp_path / 'copy.db.pr-lookups.jsonl'
    answered = {json.loads(line)['number'] for line in kept.read_text().splitlines()}
    assert answered and 30 not in answered
    with kept.open('a') as file:
        file.write('{"repo": "ang-ventures/hermes-agent", "num')   # killed inside a write
    capsys.readouterr()
    github.asked, github.answer = [], lambda n: 'MERGED'
    assert rebuild(*args) == 0
    assert set(github.asked) == set(range(20, 40)) - answered and len(github.asked) == 20 - len(answered)
    assert f'asked {20 - len(answered)}, reused {len(answered)}, failed 0' in capsys.readouterr().out
    with closing(sqlite3.connect(path)) as copy:
        assert recorded(copy) == list(range(20, 40))
        copy.execute('DELETE FROM card_prs')
        copy.commit()
    github.asked = []
    assert rebuild(*args) == 0 and not github.asked


def test_old_answer_is_reused_only_for_a_merged_pr(board, monkeypatch):
    c, _ = board
    owned(c, [20, 21])
    old = [dict(repo='ang-ventures/hermes-agent', number=n, state=state, merged_at='1970-01-01T00:00:09Z', at=1) for n, state in ((20, 'MERGED'), (21, 'OPEN'))]
    path = kb.kanban_db_path()
    path.with_name(path.name + '.pr-lookups.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in old))
    github = GitHub(monkeypatch)
    assert rebuild('--apply') == 0
    assert github.asked == [21]


def test_pr_merged_after_its_answer_was_kept_is_recorded_as_merged(board, monkeypatch):
    c, _ = board
    owned(c, [20, 21])
    github = GitHub(monkeypatch, lambda n: 'OPEN' if n == 20 else 'MERGED')
    assert rebuild('--rate', '6000') == 0   # the preview keeps OPEN for #20
    github.asked, github.answer = [], lambda n: 'MERGED'
    assert rebuild('--apply', '--rate', '6000') == 0
    assert github.asked == [20]
    assert [r[0] for r in c.execute('SELECT end_reason FROM card_prs')] == ['merged', 'merged']


def test_pr_merged_during_the_lookups_is_recorded_as_merged(board, monkeypatch):
    c, _ = board
    owned(c, [20, 21])
    github = GitHub(monkeypatch, lambda n: 'OPEN' if n == 20 and 21 not in github.asked else 'MERGED')
    assert rebuild('--apply', '--rate', '600') == 0
    assert github.asked == [20, 21, 20]
    assert [r[0] for r in c.execute('SELECT end_reason FROM card_prs')] == ['merged', 'merged']


def test_pr_handed_back_during_the_lookups_is_asked_too(board, monkeypatch):
    c, _ = board
    owned(c, [20])
    late = []

    def answer(number):
        if not late:
            late.append(number)
            with kb.connect_closing() as other:
                owned(other, [21])
        return 'MERGED'

    github = GitHub(monkeypatch, answer)
    assert rebuild('--apply', '--rate', '6000') == 0
    assert github.asked == recorded(c) == [20, 21]


def test_since_takes_open_cards_and_cards_closed_from_that_date(board, monkeypatch):
    c, _ = board
    day = 1797321600   # 2026-12-15T08:00:00Z
    owned(c, [20], closed=day - 1)
    owned(c, [21], closed=day)
    owned(c, [22], status='archived', closed=day - 1)
    late, early = owned(c, [23, 24], status='archived')   # archived without ever being done
    for tid, at in ((late, day + 5), (early, day - 5)):
        c.execute("UPDATE task_status_audit SET changed_at=? WHERE task_id=? AND new_status='archived'", (at, tid))
    owned(c, [25], status='ready')
    for tid, in c.execute("SELECT id FROM tasks WHERE title LIKE 'card %'").fetchall():
        post(c, tid, 'OPERATOR OVERRIDE: round cap')
    github = GitHub(monkeypatch)
    assert rebuild('--apply', '--since', '2026-12-15T08:00:00+00:00', '--rate', '6000') == 0
    assert sorted(github.asked) == recorded(c) == [21, 23, 25]
    assert c.execute('SELECT count(*) FROM decisions').fetchone()[0] == 3


@pytest.mark.parametrize('args', [('--since', 'last week'), ('--since', '2026-12-15', '--open-cards')])
def test_since_refuses(board, args):
    with pytest.raises(SystemExit):
        rebuild(*args)


def test_rebuild_keeps_an_operator_release_beside_a_grant_release(board):
    from tests.hermes_cli import test_kanban_sign_grants as grants

    c, tid = board
    (kb.kanban_home() / 'config.yaml').write_text("kanban: {sign_grants: 'on'}\n")
    post(c, tid, stamp(hold=True))
    gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
    grants._child_comment(tid, stamp(release=True), gid)
    assert rebuild('--apply') == 0
    assert not held()
    post(c, tid, stamp(B, release=True))
    assert rebuild('--apply') == 0
    assert grants.ksg.revoke(c, gid) == 1
    assert held(A) and not held(B, carried=A)


@pytest.mark.parametrize('column', [True, False])
def test_rebuild_keeps_a_release_the_comments_do_not_show(board, column):
    """ae852edd3d62: the replayed heads replaced the saved ones. Without the column, only lifted_* has the release."""
    from tests.hermes_cli import test_kanban_sign_grants as grants

    c, tid = board
    (kb.kanban_home() / 'config.yaml').write_text("kanban: {sign_grants: 'on'}\n")
    post(c, tid, stamp(hold=True))
    gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
    grants._child_comment(tid, stamp(release=True), gid)
    assert rebuild('--apply') == 0
    if column:
        c.execute('UPDATE pr_holds SET operator_heads=?', (B,))
    else:
        c.execute("UPDATE pr_holds SET lifted_by='apollo',lifted_head=?,operator_heads=NULL", (B,))
    assert rebuild('--apply') == 0
    assert not held()
    assert grants.ksg.revoke(c, gid) == 1
    assert held(A) and not held(B, carried=A)


@pytest.mark.parametrize('role, claim, linked', [
    ('review', None, False), ('implement', None, True), (None, None, False), (None, {'lock': 'x'}, True), (None, {'source_status': 'review'}, False)])
def test_rebuild_links_need_proof_that_the_run_implemented(board, role, claim, linked):
    """ae2886634d3f: event GC removes the claim of an old closed card and leaves its comments and runs.
    A builder's claim names no source_status (kanban_db._claim_and_open_run); every review claim does."""
    c, tid = board
    run = c.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at,role) VALUES(?,'done',5,6,?)",
                    (tid, role)).lastrowid
    if claim:
        c.execute("INSERT INTO task_events(task_id,run_id,kind,payload,created_at) VALUES(?,?,'claimed',?,5)",
                  (tid, run, json.dumps(claim)))
    c.execute('INSERT INTO task_comments(task_id,body,author,created_at,run_id) VALUES(?,?,?,10,?)',
              (tid, 'lands-after: ANG-Ventures/hermes-agent#21', 'worker', run))
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) VALUES(?,'ang-ventures/hermes-agent',11,"
              "'implements','opened',5)", (tid,))
    assert rebuild('--apply') == 0
    assert bool(c.execute('SELECT 1 FROM pr_links').fetchall()) is linked


def _old_copy(c, path):
    with closing(sqlite3.connect(path)) as dest:
        c.backup(dest)
        dest.execute('ALTER TABLE pr_holds DROP COLUMN operator_heads')
        dest.commit()
    return path


def test_snapshot_without_the_new_column_is_rebuilt_and_replayed(board, tmp_path, monkeypatch):
    """c4c715594197: neither path opens the copy with the board migration."""
    c, tid = board
    snapshot, target = _old_copy(c, tmp_path / 'snapshot'), tmp_path / 'target'
    entry = dict(ts=42, task_id=tid, kind='comment_body',
                 payload=dict(author='apollo', actor_proof='gateway', body='merge-hold: wait'))
    monkeypatch.setattr(kanban_journal, 'read_entries', lambda board: [entry])
    assert kanban_journal_replay.replay_into(None, snapshot, target, since=0).comment_record_failures == 0
    post(c, tid, 'merge-hold: wait')
    copy = _old_copy(c, tmp_path / 'copy.db')
    assert rebuild('--into', str(copy), '--apply') == 0
    for path in (target, copy):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute('SELECT reason FROM pr_holds').fetchall() == [('wait',)]
    with closing(sqlite3.connect(snapshot)) as db:
        assert 'operator_heads' not in [r[1] for r in db.execute('PRAGMA table_info(pr_holds)')]


# --- before records.prs leaves off ---------------------------------------------------------------------

OLD = PR[:-2] + '12'


def ran(c, tid, at=1, **metadata):
    c.execute("INSERT INTO task_runs(task_id,profile,status,started_at,ended_at,metadata) VALUES(?,'builder','done',?,?,?)",
              (tid, at, at + 1, json.dumps(metadata)))


def event(c, tid, kind, at, **payload):
    return c.execute('INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,?,?,?)',
                     (tid, kind, json.dumps(payload), at)).lastrowid


def links(c):
    return [tuple(r) for r in c.execute('SELECT number,role,source,end_reason FROM card_prs ORDER BY id')]


def linked(c, tid, number, *, role='implements', source='handback', at=1):
    c.execute('INSERT INTO card_prs(task_id,repo,number,role,source,created_at) '
              "VALUES(?,'ang-ventures/hermes-agent',?,?,?,?)", (tid, number, role, source, at))


def test_a_parked_pr_is_ended_although_the_card_has_a_row_for_it(board, monkeypatch):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 12)
    event(c, tid, 'routed_pr_superseded', 5, targets=[dict(closed=OLD, successor=PR)])
    ran(c, tid, own_prs=[PR])
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert links(c) == [(12, 'implements', 'handback', 'superseded'), (11, 'implements', 'rebuilt', None)]
    assert rebuild('--undo', '--apply') == 0
    assert links(c) == [(12, 'implements', 'handback', None)]


def test_a_link_set_by_hand_after_the_park_stands(board):
    c, tid = board
    event(c, tid, 'routed_pr_superseded', 5, targets=[dict(closed=OLD, successor=PR)])
    linked(c, tid, 12, source='verb', at=1)   # an older row, corrected in place
    event(c, tid, 'card_pr_linked', 6, pr='ang-ventures/hermes-agent#12', role='implements')
    event(c, tid, 'routed_pr_superseded', 7, targets=[dict(closed=PR[:-2] + '13', successor=PR)])
    assert rebuild('--apply') == 0
    assert links(c) == [(12, 'implements', 'verb', None)]


@pytest.mark.parametrize('told', ['events', 'times', 'same second'])
def test_a_verdict_is_bound_to_the_review_it_was_posted_in(board, told):
    c, tid = board
    c.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
    c.execute('UPDATE task_status_audit SET changed_at=20')
    c.execute('DELETE FROM task_events')
    said, at = 'review_coverage: ' + json.dumps(dict(pr=PR, verdict='reject')), {'same second': 20}.get(told, 11)

    def comment(when):
        cid = c.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES(?,'argus',?,?)",
                        (tid, said, when)).lastrowid
        if told == 'events':
            event(c, tid, 'commented', when, comment_id=cid)
    event(c, tid, 'review_requested', 10)
    comment(at)
    event(c, tid, 'changes_requested', 12)
    event(c, tid, 'review_requested', 20)
    comment(21)
    assert rebuild('--open-cards', '--apply') == 0
    cycle, opened = c.execute('SELECT id,opened_at FROM review_cycles').fetchone()
    assert opened == 20
    assert [r[0] for r in c.execute('SELECT cycle_id FROM pr_verdicts ORDER BY id')] == [None, cycle]


def test_other_writers_get_the_lock_between_batches_and_a_cut_run_goes_on(board, monkeypatch, capsys):
    from hermes_cli import kanban_records_rebuild as records
    c, _ = board
    ids = owned(c, range(20, 30))
    for tid in ids[:3]:
        post(c, tid, 'CHANGES REQUESTED')
    monkeypatch.setattr(records, '_BATCH_S', 0)
    monkeypatch.setattr(records, '_PAUSE_S', 0)
    got = []
    with closing(sqlite3.connect(kb.kanban_db_path(), timeout=0)) as other:
        def sleep(_):
            with other:
                other.execute("UPDATE tasks SET title='written meanwhile' WHERE id=?", (ids[len(got) % 10],))
            got.append(1)
            if len(got) == 5:
                raise KeyboardInterrupt
        monkeypatch.setattr(records.time, 'sleep', sleep)
        assert rebuild('--apply', '--rate', '1e9') == 130
        assert 'part of the records written' in capsys.readouterr().err
        assert 0 < len(recorded(c)) < 10
        assert rebuild('--apply', '--rate', '1e9') == 0
        assert recorded(c) == list(range(20, 30)) and len(got) > 20
        assert c.execute('SELECT count(*) FROM pr_verdicts').fetchone()[0] == 3
        capsys.readouterr()
        assert rebuild('--apply') == 0
    assert capsys.readouterr().out.count('(+0)') == 8


def test_undo_takes_back_the_rebuild_and_nothing_else(board):
    c, tid = board
    kept = kb.create_task(c, title='in review by now')
    linked(c, kept, 30)
    linked(c, tid, 11, role='works_on', source='stamp', at=3)
    ran(c, tid, own_prs=[PR])
    post(c, tid, 'CHANGES REQUESTED\nmerge-hold: wait\nOPERATOR OVERRIDE: round cap\nclose-on: merged')
    c.execute("UPDATE tasks SET status='review'")
    c.execute('DELETE FROM review_cycles')   # as on a board whose switch was off
    tables = ('card_prs', 'review_cycles', 'review_assignments', 'pr_verdicts', 'decisions', 'close_conditions', 'pr_holds', 'pr_links')

    def rows():
        return {t: [tuple(r) for r in c.execute(f'SELECT * FROM {t} ORDER BY 1')] for t in tables}
    before = rows()
    assert rebuild('--apply') == 0
    assert all(len(rows()[t]) > len(before[t]) for t in ('review_cycles', 'pr_verdicts', 'pr_holds'))
    after = rows()
    assert rebuild('--undo') == 0 and rows() == after   # a preview
    assert rebuild('--undo', '--apply') == 0
    assert rows() == before
    assert rebuild('--apply') == 0
    cycle = c.execute('SELECT id FROM review_cycles WHERE task_id=?', (kept,)).fetchone()[0]
    c.execute("UPDATE review_cycles SET closed_at=9,outcome='approved' WHERE id=?", (cycle,))
    assert rebuild('--undo', '--apply') == 0
    assert [r[0] for r in c.execute('SELECT id FROM review_cycles')] == [cycle]   # live work ended it


@pytest.mark.parametrize('live,after', [
    ('corrected', [(11, 'works_on', 'stamp', 'reassigned'), (11, 'works_on', 'verb', None)]),
    ('in place', [(11, 'works_on', 'verb', None)]),
    ('superseded', [(11, 'works_on', 'stamp', 'superseded')])])
def test_undo_keeps_what_live_work_did_to_a_row_it_changed(board, monkeypatch, live, after):
    from hermes_cli import kanban_records_prs as prs
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 11, role='works_on', source='stamp')
    ran(c, tid, own_prs=[PR])
    assert rebuild('--apply') == 0
    assert links(c) == [(11, 'implements', 'rebuilt', None)]
    if live == 'corrected':
        prs._correct(c, tid, kanban_open_pr.extract_pr_refs(PR)[0], 'works_on', '', 'apollo', 'operator', 7)
    elif live == 'in place':
        c.execute("UPDATE card_prs SET role='works_on',source='verb',run_id=7")
    else:
        boards.switch(kb.kanban_home(), prs='on')
        prs.record_handback(c, tid, {'own_prs': [OLD]}, run_id=None, superseded=[PR])
        c.execute('DELETE FROM card_prs WHERE number=12')
    assert rebuild('--undo', '--apply') == 0
    assert links(c) == after


def test_undo_gives_back_a_helper_of_the_pr_another_card_was_parked_from(board, monkeypatch):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    helper = kb.create_task(c, title='helper')
    linked(c, tid, 12)
    linked(c, helper, 12, role='works_on', source='stamp')
    event(c, tid, 'routed_pr_superseded', 5, targets=[dict(closed=OLD, successor=PR)])
    ran(c, helper, own_prs=[OLD])
    before = [tuple(r) for r in c.execute('SELECT * FROM card_prs')]
    assert rebuild('--apply') == 0
    assert links(c) == [(12, 'implements', 'handback', 'superseded'), (12, 'implements', 'rebuilt', None)]
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT * FROM card_prs')] == before


def test_undo_refuses_a_copy(board, tmp_path, capsys):
    c, _ = board
    path = tmp_path / 'copy.db'
    with closing(sqlite3.connect(path)) as copy:
        c.backup(copy)
    assert rebuild('--into', str(path), '--undo', '--apply') == 1
    assert 'make a new copy' in capsys.readouterr().err


def test_undo_takes_back_only_the_links_of_its_board(board, capsys):
    c, tid = board
    kb.create_board('other')
    post(c, tid, f'lands-after: {PR} {OLD}')
    with kb.connect_closing(board='other') as other:
        post(other, kb.create_task(other, title='other', board='other'), f'lands-after: {PR} ANG-Ventures/hermes-agent#17')
    on_other = ('--board', 'other', 'records', 'rebuild')

    def targets():
        return [r[0] for r in c.execute('SELECT to_number FROM pr_links ORDER BY to_number')]
    assert rebuild('--apply') == _cli(*on_other, '--apply') == 0 and targets() == [12, 17]
    for args in (('--undo',), ('--undo', '--apply')):
        capsys.readouterr()
        assert _cli(*on_other, *args) == 0
        assert 'pr_links: 2 -> 1' in capsys.readouterr().out
        assert targets() == ([12] if '--apply' in args else [12, 17])
    assert _cli(*on_other, '--apply') == 0 and targets() == [12, 17]
    assert rebuild('--undo', '--apply') == 0 and targets() == [17]


def test_a_review_that_ended_while_the_switch_was_off_makes_room_for_the_next(board):
    from tests.hermes_cli import test_kanban_records_reviews as reviews
    c, _ = board
    boards.switch(kb.kanban_home(), reviews='on')
    tid = reviews._in_review(c)
    boards.switch(kb.kanban_home(), reviews='off')
    stale = c.execute('SELECT id FROM review_cycles WHERE closed_at IS NULL').fetchone()[0]
    ok, why = kb.request_changes(c, tid, reason='fix', claimer='default', coverage=json.dumps(reviews.LENSES))
    assert ok, why
    assert kb.request_review(c, tid, summary='again')
    kb.add_comment(c, tid, 'argus', 'review_coverage: ' + json.dumps(dict(pr=PR, verdict='reject')))
    for _ in range(2):
        assert rebuild('--apply') == 0
        cycles = [tuple(r) for r in c.execute('SELECT id,outcome FROM review_cycles ORDER BY id')]
        assert cycles[0] == (stale, 'changes_requested') and cycles[1][1] is None and len(cycles) == 2
        assert [r[0] for r in c.execute('SELECT cycle_id FROM pr_verdicts WHERE event_id IS NULL ORDER BY id')][-1] == cycles[1][0]


def test_a_pr_handed_back_after_the_lookups_writes_nothing(board, monkeypatch, capsys):
    from hermes_cli import kanban_records_rebuild as records
    c, tid = board
    ran(c, tid, own_prs=[OLD])
    lookups = records._states

    def late(*args):
        states = lookups(*args)
        ran(c, tid, own_prs=[PR])
        return states
    monkeypatch.setattr(records, '_states', late)
    monkeypatch.setattr(records, '_BATCH_S', 0)
    assert rebuild('--apply') == 1 and not links(c)
    assert '#11 handed back since' in capsys.readouterr().err


@pytest.mark.parametrize('metadata,numbers', [
    ({'pr_url': PR}, [11]), ({'pr': PR, 'own_prs': []}, []), ({'pr_url': 'nousresearch/hermes-agent#11'}, []),
    ({'own_prs': [PR], 'survivor': {'refs': [{'pr': OLD}]}}, [11, 12]),
    ({'superseded_by': OLD, 'survivor': {'refs': [{'pr': OLD}]}}, []),
    ({'auto_routed_open_prs': [PR]}, [])])
def test_a_closed_card_gets_the_prs_its_hand_back_named(board, metadata, numbers):
    c, tid = board
    ran(c, tid, **metadata)
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    assert rebuild('--apply') == 0
    assert recorded(c) == numbers


@pytest.mark.parametrize('name', [None, 'other'])
def test_a_restored_named_board_lists_its_links(board, tmp_path, monkeypatch, name):
    c, tid = board
    snapshot, target = tmp_path / 'snapshot', tmp_path / 'target'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
    line = f'lands-after: {PR} {OLD}'
    entry = dict(ts=42, task_id=tid, kind='comment_body', payload=dict(author='apollo', actor_proof='gateway',
                                                                       body=line + '\nclose-on: merged'))
    monkeypatch.setattr(kanban_journal, 'read_entries', lambda board: [entry])
    result = kanban_journal_replay.replay_into(name, snapshot, target, since=0)
    with closing(sqlite3.connect(target)) as db:
        assert len(db.execute('SELECT * FROM pr_links').fetchall()) == (0 if name else 1)
        assert db.execute('SELECT kind FROM close_conditions').fetchall() == [('merge',)]
    assert result.as_dict()['links_not_restored'] == ([(tid, line)] if name else [])
    assert (line in str(result)) == bool(name)


def test_undo_keeps_a_base_declared_on_a_rebuilt_row(board, monkeypatch):
    from hermes_cli import kanban_records_prs as prs
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    ran(c, tid, own_prs=[PR])
    assert rebuild('--apply') == 0
    run = c.execute('SELECT run_id FROM card_prs').fetchone()[0]
    prs._correct(c, tid, kanban_open_pr.extract_pr_refs(PR)[0], 'implements', 'staging', 'apollo', 'operator', None)
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT role,source,base_ref,run_id FROM card_prs')] == [
        ('implements', 'verb', 'staging', run)]


@pytest.mark.parametrize('rebuilt', [False, True])
def test_undo_keeps_what_a_journal_restore_put_back(board, rebuilt):
    from hermes_cli.kanban_records_rebuild import restored
    c, tid = board
    post(c, tid, stamp(hold=True) + '\nmerge-hold: wait\nCHANGES REQUESTED\nOPERATOR OVERRIDE: round cap\nclose-on: merged')
    restored(c, c.execute('SELECT max(id) FROM task_comments').fetchone()[0])
    tables = ('card_prs', 'pr_holds', 'pr_verdicts', 'decisions', 'close_conditions')

    def rows():
        # ``seq`` counts the writes of a close condition, also those that change nothing.
        return {t: [{**dict(r), 'seq': 0} for r in c.execute(f'SELECT * FROM {t} ORDER BY 1')] for t in tables}
    before = rows()
    assert all(before.values())
    if rebuilt:
        post(c, tid, 'CHANGES REQUESTED\nOPERATOR OVERRIDE: round cap')
        assert rebuild('--apply') == 0
        assert len(rows()['decisions']) == 2
    assert rebuild('--undo', '--apply') == 0
    assert rows() == before


def test_a_pr_the_card_was_parked_back_onto_gets_an_active_row_again(board, monkeypatch):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    ran(c, tid, own_prs=[OLD])
    ran(c, tid, at=5, own_prs=[PR])
    event(c, tid, 'routed_pr_superseded', 5, targets=[dict(closed=OLD, successor=PR)])
    assert rebuild('--apply') == 0
    first = [(12, 'implements', 'rebuilt', 'superseded'), (11, 'implements', 'rebuilt', None)]
    assert links(c) == first
    event(c, tid, 'routed_pr_superseded', 9, targets=[dict(closed=PR, successor=OLD)])
    ran(c, tid, at=9, own_prs=[OLD])
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert links(c) == [first[0], (11, 'implements', 'rebuilt', 'superseded'), (12, 'implements', 'rebuilt', None)]


@pytest.mark.parametrize('assigned', [False, True])
def test_undo_takes_back_a_parked_review_and_its_stamp(board, tmp_path, assigned):
    c, _ = board
    tid = _park(c, 'needs_input')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
    if assigned:
        boards.switch(tmp_path / '.hermes', reviews='on')
        assert kb.assign_task(c, tid, 'reviewer-b')
    assert rebuild('--undo', '--apply') == 0
    left = [c.execute(f'SELECT count(*) FROM {table}').fetchone()[0] for table in ('review_cycles', 'review_assignments')]
    assert left == ([1, 1] if assigned else [0, 0])   # live work has used it


def test_undo_gives_a_stamp_back_its_older_state(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')

    def rows():
        return [[tuple(r) for r in c.execute(f'SELECT * FROM {table}')] for table in ('review_assignments', 'review_cycles')]
    live = rows()
    boards.switch(tmp_path / '.hermes', reviews='off')
    assert kb.assign_task(c, tid, 'reviewer-b')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert all(now != was for now, was in zip(rows(), live))
    assert rebuild('--undo', '--apply') == 0
    assert rows() == live


def test_undo_leaves_a_reviewer_named_since(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    boards.switch(tmp_path / '.hermes', reviews='off')
    assert kb.assign_task(c, tid, 'reviewer-b')
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.assign_task(c, tid, 'reviewer-c')
    assert rebuild('--undo', '--apply') == 0
    assert [r[0] for r in c.execute('SELECT reviewer FROM review_cycles')] == ['reviewer-c']


@pytest.mark.parametrize('left', ['moved', 'invalidated'])
def test_a_done_card_back_at_work_with_no_reopen_is_seeded_with_who_built_this_round(board, tmp_path, left):
    from hermes_cli.kanban_status_move import _set_status_direct
    from tests.hermes_cli.test_kanban_records_reviews import _in_review, _review

    c, parent = board
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.complete_task(c, tid, summary='done')
    if left == 'invalidated':
        kb.link_tasks(c, parent, tid)
        with kb.write_txn(c):
            assert kb.invalidate_descendants_for_parent_reopen(c, parent, author='apollo')['invalidated']
        kb.unlink_tasks(c, parent, tid)
        kb.recompute_ready(c)
    else:
        assert _set_status_direct(c, tid, 'ready')
    assert kb.assign_task(c, tid, 'builder-b') and kb.claim_task(c, tid)
    _review(c, tid, reviewer='reviewer-a')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT implementer,outcome FROM review_cycles')] == [('builder-b', None)]
        assert not c.execute('SELECT 1 FROM pr_verdicts').fetchone()
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


@pytest.mark.parametrize('seeded', ['off', 'on'])   # by a rebuild, or by live work
def test_a_parked_review_that_woke_unrecorded_goes_on_with_its_cycle(board, tmp_path, seeded):
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews=seeded)
    tid = _park(c, 'needs_input')
    boards.switch(tmp_path / '.hermes', reviews='off')

    def cycles():
        return [tuple(r) for r in c.execute('SELECT id,implementer,reviewer,outcome FROM review_cycles')]
    before = cycles()
    assert rebuild('--open-cards', '--apply') == 0
    (row,) = cycles()
    assert row[1:] == ('worker', 'reviewer-a', 'withdrawn')
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert cycles() == [(*row[:3], None)]
    assert rebuild('--undo', '--apply') == 0
    assert cycles() == before


def test_undo_leaves_a_review_that_live_work_resumed(board, tmp_path):
    c, _ = board
    tid = _park(c, 'needs_input')
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
    assert rebuild('--undo', '--apply') == 0
    assert c.execute('SELECT 1 FROM review_assignments WHERE task_id=?', (tid,)).fetchone()
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'worker'


@pytest.mark.parametrize('seeded', [False, True])   # the cycle is the first rebuild's own, or live work's
def test_undo_after_two_rebuilds_leaves_the_reviewer_named_between_them(board, tmp_path, seeded):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    boards.switch(home, reviews='off' if seeded else 'on')
    tid = _in_review(c, reviewer='reviewer-a')
    for unrecorded, live in (('reviewer-b', 'reviewer-c'), ('reviewer-d', None)):
        boards.switch(home, reviews='off')
        assert kb.assign_task(c, tid, unrecorded)
        assert rebuild('--open-cards', '--apply') == 0
        assert [r[0] for r in c.execute('SELECT reviewer FROM review_cycles')] == [unrecorded]
        if live:
            boards.switch(home, reviews='on')
            assert kb.assign_task(c, tid, live)
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT reviewer,outcome FROM review_cycles')] == [('reviewer-c', None)]


def test_undo_after_a_live_end_gives_back_the_reviewer_of_before_both_rebuilds(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    boards.switch(home, reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    boards.switch(home, reviews='off')
    assert kb.assign_task(c, tid, 'reviewer-b')
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(home, reviews='on')
    assert kb.block_task(c, tid, kind='needs_input', reason='x')   # live work ends it, and names nobody
    boards.switch(home, reviews='off')
    assert kb.unblock_task(c, tid)
    assert rebuild('--open-cards', '--apply') == 0
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT reviewer,outcome FROM review_cycles')] == [('reviewer-a', 'withdrawn')]


@pytest.mark.parametrize('again', [False, True])
@pytest.mark.parametrize('posted', ['live', 'unrecorded'])
def test_undo_leaves_a_reopened_review_that_got_a_live_verdict(board, tmp_path, posted, again):
    from tests.hermes_cli.test_kanban_records_reviews import NO, _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    boards.switch(home, reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    boards.switch(home, reviews='off')
    assert kb.unblock_task(c, tid)
    assert rebuild('--open-cards', '--apply') == 0

    def outcomes():
        return [r[0] for r in c.execute('SELECT outcome FROM review_cycles')]
    assert outcomes() == [None]
    boards.switch(home, reviews='on' if posted == 'live' else 'off')
    kb.add_comment(c, tid, 'worker', NO)
    boards.switch(home, reviews='off')
    if again or posted == 'unrecorded':
        if again:
            assert kb.assign_task(c, tid, 'reviewer-b')
        assert rebuild('--open-cards', '--apply') == 0
    assert c.execute("SELECT count(*) FROM pr_verdicts WHERE verdict='changes_requested'").fetchone()[0] == 1
    stamp = [tuple(r) for r in c.execute('SELECT * FROM review_assignments')]
    assert rebuild('--undo', '--apply') == 0
    assert outcomes() == [None if posted == 'live' else 'withdrawn']   # a verdict only a rebuild wrote is no live work
    if posted == 'live' and not again:
        assert [tuple(r) for r in c.execute('SELECT * FROM review_assignments')] == stamp


@pytest.mark.parametrize('to,builder', [('done', 'builder-b'), ('todo', 'worker')])
def test_a_review_resolved_in_triage_is_seeded_with_who_built_this_round(board, tmp_path, to, builder):
    from hermes_cli.kanban_status_move import _set_status_direct
    from tests.hermes_cli.test_kanban_records_reviews import _in_review, _review

    c, _ = board
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    assert kb.unblock_task(c, tid)
    assert kb.block_task(c, tid, kind='needs_input', reason='x') and kb.get_task(c, tid).status == 'triage'
    if to == 'todo':
        _behind_a_parent(c, tid)
    assert kb.triage_resolve_task(c, tid, to=to, actor='apollo', reason='go on')[0]
    if to == 'done':
        assert _set_status_direct(c, tid, 'ready')
        assert kb.assign_task(c, tid, 'builder-b') and kb.claim_task(c, tid)
        _review(c, tid, reviewer='reviewer-a')
        assert kb.block_task(c, tid, kind='deferred', reason='x', until=int(time.time()) + 3600)
    assert rebuild('--open-cards', '--apply') == 0
    assert [r[0] for r in c.execute('SELECT implementer FROM review_cycles')] == [builder]
    boards.switch(tmp_path / '.hermes', reviews='on')
    if to == 'done':
        assert kb.unblock_task(c, tid)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == builder


def test_a_review_run_is_known_by_its_role_when_its_claim_is_gone(board, tmp_path, capsys):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    stalled, running = (_in_review(c, reviewer='reviewer-a') for _ in range(2))
    for tid in (stalled, running):
        assert kb.claim_review_task(c, tid)
    run = kb.get_task(c, stalled).current_run_id
    c.execute("UPDATE tasks SET status='blocked',block_kind='capability',claim_lock=NULL,current_run_id=NULL WHERE id=?", (stalled,))
    c.execute("UPDATE task_runs SET status='stalled',outcome='stalled',ended_at=1 WHERE id=?", (run,))
    kb._append_event(c, stalled, 'blocked', {'reason': 'worker progress stalled'}, run_id=run)
    c.execute("DELETE FROM task_events WHERE kind='claimed' AND task_id IN (?,?)", (stalled, running))
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert 'unblock them first: 0' in capsys.readouterr().out
        assert {tuple(r) for r in c.execute('SELECT task_id,implementer,outcome FROM review_cycles')} == {
            (stalled, 'worker', 'withdrawn'), (running, 'worker', None)}
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.unblock_task(c, stalled) and kb.get_task(c, stalled).status == 'review'
    assert kb.request_sendback(c, stalled, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, stalled).assignee == 'worker'


@pytest.mark.parametrize('parked', [False, True])   # the stamp of the first rebuild: made in review, or outside it
def test_undo_leaves_a_seeded_review_as_its_live_verdict_found_it(board, tmp_path, parked):
    from tests.hermes_cli.test_kanban_records_reviews import NO, _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    tid = _in_review(c, reviewer='reviewer-b')
    if parked:
        assert kb.block_task(c, tid, kind='needs_input', reason='x')
        assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    assert rebuild('--open-cards', '--apply') == 0

    def records():
        return [tuple(r) for r in c.execute('SELECT * FROM review_cycles')], [
            tuple(r) for r in c.execute('SELECT * FROM review_assignments')]
    first = records()
    assert first[1][0][-1] == (not parked)
    boards.switch(home, reviews='on')
    kb.add_comment(c, tid, 'worker', NO)
    used = records()
    boards.switch(home, reviews='off')
    assert kb.assign_task(c, tid, 'reviewer-d')
    assert rebuild('--open-cards', '--apply') == 0
    assert records() != used
    assert rebuild('--undo', '--apply') == 0
    assert records() == used


@pytest.mark.parametrize('then,gets_it', [(None, 'builder-c'), ('reviewer-b', 'worker')])
def test_a_rebuild_keeps_the_builder_named_while_a_pruned_review_waited(board, tmp_path, then, gets_it):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    boards.switch(home, reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    boards.switch(home, reviews='off')   # the cycle stays open
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,))
    assert kb.assign_task(c, tid, 'builder-c') and kb.unblock_task(c, tid)
    assert rebuild('--open-cards', '--apply') == 0
    if then:   # in review, after the stamp the rebuild wrote
        assert kb.assign_task(c, tid, then)
    boards.switch(home, reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == gets_it


def test_undo_takes_no_verdict_of_before_an_older_rebuild_s_note_for_live_work(board, tmp_path):
    from tests.hermes_cli.test_kanban_records_reviews import NO, _in_review

    c, _ = board
    home = tmp_path / '.hermes'
    boards.switch(home, reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    kb.add_comment(c, tid, 'worker', NO)
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    boards.switch(home, reviews='off')
    assert kb.unblock_task(c, tid)
    assert rebuild('--open-cards', '--apply') == 0
    c.execute("UPDATE records_rebuilt SET wrote=json_remove(wrote,'$.verdicts') WHERE tab='review_cycles'")
    assert rebuild('--undo', '--apply') == 0
    assert [r[0] for r in c.execute('SELECT outcome FROM review_cycles')] == ['withdrawn']


def _follow(out, tid, start='blocked reviews with no history left'):
    """Run the commands a line of the report prints for the card, as they are printed."""
    line = next(x for x in out.splitlines() if x.startswith(start))
    assert line.endswith(f': 1 {tid}')
    for command in re.findall("'([^']*)'", line):
        for name, value in (('<id>', tid), ('<builder>', 'builder-b'), ('<who>', 'reviewer-a')):
            command = command.replace(name, value)
        assert _cli(*command.removeprefix('hermes kanban ').split()) == 0, command


@pytest.mark.parametrize('policy', ['all', 'milestone_only'])
@pytest.mark.parametrize('kinds', [(), ('blocks',), ('blocks', 'after-merge')])
def test_the_printed_commands_restore_a_blocked_review_with_no_history_left(board, tmp_path, capsys, policy, kinds):
    c, other = board
    with (tmp_path / '.hermes' / 'config.yaml').open('a', encoding='utf-8') as config:
        config.write(f'kanban:\n  review_policy: {policy}\n')
    assert kb.configured_review_policy() == policy
    tid = _park(c, 'needs_input')
    parents = [kb.create_task(c, title='parent', assignee='worker') for _ in kinds]
    for parent, kind in zip(parents, kinds):
        kb.link_tasks(c, parent, tid, kind=kind)
        kb.edit_task(c, parent, body=f'Follow-up: {tid}')   # such a link could not be made again (Prism 32740f7b75ae)
    kb.link_tasks(c, other, tid, kind='derived-from')   # holds nothing
    before = kb.parent_links(c, tid)
    c.execute("DELETE FROM task_events WHERE kind='blocked'")
    assert rebuild('--open-cards') == 0
    out, behind = capsys.readouterr().out, 'of these, still held by a parent'
    assert (behind in out) == bool(parents)
    if parents:
        _follow(out, tid, behind)
        assert kb.parent_links(c, tid) == before
        assert 'only when a new run no longer names the card here' in out
        for parent, kind in zip(parents, kinds):
            pr = {'pr_url': 'https://github.com/ANG-Ventures/hermes-agent/pull/7'} if kind == 'after-merge' else None
            assert kb.complete_task(c, parent, summary='done', metadata=pr)
            assert kb.get_task(c, parent).status == 'done'
        if 'after-merge' in kinds:   # every parent is done, but the merge still holds the card (Prism f1362ed7a116)
            assert rebuild('--open-cards') == 0
            assert behind in capsys.readouterr().out
            merged = kanban_after_merge.release_merged_edges(c, query_fn=lambda repo, number: {'state': 'MERGED'})
            assert merged == [(parents[-1], tid)]
        kb.recompute_ready(c)
        assert kb.get_task(c, tid).status == 'blocked'   # it waits for the steps, and the report still names it
        assert rebuild('--open-cards') == 0
        out = capsys.readouterr().out
        assert behind not in out
    _follow(out, tid)
    card = kb.get_task(c, tid)
    assert (card.status, card.assignee) == ('review', 'reviewer-a')
    assert rebuild('--open-cards') == 0
    assert "--reviewer <who>'): 0\n" in capsys.readouterr().out


@pytest.mark.parametrize('claimed', [False, True])
@pytest.mark.parametrize('tripped', [False, True])
def test_a_blocked_review_with_a_pruned_block_event_is_listed(board, tmp_path, capsys, claimed, tripped):
    """Prism 04919142f65a: only the status audit still shows that the block stopped a review."""
    from tests.hermes_cli.test_kanban_records_reviews import _review

    c, working = board
    tid = kb.create_task(c, title='x', assignee='worker')
    assert kb.assign_task(c, working, 'worker') and kb.claim_task(c, working)   # blocked from work, not from review
    if tripped:   # an older breaker block of the work says 'ready' (Prism 2df30385980e)
        assert kb.claim_task(c, tid)
        assert kb._record_task_failure(c, tid, 'boom', outcome='crashed', failure_limit=1, release_claim=True, end_run=True)
        assert kb.unblock_task(c, tid)
        c.execute("DELETE FROM task_events WHERE kind='unblocked'")
    assert kb.claim_task(c, tid)
    _review(c, tid, reviewer='reviewer-a')
    if claimed:
        assert kb.claim_review_task(c, tid)
    for card in (tid, working):
        assert kb.block_task(c, card, kind='needs_input', reason='x')
    c.execute("DELETE FROM task_events WHERE kind IN ('blocked','claimed')")   # by age: the claim is older
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        out = capsys.readouterr().out
        assert 'unblock them first: 0\n' in out and f"--reviewer <who>'): 1 {tid}\n" in out
        assert not c.execute('SELECT 1 FROM review_cycles').fetchone()
    # What the report says to do puts the review back, so the switch finds it.
    _follow(out, tid)
    assert rebuild('--open-cards', '--apply') == 0
    assert "--reviewer <who>'): 0\n" in capsys.readouterr().out
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


def test_a_recorded_review_with_a_pruned_block_event_is_not_listed(board, tmp_path, capsys):
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _park(c, 'needs_input')
    c.execute("DELETE FROM task_events WHERE kind='blocked'")
    assert rebuild('--open-cards', '--apply') == 0
    assert 'unblock them first: 0' in capsys.readouterr().out
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'


@pytest.mark.parametrize('mode', ['off', 'shadow'])
def test_a_recorded_claimed_review_with_pruned_events_is_not_listed(board, tmp_path, capsys, mode):
    """Prism 414e59828ea5: the run says it was a review, and with the switch on the cycle goes on."""
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.claim_review_task(c, tid)
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    c.execute('DELETE FROM task_events WHERE task_id=?', (tid,))
    boards.switch(tmp_path / '.hermes', reviews=mode)
    assert rebuild('--open-cards', '--apply') == 0
    out = capsys.readouterr().out
    assert 'unblock them first: 0\n' in out and "--reviewer <who>'): 0\n" in out
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'


@pytest.mark.parametrize('how', ['blocked once', 'blocked again', 'recorded', 'recorded, only the assignment left', 'woke'])
def test_a_builder_named_during_a_block_stands_when_the_block_event_is_pruned(board, tmp_path, how):
    """Prism 75f8cfb30bb5: the assignment says that the card was blocked; without the block event its place does not."""
    c, _ = board
    recorded = how.startswith('recorded')
    boards.switch(tmp_path / '.hermes', reviews='on' if recorded else 'off')
    tid = _park(c, 'needs_input')
    boards.switch(tmp_path / '.hermes', reviews='off')
    if how == 'blocked again':
        assert kb.unblock_task(c, tid) and kb.block_task(c, tid, kind='capability', reason='again')
    assert kb.assign_task(c, tid, 'builder-a') and kb.assign_task(c, tid, 'builder-b')
    if how == 'woke':
        assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
    c.execute("DELETE FROM task_events WHERE id=(SELECT max(id) FROM task_events WHERE kind='blocked')")
    if how.endswith('left'):
        c.execute("DELETE FROM task_events WHERE task_id=? AND kind!='assigned'", (tid,))

    def rows():
        return [tuple(r) for r in c.execute('SELECT c.implementer,c.reviewer,a.in_review FROM review_cycles c '
                                            'JOIN review_assignments a ON a.cycle_id=c.id')]
    before = rows()
    assert rebuild('--open-cards', '--apply') == 0
    if how != 'blocked once':   # nothing says what that block stopped but the audit: it is only listed
        assert rows() == [('worker', 'builder-b' if how == 'woke' else 'reviewer-a', 0)]
        assert rebuild('--undo', '--apply') == 0
        assert rows() == before
        assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert how == 'woke' or kb.unblock_task(c, tid)
    assert kb.get_task(c, tid).status == ('ready' if how == 'blocked once' else 'review')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


@pytest.mark.parametrize('pruned', [False, True])
def test_a_reopen_that_names_the_reviewer_ends_an_older_block_s_choice(board, tmp_path, monkeypatch, pruned):
    """Prism c7e922006719: the reopen gave the card to reviewer-c in review, whoever was named during a block before."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    if pruned:
        c.execute("DELETE FROM task_events WHERE kind='blocked'")
    assert kb.complete_task(c, tid, summary='done')
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: 'reviewer-c')
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    assert rebuild('--open-cards', '--apply') == 0
    assert c.execute('SELECT in_review FROM review_assignments').fetchone()[0] == 1
    boards.switch(tmp_path / '.hermes', reviews='on')
    builder = kb._last_cycle(c, tid)['implementer']
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == builder != 'reviewer-c'


def test_a_recorded_reviewer_stands_when_the_first_choice_during_a_block_is_pruned(board, tmp_path):
    """Prism b005f9e5c4fa: the oldest assignment left names the builder it replaced, not the reviewer."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _park(c, 'needs_input')
    boards.switch(tmp_path / '.hermes', reviews='off')
    assert kb.assign_task(c, tid, 'builder-a') and kb.assign_task(c, tid, 'builder-b')
    c.execute("DELETE FROM task_events WHERE id<(SELECT max(id) FROM task_events WHERE kind='assigned')")
    assert rebuild('--open-cards', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT c.reviewer,a.in_review FROM review_cycles c '
                                        'JOIN review_assignments a ON a.cycle_id=c.id')] == [('reviewer-a', 0)]


@pytest.mark.parametrize('removed', [False, True])
def test_a_reopen_that_names_nobody_keeps_a_pruned_block_s_choice(board, tmp_path, removed):
    """Prism f822b0986d5d: with the scratch directory gone, the reopen writes ``workspace_reset`` after its hand-off."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    c.execute("DELETE FROM task_events WHERE kind='blocked'")
    assert kb.complete_task(c, tid, summary='done')
    if removed:
        c.execute("UPDATE tasks SET workspace_kind='scratch',workspace_path=? WHERE id=?", (str(tmp_path / 'gone'), tid))
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    assert bool(c.execute("SELECT 1 FROM task_events WHERE kind='workspace_reset'").fetchone()) == removed
    assert rebuild('--open-cards', '--apply') == 0
    assert c.execute('SELECT in_review FROM review_assignments').fetchone()[0] == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


def test_a_hand_off_before_a_pruned_block_is_no_wake(board, tmp_path):
    """Prism e84af8c29471: with the block gone the unblock comes right after the builder's hand-off."""
    from tests.hermes_cli.test_kanban_records_reviews import _review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = kb.create_task(c, title='x', assignee='worker')
    assert kb.block_task(c, tid, kind='needs_input', reason='x')
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    _review(c, tid, reviewer='reviewer-a')
    kb.link_tasks(c, kb.create_task(c, title='parent', assignee='worker'), tid)
    assert kb.block_task(c, tid, kind='capability', reason='y')
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'todo'
    given = c.execute("SELECT max(id) FROM task_events WHERE task_id=? AND kind='review_requested'", (tid,)).fetchone()[0]
    c.execute("DELETE FROM task_events WHERE task_id=? AND id>? AND kind IN ('blocked','linked')", (tid, given))
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED)[0]
    assert kb.get_task(c, tid).assignee == 'builder-b'


def test_an_assignment_with_no_status_goes_by_the_order_of_the_events(board, tmp_path, monkeypatch):
    """Prism f822b0986d5d: builder-a was named during the block too, so he is not the reviewer builder-b replaced."""
    from hermes_cli import kanban_event_status

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    with monkeypatch.context() as older:
        older.setattr(kanban_event_status, 'enabled', lambda: False)
        assert kb.assign_task(c, tid, 'builder-a')
    assert kb.assign_task(c, tid, 'builder-b')
    assert rebuild('--open-cards', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT c.reviewer,a.in_review FROM review_cycles c '
                                        'JOIN review_assignments a ON a.cycle_id=c.id')] == [('reviewer-a', 0)]


def test_a_pruned_review_block_with_its_wait_kept_only_needs_an_unblock(board, tmp_path, capsys):
    """Prism 312f2d09741d: with records.waits on the wait row still brings the review back."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off', waits='on')
    tid = _park(c, 'transient')
    c.execute("DELETE FROM task_events WHERE kind='blocked'")
    assert rebuild('--open-cards', '--apply') == 0
    out = capsys.readouterr().out
    assert f'unblock them first: 1 {tid}\n' in out and "--reviewer <who>'): 0\n" in out
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == 'review'
    assert rebuild('--open-cards', '--apply') == 0
    assert 'unblock them first: 0\n' in capsys.readouterr().out
    assert kb._last_cycle(c, tid)['implementer'] == 'worker'


def test_a_sent_back_card_blocked_since_is_no_review(board):
    c, _ = board
    tid = _park(c, 'demoted')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    c.execute("UPDATE tasks SET status='blocked' WHERE id=?", (tid,))
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind!='review_requested'", (tid,))
    assert rebuild('--open-cards', '--apply') == 0
    assert not c.execute('SELECT 1 FROM review_cycles').fetchone()


@pytest.mark.parametrize('line', ['stacked', 'explicit'])
def test_undo_gives_back_a_link_the_rebuild_changed(board, line):
    """A rebuild can end a live link, or make an inferred one explicit. It had no note of the row before."""
    c, tid = board
    run = c.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at,role) VALUES(?,'done',5,6,'implement')",
                    (tid,)).lastrowid
    parent, sha = PR[:-2] + '12', 'a' * 40
    body = f'stacked-on: {parent}@{sha}' + (f'\nlands-after: {PR} {parent}' if line == 'explicit' else '')
    c.execute('INSERT INTO task_comments(task_id,body,author,created_at,run_id) VALUES(?,?,?,10,?)', (tid, body, 'worker', run))
    linked(c, tid, 11)
    if line == 'stacked':
        linked(c, tid, 12)   # given while the switch was off
    c.execute("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,to_head,set_by,proof,created_at) "
              "VALUES('ang-ventures/hermes-agent',11,'lands_after','ang-ventures/hermes-agent',12,?,'worker','worker_run',10)", (sha,))

    def row():
        return [tuple(r) for r in c.execute('SELECT * FROM pr_links ORDER BY id')]
    before = row()
    for _ in range(2):   # the second run finds the first one's work done
        assert rebuild('--apply') == 0
        assert len(row()) == 1 and row() != before
    assert rebuild('--undo', '--apply') == 0
    assert row() == before


def _explicit(c, tid):
    run = c.execute("INSERT INTO task_runs(task_id,status,started_at,ended_at,role) VALUES(?,'done',5,6,'implement')",
                    (tid,)).lastrowid
    parent, sha = PR[:-2] + '12', 'a' * 40
    for at, body in (10, f'stacked-on: {parent}@{sha}'), (20, f'lands-after: {PR} {parent}'):
        c.execute('INSERT INTO task_comments(task_id,body,author,created_at,run_id) VALUES(?,?,?,?,?)', (tid, body, 'worker', at, run))
    linked(c, tid, 11)
    c.execute("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,to_head,set_by,proof,created_at) "
              "VALUES('ang-ventures/hermes-agent',11,'lands_after','ang-ventures/hermes-agent',12,?,'worker','worker_run',10)", (sha,))


def test_rebuild_keeps_an_explicit_line_after_it_ended_the_inferred_link(board):
    c, tid = board
    _explicit(c, tid)
    linked(c, tid, 12)   # given while the switch was off
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert [tuple(r) for r in c.execute('SELECT to_number,to_head FROM pr_links WHERE ended_at IS NULL')] == [(12, None)]


def test_undo_leaves_a_link_declared_after_the_rebuild(board, tmp_path):
    c, tid = board
    boards.switch(tmp_path / '.hermes', links='on', prs='on')
    _explicit(c, tid)
    before = [tuple(r) for r in c.execute('SELECT * FROM pr_links')]
    assert rebuild('--apply') == 0
    with kb.write_txn(c):   # a repeated delivery reads the old lines again: no new declaration
        state.link_declared(c, tid)
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT * FROM pr_links')] == before
    assert rebuild('--apply') == 0
    with kb.write_txn(c):
        state._link(c, ('ang-ventures/hermes-agent', 11), ('ang-ventures/hermes-agent', 12), 'apollo', 'operator')
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT to_head,set_by,proof,ended_at FROM pr_links')] == [(None, 'apollo', 'operator', None)]


@pytest.mark.parametrize('line', ['lands-after: #7', f'stacked-on: #7@{A}'])
@pytest.mark.parametrize('case, waits', [('second repo later', True), ('first PR later', True), ('one hand-back', False),
                                         ('second repo in this run', False), ('first PR merged', False)])
def test_rebuild_reads_a_bare_number_by_the_repo_the_card_had_then(board, monkeypatch, line, case, waits):
    """6a50891da8b2: the line is about the card's one PR of then; the card was given a PR in another repo since."""
    c, tid = board
    second = 'ANG-Ventures/hermes-home#20'
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {
        'state': 'MERGED' if case == 'first PR merged' and number == 11 else 'OPEN'})
    if case == 'one hand-back':
        ran(c, tid, 1, own_prs=[PR, second])
    else:
        ran(c, tid, 20 if case == 'first PR later' else 1, own_prs=[PR])
        ran(c, tid, 5 if case == 'second repo in this run' else 30, own_prs=[second])
    post(c, tid, line)   # at 10
    for _ in range(2):
        assert rebuild('--apply') == 0
        assert c.execute('SELECT count(*) FROM card_prs').fetchone()[0] == 2
        assert [tuple(r) for r in c.execute('SELECT repo,number,to_repo,to_number FROM pr_links')] == (
            [('ang-ventures/hermes-agent', 11, 'ang-ventures/hermes-agent', 7)] if waits else [])


@pytest.mark.parametrize('second', [PR[:-2] + '13', 'ANG-Ventures/hermes-home#20'])
def test_rebuild_reads_a_line_without_its_child_by_the_pr_the_card_had_then(board, monkeypatch, second):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    ran(c, tid, 1, own_prs=[PR])
    ran(c, tid, 30, own_prs=[second])
    post(c, tid, f'lands-after: {PR[:-3]}#7')
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT repo,number,to_number FROM pr_links')] == [('ang-ventures/hermes-agent', 11, 7)]


@pytest.mark.parametrize('reason, waits', [('merged', []), ('superseded', [(12, 7)]), ('reassigned', [(12, 7)]),
                                           ('reassigned, given back, merged', []),
                                           ('reassigned, #13 merged, given back, reassigned', [])])
def test_only_a_replacement_takes_up_the_wait_of_an_ended_pr(board, monkeypatch, reason, waits):
    """0f58c67968cb: a line without its child was given to the one PR still open, although #11 was its child."""
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 11, at=5)
    c.execute('UPDATE card_prs SET ended_at=20,end_reason=?', (reason.split(',')[0],))
    if '#13' in reason:   # 50154fb20868: #13 took the line up, and its merge spent it
        linked(c, tid, 13, at=20)
        c.execute("UPDATE card_prs SET ended_at=21,end_reason='merged' WHERE ended_at IS NULL")
    if 'given back' in reason:
        linked(c, tid, 11, at=22)
        c.execute('UPDATE card_prs SET ended_at=25,end_reason=? WHERE ended_at IS NULL', (reason.split(', ')[-1],))
    linked(c, tid, 12, at=30)
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) VALUES(?,'acme/other',20,'implements','opened',30)", (tid,))
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


def merged(monkeypatch, number, at):
    """GitHub: ``number`` merged at second ``at``, every other PR is open."""
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, n: {
        'state': 'MERGED', 'merged_at': f'1970-01-01T00:00:{at:02}Z'} if n == number else {'state': 'OPEN'})


@pytest.mark.parametrize('second, at, waits', [(5, 7, [(12, 7)]), (20, 7, [(12, 7)]), (5, 15, []), (20, 15, [])])
def test_a_pr_that_merged_before_the_line_is_not_its_child(board, monkeypatch, second, at, waits):
    """869568e882e6: a rebuild ended a merged PR's row at the time of the rebuild, so it looked open at the line."""
    c, tid = board
    merged(monkeypatch, 11, at)
    ran(c, tid, 1, own_prs=[PR])
    ran(c, tid, second, own_prs=[PR[:-2] + '12'])
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild() == 0             # the preview keeps the answers for the next run
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits
    assert c.execute('SELECT ended_at FROM card_prs WHERE number=11').fetchone()[0] == at


def test_a_line_that_named_no_single_child_gets_none_later(board, monkeypatch):
    """dadcf8faa392: #11 or #12 could be meant; when #13 replaced #11, the wait went to #12."""
    c, tid = board
    linked(c, tid, 11, at=5)
    linked(c, tid, 12, at=5)
    c.execute("UPDATE card_prs SET ended_at=20,end_reason='superseded' WHERE number=11")
    linked(c, tid, 13, at=20)
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert not c.execute('SELECT * FROM pr_links').fetchall()


@pytest.mark.parametrize('repo', ['', PR[:-3]])
@pytest.mark.parametrize('at, waits', [(15, []), (7, [(20, 7)])])
def test_a_stack_line_whose_pr_merged_gives_no_later_pr_a_wait(board, monkeypatch, repo, at, waits):
    """0f58c67968cb: #11 was the line's child and merged; the unrelated #20 got its wait."""
    c, tid = board
    merged(monkeypatch, 11, at)
    ran(c, tid, 1, own_prs=[PR])
    ran(c, tid, 30, own_prs=[PR[:-2] + '20'])
    ran(c, tid, 40, own_prs=['acme/other#30'])
    post(c, tid, f'stacked-on: {repo}#7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


@pytest.mark.parametrize('repo', ['', PR[:-3]])
def test_a_stack_line_counts_for_a_pr_the_card_got_before_its_first_pr_merged(board, monkeypatch, repo):
    """#12 came while #11 was open, so it waits as on the live path; #20 came after the merge."""
    c, tid = board
    merged(monkeypatch, 11, 15)
    for at, number in (1, 11), (12, 12), (30, 20):
        ran(c, tid, at, own_prs=[f'{PR[:-3]}#{number}'])
    post(c, tid, f'stacked-on: {repo}#7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == [(12, 7)]


def gone(c, number, at):
    c.execute("UPDATE card_prs SET ended_at=?,end_reason='reassigned' WHERE number=?", (at, number))


def test_a_rebuilt_replacement_counts_from_its_hand_back(board, monkeypatch):
    """#12's run began before #11 was corrected off and handed back after it: the open #12 has the line, not #13."""
    c, tid = board
    merged(monkeypatch, 13, 40)
    linked(c, tid, 11)
    gone(c, 11, 20)
    ran(c, tid, 15, own_prs=[f'{PR[:-3]}#12'])
    c.execute('UPDATE task_runs SET ended_at=30')
    for at, number in (35, 13), (50, 20):
        ran(c, tid, at, own_prs=[f'{PR[:-3]}#{number}'])
    post(c, tid, f'stacked-on: #7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == [(12, 7), (20, 7)]


def test_two_corrected_prs_share_the_next_one(board, monkeypatch):
    """#13 replaced #11 and #12, and its merge spent the line for both."""
    c, tid = board
    merged(monkeypatch, 13, 40)
    for number, at in (11, 20), (12, 21):
        linked(c, tid, number)
        gone(c, number, at)
    for at, number in (30, 13), (50, 20):
        ran(c, tid, at, own_prs=[f'{PR[:-3]}#{number}'])
    post(c, tid, f'stacked-on: #7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert not c.execute('SELECT * FROM pr_links').fetchall()


def test_the_pr_of_the_run_that_wrote_the_line_counts_before_a_later_one(board, monkeypatch):
    """2eb1bd3d0609: a PR recorded before that run's hand-back made the line's repo unclear."""
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    ran(c, tid, 1)
    linked(c, tid, 11, at=30)
    c.execute('UPDATE card_prs SET run_id=(SELECT max(id) FROM task_runs)')
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) VALUES(?,'acme/other',20,'implements','verb',20)", (tid,))
    post(c, tid, f'stacked-on: #7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_repo,to_number FROM pr_links')] == [(11, 'ang-ventures/hermes-agent', 7)]


def test_undo_gives_a_worker_back_the_wait_an_operators_stack_line_took_over(board, monkeypatch):
    """59a38b8d1af0"""
    c, tid = board
    linked(c, tid, 11)
    post(c, tid, f'stacked-on: {PR[:-3]}#7@{A}')
    c.commit()
    key = 'ang-ventures/hermes-agent'
    with kb.write_txn(c):
        state._link(c, (key, 11), (key, 7), 'builder', 'worker_run')
    said = 'SELECT to_head,set_by,proof FROM pr_links'
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute(said)] == [(None, 'apollo', 'rebuilt')]
    assert rebuild('--undo', '--apply') == 0
    assert [tuple(r) for r in c.execute(said)] == [(None, 'builder', 'worker_run')]


@pytest.mark.parametrize('source, waits', [('verb', [(11, 7)]), ('handback', [])])
def test_pr_link_gives_the_card_the_pr_when_it_runs(board, monkeypatch, source, waits):
    """52a91df101da: only a hand-back's PR can have been the card's from the start of the run."""
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 11, at=5)
    ran(c, tid, 6)
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at) SELECT ?,'acme/other',20,'implements',?,max(id),30 "
              'FROM task_runs', (tid, source))
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


def test_a_merged_answer_kept_without_its_time_is_asked_again(board, monkeypatch):
    """e5455cf2c513: kept by an older build. The PR then seemed to end at the rebuild, so it was the line's child."""
    c, tid = board
    path = kb.kanban_db_path()
    old = dict(repo='ang-ventures/hermes-agent', number=11, state='MERGED', at=int(time.time()))
    path.with_name(path.name + '.pr-lookups.jsonl').write_text(json.dumps(old) + '\n')
    merged(monkeypatch, 11, 7)
    ran(c, tid, 1, own_prs=[PR])
    ran(c, tid, 5, own_prs=[OLD])
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == [(12, 7)]


@pytest.mark.parametrize('given, waits', [(12, [(20, 7)]), (16, [(20, 7)]), (30, [])])
def test_a_stack_line_counts_for_each_pr_given_before_its_prs_had_merged(board, monkeypatch, given, waits):
    """d6e67278d841: once #10 and #11 had merged, the line gave no PR a wait, whenever the card got it."""
    c, tid = board
    at = {10: 15, 11: 18}
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, n: {
        'state': 'MERGED', 'merged_at': f'1970-01-01T00:00:{at[n]}Z'} if n in at else {'state': 'OPEN'})
    ran(c, tid, 1, own_prs=[PR, PR[:-2] + '10'])
    ran(c, tid, given, own_prs=[PR[:-2] + '20'])
    ran(c, tid, 40, own_prs=[PR[:-2] + '30'])   # never gets it
    post(c, tid, f'stacked-on: #7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


@pytest.mark.parametrize('parks, waits', [
    ([(20, 11, 13)], [(13, 7)]),                  # #12 came in the same second
    ([(20, 11, 13), (25, 13, 12)], [(12, 7)]),    # replaced twice
    ([(5, 11, 12), (20, 11, 13)], [(13, 7)]),     # the park from before the line is not about it
    ([(20, 11, 21)], []),                         # another card's PR
    ([(20, 11, 7)], []),                          # by the parent itself
    ([(20, 11, 14), (20, 14, 11)], []),           # to and fro, and the card has neither any more
])
def test_the_wait_goes_to_the_successor_the_park_named(board, monkeypatch, parks, waits):
    """0f58c67968cb: the wait went to the only PR of that time, or to none, although the event names one."""
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 11, at=5)
    gone = {closed: at for at, closed, _ in parks}
    for number in (12, 13):
        linked(c, tid, number, at=20)
    if 14 in gone:
        linked(c, tid, 14, at=20)
    for number, at in gone.items():
        c.execute("UPDATE card_prs SET ended_at=?,end_reason='superseded' WHERE number=?", (at, number))
    for at, closed, successor in parks:
        event(c, tid, 'routed_pr_superseded', at, targets=[dict(closed=PR[:-2] + str(closed), successor=PR[:-2] + str(successor))])
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


@pytest.mark.parametrize('line', ['lands-after: #7', f'stacked-on: #7@{A}'])
@pytest.mark.parametrize('source', ['handback', 'verb'])
@pytest.mark.parametrize('at, waits', [(7, [(12, 7)]), (15, [])])
def test_a_recorded_pr_that_has_merged_since_is_not_the_child(board, monkeypatch, line, source, at, waits):
    """65f7ef9982c5: GitHub was asked only about PRs without a row, so a recorded one looked open for ever."""
    c, tid = board
    merged(monkeypatch, 11, at)
    linked(c, tid, 11, source=source)
    linked(c, tid, 12, at=5 if at == 7 else 20)
    before = links(c)
    post(c, tid, line)   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits
    assert links(c) == before   # who has the PR stays as it was recorded


@pytest.mark.parametrize('line', ['lands-after: #7', f'stacked-on: #7@{A}'])
@pytest.mark.parametrize('at, ended, reason, given, waits', [
    (15, 20, 'reassigned', 30, []),          # Prism 8080641b8f08: its merge spent the line before it was given away
    (25, 20, 'reassigned', 30, [(12, 7)]),   # merged on the other card
    (7, 40, 'merged', 5, [(12, 7)]),         # Prism a20af8479e98: an older rebuild ended it at its own time
])
def test_a_merge_before_the_recorded_end_counts_from_its_own_time(board, monkeypatch, line, at, ended, reason, given, waits):
    c, tid = board
    merged(monkeypatch, 11, at)
    linked(c, tid, 11, at=5)
    c.execute('UPDATE card_prs SET ended_at=?,end_reason=?', (ended, reason))
    linked(c, tid, 12, at=given)
    before = links(c)
    post(c, tid, line)   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits
    assert links(c) == before


def test_the_answers_about_recorded_prs_are_asked_only_for_cards_with_a_line(board, monkeypatch):
    c, tid = board
    github = GitHub(monkeypatch)
    linked(c, tid, 11)
    linked(c, kb.create_task(c, title='no line'), 12)
    post(c, tid, 'lands-after: #7')
    assert rebuild('--rate', '6000') == 0
    assert github.asked == [11]


@pytest.mark.parametrize('back, others, waits', [
    (30, [12], [(12, 7)]),        # Prism e0502453e723: the row of the second time hid the first one's successor
    (8, [12, 13], []),            # parked and given back before the line: that park is not about it
])
def test_the_first_time_a_pr_left_after_the_line_says_who_is_next(board, monkeypatch, back, others, waits):
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    linked(c, tid, 11, at=5)
    c.execute("UPDATE card_prs SET ended_at=?,end_reason='superseded'", (back - 2,))
    event(c, tid, 'routed_pr_superseded', back - 2, targets=[dict(closed=PR, successor=PR[:-2] + '12')])
    linked(c, tid, 11, at=back)
    c.execute("UPDATE card_prs SET ended_at=40,end_reason='reassigned' WHERE ended_at IS NULL")
    for number in others:
        linked(c, tid, number, at=back - 2 if back == 30 else 40)
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


def test_the_wait_follows_a_named_successor_through_another_repo(board, monkeypatch):
    """Prism 1a7e4819f548: the search went on in the repo of the line only, so the second park was not seen."""
    c, tid = board
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    home = 'ANG-Ventures/hermes-home#13'
    linked(c, tid, 11, at=5)
    c.execute("UPDATE card_prs SET ended_at=20,end_reason='superseded'")
    c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at,ended_at,end_reason) "
              "VALUES(?,'ang-ventures/hermes-home',13,'implements','handback',20,25,'superseded')", (tid,))
    linked(c, tid, 12, at=25)
    linked(c, tid, 14, at=25)   # without the event it would be #12 or #14
    for at, closed, successor in (20, PR, home), (25, home, PR[:-2] + '12'):
        event(c, tid, 'routed_pr_superseded', at, targets=[dict(closed=closed, successor=successor)])
    post(c, tid, 'lands-after: #7')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == [(12, 7)]


@pytest.mark.parametrize('ended, waits', [(5, []), (12, [(20, 7)])])
def test_a_pr_given_back_late_gets_the_stack_wait_only_if_the_card_had_it_since_the_line(board, monkeypatch, ended, waits):
    """Prism 4b30fb0da47a: a row that had ended before the line counted as well."""
    c, tid = board
    merged(monkeypatch, 11, 15)
    linked(c, tid, 20)
    c.execute("UPDATE card_prs SET ended_at=?,end_reason='reassigned'", (ended,))
    linked(c, tid, 11, at=6)
    linked(c, tid, 20, at=30, source='verb')
    post(c, tid, f'stacked-on: #7@{A}')   # at 10
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT number,to_number FROM pr_links')] == waits


def _reopened_after_a_choice(c, tid, then):
    """builder-b is named while the review waits; the card is completed, reopened to review, and then goes on."""
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    assert kb.complete_task(c, tid, summary='done')
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    if 'assigned' in then:
        assert kb.assign_task(c, tid, 'reviewer-z')
    if 'again' in then:
        assert kb.complete_task(c, tid, summary='done')
        assert kb.reopen_task(c, tid, actor='op', reason='still not merged', to_status='review') == (True, None)
    if 'blocked' in then:
        assert kb.block_task(c, tid, kind='capability', reason='x')


@pytest.mark.parametrize('recorded', [False, True])
@pytest.mark.parametrize('named', [None, 'reviewer-c'])
@pytest.mark.parametrize('then', ['assigned', 'blocked', 'assigned, again'])
def test_a_reopened_review_keeps_the_builder_chosen_in_an_earlier_block(board, tmp_path, monkeypatch, then, named, recorded):
    """He built what is reviewed since the reopen, whoever reviews it. ``recorded``: the round began with the switch on."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on' if recorded else 'off')
    tid = _park(c, 'needs_input')
    boards.switch(tmp_path / '.hermes', reviews='off')
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: named)
    _reopened_after_a_choice(c, tid, then)

    def rows():
        return [[tuple(r) for r in c.execute(f'SELECT * FROM {t}')] for t in ('review_cycles', 'review_assignments')]
    before = rows()
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0
        assert kb._last_cycle(c, tid)['implementer'] == 'builder-b'
    assert rebuild('--undo', '--apply') == 0
    if not (recorded and 'blocked' in then):   # there the rebuild first closes the round, as live work would: that stays
        assert rows() == before
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.get_task(c, tid).status == 'review' or kb.unblock_task(c, tid)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


def _wrote_wrongly(c, tid, in_review, reviewer):
    """What an earlier rebuild with a fault in it leaves: the row and its own note of it agree."""
    for tab, sql, value in (('review_assignments', 'UPDATE review_assignments SET in_review=? WHERE task_id=?', in_review),
                            ('review_cycles', 'UPDATE review_cycles SET reviewer=? WHERE task_id=?', reviewer)):
        c.execute(sql, (value, tid))
        row = json.dumps({**json.loads(c.execute('SELECT wrote FROM records_rebuilt WHERE tab=?', (tab,)).fetchone()[0]),
                          **dict(c.execute(f'SELECT * FROM {tab} WHERE task_id=?', (tid,)).fetchone())})
        c.execute('UPDATE records_rebuilt SET wrote=? WHERE tab=?', (row, tab))


@pytest.mark.parametrize('chosen', ['in the block', 'in review', 'by the reopen'])
def test_a_rebuild_repairs_the_stamp_an_earlier_one_wrote_wrongly(board, tmp_path, monkeypatch, chosen):
    """Prism d10a37706b00, 9472fd2a007f: a stamp about the newest hand-over is no proof when a rebuild wrote it."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    assert kb.assign_task(c, tid, 'builder-b')
    right, builder = (0, 'reviewer-a'), 'builder-b'
    if chosen != 'in the block':
        assert kb.unblock_task(c, tid)
    if chosen == 'in review':
        assert kb.assign_task(c, tid, 'reviewer-z')
        right, builder = (1, 'reviewer-z'), 'worker'
    elif chosen == 'by the reopen':
        assert kb.complete_task(c, tid, summary='done')
        monkeypatch.setattr(kb, 'configured_review_assignee', lambda: 'reviewer-c')
        assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
        right = (1, 'reviewer-c')

    def stamped():
        return tuple(c.execute('SELECT a.in_review,r.reviewer FROM review_assignments a JOIN review_cycles r ON r.id=a.cycle_id').fetchone())
    assert rebuild('--open-cards', '--apply') == 0 and stamped() == right
    _wrote_wrongly(c, tid, 1 - right[0], 'builder-b')
    for _ in range(2):
        assert rebuild('--open-cards', '--apply') == 0 and stamped() == right
    assert rebuild('--undo', '--apply') == 0
    assert not c.execute('SELECT 1 FROM review_assignments').fetchone() and not c.execute('SELECT 1 FROM review_cycles').fetchone()
    assert rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert chosen != 'in the block' or kb.unblock_task(c, tid)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == builder


@pytest.mark.parametrize('left', ['live stamp', 'no events'])
def test_a_rebuild_leaves_a_stamp_that_live_work_wrote_or_nothing_can_check(board, tmp_path, left):
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    assert kb.assign_task(c, tid, 'builder-b')
    assert rebuild('--open-cards', '--apply') == 0
    if left == 'live stamp':   # not what the rebuild noted
        c.execute('UPDATE review_assignments SET in_review=1')
    else:
        c.execute('DELETE FROM task_events WHERE task_id=?', (tid,))
    before = tuple(c.execute('SELECT * FROM review_assignments').fetchone())
    assert rebuild('--open-cards', '--apply') == 0
    assert tuple(c.execute('SELECT * FROM review_assignments').fetchone()) == before


@pytest.mark.parametrize('pruned', [False, True])
@pytest.mark.parametrize('named', [None, 'reviewer-c'])
@pytest.mark.parametrize('then', ['', 'assigned', 'blocked'])
def test_a_live_reopen_keeps_the_builder_chosen_in_an_earlier_block(board, tmp_path, monkeypatch, then, named, pruned):
    """The same with the switch on all along: the reopen's own hand-off does not hide who was named before it."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on')
    tid = _park(c, 'needs_input')
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: named)
    if pruned:
        reopen = kb.reopen_task
        monkeypatch.setattr(kb, 'reopen_task', lambda c, *a, **kw: (
            c.execute("DELETE FROM task_events WHERE kind='blocked'"), reopen(c, *a, **kw))[1])
    _reopened_after_a_choice(c, tid, then)
    assert kb.get_task(c, tid).status == 'review' or kb.unblock_task(c, tid)
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


@pytest.mark.parametrize('live', [False, True])
def test_a_worker_named_on_a_finished_card_is_not_its_builder(board, tmp_path, live):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on' if live else 'off')
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.complete_task(c, tid, summary='done') and kb.assign_task(c, tid, 'builder-b')
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    assert live or rebuild('--open-cards', '--apply') == 0
    assert kb._last_cycle(c, tid)['implementer'] == 'worker'


def test_an_ended_review_keeps_its_reviewer_when_a_builder_was_named_during_it(board):
    """A pruned block leaves only the status in the assignment to say that builder-b was not its reviewer."""
    c, _ = board
    tid = _park(c, 'dependency')
    assert kb.assign_task(c, tid, 'builder-b')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    c.execute("DELETE FROM task_events WHERE task_id=? AND kind IN ('dependency_wait','linked')", (tid,))
    assert rebuild('--apply') == 0
    assert [tuple(r) for r in c.execute('SELECT implementer,reviewer FROM review_cycles WHERE task_id=?', (tid,))] \
        == [('worker', 'reviewer-a')]


def test_an_ended_review_names_the_builder_chosen_before_its_reopen(board):
    """As for a review that is still open: a late send-back goes to who built what was reviewed."""
    c, _ = board
    tid = _park(c, 'needs_input')
    _reopened_after_a_choice(c, tid, '')
    assert kb.request_sendback(c, tid, payload=RED)[0]
    assert rebuild('--apply') == 0
    assert kb._last_cycle(c, tid)['implementer'] == 'builder-b'


@pytest.mark.parametrize('named', [None, 'reviewer-c'])
def test_the_rebuild_credits_no_worker_named_on_a_finished_card_without_a_status_stamp(board, tmp_path, monkeypatch, named):
    """Prism 92e47c4c68cd: an ``assigned`` event of an older version does not say that the card was done."""
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    monkeypatch.setattr(kanban_event_status, 'enabled', lambda: False)
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: named)
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.complete_task(c, tid, summary='done') and kb.assign_task(c, tid, 'builder-b')
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    assert rebuild('--open-cards', '--apply') == 0
    assert kb._last_cycle(c, tid)['implementer'] == 'worker'
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'worker'


def _forget_assignment(c, who):
    assert c.execute("DELETE FROM task_events WHERE kind='assigned' AND json_extract(payload,'$.assignee')=?", (who,)).rowcount == 1


def test_a_second_rebuild_keeps_a_right_stamp_whose_assignment_is_gone(board, tmp_path):
    """Prism 2dd6ccecaf54."""
    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='off')
    tid = _park(c, 'needs_input')
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    for _ in range(3):
        assert rebuild('--open-cards', '--apply') == 0
        assert c.execute('SELECT in_review FROM review_assignments').fetchone()[0] == 0
        c.execute("DELETE FROM task_events WHERE kind='assigned'")
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == 'builder-b'


@pytest.mark.parametrize('stamped', ['live', 'by a rebuild'])
@pytest.mark.parametrize('named,builder', [('reviewer-c', 'worker'), (None, 'builder-b')])
def test_a_live_reopen_makes_no_earlier_reviewer_the_builder(board, tmp_path, monkeypatch, stamped, named, builder):
    """Prism 4e6f3cdbf32c: the assignment the stamp is about is gone, and an older one, made in review, is left. With no
    reviewer configured the card still has its builder, so he is not lost."""
    from tests.hermes_cli.test_kanban_records_reviews import _in_review

    c, _ = board
    boards.switch(tmp_path / '.hermes', reviews='on' if stamped == 'live' else 'off')
    monkeypatch.setattr(kb, 'configured_review_assignee', lambda: named)
    tid = _in_review(c, reviewer='reviewer-a')
    assert kb.assign_task(c, tid, 'reviewer-z') and kb.block_task(c, tid, kind='needs_input', reason='x')
    assert kb.assign_task(c, tid, 'builder-b') and kb.unblock_task(c, tid)
    assert stamped == 'live' or rebuild('--open-cards', '--apply') == 0
    boards.switch(tmp_path / '.hermes', reviews='on')
    assert kb.complete_task(c, tid, summary='done')
    _forget_assignment(c, 'builder-b')
    assert kb.reopen_task(c, tid, actor='op', reason='not merged', to_status='review') == (True, None)
    assert kb._last_cycle(c, tid)['implementer'] == builder
    assert kb.request_sendback(c, tid, payload=RED) == (True, 'requeued')
    assert kb.get_task(c, tid).assignee == builder
