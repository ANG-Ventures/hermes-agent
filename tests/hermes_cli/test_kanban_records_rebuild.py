"""D1 A6: exercise the CLI, the hold reader and the actual snapshot restore."""
import json
import sqlite3
from contextlib import closing

import pytest

from hermes_cli import kanban_db as kb, kanban_journal, kanban_open_pr
from hermes_cli import kanban_journal_replay, kanban_records_pr_state as state
from tests.hermes_cli import kanban_records_board as boards
from tests.hermes_cli.test_kanban_records_pr_state import A, B, PR, held, stamp
from tests.hermes_cli.test_kanban_records_prs import _cli


@pytest.fixture
def board(tmp_path, monkeypatch):
    boards.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'MERGED'})
    with kb.connect_closing() as c:
        yield c, kb.create_task(c, title='old')


def post(c, tid, body, author='apollo'):
    c.execute('INSERT INTO task_comments(task_id,body,author,created_at) VALUES(?,?,?,10)', (tid, body, author))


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


def test_restore(board, tmp_path, monkeypatch):
    c, tid = board
    snapshot = tmp_path / 'snapshot'
    with closing(sqlite3.connect(snapshot)) as dest:
        c.backup(dest)
    body = stamp(hold=True) + '\nOPERATOR OVERRIDE: round cap\nclose-on: merged'
    entry = dict(ts=42, task_id=tid, kind='comment_body', payload=dict(author='apollo', body=body))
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
