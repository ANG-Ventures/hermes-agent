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
    c, tid, home = board
    c.execute('DROP TABLE card_prs')
    c.commit()
    for mode in ('on', 'shadow'):
        boards.switch(home, prs=mode)
        with pytest.raises(records.RecordsUnreadable):
            dispatch.timed_out_handback_pr(c, tid, 1)
