"""D2 K2: labels survive attribution; a claim alone cannot answer a block."""
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, actors='on')
    actors = [dict(id=name, kind='operator_agent', operator=True, spawnable=False,
                   aliases=aliases, assignee_label=None) for name, aliases in (
        ('apollo', ['user', 'human:apollo', 'default']), ('aegis', ['human:aegis']), ('agora', []))]
    (home / 'config').mkdir()
    (home / 'config/actors.json').write_text(json.dumps(dict(schema=1, actors=actors, external_prefixes=[])))
    monkeypatch.setattr(ident, 'worker_ancestor_profile', lambda: None)
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: False)
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    kb.init_db()
    with kb.connect_closing() as c:
        yield c, home


def stamps(c, tid):
    return tuple(c.execute('SELECT assignee,assignee_actor,creator_actor FROM tasks WHERE id=?', (tid,)).fetchone())


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_assignment(board, mode):
    c, home = board
    rec.switch(home, actors=mode)
    with kb.event_actor('aegis'):
        tid = kb.create_task(c, title='route', assignee='human:apollo')
    assert stamps(c, tid) == ('human:apollo', 'apollo', 'aegis')
    assert kb.assign_task(c, tid, None)
    assert stamps(c, tid) == (None, None, 'aegis')
    assert kb.assign_task(c, tid, 'human:apollo')
    assert stamps(c, tid) == ('human:apollo', 'apollo', 'aegis')


def test_backfill(board):
    c, home = board
    rec.switch(home, actors='off')
    with kb.event_actor('default'):
        tid = kb.create_task(c, title='open', assignee='human:aegis')
        closed = kb.create_task(c, title='closed', assignee='human:apollo')
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (closed,))
    rec.switch(home, actors='on')
    assert kb.backfill_task_actors(c) == 1
    assert stamps(c, tid) == ('human:aegis', None, None)
    assert kb.backfill_task_actors(c, apply=True) == 1
    assert stamps(c, tid) == ('human:aegis', 'aegis', 'apollo')
    assert stamps(c, closed) == ('human:apollo', None, None)
    assert kb.backfill_task_actors(c) == 0


def answer(c, author):
    tid = kb.create_task(c, title='question', initial_status='blocked')
    kb.add_comment(c, tid, author, 'APOLLO RULED: proceed')
    return tid


def test_unproven(board, caplog):
    c, home = board
    tid = answer(c, 'default')
    assert not kb._ruled_since_block(c, tid)
    rec.switch(home, actors='shadow')
    assert kb._ruled_since_block(c, tid)
    assert 'actors' in caplog.text and tid in caplog.text
    c.execute('ALTER TABLE task_comments RENAME COLUMN actor_proof TO missing_proof')
    assert kb._ruled_since_block(c, tid)
    rec.switch(home, actors='on')
    assert not kb._ruled_since_block(c, tid)
    rec.switch(home, actors='off')
    assert kb._ruled_since_block(c, tid)


@pytest.mark.parametrize('author', ['default', 'aegis', 'agora'])
def test_proof_cannot_expand_legacy_authority(board, author):
    c, home = board
    tid = answer(c, author)
    c.execute("UPDATE task_comments SET actor_proof='gateway' WHERE task_id=?", (tid,))
    assert kb._ruled_since_block(c, tid) is (author == 'default')
    assert kb.OPERATOR_PROFILES == {'default', 'apollo', 'aegis'}
    assert kb.AUTOMATED_CREATOR_HUMAN_NAMES == {'', 'user', 'operator', 'apollo', 'aegis'}
    c.execute("UPDATE task_comments SET actor_id='agora' WHERE task_id=?", (tid,))
    assert not kb._ruled_since_block(c, tid)
    c.execute("UPDATE task_comments SET actor_id='apollo' WHERE task_id=?", (tid,))
    (home / 'config/actors.json').unlink()
    assert not kb._ruled_since_block(c, tid)
