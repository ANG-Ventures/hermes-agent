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
    assert publish.add_no_publish_line('kind: review', None).endswith(publish.NO_PUBLISH_LINE)
    text = 'kind: review\n**publish-ok**: requested'
    assert publish.add_no_publish_line(text, None) == text
