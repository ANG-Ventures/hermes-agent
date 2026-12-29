"""D2 C2: the durable claim is not proof, even inside an operator's process."""
import json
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
    kb.init_db()
    return home


@pytest.fixture
def board(home):
    with kb.connect_closing() as c:
        yield c, kb.create_task(c, title='comment test')


def rows(c):
    return [tuple(r) for r in c.execute(f'SELECT author, {COLS} FROM task_comments ORDER BY id')]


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


def test_unproven_default(board):
    c, tid = board
    kb.add_comment(c, tid, 'default', 'note', session_ref=kb.derive_session_ref('session'))
    assert rows(c) == [('default', 'apollo', 'operator_agent', 'none', 0)]
    from hermes_cli import kanban_actors as actors
    assert not actors.may_rule(actors.resolve('default'), rows(c)[0][3])


def test_switch(home, board):
    c, tid = board
    for value in ('on', 'yes', 'bogus', '[', 'off'):
        (home / 'config.yaml').write_text('records:\n  actors: ' + value)
        assert record_switch.mode('actors') == 'off'
        kb.add_comment(c, tid, 'default', value)
        assert rows(c)[-1][1:] == (None,) * 4
    rec.switch(home, actors='on')
    kb.add_comment(c, tid, 'default', 'enabled')
    assert rows(c)[-1][3] == 'none'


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
    with kb.connect_closing(board=target) as c, kb.event_actor('worker', session_id='local'):
        tid = kb.create_task(c, title='local')
        kb.add_comment(c, tid, 'worker', 'local', run_id=7)
        assert actors.backfill(c) == {'unknown/run': 1}


def test_old_replay_run(home, board):
    from hermes_cli import kanban_actors as actors
    c, tid = board
    rec.switch(home, actors='off')
    kb.add_comment(c, tid, 'worker', 'old replay', run_id=7)
    c.execute("UPDATE task_events SET actor_session_id=NULL, actor_profile=NULL WHERE kind='commented'")
    rec.switch(home, actors='shadow')
    assert actors.backfill(c, apply=True) == {'unknown/none': 1}
    assert rows(c)[0][3] == 'none'


def test_stamp_samples_token_once(board, monkeypatch):
    c, tid = board
    states = iter(['ok', 'absent'])
    monkeypatch.setattr(kb, '_operator_token_state', lambda: next(states))
    kb.add_comment(c, tid, 'default', 'note')
    assert rows(c)[0][3] == 'token'
    assert next(states) == 'absent'


@pytest.mark.parametrize('copy', ['import', 'replay'])
def test_backfill_copied_grant(home, board, monkeypatch, copy):
    from hermes_cli import kanban_actors as actors, kanban_transfer as transfer
    c, tid = board
    (home / 'config.yaml').write_text("kanban:\n  sign_grants: 'on'\n")
    grant = grants._mint(tid)
    with sqlite3.connect(home / 'snap') as snapshot:
        c.backup(snapshot)
    with kb.event_actor('apollo', session_id=grants.CHILD_SID):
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
    with kb.event_actor('worker', session_id='local'):
        kb.add_comment(c, tid, 'default', 'run', run_id=7)
    lost = kb.add_comment(c, tid, 'default', 'pruned', run_id=7)
    c.execute("DELETE FROM task_events WHERE json_extract(payload,'$.comment_id')=?", (lost,))
    for status in ('done', 'archived'):
        other = kb.create_task(c, title=status)
        kb.add_comment(c, other, 'default', 'closed')
        c.execute('UPDATE tasks SET status=? WHERE id=?', (status, other))
    rec.switch(home, actors='shadow')
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    kb.add_comment(c, tid, 'worker', 'already stamped')
    assert actors.backfill(c) == {'operator_agent/none': 1, 'operator_agent/run': 1}
    assert rows(c)[0][1:] == (None,) * 4
    actors.backfill(c, apply=True)
    assert [r[3] for r in rows(c)] == ['run', 'none', None, None, 'none']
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
    rec.switch(home, actors='on')
    with pytest.raises(sqlite3.IntegrityError, match='no stamp'):
        kb.add_comment(c, tid, 'default', 'on')
    assert rows(c) == [('default', None, None, None, None)]


def test_backfill_does_not_report_failed_reads_as_empty(home):
    from hermes_cli import kanban_actors as actors
    with sqlite3.connect(':memory:') as c:
        with pytest.raises(records.RecordsAbsent):
            actors.backfill(c)
    c.close()
    with pytest.raises(records.RecordsUnreadable):
        actors.backfill(c)
