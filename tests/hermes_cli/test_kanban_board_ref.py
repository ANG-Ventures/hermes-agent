"""Board handles and the identity passed across a worker launch."""
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    for key in ('DB', 'BOARD_ID', 'HOME', 'SANDBOX', 'WORKSPACES_ROOT'):
        monkeypatch.delenv('HERMES_KANBAN_' + key, raising=False)
    kb.init_db(board='default')
    return tmp_path


def pin(home, monkeypatch, mode='on'):
    (home / 'config.yaml').write_text(f"records:\n  board_refs: '{mode}'\n")
    monkeypatch.setenv('HERMES_KANBAN_DB', str(home / 'kanban.db'))
    monkeypatch.setenv('HERMES_KANBAN_BOARD_ID', 'brd_wrong')


@pytest.mark.parametrize('readonly', [False, True])
def test_wrong_worker(home, monkeypatch, readonly):
    with kb.connect_closing() as conn:
        actual = conn.execute('SELECT board_id FROM board_identity').fetchone()[0]
    pin(home, monkeypatch)
    with pytest.raises(ValueError, match=f'brd_wrong.*{actual}'):
        with kb.connect_closing(readonly=readonly):
            pass
    monkeypatch.setenv('HERMES_KANBAN_BOARD_ID', actual)
    with kb.connect_closing(readonly=readonly) as conn:
        assert kb.board_identity_matches(conn, actual)


def test_public_reader_checks_pin_but_registry_can_inspect_it(home, monkeypatch):
    from hermes_cli import kanban_board_ref as refs

    pin(home, monkeypatch)
    ref = refs.resolve('default')
    with pytest.raises(ValueError, match=f'brd_wrong.*{ref.board_id}'):
        kb.connect_readonly().close()


def test_compatibility(home, monkeypatch, caplog):
    pin(home, monkeypatch, 'off')
    with kb.connect_closing():
        pass
    pin(home, monkeypatch, 'on')
    monkeypatch.delenv('HERMES_KANBAN_BOARD_ID')
    with kb.connect_closing():
        pass
    pin(home, monkeypatch, 'shadow')
    with kb.connect_closing() as conn:
        assert 'brd_wrong' in caplog.text
        conn.execute('DELETE FROM board_identity')
    pin(home, monkeypatch)
    with kb.connect_closing() as conn:
        conn.execute('DROP TABLE board_identity')
    with kb.connect_closing(readonly=True):
        pass


def test_layout(home, monkeypatch):
    from hermes_cli import kanban_board_ref as refs
    from hermes_cli.kanban_board_select import BoardNotFound

    kb.create_board('second')
    kb.create_board('old')
    kb.write_board_metadata('old', archived=True)
    kb.write_board_metadata('missing')
    paths = {s: kb.kanban_db_path(board=s) for s in ('default', 'old', 'second', 'missing')}
    monkeypatch.setenv('HERMES_KANBAN_DB', str(paths['default']))
    monkeypatch.setenv('HERMES_KANBAN_BOARD_ID', refs.resolve('default').board_id)
    (home / 'config.yaml').write_text("records: {board_refs: 'on'}\n")
    kb.board_aliases_path().write_text('{"retired": "second"}')
    assert refs.resolve('retired') == refs.resolve('second')
    assert [r.slug for r in refs.each()] == ['default', 'old', 'second']
    for slug in ('default', 'old', 'second'):
        ref = refs.resolve(slug)
        assert ref.db_path == paths[slug]
        assert ref.state_dir == kb.board_state_dir(slug)
        with kb.connect_closing(board=ref) as conn:
            assert kb.board_identity_matches(conn, ref.board_id)
        with kb.connect_closing(ref, readonly=True) as conn:
            assert kb.board_identity_matches(conn, ref.board_id)
    with pytest.raises(BoardNotFound):
        refs.resolve('missing')
    assert not paths['missing'].exists()


def test_failed_list_is_not_empty(home, monkeypatch, caplog):
    from hermes_cli import kanban_board_ref as refs, kanban_db_board_registry as registry

    kb.write_board_metadata('broken')
    kb.kanban_db_path(board='broken').write_bytes(b'not a database')
    assert [r.slug for r in refs.each()] == ['default']
    assert len([r for r in caplog.records if 'sweep skips broken' in r.message]) == 1

    def fail():
        raise OSError('cannot list')

    monkeypatch.setattr(registry, 'board_db_layout', fail)
    with pytest.raises(OSError, match='cannot list'):
        list(refs.each())


def test_spawn(home, monkeypatch):
    from hermes_cli import kanban_db_dispatch as dispatch, process_env_files

    captured = {}

    def popen(*args, **kwargs):
        captured.update(kwargs['env'])
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(kb, '_worker_processes', {})
    monkeypatch.setattr(kb, '_register_worker_identity', lambda *args: None)
    monkeypatch.setattr(subprocess, 'Popen', popen)
    task = kb.Task(id='t_abc', title='worker', body=None, assignee='teknium', status='ready',
                   priority=0, created_by='user', created_at=0, started_at=None, completed_at=None,
                   workspace_kind='scratch', workspace_path=None, claim_lock=None, claim_expires=None, tenant=None)
    owner = home / 'owner'
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(owner))
    monkeypatch.setitem(process_env_files._OVERLAY, 'HERMES_KANBAN_HOME', (None, str(owner)))
    kb.init_db(board='default')
    dispatch._default_spawn(task, str(home / 'ws'), board='default')
    assert captured.get('HERMES_KANBAN_HOME') == str(owner)
    with kb.connect_closing() as conn:
        assert kb.board_identity_matches(conn, captured['HERMES_KANBAN_BOARD_ID'])
