"""Exercise the owner scan against event-linked records on a scratch board."""
import json
import time

import pytest

from gateway import kanban_owner_wake as wake
from hermes_cli import kanban_db as kb, kanban_db_waits as waits


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, 'kanban_home', lambda: tmp_path)
    path = tmp_path / 'board.db'
    kb.init_db(path)
    conn = kb.connect(path)
    task = kb.create_task(conn, title='park', session_id='home', boomerang_wake=False)

    def event(kind, **payload):
        return conn.execute(
            'INSERT INTO task_events(task_id,kind,payload,actor_session_id,created_at) VALUES (?,?,?,?,?)',
            (task, kind, json.dumps(payload), 'other', int(time.time())),
        ).lastrowid

    def scan(mode):
        (tmp_path / 'config.yaml').write_text(f"records: {{waits: '{mode}', actors: '{mode}'}}\n")
        conn.commit()
        state = wake.WakeState(tmp_path / 'wake.json')
        state.cursors['default'] = state.comment_floor['default'] = 0
        wake.scan(state, time.time(), None, boards=[{'slug': 'default', 'db_path': path}])
        assert not state.row_failures
        return [(i['event_id'], i['trigger']) for card in state.pending.values() for i in card['items']]

    try:
        yield conn, task, event, scan
    finally:
        conn.close()


@pytest.mark.parametrize('kind', ['ruling', 'person_step'])
def test_wait_for_this_block_only(board, caplog, kind):
    conn, task, event, scan = board
    old = event('blocked', reason='until tomorrow')
    current = event('blocked', reason='wait until I decide')
    waits.open_wait(conn, task, scope='park', kind=kind, target='choice', event_id=current)
    legacy = [(old, wake.TRIGGER_PRECONDITION), (current, wake.TRIGGER_PRECONDITION)]
    assert scan('off') == legacy
    assert scan('on') == [legacy[0], (current, wake.TRIGGER_NEEDS_INPUT)]
    assert scan('shadow') == legacy
    assert 'record_mismatch name=waits' in caplog.text


def test_precondition_unknown_and_unreadable(board):
    conn, task, event, scan = board
    unknown = event('blocked', reason='until tomorrow')
    waits.open_wait(conn, task, scope='park', kind='unknown', event_id=unknown)
    current = event('blocked', reason='pending')
    waits.open_wait(conn, task, scope='park', kind='pr_merged', target='org/repo#1', event_id=current)
    assert scan('on') == [(unknown, wake.TRIGGER_PRECONDITION), (current, wake.TRIGGER_PRECONDITION)]
    conn.execute('DROP TABLE task_waits')
    assert scan('on') == [(unknown, wake.TRIGGER_PRECONDITION)]


def test_comment_by_id_not_display_label_or_latest_row(board, caplog):
    conn, task, event, scan = board

    def comment(author, kind, proof):
        cid = conn.execute(
            'INSERT INTO task_comments(task_id,author,body,created_at,actor_kind,actor_proof) VALUES (?,?,?,?,?,?)',
            (task, author, 'note', int(time.time()), kind, proof),
        ).lastrowid
        return event('commented', status='blocked', author=author, comment_id=cid)

    comment('pr-only-ci-reds', 'automation', 'none')
    bot = comment('new-producer', 'automation', 'none')
    cron = comment('operator', 'operator_agent', 'cron')
    person = comment('pr-only-ci-reds', 'person', 'gateway')
    legacy = comment('other', None, None)
    trigger = wake.TRIGGER_FOREIGN_COMMENT
    before = [(bot, trigger), (cron, trigger), (legacy, trigger)]
    assert scan('off') == before
    assert scan('on') == [(person, trigger), (legacy, trigger)]
    assert scan('shadow') == before
    assert 'record_mismatch name=actors' in caplog.text
    conn.execute('ALTER TABLE task_comments RENAME COLUMN actor_kind TO old_kind')
    assert scan('on') == before
