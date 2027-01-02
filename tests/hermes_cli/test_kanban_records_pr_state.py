"""D1 A4: the actual records verbs, comment writes and multi-board reads."""
import json
import os
import shlex
import sqlite3
import subprocess
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_actors, kanban_db as kb, kanban_identity as ident, kanban_records as rec
from hermes_cli import kanban_journal_replay, kanban_linear_in as lin, kanban_linear_out as lo, kanban_open_pr, kanban_superseded_open
from tests.hermes_cli import kanban_records_board as boards, test_kanban_records_prs as prs

REPO, PR = 'Ang-Ventures/hermes-agent', 'Ang-Ventures/hermes-agent#11'
HOME = 'ang-ventures/hermes-home'
A, B = 'a' * 40, 'b' * 40
CALLER_PROOF, LABEL_PROVEN = rec.caller_proof, ident.operator_label_proven   # before `home` stubs them


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = boards.isolate(tmp_path, monkeypatch)
    boards.switch(root, holds='on', changes='on', links='on', prs='on')
    monkeypatch.setattr(ident, 'operator_label_proven', lambda name: name in ('apollo', 'default'))
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'OPEN'})
    kb.init_db()
    return root


def held(head=A, kind='derived', carried=None):
    from hermes_cli import kanban_records_pr_state as state
    return state.active_holds(REPO, 11, head, approval_kind=kind, carried_from=carried)


def stamp(head=A, **kw):
    return 'review_coverage: ' + json.dumps(dict(pr=PR, verdict='approve', head_sha=head, **kw))


def cli(*args):
    return prs._cli('records', *args)


def test_lift_again_after_push_and_retire_previous_group(home, monkeypatch):
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('worker', 'worker_run'))
    assert cli('hold', 'set', PR, '--reason', 'one') == 0
    assert cli('hold', 'lift', PR, '--head', A) != 0
    assert held()[0].set_proof == 'worker_run'
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
    assert cli('hold', 'set', PR, '--reason', 'two') == 0
    for x, y in [(A, B), (B, A)]:
        assert cli('hold', 'lift', PR, '--head', x) == 0
        assert not held(x) and len(held(y)) == 2
    assert cli('hold', 'set', PR, '--cause', 'label', '--reason', 'three') == 0
    assert cli('hold', 'lift', PR, '--head', A, '--cause', 'label') == 0
    assert [h.reason for h in held(B)] == ['three']
    assert len(held(A)) == 2
    assert cli('hold', 'set', PR, '--reason', 'four') == 0
    assert cli('hold', 'lift', PR, '--head', A) == 0
    assert [h.reason for h in held(B)] == ['four']
    assert held(B, carried=A)  # a carried approval cannot release a ledger hold


def test_batch_atomic_and_repeatable(home, monkeypatch):
    path = home / 'batch.json'
    row = dict(repo=REPO, number=11, cause='operator', reason='why', set_at=123, set_by='reader',
               reads=['read.md'], lifted_head=A, lifted_at=234, lifted_by='operator')
    args = ('hold', 'set', '--batch', str(path))
    path.write_text(json.dumps([row, dict(row, number=-1)]))
    assert cli(*args) != 0 and not held(B)
    path.write_text(json.dumps([row]))
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('worker', 'worker_run'))
    assert cli(*args) != 0 and not held(B)
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
    assert cli(*args) == cli(*args) == 0
    (h,) = held(B)
    assert not held(A) and (h.set_by, h.set_at, json.loads(h.reads)) == ('reader', 123, ['read.md'])


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_card_hold_and_link_on_second_board(home, mode):
    boards.switch(home, holds=mode, links=mode, prs=mode)
    from hermes_cli import kanban_records_pr_state as state
    kb.create_board('other')
    with kb.connect_closing(board='other') as c:
        tid = kb.create_task(c, title='another board', board='other')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait\nstacked-on: x/y#7')
        assert 'records_default' not in [r[1] for r in c.execute('PRAGMA database_list')]
        assert not held(kind='operator') and held()[0].board == 'other'
        kb.add_comment(c, tid, 'worker', 'merge-hold: release\nlands-after: x/y#8')
        assert held()
        kb.add_comment(c, tid, 'apollo', 'merge-hold: release\nnot lands-after: x/y#9')
        assert not held()
        assert not c.execute('SELECT 1 FROM main.pr_links').fetchall()
        assert [r.to_number for r in state.links(REPO, 11)] == [7]
    assert cli('lands-after', PR, 'x/y#7') == 0
    assert [(l.board, l.to_number, l.kind) for l in state.links(REPO, 11)] == [('default', 7, 'lands_after')]


def test_stamp_hold_carry_and_limited_release(home):
    kb.create_board('other')
    with kb.connect_closing(board='other') as c:
        tid = kb.create_task(c, title='other', board='other')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        assert held(A[:7].upper(), 'operator') and not held(B)
        assert held(B, carried=A)[0].task_id == tid
        for who in ('derived/foo', 'themis/foo', 'lane/owner', 'boomerang/operator'):
            kb.add_comment(c, tid, 'apollo', stamp(B, by=who, release=True))
            assert held(B, carried=A)
        kb.add_comment(c, tid, 'worker', stamp(B, release=True))
        assert held(B, carried=A)
        kb.add_comment(c, tid, 'apollo', stamp(B, release=True))
        assert not held(B, carried=A) and held(A)
        kb.add_comment(c, tid, 'apollo', stamp(release=True))
        assert not held(A) and not held(B, carried=A)


def test_grant_release_expires_with_its_grant(home):
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        limited = grants._mint(tid, verbs=['approve'])['grant_id']
        grants._child_comment(tid, stamp(release=True), limited)
        assert held()
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        grants._child_comment(tid, stamp(release=True), gid)
        assert not held()
        assert grants.ksg.revoke(c, gid) == 1
        assert held()


def test_peer_release_and_machine_are_limited(home):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='peer')
        (home / 'state').mkdir(exist_ok=True)
        marker = home / 'state/peer-operator.disabled'
        marker.touch()
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        peer = stamp(by='aegis/operator', release=True)
        kb.add_comment(c, tid, 'apollo', peer)
        kb.add_comment(c, tid, 'apollo', stamp(operator_kind='machine', release=True))
        assert held()
        marker.unlink()
        kb.add_comment(c, tid, 'apollo', peer)
        assert not held()


def test_first_change_wins(home):
    from hermes_cli import kanban_records_pr_state as state
    args = ('change-set', PR, '--head', A, '--merge-base', B, '--base-ref', 'main', '--change-id', PR + ':' + B)
    assert cli(*args, '--proof', 'prose_split', '--from-head', B) == 0
    cli(*args, '--proof', 'generated', '--from-head', B)
    assert state.change_of(REPO, 11, A).proof == 'prose_split'
    assert state.change_of(REPO, 11, B) is None


CHANGE = ('change-set', PR, '--head', A, '--merge-base', B, '--base-ref', 'main', '--change-id', PR + ':' + B,
          '--proof', 'merge_only', '--from-head', B)


def _changes():
    with kb.connect_closing() as c:
        return [tuple(r) for r in c.execute('SELECT repo,number,head_sha,base_ref,merge_base,change_id,patch_id,proof,'
                                            'from_head FROM pr_changes')]


@pytest.fixture
def caller(home, monkeypatch):
    """The real caller_proof, asked by the root profile outside any worker and any gateway."""
    monkeypatch.setattr(rec, 'caller_proof', CALLER_PROOF)
    monkeypatch.setattr(ident, 'operator_label_proven', LABEL_PROVEN)
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: False)
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text('synthetic-token\n')
    return monkeypatch


@pytest.mark.parametrize('mode', ['shadow', 'on'])
@pytest.mark.parametrize('kind', ['worker_run', 'unverified', 'machine', 'wrong token'])
def test_change_set_refuses_every_other_caller(home, caller, capsys, kind, mode):
    boards.switch(home, changes=mode)
    if kind == 'worker_run':   # a worker that presents the token is still a worker
        caller.setattr(ident, 'worker_ancestor_profile', lambda: 'daedalus')
        caller.setenv(kb.OPERATOR_TOKEN_ENV, 'synthetic-token')
    elif kind == 'machine':
        caller.setattr('hermes_cli.profiles.current_profile_name', lambda default=None: 'daedalus')
    elif kind == 'wrong token':
        caller.setenv(kb.OPERATOR_TOKEN_ENV, 'other')
    assert cli(*CHANGE) != 0
    assert (kind if kind != 'wrong token' else 'unverified') in capsys.readouterr().err
    assert _changes() == []


def test_change_set_refuses_a_subagent_that_has_the_token(home, caller, capsys):
    from agent.delegation_context import delegated_child_context
    caller.setenv(kb.OPERATOR_TOKEN_ENV, 'synthetic-token')
    with delegated_child_context('child'):
        assert cli(*CHANGE) != 0
    assert 'delegate_task child' in capsys.readouterr().err
    assert _changes() == []


@pytest.mark.parametrize('mode, rows', [('off', 0), ('shadow', 1), ('on', 1)])
def test_change_set_writes_for_the_token_holder(home, caller, mode, rows):
    boards.switch(home, changes=mode)
    caller.setenv(kb.OPERATOR_TOKEN_ENV, 'synthetic-token')
    assert (cli(*CHANGE) == 0) == bool(rows)
    assert _changes() == [(REPO.lower(), 11, A, 'main', B, PR + ':' + B, None, 'merge_only', B)] * rows


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
def test_comment_transaction(home, mode, caplog):
    boards.switch(home, holds=mode)
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='fault')
        c.execute('DROP TABLE pr_holds')
        if mode == 'on':
            with pytest.raises(sqlite3.Error):
                kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        else:
            kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        assert bool(kb.list_comments(c, tid)) == (mode != 'on')
        assert caplog.text.count('holds failed in shadow') == (mode == 'shadow')


def test_linear_rebuild(home, monkeypatch):
    monkeypatch.setattr(prs.wire.lt, 'READ_DELAYS', (0.0,))
    fake = prs.wire.FakeLinear()
    a, transport, enr = prs._linear(home, 'a.db', fake)
    tid = kb.create_task(a, title='alpha card', body='synthetic fixture note')
    assert lo.flush(a, tid, transport).status == lo.CONFIRMED
    fake.person_comment(prs.wire._rid(a, 'card', tid), '8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4', stamp(hold=True))
    lin.poll(a, enr, transport)
    b, transport, enr = prs._linear(home, 'b.db', fake)
    lin.rebuild(b, enr, transport)
    for c in (a, b):
        assert [tuple(r) for r in c.execute('SELECT repo,number,held_head,blocks,set_proof FROM pr_holds')] == [
            (REPO.lower(), 11, A, 'all', 'machine')]
        for table in ('pr_links', 'pr_changes'):
            assert not c.execute(f'SELECT * FROM {table}').fetchall()
        c.close()

def test_grant_repeat_cannot_replace_operator_release(home):
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(release=True))
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        grants._child_comment(tid, stamp(release=True), gid)
        assert grants.ksg.revoke(c, gid) == 1
        assert not held()


def test_human_review_claim_keeps_operator_authority(home, monkeypatch):
    from tests.hermes_cli import test_kanban_human_review_sendback as human
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='review', assignee='builder', session_id=human.SESSION)
        run = kb.claim_task(c, tid)
        assert kb.request_review(c, tid, summary='ready', reviewer='human', expected_run_id=run.current_run_id)
        rid = human._claim(monkeypatch, tid)
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(release=True), run_id=rid + 1)
        assert held()
        kb.add_comment(c, tid, 'apollo', stamp(release=True), run_id=rid)
        assert not held()


def test_child_comment_is_not_an_implementer(home, monkeypatch):
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with kb.connect_closing() as c:
        tid = prs._card(c)
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        monkeypatch.setattr(rec, 'own_run', lambda c, tid: 1)
        monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: 'worker')
        grants._child_comment(tid, 'lands-after: x/y#7', None, author='worker')
        assert not c.execute('SELECT * FROM pr_links').fetchall()
        kb.add_comment(c, tid, 'worker', 'lands-after: x/y#7')
        assert c.execute('SELECT to_number FROM pr_links').fetchone()[0] == 7


def test_import_requires_local_release(home, tmp_path):
    from hermes_cli.kanban_transfer import export_board, import_board
    kb.create_board('src')
    with kb.connect_closing(board='src') as c:
        tid = kb.create_task(c, title='import', board='src')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(release=True))
        assert not held()
    board = import_board(export_board('src', str(tmp_path / 'x.tar.gz'))['archive'])['board']
    assert held()[0].set_proof == 'imported'
    with kb.connect_closing(board=board) as c:
        kb.add_comment(c, tid, 'apollo', stamp(release=True))
        assert not held()


def test_retarget_conflict_not_reported_as_replay(home):
    args = ('change-set', PR, '--head', A, '--change-id', PR + ':' + A)
    first = (*args, '--merge-base', B, '--base-ref', 'main', '--proof', 'first')
    assert cli(*first) == cli(*first) == 0
    assert cli(*args, '--merge-base', A, '--base-ref', 'release', '--proof', 'retarget', '--from-head', A) != 0
    from hermes_cli import kanban_records_pr_state as state
    assert state.change_of(REPO, 11, A).base_ref == 'main'


def test_triage_first_line_marker(home):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='triage', triage=True)
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        assert kb.triage_resolve_task(c, tid, to='todo', reason='lands-after: x/y#7', actor='apollo')[0]
        assert [link.to_number for link in state.links(REPO, 11)] == [7]


def test_card_hold_excludes_works_on(home, caplog):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='helper')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='works_on', source='opened')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        assert not held()
        assert tid in caplog.text and 'No implementing PR' in caplog.text


def test_later_release_preserves_direct_release(home):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='two heads')
        for head in (A, B):
            kb.add_comment(c, tid, 'apollo', stamp(head, hold=True))
            assert held(head)
            kb.add_comment(c, tid, 'apollo', stamp(head, release=True))
        assert not held(A) and not held(B)


def test_missing_ownership_is_diagnosed(home, caplog):
    boards.switch(home, holds='shadow', links='shadow')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='unmapped')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait\nlands-after: x/y#7')
        assert c.execute('SELECT reason FROM pr_holds').fetchone()[0] == 'wait'
        assert 'records.prs' in caplog.text and tid in caplog.text


def test_operator_files_with_a_bom_are_read(home):
    """PowerShell saves JSON with a BOM; the approver list then denied its approver and a batch did not load."""
    from hermes_cli import kanban_records_pr_state as state
    (home / 'config').mkdir(exist_ok=True)
    (home / 'config/operator-approvers.json').write_text(
        json.dumps({'approvers': ['boomerang/operator']}), encoding='utf-8-sig')
    assert state._can_release({'by': 'boomerang/operator'})
    path = home / 'batch.json'
    path.write_text(json.dumps([dict(repo=REPO, number=11, cause='operator', reason='why', set_at=123,
                                     set_by='reader')]), encoding='utf-8-sig')
    assert cli('hold', 'set', '--batch', str(path)) == 0
    assert [h.reason for h in held(B)] == ['why']


@pytest.mark.parametrize('first', ['grant', 'operator'])
def test_operator_release_outlives_a_grant_release(home, first):
    """83dc926c3101: the row kept one release, so revoking the grant also undid the operator's for the other head."""
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        steps = [lambda: grants._child_comment(tid, stamp(release=True), gid),
                 lambda: kb.add_comment(c, tid, 'apollo', stamp(B, release=True))]
        for step in steps if first == 'grant' else reversed(steps):
            step()
        assert not held(A) and not held(B, carried=A)   # the grant's release stands while it lives
        assert grants.ksg.revoke(c, gid) == 1
        assert not held(B, carried=A)
        assert held(A) and held('c' * 40, carried=A)


def test_operator_release_keeps_a_live_grant_release_of_another_head(home):
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    other = 'c' * 40
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        grants._child_comment(tid, stamp(other, release=True), gid)
        kb.add_comment(c, tid, 'apollo', stamp(B, release=True))
        assert not held(other, carried=A) and not held(B, carried=A) and held(A)
        assert grants.ksg.revoke(c, gid) == 1
        assert held(other, carried=A) and not held(B, carried=A)


def test_grant_repeat_of_an_operator_release_keeps_the_live_grant_release(home):
    """a1c67690111b: the repeat replaced the grant's release of another head."""
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    other = 'c' * 40
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        grants._child_comment(tid, stamp(other, release=True), gid)
        kb.add_comment(c, tid, 'apollo', stamp(B, release=True))
        grants._child_comment(tid, stamp(B, release=True), gid)
        assert not held(other, carried=A) and not held(B, carried=A) and held(A)


@pytest.mark.parametrize('kind', ['machine', ' Machine ', 'MACHINE', 'machine '])
def test_machine_is_read_as_the_review_writer_reads_it(home, kind):
    """fbb8c4d42fb2: another spelling of machine released an approval hold and a card hold."""
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='machine')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(operator_kind=kind, release=True))
        assert [h.blocks for h in held()] == ['all']
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: release\n' + stamp(operator_kind=kind))
        assert [h.blocks for h in held()] == ['all', 'derived']


def _run_here(c, tid):
    """Make this process the worker of the card's current run, as the dispatcher stamps it."""
    from hermes_cli.kanban_db_dispatch import _process_fingerprint
    run = kb.get_task(c, tid).current_run_id
    c.execute('UPDATE task_runs SET worker_pid=?, worker_started_at=? WHERE id=?',
              (os.getpid(), _process_fingerprint(os.getpid()), run))
    assert rec.own_run(c, tid) == run
    return run


@pytest.mark.parametrize('reviews', ['off', 'on'])
def test_review_run_cannot_order_the_pr_it_reviews(home, monkeypatch, reviews):
    """cd1668082997: a dispatched review run is the card's current run too."""
    from hermes_cli import kanban_records_pr_state as state
    boards.switch(home, holds='on', links='on', prs='on', reviews=reviews)
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('worker', 'worker_run'))
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='ordered', assignee='builder')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        assert kb.claim_task(c, tid)
        run = _run_here(c, tid)
        kb.add_comment(c, tid, 'builder', 'lands-after: x/y#7', run_id=run)
        assert cli('lands-after', PR, 'x/y#8') == 0
        assert kb.request_review(c, tid, summary='ready', reviewer='critic', expected_run_id=run)
        c.execute('UPDATE task_runs SET worker_pid=NULL')   # the builder's process is gone
        assert kb.claim_review_task(c, tid)
        run = _run_here(c, tid)
        kb.add_comment(c, tid, 'critic', 'lands-after: x/y#9', run_id=run)
        assert cli('lands-after', PR, 'x/y#10') != 0
        assert [link.to_number for link in state.links(REPO, 11)] == [7, 8]


def test_import_keeps_the_earlier_release_in_the_cards_comments(home, tmp_path, monkeypatch):
    """45072728cc4c: the import reopens the hold. Who released it, at which head and when comes with the card."""
    from hermes_cli.kanban_transfer import export_board, import_board
    kb.create_board('src')
    release = stamp(B, release=True)
    # The comment and the lift each read the clock. An hour ago, so the import's own time cannot pass for theirs.
    released_at = int(time.time()) - 3600
    with monkeypatch.context() as m, kb.connect_closing(board='src') as c:
        m.setattr(time, 'time', lambda: released_at)
        tid = kb.create_task(c, title='import', board='src')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', release)
        (h,) = c.execute('SELECT lifted_by, lifted_at, lifted_head FROM pr_holds').fetchall()
        assert (h[0], h[2]) == ('apollo', B) and not held(B, carried=A)
    board = import_board(export_board('src', str(tmp_path / 'x.tar.gz'))['archive'])['board']
    with kb.connect_closing(board=board) as c:
        assert [h.board for h in held(B, carried=A)] == [board]
        assert (h[0], release, h[1]) in [(x.author, x.body, x.created_at) for x in kb.list_comments(c, tid)]


def test_operator_release_from_before_the_upgrade_outlives_a_grant(home):
    """a1c67690111b: the row was released by an operator while pr_holds had no operator_heads."""
    from tests.hermes_cli import test_kanban_sign_grants as grants
    with (home / 'config.yaml').open('a') as f:
        f.write("kanban: {sign_grants: 'on'}\n")
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='signed')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(B, release=True))
        c.execute('UPDATE pr_holds SET operator_heads=NULL')
        gid = grants._mint(tid, verbs=['approve', 'release'])['grant_id']
        grants._child_comment(tid, stamp(release=True), gid)
        assert not held(A) and grants.ksg.revoke(c, gid) == 1
        assert held(A) and not held(B, carried=A)


def test_holds_are_read_on_a_board_without_the_new_column(home):
    """a96d82478c76: a read never migrates, so a board nobody has written to since the upgrade has the old table."""
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='old')
        kb.add_comment(c, tid, 'apollo', stamp(hold=True))
        kb.add_comment(c, tid, 'apollo', stamp(release=True))
        c.execute('ALTER TABLE pr_holds DROP COLUMN operator_heads')
        assert not held(A)
        c.execute('UPDATE pr_holds SET lifted_at=NULL, lifted_by=NULL, lifted_head=NULL')
        assert [h.operator_heads for h in held(A)] == [None]


SHA = '4b31563782ef3345e7524f235e22662094d1c528'


def _builder(home, monkeypatch, c, *numbers):
    """A claimed card whose current run is this process, implementing PRs ``numbers``."""
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('builder', 'worker_run'))
    tid = kb.create_task(c, title='stacked', assignee='builder')
    for n in numbers:
        prs.krp._link(c, tid, prs.krp._one_ref(f'{REPO}#{n}'), role='implements', source='opened')
    assert kb.claim_task(c, tid)
    return tid, _run_here(c, tid)


def _links(c):
    return [tuple(r) for r in c.execute('SELECT number, to_repo, to_number, proof FROM pr_links ORDER BY id')]


@pytest.mark.parametrize('mode', ['shadow', 'on'])
@pytest.mark.parametrize('note', ['', ' (which stacks on #1074@56f4a8bd)', ' x/y#3'])
def test_parent_line_as_workers_write_it(home, monkeypatch, mode, note):
    boards.switch(home, links=mode, prs=mode)
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}{note}\n\ntext', run_id=run)
        kb.add_comment(c, tid, 'builder', f'stacked-on: #8@{SHA[:7]}', run_id=run)
        kb.add_comment(c, tid, 'builder', f'stacked-on: other/repo#9@{SHA}', run_id=run)   # no branch of ours is cut there
        assert _links(c) == [(11, REPO.lower(), 7, 'worker_run'), (11, REPO.lower(), 8, 'worker_run')]


def test_parent_line_of_a_card_with_several_prs(home, monkeypatch):
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11, 12, 13)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        assert [link[:3:2] for link in _links(c)] == [(11, 7), (12, 7), (13, 7)]
        c.execute('DELETE FROM pr_links')
        for n in (11, 12):   # a chain inside the card: nobody waits for a later PR
            kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#{n}@{SHA}', run_id=run)
        assert [link[:3:2] for link in _links(c)] == [(12, 11), (13, 11), (13, 12)]


@pytest.mark.parametrize('prs_mode', ['shadow', 'on'])
@pytest.mark.parametrize('mode', ['shadow', 'on'])
@pytest.mark.parametrize('how', ['opened', 'handback', 'timeout'])
@pytest.mark.parametrize('board', ['default', 'other'])
def test_parent_named_before_the_pr_exists(home, monkeypatch, prs_mode, mode, how, board):
    boards.switch(home, links=mode, prs=prs_mode)
    if board != 'default':
        kb.create_board(board)
    with kb.connect_closing(board=board) as c, kb.connect_closing() as default:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        kb.add_comment(c, tid, 'stranger', f'stacked-on: {REPO}#8@{SHA}')
        assert not _links(default)

        def give():
            if how == 'opened':
                flag = () if board == 'default' else ('--board', board)
                assert prs._cli(*flag, 'records', 'pr-opened', REPO, '11', '--head-ref', f'builder/{tid}-x') == 0
            elif how == 'timeout':
                with kb.write_txn(c):
                    prs.krp.record_timeout(c, tid, {'pr': PR}, run)
            else:
                with kb.write_txn(c):
                    prs.krp.record_handback(c, tid, {'own_prs': [PR]}, run_id=run)
        give()
        assert _links(default) == [(11, REPO.lower(), 7, 'worker_run')]
        default.execute('UPDATE pr_links SET ended_at=created_at')
        give()
        assert len(_links(default)) == 1   # an ended link stays ended
        assert 'records_default' not in [r[1] for r in c.execute('PRAGMA database_list')]


def test_review_run_line_makes_no_link_when_the_pr_comes_later(home, monkeypatch):
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'critic', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        c.execute("UPDATE task_runs SET role='review' WHERE id=?", (run,))
        with kb.write_txn(c):
            prs.krp.record_handback(c, tid, {'own_prs': [PR]}, run_id=run)
        assert not _links(c)


def test_script_mirrors_a_ledger_hold_but_no_lift(home, monkeypatch):
    """A cron job that writes hermes-home's ledger is 'unverified'. Its hold was refused, so the table read as free."""
    path = home / 'batch.json'
    row = dict(repo=REPO, number=11, cause='worker_draft', reason='why', set_at=123, set_by='tick run 1 (t_1)', reads=None)
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('default', 'unverified'))
    path.write_text(json.dumps([row]))
    assert cli('hold', 'set', '--batch', str(path)) == 0
    assert [(h.set_by, h.set_proof, h.set_at) for h in held()] == [('tick run 1 (t_1)', 'unverified', 123)]
    path.write_text(json.dumps([dict(row, number=12), dict(row, number=13, lifted_head=A, lifted_at=234, lifted_by='x')]))
    assert cli('hold', 'set', '--batch', str(path)) != 0
    assert cli('hold', 'lift', PR, '--every-head') != 0
    with kb.connect_closing() as c:
        assert [tuple(r) for r in c.execute('SELECT number, lifted_at FROM pr_holds')] == [(11, None)]


def test_a_ledger_hold_keeps_its_session_event_and_head(home, monkeypatch):
    """None = the row does not know, '' = the setter gave none. A replay fills in only what a row does not know."""
    path = home / 'batch.json'
    old = dict(repo=REPO, number=11, reason='why', set_at=123, set_by='apollo')
    row = dict(old, session='own', until='+6h', set_head=B.upper())

    def replay(*rows):
        path.write_text(json.dumps(rows))
        assert cli('hold', 'set', '--batch', str(path)) == 0
        return [(h.session, h.until, h.set_head) for h in held()]
    assert replay(old) == [(None, None, None)]
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('default', 'unverified'))
    assert replay(row) == [(None, None, None)]   # a script cannot make the operator's hold its own, or end it
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
    assert replay(dict(old, session='', until='+6h')) == [('', '+6h', None)]
    assert replay(dict(old, session='', until='+6h', set_head='')) == [('', '+6h', '')]
    assert replay(old) == [('', '+6h', '')]
    assert replay(row, row) == [('', '+6h', ''), ('own', '+6h', B)]   # another hold of the same second
    assert cli('hold', 'lift', PR, '--head', A) == 0
    assert replay(row) == []   # held() asks at A: the replay did not reopen it
    for bad in (dict(session=5), dict(set_head='abc')):
        path.write_text(json.dumps([dict(old, number=12, **bad)]))
        assert cli('hold', 'set', '--batch', str(path)) != 0


def test_a_replay_brings_a_missed_lift_and_never_drops_an_open_hold(home):
    path = home / 'batch.json'
    base = dict(repo=REPO, number=11, reason='why', set_at=123, set_by='apollo')
    old, new = (dict(base, session=name, until='', set_head='') for name in ('old', 'new'))

    def lift(at, head):
        return dict(lifted_at=at, lifted_head=head, lifted_by='apollo')

    def replay(*rows):
        path.write_text(json.dumps(rows))
        assert cli('hold', 'set', '--batch', str(path)) == 0
        return [[h.session for h in held(head)] for head in (A, B)]
    assert replay(dict(base, **lift(124, A))) == [[], [None]]
    assert replay(new, dict(old, **lift(124, A))) == [['new'], ['old', 'new']]   # the lifted row was not the open one's
    assert replay(dict(new, **lift(130, A))) == [[], ['old', 'new']]
    assert replay(new) == [[], ['old', 'new']]   # nor is it reopened
    assert replay(dict(new, **lift(129, B))) == [[], ['old', 'new']]   # an older lift changes nothing
    assert replay(dict(new, **lift(131, B))) == [['new'], ['old']]
    assert replay(dict(new, **lift(124, None)), dict(old, **lift(124, None))) == [[], []]
    assert replay(dict(new, **lift(140, A))) == [[], []]   # lifted for every head: stays so
    path.write_text(json.dumps([dict(base, number=12, lifted_at=124, lifted_by='apollo')]))
    assert cli('hold', 'set', '--batch', str(path)) != 0   # every head has to be said


def test_a_replay_takes_a_row_that_knows_less_only_when_no_other_hold_can_be_meant(home):
    from hermes_cli import kanban_records_pr_state as state
    path = home / 'batch.json'
    base = dict(repo=REPO, number=11, reason='why', set_at=123, set_by='apollo')
    lifted = dict(base, lifted_at=124, lifted_head=A, lifted_by='apollo')

    def replay(*rows, number=11):
        path.write_text(json.dumps([dict(row, number=number) for row in rows]))
        assert cli('hold', 'set', '--batch', str(path)) == 0
        return [[h.session for h in state.active_holds(REPO, number, head, approval_kind='owner')] for head in (A, B)]
    # the row that has this lift is meant, not the open one that knows more
    assert replay(lifted) == [[], [None]] and replay(lifted, dict(base, session='new')) == [['new'], [None, 'new']]
    for _ in range(2):
        assert replay(lifted) == [['new'], [None, 'new']]
    # a lift of the board, then the one hold there is, replayed with more said
    assert replay(base, number=12) == [[None], [None]]
    assert cli('hold', 'lift', f'{REPO}#12', '--every-head') == 0
    assert replay(dict(base, session='own'), number=12) == [[], []]
    # two open rows, a lift that names neither: both stay
    assert replay(dict(base, session='a'), dict(base, session='b'), number=13) == [['a', 'b']] * 2
    for _ in range(2):
        assert replay(lifted, number=13)[0] == ['a', 'b']


_OWN = dict(session='s1', until='', set_head='')


@pytest.mark.parametrize('first, again, held_again', [
    ([{}, {}], [{}, {}], 0),                              # Prism 342942510a86: two ledger rows alike
    ([dict(session='a'), dict(session='b')], [{}], 0),    # its second shape: either row can be meant, both lifted
    ([{}], [_OWN, _OWN], 0),                              # Prism 0a06361afd26: one hold, given twice
    ([{}], [dict(session='a'), dict(session='b')], 2),    # two holds, one row: which one was lifted is not known
])
def test_a_lift_of_the_board_outlasts_every_replay(home, first, again, held_again):
    from hermes_cli import kanban_records_pr_state as state
    path = home / 'batch.json'
    base = dict(repo=REPO, number=11, reason='why', set_at=123, set_by='apollo')

    def replay(rows):
        path.write_text(json.dumps([dict(base, **row) for row in rows]))
        assert cli('hold', 'set', '--batch', str(path)) == 0
        with kb.connect_closing() as c:
            count = c.execute('SELECT count(*) FROM pr_holds').fetchone()[0]
        return count, [len(state.active_holds(REPO, 11, head, approval_kind='owner')) for head in (A, B)]
    replay(first)
    assert cli('hold', 'lift', PR, '--every-head') == 0
    count, active = replay(again)
    assert active == [held_again] * 2
    for _ in range(3):
        assert cli('hold', 'lift', PR, '--every-head') == 0
        assert replay(again) == (count, [0, 0])


@pytest.mark.parametrize('lifted_before', [False, True])
def test_lift_for_every_head(home, lifted_before):
    assert cli('hold', 'set', PR, '--reason', 'until x/y#1 merges') == 0
    assert cli('hold', 'set', PR, '--reason', 'by hand', '--cause', 'label') == 0
    if lifted_before:
        assert cli('hold', 'lift', PR, '--head', A, '--cause', 'operator') == 0
        assert len(held(A)) == 1
    assert cli('hold', 'lift', PR, '--every-head', '--cause', 'operator', '--reason', 'event happened') == 0
    for head in (A, B):
        assert [h.reason for h in held(head)] == ['by hand']
    with pytest.raises(SystemExit):
        cli('hold', 'lift', PR)


@pytest.mark.parametrize('before', [(), (11,)])
def test_prs_given_one_by_one_never_wait_for_each_other(home, monkeypatch, before):
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, *before)
        for n in (11, 12):
            kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#{n}@{SHA}', run_id=run)
        c.commit()
        for n in (11, 12, 13):
            assert cli('pr-opened', REPO, str(n), '--head-ref', f'builder/{tid}-x') == 0
        live = 'SELECT number, to_number FROM pr_links WHERE ended_at IS NULL ORDER BY number, to_number'
        assert [tuple(r) for r in c.execute(live)] == [(12, 11), (13, 11), (13, 12)]


def test_an_explicit_link_to_a_later_pr_stays(home):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        assert cli('lands-after', PR, f'{REPO}#12') == 0
        tid = kb.create_task(c, title='explicit')
        for n in (11, 12):
            prs.krp._link(c, tid, prs.krp._one_ref(f'{REPO}#{n}'), role='implements', source='opened')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#12@{SHA}')
        assert [link.to_number for link in state.links(REPO, 11)] == [12]


def _give(tid, *numbers):
    for n in numbers:
        assert cli('pr-opened', REPO, str(n), '--head-ref', f'builder/{tid}-x') == 0


@pytest.mark.parametrize('actors', ['off', 'on'])
def test_operator_line_before_the_pr_counts_whatever_the_actor_switch(home, monkeypatch, actors):
    boards.switch(home, links='on', prs='on', actors=actors)
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='early')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}')
        monkeypatch.setattr(ident, 'operator_label_proven', lambda name: False)
        monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'absent')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#8@{SHA}')   # only the name
        _give(tid, 11)
        assert [link[2] for link in _links(c)] == [7]


@pytest.mark.parametrize('early', [False, True])
def test_an_explicit_line_outlives_the_inferred_link_it_repeats(home, monkeypatch, early):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, *(() if early else (11,)))
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#12@{SHA}', run_id=run)
        if early:
            kb.add_comment(c, tid, 'builder', f'lands-after: {REPO}#12', run_id=run)
            _give(tid, 11)
        else:
            monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
            assert cli('lands-after', PR, f'{REPO}#12') == 0
        assert [(link.to_number, link.to_head) for link in state.links(REPO, 11)] == [(12, None)]
        _give(tid, 12)
        assert [link.to_number for link in state.links(REPO, 11)] == [12]
        assert len(_links(c)) == 1


@pytest.mark.parametrize('again', [False, True])
def test_a_new_pr_does_not_take_up_a_wait_that_was_ended(home, monkeypatch, again):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        c.execute('UPDATE task_comments SET created_at=100')
        c.execute('UPDATE pr_links SET ended_at=200')
        if again:   # said after the end: a wait of its own
            c.execute("INSERT INTO task_comments(task_id,author,body,run_id,created_at) VALUES(?,'builder',?,?,300)",
                      (tid, f'stacked-on: {REPO}#7@{SHA}', run))
        c.commit()
        _give(tid, 20)
        assert [link.to_number for link in state.links(REPO, 20)] == ([7] if again else [])


def test_an_unproven_author_declares_nothing(home):
    """The dashboard process holds the operator's proof; the person who typed the comment does not."""
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='dashboard')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}\nmerge-hold: wait', unproven_author=True)
        _give(tid, 11)
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#8@{SHA}', unproven_author=True)
        assert not _links(c) and not held()


def test_an_operators_line_from_a_review_run_counts_later(home, monkeypatch):
    from hermes_cli import kanban
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        c.execute("UPDATE task_runs SET role='review' WHERE id=?", (run,))
        monkeypatch.setattr(kanban, '_operator_review_run_id', lambda c, t: run)
        monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        _give(tid, 11)
        assert [link[2:] for link in _links(c)] == [(7, 'operator')]


def _said(c, tid, run, at, body):
    c.execute("INSERT INTO task_comments(task_id,author,body,run_id,created_at) VALUES(?,'builder',?,?,?)", (tid, body, run, at))


def test_a_reviewed_parent_is_not_the_cards_own(home, monkeypatch):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        prs.krp._link(c, tid, prs.krp._one_ref(f'{REPO}#7'), role='works_on', source='stamp')
        _said(c, tid, run, 100, f'stacked-on: {REPO}#7@{SHA}')
        c.execute("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,to_head,set_by,proof,created_at,ended_at) "
                  "VALUES(?,11,'lands_after',?,7,?,'builder','worker_run',100,200)", (REPO.lower(), REPO.lower(), SHA))
        c.commit()
        _give(tid, 20)
        assert not state.links(REPO, 20)


def test_an_ended_explicit_line_does_not_take_over_a_newer_wait(home, monkeypatch):
    from hermes_cli import kanban_records_pr_state as state
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        _said(c, tid, run, 100, f'lands-after: {REPO}#11 {REPO}#12')
        _said(c, tid, run, 300, f'stacked-on: {REPO}#12@{SHA}')
        c.executemany("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,to_head,set_by,proof,created_at,ended_at) "
                      "VALUES(?,11,'lands_after',?,12,?,'builder','worker_run',?,?)",
                      [(REPO.lower(), REPO.lower(), None, 100, 200), (REPO.lower(), REPO.lower(), SHA, 300, None)])
        c.commit()
        _give(tid, 12)
        assert not state.links(REPO, 11)


def test_a_cron_jobs_line_is_not_the_operators_later(home):
    """The hook runs before the comment gets its cron receipt, so it can take the job for the operator."""
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='cron')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}')
        c.execute("UPDATE task_comments SET cron_job='nightly'")
        c.commit()
        _give(tid, 11)
        assert not _links(c)


@pytest.mark.parametrize('token, holds', [('ok', True), ('absent', False)])
def test_the_operators_other_name_holds_a_card_when_the_token_proves_it(home, monkeypatch, token, holds):
    """`apollo/operator` signs one merge-hold in fourteen; those got no row."""
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: token)
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='alias')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        kb.add_comment(c, tid, 'apollo/operator', 'merge-hold: read first')
        assert bool(held()) is holds
        kb.add_comment(c, tid, 'apollo (subagent)', 'merge-hold: release')
        assert bool(held()) is holds
        kb.add_comment(c, tid, 'apollo/operator', 'merge-hold: release')
        assert not held()


@pytest.mark.parametrize('token', ['ok', 'absent'])
def test_a_release_under_the_operators_other_name_survives_a_restore(home, tmp_path, monkeypatch, token):
    """53ea10456030: the live release lifted the hold, and the restored board held the PR again. Without the token the
    gateway's proof is not one for this name: the hold stands on both boards."""
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL_DIR', str(tmp_path / 'journal'))
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL', '1')
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: token)
    stands = 'SELECT reason FROM pr_holds WHERE lifted_at IS NULL'
    snapshot, target = tmp_path / 'before', tmp_path / 'after'
    with kb.connect_closing() as c, closing(sqlite3.connect(snapshot)) as before:
        tid = kb.create_task(c, title='alias')
        prs.krp._link(c, tid, prs.krp._one_ref(PR), role='implements', source='opened')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: read first')
        c.backup(before)
        assert before.execute(stands).fetchall() == [('read first',)]
        kb.add_comment(c, tid, 'apollo/operator', 'merge-hold: release')
        live = [tuple(r) for r in c.execute(stands)]
    assert live == ([] if token == 'ok' else [('read first',)])
    assert kanban_journal_replay.replay_into(None, snapshot, target, since=0).comments_restored == 1
    with closing(sqlite3.connect(target)) as restored:
        assert restored.execute(stands).fetchall() == live


@pytest.fixture
def journaled(home, tmp_path, monkeypatch):
    """Operators under both names, and a journal. Gives (take the snapshot, restore onto it and read one query)."""
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL_DIR', str(tmp_path / 'journal'))
    monkeypatch.setenv('HERMES_KANBAN_JOURNAL', '1')
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    boards.switch(home, holds='on', changes='on', links='on', prs='on', close='on', reviews='on')
    snapshot, target = tmp_path / 'before', tmp_path / 'after'

    def take(c):
        with closing(sqlite3.connect(snapshot)) as before:
            c.backup(before)

    def restore(query):
        result = kanban_journal_replay.replay_into(None, snapshot, target, since=0)
        assert (result.comments_restored, result.comment_record_failures) == (1, 0)
        with closing(sqlite3.connect(target)) as c:
            return c.execute(query).fetchall()
    return take, restore


@pytest.mark.parametrize('body, stands', [('    merge-hold: release', True), ('\n\tmerge-hold: release', True),
                                          ('\n\nmerge-hold: release', False)])
def test_an_indented_release_reads_the_same_after_a_restore(journaled, body, stands):
    """0bf6d8a0726c: the line is an example, not a release. The journal had it without its indent."""
    take, restore = journaled
    query = 'SELECT reason, lifted_at IS NULL FROM pr_holds'
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: read first')
        take(c)
        kb.add_comment(c, tid, 'apollo/operator', body)
        live = [tuple(r) for r in c.execute(query)]
        stored = [tuple(r) for r in c.execute('SELECT body FROM task_comments')]
    assert live == [('read first', stands)]
    assert restore(query) == live
    assert restore('SELECT body FROM task_comments') == stored


@pytest.mark.parametrize('kind', ['machine', 'human'])
@pytest.mark.parametrize('close_when', ['manual', None])   # cfe93a6df617, 9c900c092ae0
def test_a_send_back_leaves_the_same_close_condition_after_a_restore(journaled, monkeypatch, close_when, kind):
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import _coverage
    take, restore = journaled
    monkeypatch.setattr(kb, '_operator_caller_profiles', lambda: {'apollo'})
    closes = 'SELECT kind, detail, state, set_by FROM close_conditions'
    verdicts = 'SELECT kind, verdict, by_actor, proof FROM pr_verdicts WHERE event_id IS NULL ORDER BY id'
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='review', assignee='builder', close_when=close_when)
        run = kb.claim_task(c, tid).current_run_id
        assert kb.request_review(c, tid, summary='ready', reviewer='human', expected_run_id=run)
        take(c)
        before = [tuple(r) for r in c.execute(closes)]
        ok, why = kb.request_changes(c, tid, reason='CI red', claimer='apollo/operator', operator='Apollo: CI red',
                                     operator_kind=kind, session_ref='0123456789ab', coverage=_coverage(close_on='merged'))
        assert ok, why
        live = [tuple(r) for r in c.execute(closes)]
        said = [tuple(r) for r in c.execute(verdicts)]
    assert live == (before if kind == 'machine' else [('merge', None, 'open', 'apollo/operator')])
    assert restore(closes) == live
    # An operator's own proof is not kept: a restored row of his is only `rebuilt`.
    assert said and restore(verdicts) == (said if kind == 'machine' else [(*row[:3], 'rebuilt') for row in said])


@pytest.mark.parametrize('claimer, session, live, kept', [
    ('apollo/operator', '0123456789ab', 'machine', 'machine'), ('ci-watch', '0123456789ab', 'machine', 'machine'),
    ('apollo/operator', None, 'unverified', 'rebuilt')])
def test_a_restored_machine_send_back_has_the_proof_machine_only_where_the_live_row_has(
        journaled, monkeypatch, claimer, session, live, kept):
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import _coverage
    take, restore = journaled
    monkeypatch.setattr(kb, '_operator_caller_profiles', lambda: {'apollo'})
    proofs = 'SELECT proof FROM pr_verdicts WHERE event_id IS NULL'
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='review', assignee='builder')
        run = kb.claim_task(c, tid).current_run_id
        assert kb.request_review(c, tid, summary='ready', reviewer='human', expected_run_id=run)
        take(c)
        ok, why = kb.request_changes(c, tid, reason='CI red', claimer=claimer, operator='Apollo: CI red',
                                     operator_kind='machine', session_ref=session, coverage=_coverage())
        assert ok, why
        assert [r[0] for r in c.execute(proofs)] == [live]
    assert restore(proofs) == [(kept,)]


def test_a_restored_machine_send_back_gives_its_proof_to_no_other_row(journaled, monkeypatch):
    """41168923832b: the restore also ends the review there, and nothing in the comment proves who ended it."""
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import _coverage
    take, restore = journaled
    monkeypatch.setattr(kb, '_operator_caller_profiles', lambda: {'apollo'})
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'absent')
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'unverified'))   # as it reads a caller with no token
    proofs = 'SELECT event_id IS NOT NULL, proof FROM pr_verdicts ORDER BY 1'
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='review', assignee='builder')
        run = kb.claim_task(c, tid).current_run_id
        assert kb.request_review(c, tid, summary='ready', reviewer='human', expected_run_id=run)
        take(c)
        ok, why = kb.request_changes(c, tid, reason='CI red', claimer='ci-watch', operator='Apollo: CI red',
                                     operator_kind='machine', session_ref='0123456789ab', coverage=_coverage())
        assert ok, why
        assert [tuple(r) for r in c.execute(proofs)] == [(0, 'machine'), (1, 'unverified')]
    assert restore(proofs) == [(0, 'machine'), (1, 'rebuilt')]


@pytest.mark.parametrize('author', ['apollo', 'default', 'apollo/operator'])
@pytest.mark.parametrize('line', [
    'merge-hold: release -- read by the operator at c69e5cdc',
    'merge-hold: release (both diffs read)',
    'Merge-Hold: Release. Lands now.',
    '  merge-hold: release wave 3 drafts stay held until their parent has merged',   # stored without the indent
    'Read whole.\nmerge-hold: release for x/y#7 only',
    '```\nmerge-hold: release -- quoted\n```',   # the lander reads inside a code block
    'merge-hold: release\u2028Read by the operator.'])   # one line for the lander
def test_an_operators_release_with_text_on_its_line_is_refused(home, monkeypatch, author, line):
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        before = list(c.iterdump())
        with pytest.raises(ValueError, match='alone on its line.*on the next line.*another word than `release`'):
            kb.add_comment(c, tid, author, line)
        assert list(c.iterdump()) == before


def test_the_comment_command_refuses_a_release_with_a_reason(home, monkeypatch, capsys):
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
    assert prs._cli('comment', tid, 'merge-hold: release -- read', '--author', 'apollo') != 0
    assert 'nothing was posted' in capsys.readouterr().err
    with kb.connect_closing() as c:
        assert not kb.list_comments(c, tid)


CHECKER = """import sys
body = sys.stdin.read()
open(__file__ + '.calls', 'a').write(' '.join(sys.argv[1:]) + chr(10))
if 'crash' in body:
    raise SystemExit('no board')
if 'until:' not in body:
    print('refused: names no end')
    raise SystemExit(4)
if 'later' in body:
    print('HOLDS NO OPEN PR YET: ' + sys.argv[3])
"""


@pytest.fixture
def checker(home):
    """hermes-home's land_hold_comment.py, as the kernel meets it: a program under the fleet root."""
    from hermes_cli.kanban_close_on_guard import _fleet_root
    path = _fleet_root() / 'scripts' / 'lib' / 'land_hold_comment.py'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CHECKER)
    return lambda: (path.with_name(path.name + '.calls').read_text().splitlines()
                    if path.with_name(path.name + '.calls').exists() else [])


def test_a_hold_the_fleet_rule_refuses_is_not_posted(home, checker):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        before = list(c.iterdump())
        with pytest.raises(ValueError, match='^refused: names no end$'):
            kb.add_comment(c, tid, 'apollo', 'Mine.\nmerge-hold: I read it first')
        assert list(c.iterdump()) == before and checker() == [f'check --card {tid}']
        kb.add_comment(c, tid, 'apollo', 'merge-hold: second. until: x/y#7 is merged')
        assert [r[0] for r in c.execute('SELECT reason FROM pr_holds WHERE lifted_at IS NULL')] == [
            'second. until: x/y#7 is merged']


def test_the_writer_is_told_what_the_fleet_rule_says_about_an_accepted_hold(home, checker, monkeypatch, capsys):
    import json

    from tools import kanban_tools as kt
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    monkeypatch.setattr(kt, '_persisted_identity', lambda: 'default')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
    for body, said in ('merge-hold: later. until: x/y#7 is merged', [f'HOLDS NO OPEN PR YET: {tid}']), \
            ('merge-hold: until: x/y#7 is merged', []):
        assert prs._cli('comment', tid, body, '--author', 'apollo') == 0
        assert capsys.readouterr().out.splitlines()[1:] == said
        assert json.loads(kt._handle_comment({'task_id': tid, 'body': body})).get('hold_note', '').splitlines() == said
    with kb.connect_closing() as c:
        assert len(kb.list_comments(c, tid)) == 4


def test_the_fleet_rule_is_asked_only_about_a_comment_that_can_hold(home, checker):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        for author, body in [('worker', 'merge-hold: mine'), ('apollo', 'I would post merge-hold: x'), ('apollo', 'hi')]:
            kb.add_comment(c, tid, author, body)
        assert checker() == []


def test_a_checker_that_fails_refuses_nothing(home, checker):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: crash')
        assert [r[0] for r in c.execute('SELECT reason FROM pr_holds WHERE lifted_at IS NULL')] == ['crash']


@pytest.mark.parametrize('body', ['merge-hold: release', 'merge-hold: release\nRead by the operator at c69e5cdc.',
                                  'Read whole.\r\nmerge-hold: RELEASE  \r\nIt lands now.'])
def test_a_bare_release_lifts_with_its_reason_on_the_next_line(home, body):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        kb.add_comment(c, tid, 'apollo', 'merge-hold: wait')
        kb.add_comment(c, tid, 'apollo', body)
        assert [r[0] for r in c.execute('SELECT lift_reason FROM pr_holds WHERE lifted_at IS NOT NULL')] in (
            ['release'], ['RELEASE'])
        assert not c.execute('SELECT 1 FROM pr_holds WHERE lifted_at IS NULL').fetchall()


def test_what_is_no_operators_release_line_is_still_stored(home):
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        for author, body in [('worker', 'merge-hold: release -- mine'), ('unverified:apollo', 'merge-hold: release -- x'),
                             ('apollo', 'I wrote merge-hold: release -- read'),
                             ('apollo', 'merge-hold: released only after the roll')]:
            kb.add_comment(c, tid, author, body)
        assert [r[0] for r in c.execute('SELECT reason FROM pr_holds WHERE lifted_at IS NULL')] == [
            'released only after the roll']


@pytest.mark.parametrize('body, holds', [('Read whole.\u2028merge-hold: release -- quoted', False),
                                         ('merge-hold: wait\u2028merge-hold: release', True)])
def test_a_hold_is_recorded_from_the_lines_the_lander_reads(home, body, holds):
    from gateway.kanban_wake_queue import merge_hold
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
        kb.add_comment(c, tid, 'apollo', body)
        assert merge_hold(tid, lambda: kb.list_comments(c, tid), lambda: False) is holds
        assert bool(c.execute('SELECT 1 FROM pr_holds WHERE lifted_at IS NULL').fetchall()) is holds


def _live(c):
    return [tuple(r) for r in c.execute('SELECT number, to_number FROM pr_links WHERE ended_at IS NULL ORDER BY number, to_number')]


def test_lands_after_says_what_it_wrote(home, monkeypatch, capsys):
    """76f1d5468b8f: taking over the inferred link was reported as 0 rows, like a repeat that writes nothing."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#12@{SHA}', run_id=run)
    monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
    assert cli('lands-after', PR, f'{REPO}#12') == 0
    assert '1 row(s) written' in capsys.readouterr().out
    assert cli('lands-after', PR, f'{REPO}#12') == 0
    out = capsys.readouterr().out
    assert 'already declared' in out and '0 row(s) written' in out


@pytest.mark.parametrize('mode', ['shadow', 'on'])
@pytest.mark.parametrize('state, live', [('CLOSED', []), ('OPEN', [(11, 7)]), ('MERGED', [(11, 7)]), (None, [(11, 7)])])
def test_replay_leaves_no_live_link_to_a_closed_parent(home, monkeypatch, mode, state, live):
    boards.switch(home, links=mode, prs=mode)
    asked = []

    def query(repo, number):
        asked.append((repo, number, c.in_transaction))
        return state and {'state': state}
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', query)
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        for _ in range(2):   # the second hand-back has nothing to ask
            with kb.write_txn(c):
                prs.krp.record_handback(c, tid, {'own_prs': [PR]}, run_id=run)
        assert _live(c) == live and asked == [(REPO.lower(), 7, False)]


def test_a_closed_parent_ends_the_link_of_a_named_boards_worker(home, monkeypatch):
    """4b0debda1f9c: the worker has its own board pinned, and the links are on the default board."""
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, number: {'state': 'CLOSED'})
    kb.create_board('project')
    monkeypatch.delenv('HERMES_KANBAN_SANDBOX')   # kanban-sandbox: off — the pin is what is tested; the home is tmp
    monkeypatch.setenv('HERMES_KANBAN_DB', str(kb._board_db_path_ignoring_pin('project')))
    assert home in kb.kanban_db_path().parents and home in kb._board_db_path_ignoring_pin('default').parents
    with kb.connect_closing() as c, kb.connect_closing(kb._board_db_path_ignoring_pin('default')) as default:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        with kb.write_txn(c):
            prs.krp.record_handback(c, tid, {'own_prs': [PR]}, run_id=run)
        assert _links(default) and not _live(default)


def test_a_link_declared_while_github_is_asked_stays(home, monkeypatch):
    """899bc392b947"""
    def query(repo, number):
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
        assert cli('lands-after', PR, f'{REPO}#7') == 0
        return {'state': 'CLOSED'}
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', query)
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        with kb.write_txn(c):
            prs.krp.record_handback(c, tid, {'own_prs': [PR]}, run_id=run)
        assert _live(c) == [(11, 7)]


@pytest.mark.parametrize('slow, asked_for, live', [(False, [7, 8], []), (True, [7], [(11, 8), (12, 8)])])
def test_a_hand_back_asks_once_per_parent_and_not_for_long(home, monkeypatch, slow, asked_for, live):
    """128004294a33, ba7bd1bb8e07"""
    from hermes_cli import kanban_records_pr_state as state
    asked, clock = [], [0.0]

    def query(repo, number):
        asked.append(number)
        clock[0] += kanban_open_pr.QUERY_TIMEOUT_SECONDS if slow else 0
        return {'state': 'CLOSED'}
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', query)
    monkeypatch.setattr(state, 'time', SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}\nstacked-on: {REPO}#8@{SHA}', run_id=run)
        with kb.write_txn(c):
            prs.krp.record_handback(c, tid, {'own_prs': [PR, f'{REPO}#12']}, run_id=run)
        assert (asked, _live(c)) == (asked_for, live)


def test_a_line_that_names_its_pr_is_not_ended_by_another_pr(home, monkeypatch):
    """4a5ff529050e"""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        _said(c, tid, run, 100, f'lands-after: {REPO}#20 {REPO}#7')
        c.execute("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,set_by,proof,created_at,ended_at) "
                  "VALUES(?,11,'lands_after',?,7,'builder','worker_run',100,200)", (REPO.lower(), REPO.lower()))
        c.commit()
        _give(tid, 20)
        assert _live(c) == [(20, 7)]


def test_rebuild_reads_a_short_line_of_a_card_that_has_the_parent_too(home, monkeypatch):
    """28ef63c3b519"""
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#12@{SHA}', run_id=run)
        kb.add_comment(c, tid, 'builder', 'lands-after: #12', run_id=run)
        _give(tid, 12)
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
        assert _live(c) == [(11, 12)]


@pytest.mark.parametrize('later, waits', [
    ([(HOME, 14, 30)], [(HOME, 14)]),
    ([(HOME, 14, 30), (REPO.lower(), 12, 30)], [(HOME, 14)]),   # both at once: the successor's repo comes first
    ([(REPO.lower(), 12, 30)], [(REPO.lower(), 12)]),           # nothing there: the repo of the line, as before
    ([(HOME, 14, 30), (HOME, 15, 30)], []),
    ([(REPO.lower(), 12, 25), (HOME, 14, 50)], [(REPO.lower(), 12)]),   # 8651c143b844: it had #12 when #13 left
    ([(REPO.lower(), 12, 40), (HOME, 14, 50)], [(REPO.lower(), 12)]),   # it had none then: the next one it got
    ([(HOME, 14, 40), (REPO.lower(), 12, 50)], [(HOME, 14)]),
])
def test_the_wait_stays_in_the_repo_of_a_named_successor_that_is_reassigned(home, monkeypatch, later, waits):
    """Prism da017ce7ffdd: after a park into another repo, the next PR was looked for in the repo of the line only."""
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        _said(c, tid, run, 10, 'lands-after: #7')
        for (repo, number), at, ended, reason in [((REPO.lower(), 11), 5, 20, 'superseded'), ((HOME, 13), 20, 30, 'reassigned'),
                                                  *((pr[:2], pr[2], None, None) for pr in later)]:
            c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at,ended_at,end_reason) "
                      "VALUES(?,?,?,'implements','handback',?,?,?)", (tid, repo, number, at, ended, reason))
        c.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,'routed_pr_superseded',?,20)",
                  (tid, json.dumps({'targets': [dict(closed=PR, successor=f'{HOME}#13')]})))
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
        assert [tuple(r) for r in c.execute('SELECT repo,number FROM pr_links WHERE to_repo=? AND to_number=7',
                                            (REPO.lower(),))] == waits


@pytest.mark.parametrize('line', ['lands-after: #7', f'lands-after: {REPO}#7', f'stacked-on: #7@{SHA}'])
@pytest.mark.parametrize('recorded, ended, waits', [
    (20, None, [(HOME, 13)]),
    (20, 30, [(REPO.lower(), 12)]),   # the history of the finding: #13 is reassigned
    (1, None, [(HOME, 13)]),          # as `records rebuild` stores it: from the start of the run
    (8, None, []),                    # the card had both when the line was written: it can be about either
])
def test_a_successor_recorded_on_the_declaring_run_keeps_the_wait(home, monkeypatch, line, recorded, ended, waits):
    """Prism 296b8c5694d5: the park ends the run that wrote the line, and its hand-back dated the successor from the
    run's start, so the card seemed to have two PRs when the line was written."""
    if line.startswith('stacked-on'):   # a branch is cut from its own repo
        waits = [pr for pr in waits if pr[0] == REPO.lower()]
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        c.execute('UPDATE task_runs SET started_at=1,ended_at=20 WHERE id=?', (run,))
        _said(c, tid, run, 10, line)
        for repo, number, source, run_id, at, end, reason in [
                (REPO.lower(), 11, 'opened', None, 5, 20, 'superseded'),
                (HOME, 13, 'handback', run, recorded, ended, ended and 'reassigned'),
                *([(REPO.lower(), 12, 'opened', None, 25, None, None)] if ended else [])]:
            c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at,ended_at,end_reason) "
                      "VALUES(?,?,?,'implements',?,?,?,?,?)", (tid, repo, number, source, run_id, at, end, reason))
        c.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,'routed_pr_superseded',?,20)",
                  (tid, json.dumps({'targets': [dict(closed=PR, successor=f'{HOME}#13')]})))
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
        assert [tuple(r) for r in c.execute('SELECT repo,number FROM pr_links WHERE to_repo=? AND to_number=7',
                                            (REPO.lower(),))] == waits


@pytest.mark.parametrize('line', ['lands-after: #7', f'lands-after: {REPO}#7'])
@pytest.mark.parametrize('recorded', [20, 1])   # by the hand-back; as `records rebuild` stores it, from the run's start
def test_a_successor_in_the_same_repo_recorded_on_the_declaring_run_keeps_the_wait(home, monkeypatch, line, recorded):
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        c.execute('UPDATE task_runs SET started_at=1,ended_at=20 WHERE id=?', (run,))
        _said(c, tid, run, 10, line)
        for number, source, run_id, at, end in [(11, 'opened', None, 5, 20), (12, 'handback', run, recorded, None)]:
            c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at,ended_at,end_reason) "
                      "VALUES(?,?,?,'implements',?,?,?,?,?)",
                      (tid, REPO.lower(), number, source, run_id, at, end, end and 'superseded'))
        c.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,'routed_pr_superseded',?,20)",
                  (tid, json.dumps({'targets': [dict(closed=PR, successor=f'{REPO}#12')]})))
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
        assert [tuple(r) for r in c.execute('SELECT repo,number,to_repo,to_number FROM pr_links')] == [
            (REPO.lower(), 12, REPO.lower(), 7)]


@pytest.mark.parametrize('line', ['lands-after: #7', f'lands-after: {REPO}#7'])
@pytest.mark.parametrize('links, merged, live', [('off', False, []), ('off', True, []), ('shadow', False, [12, 13])])
def test_a_successor_keeps_the_wait_when_the_closed_pr_has_no_row(home, monkeypatch, line, links, merged, live):
    """ea0d35c0aa67: the delivery of #11 was missed, and the card got #13 after the line. The wait went to #13."""
    clock = [1000]
    monkeypatch.setattr(time, 'time', lambda: float(clock[0]))
    states = {11: {'state': 'CLOSED'}, **({13: {'state': 'MERGED', 'merged_at': '1970-01-01T00:16:58Z'}} if merged else {})}
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, n, **_: states.get(n, {'state': 'OPEN'}))
    monkeypatch.setattr(kanban_open_pr, '_default_query', lambda: kanban_open_pr.query_pr_state)   # None under pytest
    monkeypatch.setattr(kanban_superseded_open, '_default_thread', lambda: lambda repo, n: {
        'body': f'for {tid}', 'comments': [{'body': f'CLOSED: SUPERSEDED-BY #12 [card {tid}]',
                                           'login': 'ang-fleet-interactive[bot]', 'assoc': 'NONE'}] if n == 11 else []})
    boards.switch(home, links=links, prs='on')

    def waiting():
        return [n for n, in c.execute('SELECT number FROM pr_links WHERE to_number=7 AND ended_at IS NULL ORDER BY number')]

    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='x', assignee='builder')
        assert kb.claim_task(c, tid)
        run = _run_here(c, tid)
        clock[0] = 1010
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        clock[0] = 1015
        assert cli('pr-opened', REPO, '13', '--head-ref', f'builder/{tid}-x') == 0
        clock[0] = 1020
        kb.complete_task(c, tid, summary='done', superseded_by=f'{REPO}#12', expected_run_id=run, metadata={
            'pr_urls': [f'https://github.com/{REPO}/pull/{n}' for n in ((11, 13) if merged else (11,))]})
        assert c.execute("SELECT count(*) FROM task_events WHERE kind='routed_pr_superseded'").fetchone()[0] == 1
        assert waiting() == live
        if links == 'off':
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
            assert waiting() == [12]


@pytest.mark.parametrize('line', [f'stacked-on: #7@{"a" * 40}', 'lands-after: #7'])
@pytest.mark.parametrize('links', ['shadow', 'off'])
def test_a_park_of_a_pr_the_card_only_works_on_leaves_the_wait_of_its_own(home, monkeypatch, line, links):
    """d860446be36e: #11 has a row, of another role, so its delivery was not missed: the line is about #13."""
    clock = [1000]
    monkeypatch.setattr(time, 'time', lambda: float(clock[0]))
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, n, **_: {'state': 'CLOSED' if n == 11 else 'OPEN'})
    monkeypatch.setattr(kanban_open_pr, '_default_query', lambda: kanban_open_pr.query_pr_state)   # None under pytest
    monkeypatch.setattr(kanban_superseded_open, '_default_thread', lambda: lambda repo, n: {
        'body': f'for {tid}', 'comments': [{'body': f'CLOSED: SUPERSEDED-BY #12 [card {tid}]',
                                           'login': 'ang-fleet-interactive[bot]', 'assoc': 'NONE'}] if n == 11 else []})
    boards.switch(home, links=links, prs='on')
    with kb.connect_closing() as c:
        other, tid = (kb.create_task(c, title='x', assignee='builder') for _ in range(2))
        assert kb.claim_task(c, tid)
        run = _run_here(c, tid)
        clock[0] = 1005
        for card, repo, number in ((other, REPO, 11), (tid, REPO, 11), (tid, HOME, 13)):
            assert cli('pr-opened', repo, str(number), '--head-ref', f'builder/{card}-x') == 0
        clock[0] = 1010
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        clock[0] = 1020
        kb.complete_task(c, tid, summary='done', superseded_by=f'{REPO}#12', expected_run_id=run,
                         metadata={'pr_urls': [f'https://github.com/{REPO}/pull/11']})
        assert c.execute("SELECT count(*) FROM task_events WHERE kind='routed_pr_superseded'").fetchone()[0] == 1
        assert c.execute("SELECT role FROM card_prs WHERE task_id=? AND number=11", (tid,)).fetchone()[0] == 'works_on'
        if links == 'off':
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
        assert [tuple(r) for r in c.execute('SELECT repo,number,to_repo,to_number FROM pr_links WHERE ended_at IS NULL')] == [
            (HOME, 13, HOME, 7)]


@pytest.mark.parametrize('first, successor, parked, line, waits', [
    # d40bde7308d7: the line came before the first PR, so a bare number is of that one's repo, not the successor's.
    (('opened', 15), ('handback', 20), 20, 'lands-after: #7', [(HOME, 13, REPO.lower(), 7)]),
    (('opened', 15), ('handback', 20), 20, f'lands-after: {REPO}#7', [(HOME, 13, REPO.lower(), 7)]),
    (('handback', 20), ('handback', 20), 20, 'lands-after: #7', [(HOME, 13, REPO.lower(), 7)]),   # one hand-back gave both
    (('handback', 20), ('handback', 20), 21, 'lands-after: #7', [(HOME, 13, REPO.lower(), 7)]),
    # 164987d23dae: `pr-link` gave the card the successor before the line, and the park came a second later.
    (('opened', 5), ('verb', 10), 11, f'lands-after: {REPO}#7', []),
])
def test_a_line_is_about_the_pr_that_the_card_had_first(home, monkeypatch, first, successor, parked, line, waits):
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c)
        c.execute('UPDATE task_runs SET started_at=1,ended_at=20 WHERE id=?', (run,))
        _said(c, tid, run, 10, line)
        for (repo, number), (source, at), end in [((REPO.lower(), 11), first, parked), ((HOME, 13), successor, None)]:
            c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,run_id,created_at,ended_at,end_reason) "
                      "VALUES(?,?,?,'implements',?,?,?,?,?)",
                      (tid, repo, number, source, None if source == 'opened' else run, at, end, end and 'superseded'))
        c.execute("INSERT INTO task_events(task_id,kind,payload,created_at) VALUES(?,'routed_pr_superseded',?,?)",
                  (tid, json.dumps({'targets': [dict(closed=PR, successor=f'{HOME}#13')]}), parked))
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply', '--rate', '60000') == 0
        assert [tuple(r) for r in c.execute('SELECT repo,number,to_repo,to_number FROM pr_links')] == waits


def test_a_rebuild_asks_github_only_about_the_prs_of_a_card_with_a_link_line(home, monkeypatch):
    """Prism b1145ece1a6b: a mention in prose or a fence counted, so a failed lookup of its card's PR stopped the rebuild."""
    boards.switch(home, links='off', prs='on')
    asked = []
    monkeypatch.setattr(kanban_open_pr, 'query_pr_state', lambda repo, n: asked.append(n) or {'state': 'MERGED', 'merged_at': '1970-01-01T00:00:09Z'})
    with kb.connect_closing() as c:
        for number, body in (11, 'lands-after: #7'), (12, '```\nlands-after: #7\n```'), (13, 'not lands-after: #7'):
            tid, run = _builder(home, monkeypatch, c, number)
            _said(c, tid, run, 10, body)
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild') == 0
    assert set(asked) == {11}


@pytest.mark.parametrize('line, first', [('lands-after: #12', []), (f'stacked-on: #7@{SHA}', [(REPO.lower(), 12, 7)])])
def test_a_bare_number_names_no_pr_of_another_repo(home, monkeypatch, line, first):
    """6a50891da8b2: the line is about the first PR's repo; a PR in a second repo must not wait for its #N."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 12)
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        assert cli('pr-opened', 'x/other', '11', '--head-ref', f'builder/{tid}-x') == 0
        assert c.execute('SELECT count(*) FROM card_prs').fetchone()[0] == 2
        assert [tuple(r) for r in c.execute('SELECT repo, number, to_number FROM pr_links')] == first


def test_a_bare_number_ends_no_wait_of_another_repo(home, monkeypatch):
    """cbc650c35eeb: with PRs in two repos nothing says whose #12 the second line names."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#12@{SHA}', run_id=run)
        for ref in (f'{REPO}#12', 'x/other#20'):   # given while the links were off
            prs.krp._link(c, tid, prs.krp._one_ref(ref), role='implements', source='opened')
        kb.add_comment(c, tid, 'builder', f'stacked-on: #12@{"b" * 40}', run_id=run)
        assert _live(c) == [(11, 12)]


@pytest.mark.parametrize('explicit', [False, True])
def test_undo_leaves_a_stack_line_said_again_after_the_rebuild(home, monkeypatch, explicit):
    """43eebeca19dc"""
    boards.switch(home, links='off', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        line = f'stacked-on: {REPO}#7@{SHA}'
        kb.add_comment(c, tid, 'builder', line + (f'\nlands-after: {REPO}#7' if explicit else ''), run_id=run)
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
        boards.switch(home, links='on', prs='on')
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        boards.switch(home, links='on', prs='off')   # --undo is refused while prs is on
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--undo', '--apply') == 0
        rows = [tuple(r) for r in c.execute('SELECT proof, to_head, ended_at FROM pr_links')]
        assert rows == [('worker_run', None if explicit else SHA, None)]


def test_the_operators_other_name_counts_later(home, monkeypatch):
    """3d544c2f7afe"""
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='alias')
        kb.add_comment(c, tid, 'apollo/operator', f'stacked-on: {REPO}#7@{SHA}')
        monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'absent')
        kb.add_comment(c, tid, 'apollo/operator', f'stacked-on: {REPO}#8@{SHA}')   # only the name
        _give(tid, 11)
        assert _live(c) == [(11, 7)]


def test_a_restored_cron_line_is_not_the_operators(home, monkeypatch):
    """8e1cdc273f42: the journal keeps the event but not the comment's cron receipt."""
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='cron')
        monkeypatch.setenv(ident.CRON_JOB_ID_ENV, 'nightly')
        kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}')
        monkeypatch.delenv(ident.CRON_JOB_ID_ENV)
        c.execute('UPDATE task_comments SET cron_job=NULL, actor_proof=NULL')
        c.commit()
        _give(tid, 11)
        assert not _live(c)


@pytest.mark.parametrize('repo', ['', REPO])
@pytest.mark.parametrize('taken', [False, True])
@pytest.mark.parametrize('line', [f'stacked-on: {{}}#7@{SHA}', 'lands-after: {}#7'])
def test_a_pr_corrected_off_the_card_does_not_spend_its_line(home, monkeypatch, repo, taken, line):
    """Only a merge does: #11 was recorded on the wrong card, and #12 is the branch that the line is about."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', line.format(repo), run_id=run)
        for table in 'card_prs', 'task_comments':   # not in the second of the correction and of #12
            c.execute(f'UPDATE {table} SET created_at=created_at-10')
        c.commit()
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
        card, role = (kb.create_task(c, title='other'), 'implements') if taken else (tid, 'works_on')
        assert cli('pr-link', card, PR, '--role', role) == 0
        _give(tid, 12)
        assert _live(c) == [(11, 7), (12, 7)]
        for table in 'card_prs', 'task_comments':
            c.execute(f'UPDATE {table} SET created_at=created_at-10')
        c.execute("UPDATE card_prs SET ended_at=ended_at-10 WHERE ended_at IS NOT NULL")
        c.execute("UPDATE card_prs SET ended_at=created_at+5,end_reason='merged' WHERE number=12")
        c.commit()
        _give(tid, 20)   # #12 took the line up, and its merge spent it
        assert _live(c) == [(11, 7), (12, 7)]


@pytest.mark.parametrize('line', [f'stacked-on: #7@{SHA}', 'lands-after: #7'])
def test_a_pr_given_to_another_card_passes_its_line_to_the_one_left(home, monkeypatch, line):
    """ff0a31975e0f: the card already had #12, so no later PR makes it read its line again."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        for table in 'card_prs', 'task_comments':
            c.execute(f'UPDATE {table} SET created_at=created_at-10')
        c.commit()
        _give(tid, 12)
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
        assert cli('pr-link', kb.create_task(c, title='other'), PR, '--role', 'implements') == 0
        assert _live(c) == [(11, 7), (12, 7)]


@pytest.mark.parametrize('case', ['raised after the merge', 'gone before the line'])
def test_a_pr_the_card_did_not_implement_before_the_merge_gets_no_wait(home, monkeypatch, case):
    """#11 is the line's PR and merged. The card had #12 before that, but not as its own while the line counted."""
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        kb.add_comment(c, tid, 'builder', f'stacked-on: {REPO}#7@{SHA}', run_id=run)
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
        if case == 'raised after the merge':
            assert cli('pr-link', tid, f'{REPO}#12', '--role', 'works_on') == 0
            c.execute('UPDATE card_prs SET created_at=created_at-15 WHERE number=12')
        else:
            c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at,ended_at,end_reason) SELECT "
                      "task_id,repo,12,role,source,created_at-50,created_at-40,'reassigned' FROM card_prs WHERE number=11")
        c.execute('UPDATE task_comments SET created_at=created_at-20')
        c.execute("UPDATE card_prs SET created_at=created_at-30,ended_at=created_at-10,end_reason='merged' WHERE number=11")
        c.commit()
        assert cli('pr-link', tid, f'{REPO}#12', '--role', 'implements') == 0
        assert _live(c) == [(11, 7)]


@pytest.mark.parametrize('rebuilt', [False, True])
def test_a_wait_ended_by_hand_stays_ended_until_it_is_said_again(home, monkeypatch, rebuilt):
    boards.switch(home, links='off' if rebuilt else 'on', prs='on')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        line = f'stacked-on: {REPO}#7@{SHA}'
        kb.add_comment(c, tid, 'builder', line, run_id=run)
        _said(c, tid, run, 100, f'lands-after: {REPO}#7')   # never read: the links were off
        c.commit()
        if rebuilt:
            c.execute("DELETE FROM task_comments WHERE body LIKE 'lands%'")
            c.commit()
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
            boards.switch(home, links='on', prs='on')
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('apollo', 'operator'))
        assert _live(c) == [(11, 7)]
        assert cli('link-end', PR, f'{REPO}#8') != 0
        assert _live(c) == [(11, 7)]
        assert cli('link-end', PR, f'{REPO}#7') == 0
        assert not _live(c)
        if rebuilt:
            boards.switch(home, links='on', prs='off')   # --undo is refused while prs is on
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--undo', '--apply') == 0
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
        _give(tid, 20)
        assert not _live(c)
        assert [tuple(r) for r in c.execute('SELECT set_by, proof FROM pr_links')] == [('apollo', 'operator')]
        assert cli('lands-after', PR, f'{REPO}#7') == 0
        assert _live(c) == [(11, 7)]


@pytest.mark.parametrize('declared, ender, ends', [
    ('worker_run', 'worker_run', True), ('operator', 'worker_run', False), ('rebuilt', 'worker_run', False),
    ('worker_run', 'machine', False), ('worker_run', 'other_run', False)])
def test_who_may_end_a_wait(home, monkeypatch, declared, ender, ends):
    with kb.connect_closing() as c:
        _builder(home, monkeypatch, c, 11)
        c.execute("INSERT INTO pr_links(repo,number,kind,to_repo,to_number,set_by,proof,created_at) "
                  "VALUES(?,11,'lands_after',?,7,'x',?,100)", (REPO.lower(), REPO.lower(), declared))
        c.commit()
        if ender == 'other_run':
            monkeypatch.setattr(rec, 'own_run', lambda c, tid: None)
        monkeypatch.setattr(rec, 'caller_proof', lambda: ('builder', 'worker_run' if ender == 'other_run' else ender))
        assert (cli('link-end', PR, f'{REPO}#7') == 0) is ends
        assert _live(c) == ([] if ends else [(11, 7)])


@pytest.mark.parametrize('order', ['operator first', 'worker first', 'rebuilt', 'rebuilt alias'])
def test_a_worker_does_not_end_a_wait_the_operator_declared_too(home, monkeypatch, order):
    """dde9bbe49373: saying the operator's wait again made it the worker's. 7bac61baa264: or a registered alias's."""
    rebuilt, name = order.startswith('rebuilt'), 'release-operator' if order == 'rebuilt alias' else 'apollo'
    boards.switch(home, links='off' if rebuilt else 'on', prs='on', actors='on')
    (home / 'config').mkdir(exist_ok=True)
    (home / 'config/actors.json').write_text(json.dumps({'schema': kanban_actors.SCHEMA, 'external_prefixes': [], 'actors': [dict(
        id='apollo', kind='operator_agent', aliases=['release-operator'], operator=True, spawnable=False, assignee_label=None)]}))
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid, _ = _builder(home, monkeypatch, c, 11)

        def operator():
            with monkeypatch.context() as m:
                m.setattr(ident, 'worker_ancestor_profile', lambda: None)
                kb.add_comment(c, tid, 'apollo', f'stacked-on: {REPO}#7@{SHA}')
        if rebuilt:
            c.execute("INSERT INTO task_comments(task_id,author,body,created_at,actor_proof) VALUES(?,?,?,100,'token')",
                      (tid, name, f'stacked-on: {REPO}#7@{SHA}'))
            c.commit()
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
            assert _links(c)[0][3] == 'rebuilt'
            boards.switch(home, links='on', prs='on')
        elif order == 'operator first':
            operator()
        assert cli('lands-after', PR, f'{REPO}#7') == 0
        if order == 'worker first':
            operator()
        assert [tuple(r) for r in c.execute('SELECT to_head,set_by,proof FROM pr_links')] == [(None, name, 'operator')]
        assert cli('link-end', PR, f'{REPO}#7') != 0
        assert _live(c) == [(11, 7)]
        if rebuilt:   # the worker's line is live work, so the undo leaves it
            boards.switch(home, links='on', prs='off')   # --undo is refused while prs is on
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--undo', '--apply') == 0
            assert _live(c) == [(11, 7)]


@pytest.mark.parametrize('since', ['listed', 'retired', 'unreadable'])
@pytest.mark.parametrize('undo', [False, True])
def test_a_rebuilt_wait_stays_the_operators_when_the_registry_changes(home, monkeypatch, since, undo):
    """7bac61baa264: whether an operator declared it was worked out again from the registry of the day."""
    boards.switch(home, links='off', prs='on', actors='on')
    registry = home / 'config/actors.json'
    registry.parent.mkdir(exist_ok=True)

    def write(*aliases):
        registry.write_text(json.dumps({'schema': kanban_actors.SCHEMA, 'external_prefixes': [], 'actors': [dict(
            id='apollo', kind='operator_agent', aliases=list(aliases), operator=True, spawnable=False, assignee_label=None)]}))
    write('release-operator')
    with kb.connect_closing() as c:
        tid, run = _builder(home, monkeypatch, c, 11)
        c.execute("INSERT INTO task_comments(task_id,author,body,created_at,actor_proof) VALUES(?,'release-operator',?,100,'token')",
                  (tid, f'stacked-on: {REPO}#7@{SHA}'))
        _said(c, tid, run, 100, f'stacked-on: {REPO}#8@{SHA}')
        c.commit()
        assert prs._cli('--board', 'default', 'records', 'rebuild', '--apply') == 0
        assert _live(c) == [(11, 7), (11, 8)]
        if since == 'retired':
            write()
        elif since == 'unreadable':
            registry.write_text('{')
        monkeypatch.setattr(kanban_actors, '_KEPT', {})
        if undo:
            boards.switch(home, links='on', prs='off')   # --undo is refused while prs is on
            assert prs._cli('--board', 'default', 'records', 'rebuild', '--undo', '--apply') == 0
            assert not _links(c)
            return
        boards.switch(home, links='on', prs='on', actors='on')
        for parent in (7, 8):
            assert cli('lands-after', PR, f'{REPO}#{parent}') == 0
        assert cli('link-end', PR, f'{REPO}#7') != 0
        assert cli('link-end', PR, f'{REPO}#8') == 0   # the worker's own line
        assert _live(c) == [(11, 7)]


def test_a_named_boards_worker_declares_and_ends_a_wait(home, monkeypatch):
    """8f3eb4fe8802: the worker has its own board pinned, and the links are on the default board."""
    kb.create_board('project')
    monkeypatch.delenv('HERMES_KANBAN_SANDBOX')   # kanban-sandbox: off — the pin is what is tested; the home is tmp
    monkeypatch.setenv('HERMES_KANBAN_DB', str(kb._board_db_path_ignoring_pin('project')))
    assert home in kb.kanban_db_path().parents and home in kb._board_db_path_ignoring_pin('default').parents
    with kb.connect_closing() as c, kb.connect_closing(kb._board_db_path_ignoring_pin('default')) as default:
        _builder(home, monkeypatch, c, 11)
        for board in (), ('--board', 'default'), ('--board', 'project'):
            assert prs._cli(*board, 'records', 'lands-after', PR, f'{REPO}#7') == 0
            assert _live(default) == [(11, 7)]
            assert prs._cli(*board, 'records', 'link-end', PR, f'{REPO}#7') == 0
            assert not _live(default) and not _links(c)
        assert prs._cli('--board', 'other', 'records', 'lands-after', PR, f'{REPO}#7') != 0
        assert not _live(default)


READER = """import sqlite3, sys
a = sys.argv
body = sqlite3.connect(__file__.replace('scripts/lib/land_held.py', 'kanban.db')).execute('SELECT body FROM task_comments WHERE id=?', (a[5],)).fetchone()[0]
if 'crash' in body:
    raise SystemExit('no board')
if 'free' not in body:
    print('HELD STILL: x/y 7 by the merge-hold on ' + a[3] + '; release with: cmd')
"""
LAND = 'Note: y 7 at abcdef12: LAND on green CI'


@pytest.fixture
def land_reader(home):
    """hermes-home's land_held.py, as the comment verb meets it: a program under the fleet root."""
    from hermes_cli.kanban_close_on_guard import _fleet_root
    path = _fleet_root() / 'scripts' / 'lib' / 'land_held.py'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(READER)


def test_the_comment_command_says_when_a_landed_pr_is_still_held(home, land_reader, monkeypatch, capsys):
    from hermes_cli.kanban_records_pr_state import land_held_note
    monkeypatch.setattr(kb, '_operator_token_state', lambda *a, **k: 'ok')
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')

    def said(body, author='apollo'):
        assert prs._cli('comment', tid, body, '--author', author) == 0
        return capsys.readouterr().out.splitlines()
    assert said(LAND)[1:] == [f'HELD STILL: x/y 7 by the merge-hold on {tid}; release with: cmd']
    assert said('y 7 at abcdef12, whole diff read. LAND.')[1:] == said(LAND)[1:]
    assert len(said(LAND + ' free')) == len(said('It is LANDED')) == 1
    line, = said(LAND + ' crash')[1:]
    assert line.startswith('HOLD NOT CHECKED (rc 1 no board)')
    by_hand = shlex.split(line.split('run by hand: ')[1])
    assert by_hand[2:5] == ['note', '--card', tid] and subprocess.run(by_hand, capture_output=True, text=True).stderr == 'no board\n'

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 60)
    with monkeypatch.context() as m:
        m.setattr(subprocess, 'run', slow)
        note = land_held_note(tid, 1, 'apollo', LAND)
    assert 'HOLD NOT CHECKED (no answer in 60 s)' in note and note.endswith(f'note --card {tid} --comment 1')
    # a sandbox board below the fleet root: the reader there would answer from the fleet's board
    monkeypatch.setattr(kb, 'kanban_home', lambda: home / 'scratch')
    assert land_held_note(tid, 1, 'apollo', LAND) == ''


def test_the_comment_tool_says_it_too_and_a_worker_is_told_nothing(home, land_reader, monkeypatch):
    import json

    from tools import kanban_tools as kt
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='held')
    monkeypatch.setattr(kt, '_persisted_identity', lambda: 'default')
    assert json.loads(kt._handle_comment({'task_id': tid, 'body': LAND}))['held_still'].startswith('HELD STILL: x/y 7')
    monkeypatch.setattr(kt, '_persisted_identity', lambda: 'daedalus')
    assert 'held_still' not in json.loads(kt._handle_comment({'task_id': tid, 'body': LAND}))
