"""D2 C2: the durable claim is not proof, even inside an operator's process."""
import json
import os
import re
import sqlite3
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident, kanban_records as records, record_switch
from hermes_cli import kanban_close_on_guard as guard, kanban_journal_replay as replay
from hermes_cli import kanban_linear_in as lin, kanban_linear_out as lo
from tests.hermes_cli import kanban_records_board as rec, test_kanban_records_reviews as reviews
from tests.hermes_cli import test_kanban_sign_grants as grants, test_kanban_linear_transport as wire

COLS = 'actor_id, actor_kind, actor_proof, via_child'


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, actors='shadow')
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: False)
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    from hermes_cli import kanban_actors as actors
    monkeypatch.setattr(actors, '_KEPT', {}, raising=False)
    kb.init_db()
    return home


@pytest.fixture
def board(home):
    with kb.connect_closing() as c:
        yield c, kb.create_task(c, title='comment test')


def rows(c):
    return [tuple(r) for r in c.execute(f'SELECT author, {COLS} FROM task_comments ORDER BY id')]


def worker_run(c, tid):
    """The card's run, dispatched: claimed, and with the pid of a worker."""
    from hermes_cli import kanban_db_dispatch as kbd
    c.execute("UPDATE tasks SET assignee='worker' WHERE id=?", (tid,))
    run = kb.claim_task(c, tid).current_run_id
    assert kbd._set_worker_pid(c, tid, os.getpid())
    return run


def claimed_review(c, monkeypatch, sid='review-session', **claim):
    """A review card claimed by the session this process then speaks for."""
    from hermes_cli import kanban
    tid = reviews._in_review(c)
    run = kb.claim_review_task(c, tid, session_ref=kb.derive_session_ref(sid), **claim).current_run_id
    monkeypatch.setattr(kanban, '_caller_session_id', lambda: sid)
    monkeypatch.setattr(ident, '_resolve_current_session_id', lambda: sid)
    return tid, run


def last(c):
    return c.execute('SELECT author, actor_proof, run_id FROM task_comments ORDER BY id DESC LIMIT 1').fetchone()[:]


@pytest.mark.parametrize('token', ['absent', 'ok'])
def test_dashboard_does_not_inherit_operator_proof(board, monkeypatch, token):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from plugins.kanban.dashboard import plugin_api

    c, tid = board
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: token)
    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        response = client.post(f'/tasks/{tid}/comments?board=default', json={'author': 'default', 'body': 'note'})
        assert response.status_code == 200, response.text
        assert rows(c) == [('default', 'apollo', 'operator_agent', 'none', 0)]
        response = client.post(f'/tasks/{reviews._in_review(c)}/request-changes?board=default', json={
            'author': 'default', 'reason': 'fix', 'coverage': json.dumps(reviews.LENSES)})
        assert response.status_code == 200, response.text
        assert last(c)[:2] == ('default', 'none')


def test_unproven_default(board):
    c, tid = board
    kb.add_comment(c, tid, 'default', 'note', session_ref=kb.derive_session_ref('session'))
    assert rows(c) == [('default', 'apollo', 'operator_agent', 'none', 0)]
    from hermes_cli import kanban_actors as actors
    assert not actors.may_rule(actors.resolve('default'), rows(c)[0][3])


CONFIGS = ["records: {actors: 'off'}", "records: {actors: shadow}", "records: {actors: 'on'}", 'records: {actors: on}',
           'records: {actors: bogus}', 'records: [', 'records: []', '- records', '[]', 'records', '0', 'null', '', None]


@pytest.mark.parametrize('config', CONFIGS)
def test_every_comment_is_stamped_whatever_the_config_says(home, board, monkeypatch, config):
    c, tid = board
    path = home / 'config.yaml'
    path.unlink() if config is None else path.write_text(config)
    kb.add_comment(c, tid, 'default', 'unproven')
    kb.add_comment(c, tid, 'default', 'dashboard', unproven_author=True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    kb.add_comment(c, tid, 'default', 'proven')
    assert rows(c) == [('default', 'apollo', 'operator_agent', proof, 0) for proof in ('none', 'none', 'token')]


def test_proofs_and_child(board, monkeypatch):
    c, tid = board
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'absent')
    kb.add_comment(c, tid, 'default', 'gateway')
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    kb.add_comment(c, tid, 'default', 'token')
    kb.add_comment(c, tid, 'unverified:default', 'claimed')
    kb.add_comment(c, tid, 'default', 'worker', run_id=9)
    monkeypatch.setattr(kb, '_persist_cron_receipt', lambda *a: ('job', 'execution'))
    kb.add_comment(c, tid, 'default', 'receipt')
    with grants.delegated_child_context(grants.CHILD_SID):
        kb.add_comment(c, tid, 'default', 'delegated')
    assert [r[3] for r in rows(c)] == ['gateway', 'token', 'none', 'run', 'cron', 'none']
    assert rows(c)[-1] == ('default (subagent)', 'apollo', 'operator_agent', 'none', 1)


def test_grant(home, board):
    c, tid = board
    (home / 'config.yaml').write_text("kanban:\n  sign_grants: 'on'\nrecords:\n  actors: shadow\n")
    grant = grants._mint(tid)
    grants._child_comment(tid, grants._approve(), grant['grant_id'])
    assert rows(c) == [(grants._marked(grant), 'apollo', 'operator_agent', 'grant', 1)]


def test_token_alias_cli(board, monkeypatch):
    from hermes_cli import kanban
    c, tid = board
    import secrets
    token = secrets.token_hex(32)
    kb.operator_token_path().parent.mkdir(exist_ok=True)
    kb.operator_token_path().write_text(token)
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, token)
    args = SimpleNamespace(task_id=tid, text=['note'], max_len=None, author='apollo/operator')
    assert kanban._cmd_comment(args) == 0
    assert rows(c) == [('apollo/operator', 'apollo', 'operator_agent', 'token', 0)]


def test_human_review_token(board, monkeypatch):
    from hermes_cli import kanban
    c, _ = board
    tid = reviews._in_review(c)
    sid = 'review-session'
    ref = kb.derive_session_ref(sid)
    claim = kb.claim_review_task(c, tid, session_ref=ref, operator_claim=True)
    monkeypatch.setattr(kanban, '_caller_session_id', lambda: sid)
    monkeypatch.setattr(ident, '_resolve_current_session_id', lambda: sid)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    args = SimpleNamespace(task_id=tid, text=['note'], max_len=None, author='apollo/operator')
    assert kanban._cmd_comment(args) == 0
    assert c.execute('SELECT run_id FROM task_comments').fetchone()[0] == claim.current_run_id
    assert rows(c)[0][3] == 'token'


def test_local_after_import(home, board):
    from hermes_cli import kanban_actors as actors, kanban_transfer as transfer
    rec.switch(home, actors='off')
    archive = transfer.export_board('default', str(home / 'export'))['archive']
    target = transfer.import_board(archive)['board']
    with kb.connect_closing(board=target) as c, kb.event_actor('worker', session_id='local'), rec.older_build():
        tid = kb.create_task(c, title='local')
        kb.add_comment(c, tid, 'worker', 'local', run_id=worker_run(c, tid))
        assert actors.backfill(c) == {'unknown/run': 1}


def test_old_replay_run(home, board):
    from hermes_cli import kanban_actors as actors
    c, tid = board
    rec.switch(home, actors='off')
    with rec.older_build():
        kb.add_comment(c, tid, 'worker', 'old replay', run_id=7)
    c.execute("UPDATE task_events SET actor_session_id=NULL, actor_profile=NULL WHERE kind='commented'")
    rec.switch(home, actors='shadow')
    assert actors.backfill(c, apply=True) == {'unknown/none': 1}
    assert rows(c)[0][3] == 'none'


@pytest.mark.parametrize('states,proof', [(['ok', 'absent'], 'none'), (['absent', 'ok'], 'token')])
def test_token_is_read_when_the_comment_is_written(board, monkeypatch, states, proof):
    """Rotated between the look and the write, it proves nothing, not the gateway either."""
    c, tid = board
    reads = iter(states)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: next(reads))
    kb.add_comment(c, tid, 'default', 'note')
    assert rows(c)[0][3] == proof
    assert not list(reads)


@pytest.mark.parametrize('copy', ['import', 'replay'])
def test_backfill_copied_grant(home, board, monkeypatch, copy):
    from hermes_cli import kanban_actors as actors, kanban_transfer as transfer
    c, tid = board
    (home / 'config.yaml').write_text("kanban:\n  sign_grants: 'on'\n")
    grant = grants._mint(tid)
    with sqlite3.connect(home / 'snap') as snapshot:
        c.backup(snapshot)
    with kb.event_actor('apollo', session_id=grants.CHILD_SID), rec.older_build():
        grants._child_comment(tid, grants._approve(), grant['grant_id'])
    assert actors.backfill(c) == {'operator_agent/grant': 1}
    if copy == 'import':
        archive = transfer.export_board('default', str(home / 'export'))['archive']
        target = transfer.import_board(archive)['board']
        restored = kb.connect_closing(board=target)
    else:
        payload = json.loads(c.execute("SELECT payload FROM task_events WHERE kind='commented'").fetchone()[0])
        entries = [dict(ts=1, task_id=tid, kind='commented', payload=payload),
                   dict(ts=2, task_id=tid, kind='comment_body', payload=dict(payload, body=grants._approve()))]
        monkeypatch.setattr(replay.kanban_journal, 'read_entries', lambda _: entries)
        with rec.older_build():
            assert replay.replay_into(None, home / 'snap', home / 'copy', since=0).comments_restored == 1
        from contextlib import closing
        restored = closing(sqlite3.connect(home / 'copy', isolation_level=None))
    rec.switch(home, actors='shadow')
    with restored as conn:
        assert actors.backfill(conn) == {'operator_agent/none': 1}
        actors.backfill(conn, apply=True)
        assert rows(conn) == [(grants._marked(grant), 'apollo', 'operator_agent', 'none', 1)]


def test_inline_dispatch_and_triage(board):
    c, tid = board
    with kb.write_txn(c):
        kb._insert_comment(c, tid, 'kanban', 'inline', 1)
        kb._insert_dispatcher_comment(c, tid, 'warning')
        assert rows(c) == [('kanban', 'kanban', 'unknown', 'none', 0),
                           ('kanban-dispatcher', 'kanban-dispatcher', 'unknown', 'none', 0)]
    triage = kb.create_task(c, title='triage', triage=True)
    assert kb.triage_resolve_task(c, triage, to='todo', reason='resolved', actor='ace')[0]
    assert rows(c)[-1] == ('ace', 'ace', 'person', 'none', 0)


def test_review_coverage(board):
    c, _ = board
    reviews._send_back(c, reviews._in_review(c))
    assert rows(c)[-1][3:] == ('run', 0)


@pytest.mark.parametrize('token,proof', [('ok', 'token'), ('absent', 'none')])
@pytest.mark.parametrize('claimed', [True, False])
def test_operator_send_back(board, monkeypatch, claimed, token, proof):
    """The coverage comment stays linked to the run it closes, which is not the operator's."""
    c, _ = board
    monkeypatch.setattr(kb, '_operator_token_state', lambda: token)
    author = 'default' if token == 'ok' else 'unverified:default'
    if claimed:     # `claim --review`, then `request-changes`: the CLI passes the run it holds
        tid, run = claimed_review(c, monkeypatch, operator_claim=True)
        how = dict(expected_run_id=run)
    else:           # a parked card: the send-back opens the run for this session
        tid, how = reviews._in_review(c), dict(session_ref=kb.derive_session_ref('s'))
    ok, why = kb.request_changes(c, tid, reason='fix', claimer=author, coverage=json.dumps(reviews.LENSES), **how)
    assert ok, why
    assert last(c)[:2] == (author, proof) and last(c)[2]


@pytest.mark.parametrize('token,proof', [('ok', 'token'), ('absent', 'none')])
def test_cli_send_back_mirror(board, monkeypatch, token, proof):
    """The human-lane mirror comment is stamped as the coverage comment beside it, and keeps its run link."""
    import shlex
    from hermes_cli import kanban
    c, _ = board
    monkeypatch.setenv('HERMES_PROFILE', 'default')
    monkeypatch.setattr(kb, '_operator_token_state', lambda: token)
    tid, run = claimed_review(c, monkeypatch, operator_claim=True)
    c.execute("UPDATE tasks SET session_id='review-session' WHERE id=?", (tid,))
    out = kanban.run_slash(f'request-changes {tid} fix --coverage {shlex.quote(json.dumps(reviews.LENSES))}')
    assert 'cannot' not in out, out
    stored = c.execute('SELECT body, actor_proof, run_id FROM task_comments ORDER BY id').fetchall()
    assert [r[1:] for r in map(tuple, stored)] == [(proof, run)] * 2, out
    assert stored[1][0].startswith('changes requested (human review lane)')


def test_dispatched_send_back_is_the_run(board):
    c, _ = board
    from hermes_cli import kanban_db_dispatch as kbd
    tid = reviews._in_review(c)
    run = kb.claim_review_task(c, tid).current_run_id
    assert kbd._set_worker_pid(c, tid, os.getpid())
    ok, why = kb.request_changes(c, tid, reason='fix', claimer='default', expected_run_id=run,
                                 coverage=json.dumps(reviews.LENSES))
    assert ok, why
    assert last(c) == ('default', 'run', run)


@pytest.mark.parametrize('author', ['default', 'reviewer'])
def test_send_back_of_a_run_no_worker_had(board, monkeypatch, author):
    """A bare claim: nothing tells whose it is, so not the run, and not this process's gateway either."""
    c, _ = board
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    tid = reviews._in_review(c)
    run = kb.claim_review_task(c, tid).current_run_id
    ok, why = kb.request_changes(c, tid, reason='fix', claimer=author, expected_run_id=run,
                                 coverage=json.dumps(reviews.LENSES))
    assert ok, why
    assert last(c) == (author, 'none', run)


@pytest.mark.parametrize('config_out', [False, True])
def test_send_back_by_nobody_identified(home, board, monkeypatch, config_out):
    """The dashboard's route: a display name, no session, inside a process that holds every operator proof."""
    c, _ = board
    if config_out:
        (home / 'config.yaml').write_text('[]')
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    for name in ('default', 'Ace', 'human:ace'):
        ok, why = kb.request_changes(c, reviews._in_review(c), reason='fix', claimer=name,
                                     coverage=json.dumps(reviews.LENSES))
        assert ok, why
        assert last(c)[:2] == (name, 'none')


def test_review_link_of_an_unverified_label(board, monkeypatch):
    from hermes_cli import kanban
    c, _ = board
    monkeypatch.setenv('HERMES_PROFILE', 'default')
    tid, run = claimed_review(c, monkeypatch, operator_claim=True)
    assert kanban._cmd_comment(SimpleNamespace(task_id=tid, text=['note'], max_len=None, author=None)) == 0
    assert last(c) == ('unverified:default', 'none', run)
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: 'argus')     # the same link, written by a worker
    from hermes_cli import kanban_actors as actors
    actors._KEPT.clear()
    kb.add_comment(c, tid, 'argus', 'note', run_id=run, session_ref=kb.derive_session_ref('review-session'))
    assert last(c) == ('argus', 'run', run)


@pytest.mark.parametrize('how', ['operator_claim', 'session', 'no worker', 'reviewer'])
def test_backfill_review_link(home, board, monkeypatch, how):
    from hermes_cli import kanban_actors as actors, kanban_db_dispatch as kbd
    c, _ = board
    rec.switch(home, actors='off')
    if how in ('operator_claim', 'session'):
        tid, run = claimed_review(c, monkeypatch, operator_claim=how == 'operator_claim')
    else:
        tid = reviews._in_review(c)
        run = kb.claim_review_task(c, tid).current_run_id
        if how == 'reviewer':
            assert kbd._set_worker_pid(c, tid, os.getpid())
            c.execute('UPDATE task_runs SET worker_pid=NULL WHERE id=?', (run,))    # reaped: the event stays
    with kb.event_actor('default', session_id='review-session'), rec.older_build():
        kb.add_comment(c, tid, 'default', 'note', run_id=run)
    rec.switch(home, actors='shadow')
    actors.backfill(c, apply=True)
    assert last(c) == ('default', 'run' if how == 'reviewer' else None, run)   # unproven: left as before the switch


# --- other callers whose text or command comes from a person or a client ---------------------------

@pytest.fixture
def operator_process(board, monkeypatch):
    """This process is the operator's gateway, with the token in its environment too."""
    monkeypatch.setenv('HERMES_PROFILE', 'default')
    monkeypatch.setattr(kb, '_process_is_gateway', lambda: True)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    return board


NOT_A_RULING = 'does not count as a ruling'


@pytest.mark.parametrize('token', ['absent', 'ok'])
@pytest.mark.parametrize('admin', [True, False])
def test_chat_slash_command(operator_process, monkeypatch, admin, token):
    from hermes_cli import kanban
    c, tid = operator_process
    monkeypatch.setattr(kb, '_operator_token_state', lambda: token)
    out = kanban.run_slash(f'comment {tid} "from a chat"', session_id='chat', chat_admin=admin)
    assert 'Comment added' in out and NOT_A_RULING in out
    assert last(c)[:2] == ('default', 'none')


@pytest.mark.parametrize('surface', ['gateway', 'web_chat', None])
def test_slash_command_by_surface(operator_process, monkeypatch, surface):
    """Forwarded from another computer's chat, typed in the browser, and typed in the operator's own terminal."""
    from hermes_cli.kanban_slash_surface import forwarded_slash
    c, tid = operator_process
    monkeypatch.setattr(kb, '_process_is_gateway', lambda: False)
    out = forwarded_slash(f'comment {tid} note', surface=surface)
    assert 'Comment added' in out and (NOT_A_RULING in out) == bool(surface)
    assert last(c)[:2] == ('default', 'none' if surface else 'gateway')


def test_cli_child_of_the_browser(operator_process, monkeypatch, capsys):
    from hermes_cli import kanban, kanban_actors as actors
    c, tid = operator_process
    assert actors.WEB_CHAT_ENV == kanban.WEB_CHAT_ENV
    monkeypatch.setenv(kanban.WEB_CHAT_ENV, '1')
    assert kanban._cmd_comment(SimpleNamespace(task_id=tid, text=['note'], max_len=None, author=None)) == 0
    assert last(c)[:2] == ('default', 'none') and NOT_A_RULING in capsys.readouterr().out


@pytest.mark.parametrize('platform', ['discord', 'api_server', 'webhook'])
def test_agent_tool(operator_process, monkeypatch, platform):
    """The agent of a chat, API or webhook turn is the writer: the kernel checked its process for its own label.
    No request text or tool argument reaches the author."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from tools import kanban_tools as tools
    c, tid = operator_process
    bound = set_session_vars(platform=platform, chat_id='1', session_id='client-chosen')
    try:
        assert json.loads(tools._handle_comment({'task_id': tid, 'body': 'note'}))['ok']
        assert last(c)[:2] == ('default', 'gateway')
        assert 'error' in json.loads(tools._handle_comment({'task_id': tid, 'body': 'note', 'author': 'ace'}))
        monkeypatch.setattr(ident, 'external_server', True)
        monkeypatch.setattr(tools, '_current_session_id', lambda: 'mcp-codex-0123456789ab')
        assert json.loads(tools._handle_comment({'task_id': tid, 'body': 'note'}))['ok']
        assert last(c)[:2] == ('codex', 'none')
    finally:
        clear_session_vars(bound)


def test_api_and_webhook_text_is_no_command():
    from gateway.platforms.event import idle_command_word
    from tools.toolsets import resolve_toolset
    assert idle_command_word('/kanban comment t_1 note', allow_gateway_control=False) is None
    for name in ('hermes-webhook', 'hermes-api-server'):
        assert not [tool for tool in resolve_toolset(name) if tool.startswith('kanban')]


def test_orphan_menu(operator_process, monkeypatch):
    from gateway import kanban_home_route, kanban_orphan_menu as menu
    c, _ = operator_process
    tid = kb.create_task(c, title='orphan', assignee='w', session_explicit=True)
    origin = json.dumps(dict(platform='discord', chat_id='1502', chat_type='group'))
    monkeypatch.setattr(kanban_home_route, 'read_session_row', lambda sid: {'origin_json': origin})
    assert 're-homed' in menu.apply_choice(menu.MenuChoice(1, tid, 'default', '20261003_141500_aaaa'), actor='Ace')
    assert last(c)[:2] == ('kanban-orphan-menu', 'none')


# --- when the process is looked at ---------------------------------------------------------------

@pytest.fixture
def looks(board, monkeypatch):
    """[(question, whether the board's write lock was held)]"""
    c, seen = board[0], []
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: seen.append(('worker', c.in_transaction)))
    monkeypatch.setattr(ident, '_runs_under_operator_gateway',
                        lambda name: seen.append(('gateway', c.in_transaction)) or True)
    return seen


@pytest.mark.parametrize('mode', ['shadow', 'on', 'off'])
def test_first_comment_looks_before_the_write_lock(home, board, looks, mode):
    c, tid = board
    rec.switch(home, actors=mode)
    kb.add_comment(c, tid, 'default', 'note')
    # A coverage comment is also a verdict, whose row is written on every board: its author is proved as well.
    assert looks == [('worker', False), ('gateway', False)] * (2 if verb == 'send back' else 1)
    assert last(c)[1] == 'gateway'


@pytest.mark.parametrize('author', ['coder', 'kanban', 'unverified:default'])
@pytest.mark.parametrize('config', ["records: {actors: 'off'}", 'records: ['])
def test_switched_off_a_label_that_cannot_rule_opens_no_board(home, board, looks, config, author):
    """With 48 boards the look took 80 ms a comment, and under a caller's transaction it held the write lock."""
    c, tid = board
    (home / 'config.yaml').write_text(config)
    kb.add_comment(c, tid, author, 'note')
    with kb.write_txn(c):
        kb.add_comment(c, tid, author, 'in a transaction')
        kb._insert_comment(c, tid, author, 'kernel note', 1)
    assert not looks
    assert [r[3] for r in rows(c)] == ['none'] * 3


@pytest.mark.parametrize('author', ['default', 'ace'])
def test_switched_off_a_worker_with_the_token_is_still_no_operator(home, board, monkeypatch, author):
    c, tid = board
    rec.switch(home, actors='off')
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: 'daedalus')
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok')
    kb.add_comment(c, tid, author, 'ruling')
    with kb.write_txn(c):
        kb.add_comment(c, tid, author, 'ruling in a transaction')
    assert [r[3] for r in rows(c)] == ['run'] * 2


@pytest.mark.parametrize('surface', ['tool', 'cli'])
def test_label_check_and_proof_share_one_look(tmp_path, monkeypatch, surface):
    from tools import kanban_tools
    from hermes_cli import kanban
    rec.switch(rec.isolate(tmp_path, monkeypatch), actors='shadow')
    monkeypatch.setenv('HERMES_PROFILE', 'default')
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    kb.init_db()
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title='comment test')
        seen = []
        monkeypatch.setattr(ident, '_ancestry', lambda: seen.append('worker') or [])
        monkeypatch.setattr(ident, '_operator_gateway_pids', lambda name: seen.append('gateway') or frozenset())
        if surface == 'tool':
            assert json.loads(kanban_tools._handle_comment({'task_id': tid, 'body': 'note'}))['ok']
        else:
            assert kanban._cmd_comment(SimpleNamespace(task_id=tid, text=['note'], max_len=None, author=None)) == 0
        assert last(c)[:2] == ('unverified:default', 'none')
    assert seen == ['worker', 'gateway']


@pytest.mark.parametrize('verb', ['unblock', 'triage', 'send back'])
def test_a_verb_that_comments_looks_before_the_write_lock(board, looks, verb):
    c, _ = board
    if verb == 'unblock':
        tid = kb.create_task(c, title='q', initial_status='blocked')
        looks.clear()
        assert kb.unblock_task(c, tid, comment=('default', 'go on', None, None))
    elif verb == 'triage':
        tid = kb.create_task(c, title='q', triage=True)
        looks.clear()
        assert kb.triage_resolve_task(c, tid, to='todo', reason='go on', actor='default')[0]
    else:
        tid = reviews._in_review(c)
        looks.clear()
        ok, why = kb.request_changes(c, tid, reason='fix', claimer='default', coverage=json.dumps(reviews.LENSES),
                                     session_ref=kb.derive_session_ref('s'), human_mirror=('fix', None))
        assert ok, why
        assert [r[3] for r in rows(c)] == ['gateway'] * 2
    assert looks == [('worker', False), ('gateway', False)]
    assert last(c)[1] == 'gateway'


def test_no_answer_is_kept_for_the_next_comment(board, monkeypatch):
    c, tid = board
    worker, gateway = [None], [True]
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: worker[0])
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: gateway[0])

    def proof():
        kb.add_comment(c, tid, 'default', 'note')
        return last(c)[1]

    assert proof() == 'gateway'
    gateway[0] = False          # the gateway's record is gone
    assert proof() == 'none'
    worker[0] = 'daedalus'      # the dispatcher recorded this process's pid
    assert proof() == 'run'


def test_ancestry_is_looked_up_once_under_the_callers_lock(board, monkeypatch):
    from hermes_cli import kanban_actors as actors
    c, tid = board
    looks, clock, worker, gateway = [], [1000.0], [None], [False]
    monkeypatch.setattr(actors, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: looks.append('worker') or worker[0])
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: looks.append('gateway') or gateway[0])

    def proof():
        with kb.write_txn(c):
            kb.add_comment(c, tid, 'default', 'note')
        return last(c)[1]

    assert proof() == 'none'
    gateway[0] = True                           # the gateway's pid record is there now: a no was not kept
    assert [proof(), proof()] == ['gateway'] * 2
    assert looks == ['worker', 'gateway', 'gateway']
    clock[0] += actors._KEEP_S
    gateway[0] = False                          # this process outlived its gateway
    assert proof() == 'none'
    clock[0] += actors._KEEP_S
    worker[0] = 'daedalus'                      # the dispatcher recorded the pid
    assert proof() == 'run'
    worker[0], looks[:] = None, []
    clock[0] += 1e6
    assert proof() == 'run' and not looks


def test_rotated_token_is_not_kept(board, monkeypatch):
    c, tid = board
    path = kb.operator_token_path()
    path.parent.mkdir(exist_ok=True)
    path.write_text('first')
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, 'first')
    kb.add_comment(c, tid, 'default', 'note')
    path.write_text('second')
    kb.add_comment(c, tid, 'default', 'note')
    assert [r[3] for r in rows(c)] == ['token', 'none']


def test_release_probe_in_savepoint(board):
    c, tid = board
    def latest(conn, task_id, **kw):
        assert rows(conn) == [('apollo', 'apollo', 'operator_agent', 'none', 0)]
        return {'raw': 'gate'}
    assert guard._restates(c, tid, 'gate', latest, SimpleNamespace(is_machine=lambda _: False),
                           lambda *args: True, re.compile('(?P<gate>gate)'), 'gate', 'apollo', 1)
    assert not rows(c)


def test_replay_never_proves(home, board, monkeypatch):
    c, tid = board
    with sqlite3.connect(home / 'snap') as snapshot:
        c.backup(snapshot)
    monkeypatch.setattr(replay.kanban_journal, 'read_entries', lambda _: [dict(
        ts=1, task_id=tid, kind='comment_body', run_id=7, payload=dict(author='ace', body='note'))])
    assert replay.replay_into(None, home / 'snap', home / 'copy', since=0).comments_restored == 1
    with sqlite3.connect(home / 'copy') as restored:
        assert rows(restored) == [('ace', 'ace', 'person', 'none', 0)]


def test_backfill(home, board, monkeypatch):
    from hermes_cli import kanban_actors as actors
    c, tid = board
    rec.switch(home, actors='off')
    run = worker_run(c, tid)
    with kb.event_actor('worker', session_id='local'), rec.older_build():
        kb.add_comment(c, tid, 'default', 'run', run_id=run)
    with rec.older_build():
        lost = kb.add_comment(c, tid, 'default', 'pruned', run_id=run)
    c.execute("DELETE FROM task_events WHERE json_extract(payload,'$.comment_id')=?", (lost,))
    for status in ('done', 'archived'):
        other = kb.create_task(c, title=status)
        with rec.older_build():
            kb.add_comment(c, other, 'default', 'closed')
        c.execute('UPDATE tasks SET status=? WHERE id=?', (status, other))
    rec.switch(home, actors='shadow')
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    kb.add_comment(c, tid, 'worker', 'already stamped')
    assert actors.backfill(c) == {'operator_agent/run': 1}
    assert rows(c)[0][1:] == (None,) * 4
    actors.backfill(c, apply=True)
    assert [r[3] for r in rows(c)] == ['run', None, None, None, 'none']
    assert not actors.backfill(c)


def registry(home):
    path = home / 'config' / 'actors.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(dict(schema=1, external_prefixes=['linear:'], actors=[
        dict(id='kanban', aliases=['dispatcher'], kind='automation', operator=False, spawnable=False,
             assignee_label=None)])))
    return path


def test_registry(home):
    from hermes_cli import kanban_actors as actors
    profile = home / 'profiles' / 'daedalus-opus'
    profile.mkdir(parents=True)
    (profile / 'SOUL.md').touch()
    path = registry(home)
    assert actors.resolve('dispatcher') == actors.Actor('kanban', 'automation', False, False, None)
    assert actors.resolve('linear:4F2A') == actors.Actor('linear:4f2a', 'external', False, False, None)
    assert actors.resolve('daedalus-opus') == actors.Actor('daedalus-opus', 'worker', False, True, 'daedalus-opus')
    (home / 'profiles/.deleted/daedalus-opus').mkdir(parents=True)
    for name in ('daedalus-opus', 'linear:', '../profiles/aegis', '', None, 7):
        assert actors.resolve(name).kind == 'unknown'
    for bad in ('{', '[]', '{"schema":1,"actors":[],"external_prefixes":[]}'):
        path.write_text(bad)
        assert actors.resolve('dispatcher').kind == actors.resolve('linear:x').kind == 'unknown'
        assert [actors.resolve(s).id for s in ('human:ace', 'default', 'human:aegis')] == ['ace', 'apollo', 'aegis']


def test_labels(home):
    from hermes_cli import kanban_actors as actors
    for label in ('apollo', 'default', 'human:apollo', 'user', 'apollo/operator', ' Apollo '):
        assert actors.resolve(label) == actors.Actor('apollo', 'operator_agent', True, False, 'human:apollo')
    for label in ('default', 'unverified:default', 'default (subagent)', 'unverified:default (subagent)',
                  '[grant:g-1] default (subagent)', '[grant:g-1] unverified:default'):
        actor = actors.resolve(label)
        assert actor.id == 'apollo'
        assert actor.operator == (label in ('default', '[grant:g-1] default (subagent)'))
        assert {p for p in (*actors.PROOFS, '', None) if actors.may_rule(actor, p)} == (
            {'token', 'gateway', 'grant'} if actor.operator else set())


def test_linear_rebuild(home, monkeypatch):
    # lin.rebuild takes kanban_linear_rebuild.board_sync_lock; the latter has no rebuild verb.
    registry(home)
    monkeypatch.setattr(wire.lt, 'READ_DELAYS', (0.0,))
    fake = wire.FakeLinear()
    a, transport, enr = reviews._linear(home, 'a.db', fake)
    tid = reviews._card(a, 'alpha card')
    assert lo.flush(a, tid, transport).status == lo.CONFIRMED
    remote = wire._rid(a, 'card', tid)
    kb.add_comment(a, tid, 'kanban', 'synthetic comment')
    outcome = lo.flush(a, tid, transport)
    assert any(c['user'] == wire.ME for c in fake.comments.values()), outcome
    fake.person_comment(remote, '8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4', 'from Linear')
    fake.person_edit(remote)
    lin.poll(a, enr, transport)
    b, transport, enr = reviews._linear(home, 'b.db', fake)
    lin.rebuild(b, enr, transport)
    local, rebuilt = [[r[1:] for r in rows(c)] for c in (a, b)]
    assert rebuilt == [(f'linear:{wire.PERSON.lower()}', 'external', 'none', 0)]
    assert local == [('kanban', 'automation', 'none', 0)] + rebuilt
    a.close()
    b.close()

def test_failure_modes_and_rollback(home, board):
    c, tid = board
    c.execute("CREATE TEMP TRIGGER reject_stamp BEFORE UPDATE OF actor_id ON task_comments "
              "BEGIN SELECT RAISE(ABORT, 'no stamp'); END")
    kb.add_comment(c, tid, 'default', 'shadow')
    rec.switch(home, actors='off')
    kb.add_comment(c, tid, 'default', 'off')
    rec.switch(home, actors='on')
    with pytest.raises(sqlite3.IntegrityError, match='no stamp'):
        kb.add_comment(c, tid, 'default', 'on')
    assert rows(c) == [('default', None, None, None, None)] * 2


def test_backfill_does_not_report_failed_reads_as_empty(home):
    from hermes_cli import kanban_actors as actors
    with sqlite3.connect(':memory:') as c:
        with pytest.raises(records.RecordsAbsent):
            actors.backfill(c)
    c.close()
    with pytest.raises(records.RecordsUnreadable):
        actors.backfill(c)


def test_registry_file_with_a_bom_is_read(tmp_path):
    from hermes_cli import kanban_actors as actors
    path = tmp_path / 'actors.json'
    path.write_text(json.dumps({'schema': actors.SCHEMA, 'external_prefixes': [], 'actors': [
        {'id': 'ace', 'kind': 'person', 'operator': True, 'spawnable': False, 'aliases': [], 'assignee_label': None},
    ]}), encoding='utf-8-sig')
    assert actors.load(path)
