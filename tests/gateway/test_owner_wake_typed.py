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


def test_unverified_operator_claim_preserves_machine_filter(board):
    conn, task, event, scan = board
    event('commented', status='blocked', author='unverified:default', comment_id=conn.execute(
        "INSERT INTO task_comments(task_id,author,body,created_at,actor_kind,actor_proof) "
        "VALUES (?, 'unverified:default', 'update', ?, 'operator_agent', 'none')", (task, int(time.time())),
    ).lastrowid)
    assert scan('on') == []


@pytest.mark.parametrize('kind', ['capability', 'external'])
def test_operator_released_human_ask(board, kind):
    conn, task, _, scan = board
    assert scan('on') == []
    reason = ('Need: enable GPU access\nWhy: validation cannot run\nHow to reply: confirm access\n'
              f'unblock_when: {kind}:gpu')
    assert kb.block_task(conn, task, kind='needs_input', reason=reason)
    wait, = waits.open_waits(conn, task, scope='park')
    assert (wait.kind, wait.release_by) == (kind, 'operator')
    assert scan('on') == [(wait.opened_event_id, wake.TRIGGER_NEEDS_INPUT)]


@pytest.mark.parametrize('kind, trigger', [('needs_input', wake.TRIGGER_NEEDS_INPUT),
                                           ('transient', wake.TRIGGER_PRECONDITION)])
def test_only_a_question_that_names_a_pr_is_a_question(board, kind, trigger):
    """The PR may release the card first; a needs_input block still asks the operator."""
    conn, task, _, scan = board
    assert scan('on') == []
    assert kb.block_task(conn, task, kind=kind, reason='Need: approve it\nunblock_when: pr_merged:org/repo#1')
    wait, = waits.open_waits(conn, task, scope='park')
    assert wait.kind == 'pr_merged'
    assert scan('on') == [(wait.opened_event_id, trigger)]


def test_initial_hold_does_not_name_a_precondition(board):
    conn, task, event, scan = board
    eid = event('blocked', source='initial_status', reason='created with initial_status=blocked')
    waits.open_wait(conn, task, scope='park', kind='start_hold', event_id=eid)
    assert scan('on') == []


def test_a_date_that_passes_under_a_start_hold_wakes_the_owner(board):
    conn, _, _, scan = board
    assert scan('on') == []
    due = int(time.time()) + 600
    task = kb.create_task(conn, title='held', assignee='worker', session_id='home', boomerang_wake=False,
                          initial_status='blocked')
    assert kb.schedule_task(conn, task, wake_at=due, wait='start_hold')
    assert scan('on') == []
    kb.wake_due_scheduled(conn, now=due)
    assert kb.get_task(conn, task).status == 'blocked'
    assert wake.TRIGGER_NEEDS_INPUT in [trigger for _, trigger in scan('on')]


@pytest.mark.parametrize('decision', [True, False])
def test_deferred_block_with_optional_decision(board, decision, caplog):
    conn, task, _, scan = board
    assert scan('on') == []
    reason = 'unblock_when: ruling:pick-host' if decision else 'until tomorrow'
    assert kb.block_task(conn, task, kind='deferred', until=int(time.time()) + 3600, reason=reason)
    eid = conn.execute("SELECT id FROM task_events WHERE kind='scheduled' AND task_id=?", (task,)).fetchone()[0]
    assert {w.kind for w in waits.open_waits(conn, task, scope='park')} == ({'time', 'ruling'} if decision else {'time'})
    assert scan('off') == scan('shadow') == []
    assert scan('on') == ([(eid, wake.TRIGGER_NEEDS_INPUT)] if decision else [])
    assert ('record_mismatch name=waits' in caplog.text) == decision


@pytest.mark.parametrize('trigger, status, kept', [
    (wake.TRIGGER_NEEDS_INPUT, 'ready', False), (wake.TRIGGER_NEEDS_INPUT, 'running', False),
    (wake.TRIGGER_NEEDS_INPUT, 'scheduled', True), (wake.TRIGGER_PARKED_HANDBACK, 'ready', True)])
def test_deferred_question_is_dropped_once_the_card_resumed(trigger, status, kept):
    """Held in the coalescing window while the timer released the park: nobody is asked about a card that runs."""
    item = {'event_id': 1, 'kind': 'scheduled', 'trigger': trigger, 'event_ts': 1, 'payload': {'kind': 'deferred'}}
    card = {'task_id': 't_1', 'items': [item]}
    assert wake._live_items(card, {'status': status}, 2.0) == ([item] if kept else [])
