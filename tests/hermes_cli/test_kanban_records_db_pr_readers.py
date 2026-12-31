"""D1 A8: PR ownership and proof of a push are independent."""
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch
from hermes_cli import kanban_open_pr as op, kanban_records as records, kanban_records_prs as prs
from hermes_cli.kanban_pr_gate import PrRef
from tests.hermes_cli import kanban_records_board as boards

REPO = 'ang-ventures/hermes-agent'
OWN = PrRef(REPO, 22)
OTHER = PrRef(REPO, 11)


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = boards.isolate(tmp_path, monkeypatch)
    boards.switch(home, prs='on')
    kb.init_db()
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='implementation', assignee='worker', completion_contract=REPO)
        assert kb.claim_task(c, tid)
        md = {'pr_url': str(OTHER), 'own_prs': [str(OTHER)], 'auto_routed_open_prs': [str(OTHER), str(OWN)],
              'start_head': {'branch': 'topic', 'sha': 'old'}}
        c.execute('UPDATE task_runs SET metadata=? WHERE task_id=?', (json.dumps(md), tid))
        prs._link(c, tid, OWN, role='implements', source='verb')
        c.commit()
        yield c, tid, home


@pytest.mark.parametrize('mode,number', [('on', 22), ('shadow', 11), ('off', 11)])
def test_guard(board, monkeypatch, caplog, mode, number):
    c, tid, home = board
    kb.add_comment(c, tid, 'worker', f'https://github.com/{REPO}/pull/11')
    monkeypatch.setitem(kb._PR_HEAD_REF_CACHE, (REPO, 11), f'w/{tid}')
    monkeypatch.setitem(kb._PR_HEAD_REF_CACHE, (REPO, 22), 'w/t_deadbeef-topic')
    boards.switch(home, prs=mode)
    detail = {}
    resolver = SimpleNamespace(resolve=lambda *_: 'OPEN')
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=resolver, detail=detail) == 'active_pr'
    assert detail['pr'] == f'https://github.com/{REPO}/pull/{number}'
    assert detail['pr_owned'] is True
    if mode == 'shadow':
        assert f'record_mismatch name=prs key={tid} field=respawn' in caplog.text


def test_archive_and_survivor(board):
    c, tid, _ = board
    assert kb._routed_own_prs(c, tid, routed_only=True) == [str(OWN)]
    with pytest.raises(op.RoutedPrOpenError):
        kb._enforce_routed_pr_survivor(c, tid, survivor_pr=str(OTHER), survivor_ref=None,
                                      abandon_routed_pr=None, query_fn=lambda *_: {'state': 'OPEN'})
    c.execute('UPDATE task_runs SET metadata=?', (json.dumps({'pr_url': str(OTHER)}),))
    with pytest.raises(op.ClosedUnmergedPrError):
        kb._archive_closed_pr_gate(c, tid, lambda _, n: {'state': 'CLOSED' if n == 22 else 'MERGED'})


@pytest.mark.parametrize('state,sha,expected', [('closed', 'new', 33), ('open', 'old', 33), ('open', 'new', 22)])
def test_timeout_row_then_walk(board, monkeypatch, state, sha, expected):
    c, tid, _ = board
    calls = []

    def get(path):
        calls.append(path)
        if path.endswith('/pulls/22'):
            return {'number': 22, 'state': state, 'head': {'ref': 'topic', 'sha': sha}}
        return [{'number': 33, 'head': {'ref': f'wt/{tid}', 'sha': 'pushed'}}]

    monkeypatch.setattr(dispatch, '_gh_json', get)
    monkeypatch.setattr(dispatch, '_pushed_during_run', lambda _, h, t: h['sha'] == 'pushed' and t == 123)
    assert dispatch.timed_out_handback_pr(c, tid, 123)['pr'] == f'{REPO}#{expected}'
    assert calls[0] == f'repos/{REPO}/pulls/22'
    assert len(calls) == (1 if expected == 22 else 2)


def test_no_empty_on_read_failure(board):
    c, tid, _ = board
    c.execute('DROP TABLE card_prs')
    c.commit()
    with pytest.raises(records.RecordsUnreadable):
        dispatch.timed_out_handback_pr(c, tid, 1)


def test_row_only_requeue_consumed_once(board):
    c, tid, _ = board
    c.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL")
    c.commit()
    resolver = SimpleNamespace(resolve=lambda *_: 'OPEN')
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=resolver) == 'active_pr'
    assert kb.requeue_task(c, tid, actor='operator', reason='resume this PR') == (True, None)
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=resolver) is None
    kb._append_event(c, tid, 'spawned', {})
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=resolver) == 'active_pr'


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_failed_lookup_still_walks(board, monkeypatch, mode):
    c, tid, home = board
    boards.switch(home, prs=mode)

    def get(path):
        if path.endswith('/22'):
            raise RuntimeError('404')
        return [{'number': 33, 'head': {'ref': f'wt/{tid}', 'sha': 'pushed'}}]

    monkeypatch.setattr(dispatch, '_gh_json', get)
    monkeypatch.setattr(dispatch, '_pushed_during_run', lambda *_: True)
    assert dispatch.timed_out_handback_pr(c, tid, 123)['pr'] == f'{REPO}#33'


def test_walk_does_not_revive_reassigned_pr(board, monkeypatch):
    c, tid, _ = board
    c.execute("UPDATE card_prs SET ended_at=created_at, end_reason='reassigned'")
    c.commit()
    pulls = [{'number': n, 'head': {'ref': f'wt/{tid}', 'sha': 'pushed'}} for n in (22, 33)]
    monkeypatch.setattr(dispatch, '_gh_json', lambda _: pulls)
    monkeypatch.setattr(dispatch, '_pushed_during_run', lambda *_: True)
    assert dispatch.timed_out_handback_pr(c, tid, 123)['pr'] == f'{REPO}#33'


@pytest.mark.parametrize('mode,expected', [('on', 33), ('shadow', 22), ('off', 22)])
def test_walk_respects_another_implementer(board, monkeypatch, caplog, mode, expected):
    c, _, home = board
    tid = kb.create_task(c, title='timeout', assignee='worker', completion_contract=REPO)
    boards.switch(home, prs=mode)
    pulls = [{'number': n, 'head': {'ref': f'wt/{tid}', 'sha': 'pushed'}} for n in (22, 33)]
    monkeypatch.setattr(dispatch, '_gh_json', lambda _: pulls)
    monkeypatch.setattr(dispatch, '_pushed_during_run', lambda *_: True)
    assert dispatch.timed_out_handback_pr(c, tid, 123)['pr'] == f'{REPO}#{expected}'
    if mode == 'shadow':
        assert f'record_mismatch name=prs key={tid} field=timeout' in caplog.text


def test_walk_propagates_owner_read_failure(board, monkeypatch):
    c, _, _ = board
    tid = kb.create_task(c, title='timeout', assignee='worker', completion_contract=REPO)
    pulls = [{'number': 33, 'head': {'ref': f'wt/{tid}', 'sha': 'pushed'}}]
    monkeypatch.setattr(dispatch, '_gh_json', lambda _: pulls)

    def unreadable(*args, **kwargs):
        raise records.RecordsUnreadable('offline')

    monkeypatch.setattr(prs, 'cards_for_pr', unreadable)
    with pytest.raises(records.RecordsUnreadable):
        dispatch.timed_out_handback_pr(c, tid, 123)


def test_parked_successor_guards_bind_without_ownership(board, monkeypatch):
    from hermes_cli import kanban_superseded_open as successors
    from hermes_cli.kanban_pr_acceptance_store import RoutedPrBindError

    c, owner, _ = board
    tid = kb.create_task(c, title='park', assignee='worker', completion_contract=REPO)
    prs._link(c, tid, OTHER, role='implements', source='handback')
    c.commit()
    targets = [{'closed': str(OTHER), 'successor': str(OWN), 'token': 'SUPERSEDED-BY'}]
    assert successors.park(c, tid, targets, own_prs=[str(OTHER)])
    assert prs.implementer_card(REPO, 22).task_id == owner
    assert kb._routed_own_prs(c, tid) == [str(OWN)]
    with pytest.raises(op.RoutedPrOpenError):   # the card waits for the successor: another merged PR is no way past it
        kb._enforce_routed_pr_survivor(c, tid, survivor_pr=f'{REPO}#33', survivor_ref=None, abandon_routed_pr=None,
                                       query_fn=lambda _, n: {'state': 'MERGED' if n == 33 else 'OPEN'})
    monkeypatch.setattr(op, '_default_query', lambda: lambda *_: {'state': 'MERGED'})
    monkeypatch.setattr('hermes_cli.kanban_pr_acceptance_store.collect_acceptance',
                        lambda *_args, **_kwargs: pytest.fail('unrelated PR reached receipt collection'))
    with pytest.raises(RoutedPrBindError):
        kb.complete_task(c, tid, summary='reviewed', metadata={'published_pr': f'https://github.com/{REPO}/pull/33'})
    assert kb.get_task(c, tid).completion_contract == REPO


def test_timeout_bookkeeping_before_raise(board, monkeypatch):
    from tests.hermes_cli.test_kanban_timeout_handback import _running, _sig

    c, _, _ = board
    monkeypatch.setattr(kb, '_pid_alive', lambda pid: False)
    tids = [_running(c, limit=60, started_ago=120)[0] for _ in range(2)]

    def unreadable(*args):
        raise records.RecordsUnreadable('offline')

    with pytest.raises(records.RecordsUnreadable):
        dispatch.enforce_max_runtime(c, signal_fn=_sig, handback_fn=unreadable)
    for tid in tids:
        assert kb.list_runs(c, tid)[0].outcome == 'timed_out'


def test_shadow_compares_identity_not_spelling(board, caplog):
    c, tid, home = board
    boards.switch(home, prs='shadow')
    urls = [f'https://github.com/{REPO.upper()}/pull/22']
    c.execute('UPDATE task_runs SET metadata=?', (json.dumps({'auto_routed_open_prs': urls}),))
    assert kb._routed_own_prs(c, tid) == urls
    assert 'field=survivor' not in caplog.text
