"""Exercise the real kanban parser with independent GraphQL fixtures and synthetic boards only."""
import contextlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from copy import deepcopy

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp
from hermes_cli import kanban_linear_recovery as recovery, kanban_linear_transport as lt
from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli


def setup(tmp_path, monkeypatch, *, opt=True, alias_name=None):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    if alias_name:
        conn.close()
        alias = kb.kanban_db_path()
        dest = alias.with_name(alias_name)
        alias.rename(dest)
        alias.symlink_to(dest)
        conn = kb.connect()
    with contextlib.closing(conn):
        cfg = kb.kanban_home() / 'config.yaml'
        if opt:
            cfg.write_text(cfg.read_text() + '        recovery_checkpoint: true\n        send: deferred\n')
        a = kb.create_task(conn, title='alpha card', body='synthetic note')
        b = kb.create_task(conn, title='bravo card')
        c = kb.create_task(conn, title='charlie card')
        kb.link_tasks(conn, a, c, kind='derived-from')
        with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw:
            result = cli('linear-sync')
            assert result['exit'] == 0, result
            if opt:
                assert 'checkpoint: confirmed' in result['stdout'], result
                with pytest.raises(sqlite3.OperationalError, match='checkpoint_dirty'):
                    raw.execute('UPDATE tasks SET title=? WHERE id=?', ('delta card', a))
                raw.execute('UPDATE tasks SET last_heartbeat_at=1 WHERE id=?', (a,))
                raw.commit()
                assert cp.read(cp._path(kb.kanban_db_path().resolve()))['state'] == 'clean'
            else:
                raw.execute('UPDATE tasks SET title=? WHERE id=?', ('delta card', a))
                raw.commit()
            # A supported connection opened before activation.
            cid = kb.add_comment(conn, a, 'synthetic', 'synthetic comment one')
        result = cli('linear-sync')
        assert result['exit'] == 0, result
        if opt:
            assert 'checkpoint: confirmed' in result['stdout'], result
    return fake, a, b, c, cid


def cold(tmp_path, monkeypatch, *, copy=True):
    source = kb.kanban_db_path()
    cfg = kb.kanban_home() / 'config.yaml'
    home = tmp_path / 'cold'
    home.mkdir()
    (home / 'config.yaml').write_bytes(cfg.read_bytes())
    monkeypatch.setenv('HERMES_HOME', str(home))
    dest = cp._path(kb.kanban_db_path())
    if copy:
        dest.write_bytes(cp._path(source).read_bytes())
    return dest


def matched():
    result = cli('linear-sync', '--rebuild')
    assert result['exit'] == 0 and 'completeness=matched-to-checkpoint' in result['stdout'], result
    assert 'freshness=unknown' in result['stdout'] and 'not dispatchable' in result['stdout']
    return result


def refused(reason):
    result = cli('linear-sync', '--rebuild')
    assert result['exit'] == 3 and reason in result['stderr'], result


def test_missing_secure_io_does_not_open_or_create_witness(tmp_path, monkeypatch):
    path = tmp_path / 'witness'
    monkeypatch.delattr(os, 'O_NONBLOCK', raising=False)
    assert cp.read(path) is None
    with pytest.raises(cp.CheckpointError, match='unsupported'):
        cp._store(path, {})
    assert not path.exists()
    path.write_bytes(b'not a witness')
    with pytest.raises(cp.CheckpointError, match='unsupported'):
        cp.read(path)


def test_rebuild_refuses_without_secure_lock(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, opt=False)
    monkeypatch.delattr(os, 'O_NOFOLLOW', raising=False)
    refused('unsupported')


def test_actual_cli_detects_omission_and_coherent_alterations(tmp_path, monkeypatch):
    fake, a, b, c, cid = setup(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, a, b, kind='after-merge')
    assert cli('linear-sync')['exit'] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.unlink_tasks(conn, a, b)
    assert cli('linear-sync')['exit'] == 0
    p = cold(tmp_path, monkeypatch)
    assert p.stat().st_size < 4096
    matched()
    cache = recovery.location('default')[0]
    saved = cache.read_bytes()
    iid = next(i for i, x in fake.issues.items() if x['title'] == 'bravo card')
    bravo = fake.issues.pop(iid)  # no active edge references the omitted issue
    refused('does not match checkpoint')
    fake.issues[iid] = bravo
    prior = deepcopy(fake.issues), deepcopy(fake.comments)
    meta = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
                if x['metadata']['task_id'] == a)
    entry = meta['comments'][str(cid)]
    fake.comments[entry['id']]['body'] = 'coherently altered comment'
    meta['comments'][str(cid)] = lt.comment_entry(entry['id'], 'coherently altered comment')
    refused('does not match checkpoint')
    fake.issues, fake.comments = prior
    removed_child = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
                         if x['metadata']['task_id'] == b)
    removal = removed_child['links'][f'{a}>{b}']
    assert removal['deleted'] is True and removal['removed_kind'] == 'after-merge'
    removal['removed_kind'] = 'blocks'
    refused('does not match checkpoint')
    removal['removed_kind'] = 'after-merge'
    child = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
                 if x['metadata']['task_id'] == c)
    child['links'][f'{a}>{c}']['state']['kind'] = 'blocks'
    refused('does not match checkpoint')
    assert cache.read_bytes() == saved and not kb.kanban_db_path().exists()


def test_pending_local_change_dry_run_resume_and_old_view(tmp_path, monkeypatch):
    fake, a, _, _, _ = setup(tmp_path, monkeypatch)
    older = deepcopy(fake.issues), deepcopy(fake.comments)
    witness = cp._path(kb.kanban_db_path())
    with contextlib.closing(kb.connect()) as source:
        cid = kb.add_comment(source, a, 'synthetic', 'synthetic comment two')
        # Same-source retention: the live row disappears, but must still be
        # read from the local projection when real sync confirms it.
        with kb.write_txn(source):
            source.execute('DELETE FROM task_comments WHERE id=?', (cid,))
        assert source.execute('SELECT comment_id FROM kanban_capture_retained').fetchone()[0] == cid
        cp._guard_intact(source)
        before = list(source.iterdump())
    assert cp.read(witness)['state'] == 'pending'
    pending = witness.read_bytes()
    dry = cli('linear-sync', '--dry-run')
    assert dry['exit'] == 0 and 'would send cards=0 comments=1 links=0' in dry['stdout'], dry
    assert (fake.issues, fake.comments) == older
    assert witness.read_bytes() == pending
    with contextlib.closing(kb.connect(readonly=True)) as source:
        cp._guard_intact(source)
        assert list(source.iterdump()) == before
    n = len(fake.http)
    refused('checkpoint is pending')
    assert len(fake.http) == n
    # Lost DB with unchanged provider is still pending, even with no omitted issue.
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        refused('checkpoint is pending')
        assert not kb.kanban_db_path().exists()
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    matched()
    fake.issues, fake.comments = older
    refused('does not match checkpoint')


def test_wrong_scope_and_legacy_no_checkpoint(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    path = cold(tmp_path, monkeypatch)
    record = cp.read(path)
    record['scope'][0] = 'other'
    cp._store(path, record)
    refused('checkpoint scope mismatch')
    path.unlink()
    assert 'completeness=unknown' in cli('linear-sync', '--rebuild')['stdout']


@pytest.mark.parametrize('retry', [True, False])
def test_interrupted_activation(tmp_path, monkeypatch, retry):
    fake, a, _, c, _ = setup(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, a, c)
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    assert cli('linear-unenrol')['exit'] == 0
    path = cp._path(kb.kanban_db_path())
    original = cp._store
    def interrupt(path, obj):
        original(path, obj)
        raise OSError('simulated activation interrupt')
    with monkeypatch.context() as m:
        m.setattr(cp, '_store', interrupt)
        step = cli('linear-sync')
        assert step['exit'] == 3 and 'activation interrupt' in step['stderr'], step
    assert cp.read(path)['state'] == 'pending'
    if not retry:
        with contextlib.closing(kb.connect()) as conn:
            names = [r[0] for r in conn.execute('SELECT id FROM tasks')]
        step = cli('linear-unenrol', *(arg for n in names for arg in ('--name', n)))
        assert step['exit'] == 0, step
        assert cp.read(path)['state'] == 'retired'
    step = cli('linear-sync')
    assert 'checkpoint: confirmed' in step['stdout'], step
    matched()


def test_checkpoint_person_refresh(tmp_path, monkeypatch):
    fake, a, _, _, _ = setup(tmp_path, monkeypatch)
    iid = next(i for i, node in fake.issues.items() if node['title'] == 'alpha card')
    fake.person_edit(iid, description='synthetic record green', title='alpha charlie card')
    step = cli('linear-sync')
    assert 'checkpoint: confirmed' in step['stdout'], step
    assert fake.issues[iid]['description'] == 'synthetic record green'
    assert fake.issues[iid]['title'] == 'alpha charlie card'
    cold(tmp_path, monkeypatch)
    matched()


def test_checkpoint_retained_rotation(tmp_path, monkeypatch):
    fake, a, _, _, cid = setup(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute('DELETE FROM task_comments WHERE id=?', (cid,))
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    old = set(fake.comments)
    assert cli('linear-unenrol')['exit'] == 0
    step = cli('linear-sync')
    assert 'checkpoint: confirmed' in step['stdout'], step
    assert old == set(fake.comments)
    cold(tmp_path, monkeypatch)
    matched()


def test_checkpoint_dry_optout(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    cfg = kb.kanban_home() / 'config.yaml'
    cfg.write_text(cfg.read_text().replace('recovery_checkpoint: true', 'recovery_checkpoint: false'))
    path = cp._path(kb.kanban_db_path())
    before = path.read_bytes()
    step = cli('linear-sync', '--dry-run')
    assert step['exit'] == 3 and 'unenrol' in step['stderr'], step
    assert before == path.read_bytes()


def test_default_off_keeps_raw_writes(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, opt=False)
    assert not cp._path(kb.kanban_db_path()).exists()
    assert 'completeness=unknown' in cli('linear-sync', '--rebuild')['stdout']


@pytest.mark.parametrize('commit', [False, True])
def test_process_death_before_or_after_commit_keeps_checkpoint_pending(tmp_path, monkeypatch, commit):
    _, a, _, _, _ = setup(tmp_path, monkeypatch)
    source = kb.kanban_db_path()
    script = '''
import os, sqlite3, sys
from hermes_cli import kanban_db as kb
conn = kb.connect()
conn.execute('BEGIN IMMEDIATE')
conn.execute("UPDATE tasks SET title='delta card' WHERE id=?", (sys.argv[1],))
if sys.argv[2] == 'True':
    conn.execute('COMMIT')
print(sqlite3.sqlite_version, conn.execute('PRAGMA journal_mode').fetchone()[0], flush=True)
os._exit(77)
'''
    # Use Hermes' default selection on both runtimes, not a journal override.
    expected_mode = 'delete' if is_sqlite_wal_reset_vulnerable(sqlite3.sqlite_version_info) else 'wal'
    result = subprocess.run([sys.executable, '-c', script, a, str(commit)], stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=15)
    exit_code = result.returncode
    assert exit_code == 77, result.stderr
    writer_version, writer_mode = result.stdout.split()
    assert (writer_version, writer_mode) == (sqlite3.sqlite_version, expected_mode), result.stderr
    assert cp.read(cp._path(source))['state'] == 'pending'
    with contextlib.closing(kb.connect()) as conn:
        reopened_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        assert reopened_mode == expected_mode
        title = kb.get_task(conn, a).title
        assert title == ('delta card' if commit else 'alpha card')
    with monkeypatch.context() as ctx:
        cold(tmp_path, ctx)
        refused('checkpoint is pending')
        assert not kb.kanban_db_path().exists()
    result = cli('linear-sync')
    assert result['exit'] == 0 and 'checkpoint: confirmed' in result['stdout'], result
    assert cp.read(cp._path(source))['state'] == 'clean'
    matched()
    print(f'crash commit={commit} exit={exit_code} sqlite={writer_version} '
          f'writer={writer_mode} reopened={reopened_mode} title={title!r} '
          'cold_rebuild=refused_pending resync=clean')


def test_rebuild_rechecks_after_provider_inventory(tmp_path, monkeypatch):
    _, a, _, _, _ = setup(tmp_path, monkeypatch)
    matched()
    stage = recovery.location('default')[0]
    previous = stage.read_bytes()
    inventory = recovery._inventory

    def concurrent(*args):
        result = inventory(*args)
        with contextlib.closing(kb.connect()) as conn:
            kb.add_comment(conn, a, 'synthetic', 'synthetic comment two')
        return result

    monkeypatch.setattr(recovery, '_inventory', concurrent)
    refused('changed during recovery')
    assert previous == stage.read_bytes()


def test_two_publishers_cannot_publish_while_writer_has_pending_change(tmp_path, monkeypatch):
    fake, a, _, _, _ = setup(tmp_path, monkeypatch)
    from hermes_cli import kanban_backend_setting as settings, kanban_db_capture as cap

    ready = threading.Barrier(3, timeout=10)
    cfg = settings.linear_enrollment('default')
    db = kb.kanban_db_path()
    with contextlib.closing(kb.connect()) as writer:
        enr = cap.enrollment(writer)
        outcomes = []

        def publish():
            with contextlib.closing(kb.connect(db)) as conn:
                transport = lt.build(cfg).bind(conn)
                ready.wait()
                try:
                    cp.publish(conn, 'default', cfg, enr, transport)
                except cp.CheckpointError as exc:
                    outcomes.append(str(exc))

        threads = [threading.Thread(target=publish) for _ in range(2)]
        for t in threads:
            t.start()
        with kb.write_txn(writer):
            writer.execute("UPDATE tasks SET title='delta card' WHERE id=?", (a,))
            ready.wait()
        for t in threads:
            t.join(timeout=10)
            assert not t.is_alive()
    assert outcomes == ['local changes, pause or conflicts remain'] * 2
    assert cp.read(cp._path(db))['state'] == 'pending'
    assert 'RecoveryIssues' not in fake.http
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']


def test_unenrol_and_reenrol_rotate_incarnation_and_refuse_old_db(tmp_path, monkeypatch):
    _, _, _, _, _ = setup(tmp_path, monkeypatch)
    db = kb.kanban_db_path()
    saved = tmp_path / 'old-board.db'
    with contextlib.closing(kb.connect()) as source, contextlib.closing(sqlite3.connect(saved)) as dst:
        source.backup(dst)
    old = cp.read(cp._path(db))
    result = cli('linear-unenrol')
    assert result['exit'] == 0, result
    refused('checkpoint is retired')
    result = cli('linear-sync')
    assert result['exit'] == 0 and 'checkpoint: confirmed' in result['stdout'], result
    assert cp.read(cp._path(db))['incarnation'] != old['incarnation']
    matched()
    os.replace(saved, db)
    result = cli('linear-sync')
    assert result['exit'] == 3 and 'does not match' in result['stderr'], result
    refused('checkpoint is pending')


@pytest.mark.parametrize('witness_state', ['retired', 'invalid', 'foreign', 'pending', 'active'])
def test_opt_out_requires_a_retired_witness(tmp_path, monkeypatch, witness_state):
    setup(tmp_path, monkeypatch)
    db = kb.kanban_db_path()
    witness = cp._path(db)
    if witness_state != 'active':
        assert cli('linear-unenrol')['exit'] == 0
    cfg = kb.kanban_home() / 'config.yaml'
    cfg.write_text(cfg.read_text().replace('        recovery_checkpoint: true\n', ''))
    if witness_state == 'invalid':
        witness.write_text('invalid')
    elif witness_state == 'foreign':
        cp._store(witness, {**cp.read(witness), 'file': [0, 0]})
    elif witness_state == 'pending':
        cp._store(witness, {**cp.read(witness), 'state': 'pending'})
    before = witness.read_bytes()
    step = cli('linear-sync')
    if witness_state == 'retired':
        assert step['exit'] == 0 and 'checkpoint: confirmed' not in step['stdout'], step
        assert witness.read_bytes() == before
        refused('checkpoint is retired')
    else:
        assert step['exit'] == 3 and 'checkpoint refused' in step['stderr'], step


def test_db_file_alias_uses_canonical_witness_and_lock(tmp_path, monkeypatch):
    from hermes_cli import kanban_linear_rebuild as locks

    # Before enrollment the configured DB is already a symlink with another basename.
    fake, _, _, _, _ = setup(tmp_path, monkeypatch, alias_name='operational.sqlite')
    alias = kb.kanban_db_path()
    dest = alias.resolve()
    witness = cp._path(dest)
    assert cp.read(witness)['state'] == 'clean'
    lock = witness.with_name(witness.name + locks.LOCK_SUFFIX)
    assert lock.exists() and not cp._path(alias).exists()
    matched()
    stage = recovery.location('default')[0]
    saved = stage.read_bytes()
    iid = next(i for i, x in fake.issues.items() if x['title'] == 'bravo card')
    bravo = fake.issues.pop(iid)
    refused('does not match checkpoint')
    fake.issues[iid] = bravo
    dest.unlink()  # dangling DB symlink still identifies the canonical sidecar
    matched()
    assert not dest.exists() and stage.read_bytes() == saved

    inventory = recovery._inventory
    other = dest.with_name('retarget.sqlite')

    def retarget(*args, **kwargs):
        result = inventory(*args, **kwargs)
        alias.unlink()
        alias.symlink_to(other)
        return result

    monkeypatch.setattr(recovery, '_inventory', retarget)
    refused('operational path changed during recovery')
    assert stage.read_bytes() == saved and not other.exists()


@pytest.mark.parametrize('active', [False, True])
@pytest.mark.parametrize('proven', [False, True])
def test_reenrol_carries_only_proven_typed_removals(tmp_path, monkeypatch, active, proven):
    fake, a, b, c, _ = setup(tmp_path, monkeypatch)
    key = f'{a}>{c}'
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, a, c)
        if active:
            kb.link_tasks(conn, a, b, kind='blocks')
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    assert cli('linear-unenrol')['exit'] == 0
    if not proven:
        # Simulate history with no exact proof archive, not a history backfill.
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            old = cp.read(cp._path(kb.kanban_db_path()))['incarnation']
            conn.execute(f'DROP TABLE IF EXISTS {cp.PROOF}_{old}')
    step = cli('linear-sync')
    assert step['exit'] == 0, step
    raw = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
               if x['metadata']['task_id'] == c)
    assert raw['links'][key] == {'kind': 'link', 'key': key, 'deleted': True, 'removed_kind': 'derived-from'}
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert [tuple(row) for row in conn.execute('SELECT parent_id,child_id FROM task_links')] == (
            [(a, b)] if active else [])
    if proven:
        assert 'checkpoint: confirmed' in step['stdout'], step
        matched()
        raw['links'][key]['removed_kind'] = 'blocks'
        refused('does not match checkpoint')
    else:
        assert 'missing confirmed typed record' in step['stdout'], step
        refused('checkpoint is pending')


def test_reenrol_relinked_removal_is_not_carried_as_tombstone(tmp_path, monkeypatch):
    fake, a, _, c, _ = setup(tmp_path, monkeypatch)
    key = f'{a}>{c}'
    with contextlib.closing(kb.connect()) as conn:
        assert kb.unlink_tasks(conn, a, c)
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    assert cli('linear-unenrol')['exit'] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, a, c, kind='blocks')  # same key, re-linked while unenrolled
    step = cli('linear-sync')
    assert step['exit'] == 0 and 'checkpoint: confirmed' in step['stdout'], step
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert conn.execute(f'SELECT count(*) FROM {cp.REMOVALS}').fetchone()[0] == 0
    raw = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
               if x['metadata']['task_id'] == c)
    assert raw['links'][key]['state']['kind'] == 'blocks' and 'deleted' not in raw['links'][key]
    matched()


def test_reenrol_legacy_comment_entry_gives_no_checkpoint_receipt(tmp_path, monkeypatch):
    # Negative control for the #1143 seam: a legacy {id, h} index entry may at most confirm
    # operationally; it never yields an exact checkpoint receipt or a matched checkpoint.
    fake, a, _, _, cid = setup(tmp_path, monkeypatch)
    assert cli('linear-unenrol')['exit'] == 0
    meta = next(x['metadata'] for issue in fake.issues.values() for x in issue['attachments'].values()
                if x['metadata']['task_id'] == a)
    remote = meta['comments'][str(cid)]['id']
    meta['comments'][str(cid)] = {'id': remote, 'h': lt.comment_hash(fake.comments[remote]['body'])}
    step = cli('linear-sync')
    assert 'checkpoint: confirmed' not in step['stdout'], step
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert conn.execute(f"SELECT 1 FROM {cp.PROOF} WHERE kind='comment' AND key=?", (str(cid),)).fetchone() is None
    refused('checkpoint is pending')


def test_refused_write_logs_the_cause_sqlite_hides(tmp_path, monkeypatch, caplog):
    _, task, *_ = setup(tmp_path, monkeypatch)
    path = cp._path(kb.kanban_db_path().resolve())
    foreign = cp._changed(path, cp.read(path), 'pending', incarnation='0' * 32)
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(sqlite3.OperationalError, match='user-defined function raised exception'):
            kb.add_comment(conn, task, 'synthetic', 'refused comment')
        assert not conn.execute("SELECT 1 FROM task_comments WHERE body='refused comment'").fetchone()
    assert cp.read(path) == foreign
    assert 'refused a board write: CheckpointError: checkpoint owner or board file does not match' in caplog.text


def _reboot(path):
    """The witness as a reboot leaves it: the same board file, whose volume had another st_dev when it was written."""
    now = cp.read(path)
    cp._store(path, {**now, 'file': [now['file'][0] - 5, now['file'][1]]})
    return now['file']


@pytest.mark.parametrize('state', ['clean', 'pending'])
def test_witness_survives_a_new_st_dev_and_is_upgraded_in_place(tmp_path, monkeypatch, state):
    # 2026-12-23: a reboot renumbered the volume and every guarded write on the board was refused.
    _, task, *_ = setup(tmp_path, monkeypatch)
    path = cp._path(kb.kanban_db_path().resolve())
    if state == 'pending':
        cp._mark_pending(path, cp.read(path))
    file = _reboot(path)
    before = cp.read(path)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, task, 'synthetic', 'synthetic comment two')
    after = cp.read(path)
    assert after == {**before, 'file': file, 'state': 'pending', 'digest': None, 'serial': after['serial']}
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    # A sync with nothing to send upgrades a clean witness and keeps its certificate.
    clean = cp.read(path)
    _reboot(path)
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    assert cp.read(path) == {**clean, 'serial': cp.read(path)['serial']}
    # Unenrol, reboot, enrol again.
    _reboot(path)
    assert cli('linear-unenrol')['exit'] == 0
    assert cp.read(path)['state'] == 'retired' and cp.read(path)['file'] == file
    _reboot(path)
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    matched()


@pytest.mark.parametrize('rebooted', [False, True])
def test_copied_board_file_is_refused_and_the_cli_says_why(tmp_path, monkeypatch, rebooted):
    _, task, *_ = setup(tmp_path, monkeypatch)
    db = kb.kanban_db_path().resolve()
    copy = db.with_name('copy.db')
    with contextlib.closing(sqlite3.connect(db)) as src, contextlib.closing(sqlite3.connect(copy)) as dst:
        src.backup(dst)
    os.replace(copy, db)   # same content, incarnation and generation; only the inode differs
    if rebooted:
        _reboot(cp._path(db))
    before = cp._path(db).read_bytes()
    step = cli('comment', task, 'refused comment')
    assert step['exit'] == 1 and 'board file does not match (missing, moved, or restored)' in step['stderr'], step
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert not conn.execute("SELECT 1 FROM task_comments WHERE body='refused comment'").fetchone()
    assert cp._path(db).read_bytes() == before
    step = cli('linear-sync')
    assert step['exit'] == 3 and 'board file does not match' in step['stderr'], step


def test_older_copy_with_an_equal_inode_number_is_refused_by_generation(tmp_path, monkeypatch):
    # Another volume can hold a copy under the same inode number; without st_dev the generation is what refuses it.
    _, task, *_ = setup(tmp_path, monkeypatch)
    db = kb.kanban_db_path().resolve()
    old = db.with_name('old.db')
    with contextlib.closing(sqlite3.connect(db)) as src, contextlib.closing(sqlite3.connect(old)) as dst:
        src.backup(dst)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, task, 'synthetic', 'synthetic comment two')
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    os.replace(old, db)
    path = cp._path(db)
    cp._changed(path, cp.read(path), 'pending', file=[db.stat().st_dev - 5, db.stat().st_ino])
    step = cli('linear-sync')
    assert step['exit'] == 3 and 'local generation went backwards' in step['stderr'], step
    refused('checkpoint is pending')


def test_pending_witness_write_overhead_separate_from_publication(tmp_path):
    # Measured, not tuned: the durable directory fsync on every covered write stays (Prism 4a9285e83a7e).
    db = tmp_path / 'board.db'
    db.write_bytes(b'')
    path = cp._path(db)
    obj = {'version': 1, 'scope': ['default', 'w', 't', 'n'], 'incarnation': uuid.uuid4().hex,
           'file': [1, 1], 'generation': 1}
    n = 200
    start = time.perf_counter()
    for i in range(n):
        obj = cp._changed(path, obj, 'clean', digest=f'{i:064x}')
    publication = (time.perf_counter() - start) / n
    obj = cp._changed(path, obj, 'pending')
    start = time.perf_counter()
    for _ in range(n):
        cp._mark_pending(path, cp.read(path))
    pending = (time.perf_counter() - start) / n
    assert cp.read(path)['state'] == 'pending'
    print(f'pid={os.getpid()} witness fsync per write: already-pending={pending * 1e3:.3f}ms '
          f'state-change={publication * 1e3:.3f}ms n={n}')


def test_w7_stored_form_binds_source_and_human_drift(tmp_path, monkeypatch):
    from tests.hermes_cli.test_kanban_linear_w7 import BODY, REAL, RewritingLinear, linear_markdown

    class RewritingRecoveryLinear(RecoveryLinear, RewritingLinear):
        pass

    fake = RewritingRecoveryLinear()
    _inject(monkeypatch, fake)
    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / 'config.yaml'
        cfg.write_text(cfg.read_text() + f'        real_text: {REAL}\n        recovery_checkpoint: true\n')
        kb.create_task(conn, title='alpha card', body=BODY)
    step = cli('linear-sync')
    assert step['exit'] == 0, step
    iid, issue = next(iter(fake.issues.items()))
    raw = next(iter(issue['attachments'].values()))['metadata']['card']
    assert raw['src'] == BODY and issue['description'] == linear_markdown(BODY) != BODY
    assert 'checkpoint: confirmed' in step['stdout'], step
    cold(tmp_path, monkeypatch)
    matched()
    stage = recovery.location('default')[0]
    saved = stage.read_bytes()
    raw['src'] = BODY + '\n'
    refused('does not match checkpoint')
    raw['src'] = BODY
    fake.person_edit(iid, description=BODY + '\nperson change')
    refused('does not match checkpoint')
    assert stage.read_bytes() == saved and not kb.kanban_db_path().exists()


def test_terminal_after_confirmation_is_not_silently_filtered_on_rotation(tmp_path, monkeypatch):
    from hermes_cli import kanban_linear_out as lo

    fake, _, b, _, _ = setup(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.archive_task(conn, b)
        assert b not in lo.excluded_cards(conn)  # still in the original enrollment
    assert 'checkpoint: confirmed' in cli('linear-sync')['stdout']
    matched()
    visible = deepcopy(fake.issues)
    assert cli('linear-unenrol')['exit'] == 0
    step = cli('linear-sync')
    with contextlib.closing(kb.connect(readonly=True)) as conn:
        assert b in lo.excluded_cards(conn)
    assert step['exit'] == 0 and 'a mapped card is missing or excluded' in step['stdout'], step
    assert fake.issues == visible
    refused('checkpoint is pending')


def test_unseen_remote_edit_negative_control(tmp_path, monkeypatch):
    fake, a, _, _, _ = setup(tmp_path, monkeypatch)
    live = deepcopy(fake.issues)
    stale = fake.issues
    changed = next(x for x in live.values() if x['title'] == 'alpha card')
    changed['title'] = 'delta card'
    fake.issues = live
    refused('source text missing or differs')
    provider_requests = len(fake.http)
    fake.issues = stale  # the provider returns an older view instead of the actual edit
    matched()
    assert len(fake.http) > provider_requests


def test_checkpoint_projection_overhead_336_cards_12239_comments(tmp_path, monkeypatch):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    from hermes_cli import kanban_backend_setting as settings, kanban_linear_out as lo

    with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
        cfg = kb.kanban_home() / 'config.yaml'
        cfg.write_text(cfg.read_text() + '        recovery_checkpoint: true\n'
                       '        enrollment_profile: large\n        send: deferred\n'
                       '        real_text: {approved_ref: "12345678901234567"}\n')
        config = settings.linear_enrollment('default')
        cards = [kb.create_task(conn, title='alpha card') for _ in range(336)]
        # Seed synthetic confirmation receipts independently of recovery and do
        # not fold provider simulation cost into this local hot-lock measurement.
        # Seed the board before activation: afterwards every seeded row fires the
        # witness trigger (one directory fsync each), which is setup cost here and
        # ran into the 60s per-test wall on a loaded runner (t_746b4ef1).
        enr = lo.enroll(conn, config['namespace'], board='default', large=True)
        receipts = []

        def seed(kind, key, prefix, suffix):
            rid = str(uuid.uuid4())
            conn.execute('INSERT INTO kanban_linear_out_sent VALUES (?,?,?)', (kind, key, rid))
            conn.execute('INSERT INTO kanban_linear_out_confirmed VALUES (?,?,1)', (kind, key))
            receipts.append((kind, key, 1, [*prefix, rid, *suffix]))

        with kb.write_txn(conn):
            for tid in cards:
                seed('card', tid, ['card', tid], ['alpha card', '', lo.text_hash('')])
            for i in range(12239):
                tid = cards[i % len(cards)]
                cur = conn.execute('INSERT INTO task_comments(task_id,author,body,created_at) VALUES (?,?,?,?)',
                                   (tid, 'synthetic', 'synthetic comment one', 1))
                cid = cur.lastrowid
                seed('comment', str(cid), ['comment', tid, cid], ['synthetic comment one'])
            conn.execute('DELETE FROM kanban_capture_dirty')
        assert cp.prepare(conn, 'default', config, enr)
        with kb.write_txn(conn):
            for receipt in receipts:
                cp.confirm(conn, *receipt)
        tr = lt.build(config).bind(conn)
        requests = len(fake.http)
        start = time.perf_counter()
        cp.publish(conn, 'default', config, enr, tr)
        first = time.perf_counter() - start
        start = time.perf_counter()
        cp.publish(conn, 'default', config, enr, tr)
        idle = time.perf_counter() - start
        witness = cp._path(kb.kanban_db_path())
        print(f'pid={os.getpid()} checkpoint 336/12239: publish={first:.4f}s idle={idle:.4f}s '
              f'witness_bytes={witness.stat().st_size} provider_requests={len(fake.http) - requests}')
        assert len(fake.http) == requests and cp.read(witness)['state'] == 'clean'
