"""Board handles and the identity passed across a worker launch."""
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    for key in ('DB', 'BOARD_ID', 'BOARD_SWITCH_HOME', 'HOME', 'SANDBOX', 'WORKSPACES_ROOT'):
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


@pytest.fixture
def spawned(home, monkeypatch):
    from hermes_cli import kanban_db_dispatch as dispatch, process_env_files

    captured = {}

    def popen(*args, **kwargs):
        captured.update(kwargs['env'])
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(kb, '_worker_processes', {})
    monkeypatch.setattr(kb, '_register_worker_identity', lambda *args: None)
    task = kb.Task(id='t_abc', title='worker', body=None, assignee='teknium', status='ready',
                   priority=0, created_by='user', created_at=0, started_at=None, completed_at=None,
                   workspace_kind='scratch', workspace_path=None, claim_lock=None, claim_expires=None, tenant=None)
    owner = home / 'owner'
    monkeypatch.setenv('HERMES_KANBAN_HOME', str(owner))
    monkeypatch.setitem(process_env_files._OVERLAY, 'HERMES_KANBAN_HOME', (None, str(owner)))
    kb.init_db(board='default')
    with monkeypatch.context() as launch:
        launch.setattr(subprocess, 'Popen', popen)
        dispatch._default_spawn(task, str(home / 'ws'), board='default')
    return owner, captured


def test_launch_keeps_claim_identity_if_pin_points_elsewhere(home, monkeypatch):
    from hermes_cli import kanban_board_ref as refs

    kb.create_board('other')
    claimed = refs.resolve('default')
    other = refs.resolve('other')
    with kb.connect_closing(claimed) as conn:
        monkeypatch.setenv('HERMES_KANBAN_DB', str(other.db_path))
        ref = refs.for_launch(conn, None)
    assert ref.board_id == claimed.board_id
    assert ref.db_path == other.db_path


def test_spawn(spawned):
    owner, captured = spawned
    assert captured.get('HERMES_KANBAN_BOARD_SWITCH_HOME') == str(owner)
    with kb.connect_closing() as conn:
        assert kb.board_identity_matches(conn, captured['HERMES_KANBAN_BOARD_ID'])

def test_redirected_worker_home_refuses_inherited_pin(spawned, home, monkeypatch):
    _, env = spawned
    monkeypatch.delenv('HERMES_KANBAN_HOME')
    for key, value in env.items():
        if key.startswith('HERMES_KANBAN_'):
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(kb, '_PIN_AT_IMPORT', env['HERMES_KANBAN_DB'])
    monkeypatch.setattr(kb, '_HERMES_HOME_AT_IMPORT', env['HERMES_HOME'])
    monkeypatch.setenv('HERMES_HOME', str(home / 'scratch'))
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path()


@pytest.mark.platforms('posix')
def test_worker_overlay_cannot_replace_claim_or_switch_owner(spawned, home, monkeypatch):
    from hermes_cli import process_env_files

    owner, env = spawned
    (owner / 'config.yaml').write_text("records: {board_refs: 'on'}\n")
    (home / 'config.yaml').write_text("records: {board_refs: 'off'}\n")
    claimed = env['HERMES_KANBAN_BOARD_ID']
    with kb.connect_closing(home / 'kanban.db') as conn:
        other = conn.execute('SELECT board_id FROM board_identity').fetchone()[0]
    overlay = home / 'worker.sh'
    overlay.write_text(f'export HERMES_KANBAN_BOARD_SWITCH_HOME="{home}"\n'
                       f'export HERMES_KANBAN_HOME="{home}"\n'
                       f'export HERMES_KANBAN_BOARD_ID={other}\n')
    process_env_files.apply_process_env_files({'agent': {'process_env_files': [str(overlay)]}}, env)
    assert env['HERMES_KANBAN_HOME'] == str(home)  # the overlay actually ran
    for key, value in env.items():
        if key.startswith('HERMES_KANBAN_'):
            monkeypatch.setenv(key, value)
    monkeypatch.setenv('HERMES_KANBAN_DB', str(home / 'kanban.db'))
    with pytest.raises(ValueError, match=f'{claimed}.*{other}'):
        kb.connect_readonly().close()
