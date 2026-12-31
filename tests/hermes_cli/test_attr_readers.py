"""D2 P6: the board switch selects declarations, not mentions."""
from pathlib import Path

import pytest

from hermes_cli import kanban_branch_base as base, kanban_db as kb, kanban_db_attrs as attrs
from hermes_cli import kanban_mint_scratch as mint, kanban_publish_line as publish
from hermes_cli import kanban_records as records, kanban_resources as resources
from hermes_cli import kanban_retired_repo as retired, kanban_survivor as survivor, record_switch


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(home))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    for name in ('TASK', 'RUN_ID', 'BOARD', 'DB'):
        monkeypatch.delenv('HERMES_KANBAN_' + name, raising=False)
    with kb.connect_closing() as conn:
        yield conn


def mode(monkeypatch, value):
    original = record_switch.mode
    monkeypatch.setattr(record_switch, 'mode', lambda name, **kw: value if name == 'attrs' else original(name, **kw))


@pytest.mark.parametrize('switch', ['off', 'shadow', 'on'])
def test_no_pr_prose(board, tmp_path, monkeypatch, caplog, switch):
    tid = kb.create_task(board, title='report', body='there is no PR yet')
    ws = tmp_path / 'ws'
    ws.mkdir()
    art = tmp_path / 'report'
    art.write_text('ok')
    kb.add_attachment(board, tid, filename='report', stored_path=str(art), size=2,
                      content_type='text/plain', uploaded_by='worker')
    task = kb.get_task(board, tid)
    mode(monkeypatch, switch)

    def check(metadata=None):
        return survivor._artifact_survivor(board, task, metadata, ws, {}, None)

    assert bool(check()) == (switch != 'on')
    if switch == 'shadow':
        assert 'no_pr' in caplog.text and tid in caplog.text
    assert check({'no_pr': True})['kind'] == 'artifact'
    attrs.set_attr(board, tid, 'no_pr', 'attachment', source='flag')
    assert check()['kind'] == 'artifact'
    monkeypatch.setattr(survivor, '_repos', lambda path: [path])
    assert check() is None
    if switch == 'on':
        board.execute('DROP TABLE task_attrs')
        with pytest.raises(survivor.SurvivorUnavailable, match='cannot read no_pr'):
            check()


@pytest.mark.parametrize('body', [
    'Example:\n~~~~yaml\n```\nno_pr: example\n~~~~',
    'Example:\n\n- ```yaml\n  no_pr: example\n  ```',
    'Example:\n\n1. ~~~yaml\n   no_pr: example\n   ~~~',
    '```yaml\n    ```\nno_pr: example\n```',
    'Example:\n\n    no_pr: example\n',
    'Example:\n\n\tno_pr: example\n',
    # no list item, so the fence does not end with one (Prism a436930c55b7): a heading underline, a bare marker that
    # cannot interrupt a paragraph, an empty item that a blank line ended
    'Example\n-\n  ```\nno_pr: example\n  ```',
    'Example\n*\n  ```\nno_pr: example\n  ```',
    '-\n\n  ```\nno_pr: example\n  ```',
    '<!-- a\nb -->\nExample\n-\n  ```\nno_pr: example\n  ```',   # text under a comment is a paragraph again
    '<!--\n- a\n-->\nExample\n-\n  ```\nno_pr: example\n  ```',
    '<!--\n```\nno_pr: example -->\n',
])
def test_example_is_not_a_no_pr_declaration(board, monkeypatch, body):
    from hermes_cli import kanban_card_state

    mode(monkeypatch, 'on')
    tid = kb.create_task(board, title='report', body=body)
    task = kb.get_task(board, tid)
    assert not survivor._no_pr(board, task, None)
    assert not kanban_card_state._no_pr(board, tid)
    assert survivor._no_pr(board, task, {'no_pr': True})
    attrs.set_attr(board, tid, 'no_pr', 'report', source='operator')
    assert survivor._no_pr(board, task, None)
    tid = kb.create_task(board, title='report', body=body + '\nno_pr: deliver report')
    assert survivor._no_pr(board, kb.get_task(board, tid), None)


def test_a_body_row_from_an_example_is_not_a_no_pr_declaration(board, monkeypatch):
    """Prism 5ae113d5ef03: code that did not know fences left such rows; a row somebody set needs no text."""
    from hermes_cli import kanban_card_state

    mode(monkeypatch, 'on')
    body = 'Example:\n```yaml\nno_pr: example\n```'
    for source, declared in (('body', False), ('operator', True)):
        tid = kb.create_task(board, title='report', body=body)
        attrs.set_attr(board, tid, 'no_pr', 'example', source=source)
        assert survivor._no_pr(board, kb.get_task(board, tid), {}) is declared
        assert kanban_card_state._no_pr(board, tid) is declared


def test_shadow_names_a_card_once(board, monkeypatch, caplog):
    first, second = (kb.create_task(board, title=t, body='there is no PR yet\nSee src/a.py') for t in 'ab')
    mode(monkeypatch, 'shadow')
    for _ in range(3):
        for tid in (first, second):
            task = kb.get_task(board, tid)
            survivor._no_pr(board, task, None)
            base._task_scope(tid)
            kb._legacy_handback_scope(task, [])
    for tid in (first, second):
        assert [r.getMessage() for r in caplog.records if tid in r.getMessage()] == [
            f'records.attrs shadow: no_pr differs for {tid}', f'records.attrs shadow: scope_path differs for {tid}']


@pytest.mark.parametrize('rollback', [False, True])
def test_pending_terminal_resource_at_cutover(board, monkeypatch, rollback):
    from hermes_cli import kanban_attr_backfill

    mode(monkeypatch, 'shadow' if rollback else 'off')
    tid = kb.create_task(board, title='demo', body='keep-alive: demo', assignee='daedalus')
    assert kb.claim_task(board, tid)
    resources.kanban_run_resource(board, tid, 'container', 'demo', 'localhost')
    if rollback:
        mode(monkeypatch, 'off')
        assert tid in kanban_attr_backfill.reconcile(board, undo=True)[1]
    assert kb.complete_task(board, tid, summary='demo')
    mode(monkeypatch, 'shadow')
    kanban_attr_backfill.reconcile(board, apply=True)
    assert not kanban_attr_backfill.reconcile(board)[1]
    mode(monkeypatch, 'on')
    assert resources.release_finished(board, dry_run=True)[0]['action'] == 'kept'
    assert not attrs.read_attrs(board, tid, 'keep_alive')
    assert resources.release_finished(board, runner=lambda argv: pytest.fail('stopped'))[0]['reason'] == 'demo'
    assert attrs.read_attrs(board, tid, 'keep_alive')[0].value == 'demo'
    attrs.set_attr(board, tid, 'keep_alive', 'demo', source='operator')
    attrs.remove_attr(board, tid, 'keep_alive')
    assert resources._keep_alive(board, {'task_id': tid, 'body': 'keep-alive: demo'}, 'on', dry_run=True) is None


def test_scope_rows_and_any(board, monkeypatch):
    tid = kb.create_task(board, title='scope', body='See unrelated/example.py')
    attrs.set_attr(board, tid, 'scope_path', 'src/a.py', source='flag')
    mode(monkeypatch, 'on')
    assert base._task_scope(tid)[0] == ['src/a.py']
    attrs.remove_attr(board, tid, 'scope_path')
    attrs.set_attr(board, tid, 'scope_path', 'any', source='flag')
    assert base._task_scope(tid)[0] == []
    def unreadable(*args):
        raise records.RecordsUnreadable('locked')

    monkeypatch.setattr(attrs, 'read_attrs', unreadable)
    with pytest.raises(records.RecordsUnreadable):
        base._task_scope(tid)


def test_keep_alive_empty_body_and_failed_read(board, monkeypatch):
    tid = kb.create_task(board, title='service', body='', assignee='daedalus')
    assert kb.claim_task(board, tid)
    monkeypatch.setattr(resources, 'fleet_hosts', lambda: {'test-box'})
    resources.kanban_run_resource(board, tid, 'container', 'example', 'test-box')
    assert kb.complete_task(board, tid, summary='registered container')
    attrs.set_attr(board, tid, 'keep_alive', 'still needed', source='operator')
    mode(monkeypatch, 'on')
    # Create can append standing instructions; exercise an actually empty body.
    board.execute("UPDATE tasks SET body='' WHERE id=?", (tid,))
    assert not kb.get_task(board, tid).body
    assert resources.release_finished(board, dry_run=True)[0]['reason'] == 'still needed'
    board.execute('DROP TABLE task_attrs')
    with pytest.raises(records.RecordsUnreadable):
        resources.release_finished(board, runner=lambda argv: pytest.fail('released'))
    assert resources.outstanding(board, tid)[0]['state'] == 'started'


def test_mint_uses_projection_and_preserves_retired_gate(monkeypatch):
    mode(monkeypatch, 'on')
    monkeypatch.setattr(retired, 'dead_aliases', lambda: {'old/r': 'live/r'})
    monkeypatch.setattr(mint, 'foreign_origin_slug', lambda *a: 'live/r')
    assert retired.refusal('Repo: live/r, https://github.com/old/r/pull/2')
    assert mint.rewrite('worktree', '/ws', None, 'Repo: live/r, old/r') is None
    assert mint.rewrite('worktree', '/ws', None, 'Repo: https://github.com/live/r/tree/main') is None
    assert mint.rewrite('worktree', '/ws', None, 'Repo: https://github.com/live/r.git')
    rewritten, _ = mint.rewrite('worktree', '/ws', None, '**Repo**: https://github.com/live/r/tree/main')
    assert 'Repo: live/r' in rewritten.splitlines()
    assert publish.add_no_publish_line('kind: review', None).endswith(publish.NO_PUBLISH_LINE)
    text = 'kind: review\n**publish-ok**: requested'
    assert publish.add_no_publish_line(text, None) == text
