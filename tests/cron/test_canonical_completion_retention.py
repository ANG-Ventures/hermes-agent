"""A recurring canonical cron job's completion tombstones stay bounded: an id is retired once its
admission journal is gone (nothing can replay it), never while recovery could still replay it."""
import json

import pytest

from cron import jobs, runtime_state, scheduler_authority


def _fire(job_id, eid, *, retire_journal=True):
    journal = scheduler_authority.journal_path(job_id, eid)
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text('{}', encoding='utf-8')  # run_canonical_job writes it before admission
    assert jobs.mark_job_run(job_id, True, execution_id=eid) is True
    if retire_journal:
        journal.unlink()  # finish_completed_run's tail


def test_completion_ids_retire_with_their_journal(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    with jobs.use_cron_store(tmp_path / 'cron'):
        job_id = jobs.create_job(prompt='report', schedule='every 1m', deliver='local')['id']
        _fire(job_id, 'pending', retire_journal=False)  # a tail that crashed before unlinking
        for n in range(64):
            _fire(job_id, f'run-{n}')
        assert jobs.get_job(job_id)['canonical_completions'] == ['pending', 'run-63']
        completed = jobs.get_job(job_id)['repeat']['completed']
        # The still-journaled completion replayed by recovery is a no-op, not a second run.
        assert jobs.mark_job_run(job_id, True, execution_id='pending') is True
        assert jobs.get_job(job_id)['repeat']['completed'] == completed


def test_completion_ids_never_reach_the_tracked_definitions(tmp_path, monkeypatch):
    """t_58184a24: the ids change on every run; in jobs.json they held hermes-home's cron committer for hours."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('HERMES_CRON_DEFINITIONS_ONLY', '1')
    with jobs.use_cron_store(tmp_path / 'cron'):
        job_id = jobs.create_job(prompt='report', schedule='every 1m', deliver='local')['id']
        _fire(job_id, 'run-1')
        jobs.update_job(job_id, {'name': 'renamed'})  # a definition save rewrites the tracked file
        text = next(tmp_path.rglob('jobs.json')).read_text(encoding='utf-8')
        assert 'renamed' in text and 'canonical_completions' not in text
        assert jobs.get_job(job_id)['canonical_completions'] == ['run-1']


@pytest.mark.parametrize('definitions_only', ['1', '0'])
@pytest.mark.parametrize('first_touch', ['load', 'mark', 'definition-save', 'json-kill-switch'])
def test_upgrade_keeps_a_replayable_id_that_only_jobs_json_holds(tmp_path, monkeypatch, definitions_only, first_touch):
    """Before t_58184a24 the ids were a definition key: jobs.json held them and the job's row did not. Whatever
    touches the store first after the upgrade, recovery replaying a journaled run must not count it again."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('HERMES_CRON_DEFINITIONS_ONLY', definitions_only)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job_id = jobs.create_job(prompt='report', schedule='every 1m', deliver='local', repeat=2)['id']
        _fire(job_id, 'run-1', retire_journal=False)
        # Rewind to the old layout: the row loses the ids, the file's record carries them.
        store = jobs._current_cron_store()
        with runtime_state.transaction(store.cron_dir) as conn:
            row = runtime_state.read_row(conn, job_id)
            row.pop('canonical_completions', None)
            runtime_state.upsert_rows(conn, {job_id: row})
        data = json.loads(store.jobs_file.read_text(encoding='utf-8'))
        data['jobs'][0]['canonical_completions'] = ['retired', 'run-1']
        store.jobs_file.write_text(json.dumps(data, indent=2), encoding='utf-8')
        jobs._defs_cache.clear()  # the upgraded process starts cold

        if first_touch == 'load':
            jobs.load_jobs()
        elif first_touch == 'definition-save':
            jobs.update_job(job_id, {'name': 'renamed'})
        elif first_touch == 'json-kill-switch':
            monkeypatch.setenv('HERMES_CRON_RUNTIME_STATE', 'json')
            jobs.load_jobs()
        if first_touch != 'mark':  # 'mark' goes straight to the single-job fast path
            jobs.maybe_flush_runtime_mirror(force=True)

        assert jobs.mark_job_run(job_id, True, execution_id='run-1') is True
        job = jobs.get_job(job_id)
        assert job is not None and job['repeat']['completed'] == 1
        assert 'run-1' in job['canonical_completions']
        jobs.maybe_flush_runtime_mirror(force=True)
        assert 'run-1' in jobs.get_job(job_id)['canonical_completions']
        if definitions_only == '1' and first_touch != 'json-kill-switch':
            assert 'canonical_completions' not in store.jobs_file.read_text(encoding='utf-8')


def _legacy_job(monkeypatch, tmp_path):
    """A definitions-only store as the older build left it: one journaled run of a repeat=2 job, its id in
    jobs.json and in the merged mirror, not in the row. Returns ``(store, job_id, jobs.json payload)``."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('HERMES_CRON_DEFINITIONS_ONLY', '1')
    job_id = jobs.create_job(prompt='report', schedule='every 1m', deliver='local', repeat=2)['id']
    _fire(job_id, 'run-1', retire_journal=False)
    jobs.maybe_flush_runtime_mirror(force=True)
    store = jobs._current_cron_store()
    with runtime_state.transaction(store.cron_dir) as conn:
        row = runtime_state.read_row(conn, job_id)
        row.pop('canonical_completions')
        runtime_state.upsert_rows(conn, {job_id: row})
    data = json.loads(store.jobs_file.read_text(encoding='utf-8'))
    data['jobs'][0]['canonical_completions'] = ['run-1']
    return store, job_id, data


def _lose_database(store):
    for path in store.cron_dir.glob(runtime_state.DB_NAME + '*'):
        path.unlink()
    jobs._defs_cache.clear()


def _assert_replay_is_a_noop(job_id):
    assert jobs.mark_job_run(job_id, True, execution_id='run-1') is True
    job = jobs.get_job(job_id)
    assert job is not None and job['repeat']['completed'] == 1 and job['last_status'] == 'ok'
    assert 'run-1' in job['canonical_completions']


@pytest.mark.parametrize('mirror_ids', [None, ['run-1'], ['run-0']])
def test_lost_database_recovers_the_mirror_runtime_of_a_job_whose_file_holds_only_ids(
        tmp_path, monkeypatch, mirror_ids):
    """Prism 596067c82e1d: ids alone in jobs.json are not the job's runtime; the mirror holds the rest."""
    with jobs.use_cron_store(tmp_path / 'cron'):
        store, job_id, data = _legacy_job(monkeypatch, tmp_path)
        store.jobs_file.write_text(json.dumps(data, indent=2), encoding='utf-8')
        path = store.cron_dir / runtime_state.RUNTIME_MIRROR_NAME
        mirror = json.loads(path.read_text(encoding='utf-8'))
        mirror['jobs'][0].pop('canonical_completions', None)
        if mirror_ids:
            mirror['jobs'][0]['canonical_completions'] = mirror_ids
        path.write_text(json.dumps(mirror, indent=2), encoding='utf-8')
        _lose_database(store)

        jobs.load_jobs()
        # The last id names the latest run (delivery_outcome settles only that one): jobs.json's, not a stale mirror's.
        assert jobs.get_job(job_id)['canonical_completions'][-1] == 'run-1'
        jobs.update_job(job_id, {'name': 'renamed'})
        jobs.maybe_flush_runtime_mirror(force=True)

        assert json.loads(path.read_text(encoding='utf-8'))['jobs'][0]['repeat']['completed'] == 1
        _assert_replay_is_a_noop(job_id)


def test_lost_database_and_mirror_still_keep_the_file_ids(tmp_path, monkeypatch):
    with jobs.use_cron_store(tmp_path / 'cron'):
        store, job_id, data = _legacy_job(monkeypatch, tmp_path)
        store.jobs_file.write_text(json.dumps(data, indent=2), encoding='utf-8')
        (store.cron_dir / runtime_state.RUNTIME_MIRROR_NAME).unlink()
        _lose_database(store)
        jobs.update_job(job_id, {'name': 'renamed'})
        assert jobs.get_job(job_id)['canonical_completions'] == ['run-1']


@pytest.mark.parametrize('row_lost', [False, True])
def test_ids_restored_to_jobs_json_during_a_definition_save_are_kept(tmp_path, monkeypatch, row_lost):
    """Prism ff302298839d: a job the save's shrink-merge pulls back from disk never went through load_jobs, so
    the save itself must move its ids into the row before it strips the file."""
    with jobs.use_cron_store(tmp_path / 'cron'):
        store, job_id, data = _legacy_job(monkeypatch, tmp_path)
        other = jobs.create_job(prompt='other', schedule='every 1m', deliver='local')['id']
        current = json.loads(store.jobs_file.read_text(encoding='utf-8'))
        both = {**current, 'jobs': data['jobs'] + [j for j in current['jobs'] if j['id'] == other]}
        alone = {**current, 'jobs': [j for j in current['jobs'] if j['id'] == other]}
        store.jobs_file.write_text(json.dumps(alone, indent=2), encoding='utf-8')
        if row_lost:
            with runtime_state.transaction(store.cron_dir) as conn:
                conn.execute('DELETE FROM job_runtime WHERE job_id=?', (job_id,))

        with jobs._jobs_lock():
            loaded = jobs.load_jobs()
            assert [j['id'] for j in loaded] == [other]
            store.jobs_file.write_text(json.dumps(both, indent=2), encoding='utf-8')
            loaded[0]['name'] = 'renamed'
            jobs.save_jobs(loaded)

        assert 'canonical_completions' not in store.jobs_file.read_text(encoding='utf-8')
        _assert_replay_is_a_noop(job_id)
