"""D2 K2: labels survive attribution; a claim alone cannot answer a block."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident, kanban_task_actors as task_actors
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
    sessions(home, 'root-session')
    with kb.event_actor('default', session_id='root-session'):
        tid = kb.create_task(c, title='open', assignee='human:aegis')
        closed = kb.create_task(c, title='closed', assignee='human:apollo')
    c.execute("UPDATE tasks SET status='done' WHERE id=?", (closed,))
    rec.switch(home, actors='on')
    assert task_actors.backfill(c) == {'cards': 1, 'creator/apollo': 1}
    assert stamps(c, tid) == ('human:aegis', None, None)
    assert task_actors.backfill(c, apply=True) == {'cards': 1, 'creator/apollo': 1}
    assert stamps(c, tid) == ('human:aegis', 'aegis', 'apollo')
    assert stamps(c, closed) == ('human:apollo', None, None)
    assert task_actors.backfill(c) == {'cards': 0}


@contextmanager
def served(profile):
    """A turn of ``profile`` inside a process launched as another one."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    profile.mkdir(parents=True, exist_ok=True)
    token = set_hermes_home_override(profile)
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def sessions(home, *ids):
    with sqlite3.connect(home / 'state.db') as store:
        store.execute('CREATE TABLE sessions (id TEXT PRIMARY KEY)')
        store.executemany('INSERT INTO sessions VALUES (?)', [(i,) for i in ids])
    store.close()


@pytest.mark.parametrize('launched_as', ['default', 'launch-host'])
@pytest.mark.parametrize('session', [None, 'served-session'])
def test_backfill_leaves_an_unproven_creator_empty(board, monkeypatch, launched_as, session):
    """The old event of a served turn names the profile the process was launched as."""
    c, home = board
    rec.switch(home, actors='off')
    monkeypatch.setenv('HERMES_PROFILE', launched_as)
    monkeypatch.delenv('HERMES_PROFILE_NAME', raising=False)
    monkeypatch.delenv('HERMES_SESSION_ID', raising=False)
    if session:
        monkeypatch.setenv('HERMES_SESSION_ID', session)
    sessions(home, 'another')
    with served(home / 'profiles' / 'alpha'):
        tid = kb.create_task(c, title='served', assignee='human:apollo')
    sessions(home / 'profiles' / 'alpha', 'served-session')
    assert events(c, tid) == [('created', launched_as)]
    rec.switch(home, actors='shadow')
    assert task_actors.backfill(c, apply=True) == {'cards': 1, f'creator unproven/{launched_as}': 1}
    assert stamps(c, tid) == ('human:apollo', 'apollo', None)


def events(c, tid):
    """Of a writer: the ``needs_operator`` row is a trigger's."""
    return [tuple(r) for r in c.execute("SELECT kind, actor_profile FROM task_events WHERE task_id=? "
                                        "AND kind != 'needs_operator' ORDER BY id", (tid,))]


@pytest.mark.parametrize('mode,name', [('off', 'launch-host'), ('shadow', 'alpha'), ('on', 'alpha')])
def test_every_event_of_a_served_turn_names_its_profile(board, monkeypatch, mode, name):
    c, home = board
    rec.switch(home, actors=mode)
    monkeypatch.setenv('HERMES_PROFILE', 'launch-host')
    monkeypatch.delenv('HERMES_PROFILE_NAME', raising=False)
    with served(home / 'profiles' / 'alpha'):
        tid = kb.create_task(c, title='served', assignee='human:apollo')
        kb.add_comment(c, tid, 'alpha', 'note')
        kb.assign_task(c, tid, None)
    assert {who for _, who in events(c, tid)} == {name}
    assert {'created', 'commented', 'assigned'} <= {kind for kind, _ in events(c, tid)}


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('profile', ['alpha', None])
def test_cli_create_from_a_named_profile(board, mode, profile):
    """``hermes -p alpha kanban create``: no session and no profile variable, only the home it runs in."""
    c, home = board
    rec.switch(home, actors=mode)
    named = home / 'profiles' / 'alpha'
    named.mkdir(parents=True)
    (named / 'config.yaml').write_text('{}')
    env = {k: v for k, v in os.environ.items() if not k.startswith(('HERMES_PROFILE', 'HERMES_SESSION'))}
    env.update(HOME=str(home.parent), HERMES_HOME=str(home), HERMES_KANBAN_ALLOW_UNHOMED_CREATE='1')
    out = subprocess.run(
        [sys.executable, '-m', 'hermes_cli.main', *(['-p', profile] if profile else []), 'kanban', '--board', 'default', 'create', 'card',
         '--assignee', 'alpha', '--created-by', 'mallory', '--unhomed', '--json'],
        env=env, cwd=Path(kb.__file__).parents[1], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    tid = c.execute('SELECT id FROM tasks').fetchone()[0]
    creator = profile if mode != 'off' else None
    assert stamps(c, tid) == ('alpha', None if mode == 'off' else 'alpha', creator)
    assert events(c, tid)[0] == ('created', creator)


def test_default_is_an_assignee_the_dispatcher_takes(board):
    """``apollo``, ``user`` and ``agora`` are labels of nobody who works a card; ``default`` is the root profile."""
    from hermes_cli import kanban_db_dispatch as kbd
    c, home = board
    alpha = home / 'profiles' / 'alpha'
    alpha.mkdir(parents=True)
    (alpha / 'config.yaml').write_text('{}')
    taken = []
    with served(alpha):
        tid = kb.create_task(c, title='for the root profile', assignee='default')
        for name in ('apollo', 'user', 'agora'):
            with pytest.raises(kb.UnknownAssigneeRefused):
                kb.create_task(c, title='for nobody', assignee=name)
    kbd.dispatch_once(c, spawn_fn=lambda task, _ws, board=None: taken.append((task.id, task.assignee)) or 4242)
    assert taken == [(tid, 'default')]


@pytest.mark.parametrize('mode', ['off', None])
@pytest.mark.parametrize('profile_env', ['launch-host', None])
def test_served_creator_disabled(board, monkeypatch, mode, profile_env):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override

    c, home = board
    if mode is None:
        (home / 'config.yaml').unlink()
    else:
        rec.switch(home, actors=mode)
    for key in ('HERMES_PROFILE_NAME', 'HERMES_PROFILE', 'HERMES_SESSION_ID'):
        monkeypatch.delenv(key, raising=False)
    if profile_env:
        monkeypatch.setenv('HERMES_PROFILE', profile_env)
    profile = home / 'profiles' / 'alpha'
    profile.mkdir(parents=True)
    token = set_hermes_home_override(profile)
    try:
        tid = kb.create_task(c, title='served', assignee='human:apollo')
    finally:
        reset_hermes_home_override(token)
    assert c.execute("SELECT actor_profile FROM task_events WHERE task_id=? AND kind='created'", (tid,)).fetchone()[0] == profile_env
    assert stamps(c, tid)[2] is None


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_served_creator(board, monkeypatch, kanban_worker, mode):
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from tools import kanban_tools as kt

    c, home = board
    rec.switch(home, actors=mode)
    parent = kb.create_task(c, title='parent', assignee='alpha')
    kb.claim_task(c, parent)
    monkeypatch.setenv('HERMES_KANBAN_TASK', parent)
    monkeypatch.setenv('HERMES_PROFILE', 'launch-host')
    monkeypatch.delenv('HERMES_PROFILE_NAME', raising=False)
    profile = home / 'profiles' / 'alpha'
    profile.mkdir(parents=True)
    token = set_hermes_home_override(profile)
    try:
        result = json.loads(kt._handle_create({'title': 'served child', 'assignee': 'alpha', 'parents': [parent]}))
    finally:
        reset_hermes_home_override(token)
    assert result['ok'], result
    tid = result['task_id']
    assert stamps(c, tid)[2] == 'alpha'
    assert c.execute("SELECT actor_profile FROM task_events WHERE task_id=? AND kind='created'", (tid,)).fetchone()[0] == 'alpha'


def test_backfill_requires_registry(board):
    c, home = board
    path = home / 'config/actors.json'
    doc = json.loads(path.read_text())
    doc['actors'][2]['aliases'] = ['human:agora']
    path.write_text(json.dumps(doc))
    tid = kb.create_task(c, title='alias', assignee='human:agora')
    assert stamps(c, tid)[1] == 'agora'
    path.unlink()
    for apply in (False, True):
        with pytest.raises(kb._actors.RegistryError):
            task_actors.backfill(c, apply=apply)
    assert stamps(c, tid)[1] == 'agora'


def answer(c, author):
    tid = kb.create_task(c, title='question')
    assert kb.block_task(c, tid, kind='needs_input', reason='which one?\nunblock_when: ruling:which')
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


@pytest.mark.parametrize('proof', ['gateway', 'token'])
def test_a_proven_ruling_answers(board, monkeypatch, proof):
    c, _ = board
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: proof == 'gateway')
    monkeypatch.setattr(kb, '_operator_token_state', lambda: 'ok' if proof == 'token' else 'absent')
    assert kb._ruled_since_block(c, answer(c, 'default'))


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
def test_a_grant_holder_does_not_answer_a_block(board, mode):
    """A signing grant lets a delegated child sign one record for the operator. It is not the operator's ruling."""
    from hermes_cli.kanban_sign_grants import granted_author
    c, home = board
    tid = answer(c, 'someone')
    c.execute("UPDATE task_comments SET author=?, actor_id='apollo', actor_kind='operator_agent', actor_proof='grant', "
              "via_child=1 WHERE task_id=?", (granted_author('apollo', 'g-1'), tid))
    rec.switch(home, actors=mode)
    assert not kb._ruled_since_block(c, tid)


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_one_pager_pass_reads_the_switch_and_the_registry_once(board, monkeypatch, mode):
    c, home = board
    monkeypatch.setattr(ident, '_runs_under_operator_gateway', lambda name: True)
    for _ in range(5):
        c.execute("UPDATE tasks SET block_kind='needs_input' WHERE id=?", (answer(c, 'default'),))
    rec.switch(home, actors=mode)
    kb.record_switch.mode('actors', fresh=True)
    reads, mode_of, registry = [], kb.record_switch.mode, kb._actors.current_registry
    monkeypatch.setattr(kb.record_switch, 'mode',
                        lambda name, **kw: (name == 'actors' and reads.append('switch')) or mode_of(name, **kw))
    monkeypatch.setattr(kb._actors, 'current_registry', lambda *a: reads.append('registry') or registry(*a))
    assert kb.needs_input_page_candidates(c) == []
    assert sorted(reads) == ['registry', 'switch']


def test_a_differing_answer_is_logged_once_per_block(board, caplog):
    c, home = board
    tid = answer(c, 'default')
    rec.switch(home, actors='shadow')

    def logged():
        caplog.clear()
        assert kb._ruled_since_block(c, tid)
        return caplog.text.count('ruling differs')

    assert [logged(), logged()] == [1, 0]
    assert kb.unblock_task(c, tid) and kb.block_task(c, tid, reason='again\nunblock_when: ruling:which', kind='capability')
    kb.add_comment(c, tid, 'default', 'APOLLO RULED: proceed')
    assert [logged(), logged()] == [1, 0]
