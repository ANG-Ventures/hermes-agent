"""Offline runbook: keep current definitions and execution receipts, not an old cron tree."""
import shutil
import sqlite3
from datetime import timedelta

import pytest

from cron import executions, jobs, occurrence_store, runtime_state, store_pair
from tests.cron.test_occurrence_shadow import _claim, _job, _switch
from tests.cron.test_occurrence_shadow import clock, home  # noqa: F401


def recover(home, backup, rescue):
    """Writers stopped and drained. rescue must be a fresh private directory outside cron."""
    from cron.occurrences import scheduled_instant

    live = home / 'cron'
    # A backup cannot prove which live overrides changed after capture.
    if (runtime_state.overrides_mode() != '0' or
            runtime_state.mirror_overrides_mode(live / runtime_state.RUNTIME_MIRROR_NAME) in ('only', 'both')):
        raise RuntimeError('Reconcile live override records before restore; leave cron stopped')
    rescue.mkdir(mode=0o700)
    stage = rescue / 'stage'
    stage.mkdir()
    executions.close_shared_connections()
    runtime_state.release_anchor(live)
    for name in ('jobs.json', 'executions.db', 'executions.db-wal', 'executions.db-shm', 'executions.db-journal'):
        if (live / name).exists():
            shutil.copy2(live / name, rescue / name)
    shutil.copy2(rescue / 'jobs.json', stage / 'jobs.json')
    shutil.copy2(backup / 'runtime_state.db', stage / 'runtime_state.db')
    for suffix in ('', '-wal', '-shm', '-journal'):
        path = live / ('runtime_state.db' + suffix)
        if path.exists():
            path.rename(rescue / path.name)
    store_pair.restore(stage, home)
    try:
        db = sqlite3.connect((live / 'executions.db').as_uri() + '?mode=ro', uri=True)
        try:
            records = db.execute('SELECT job_id, scheduled_instant, status, id FROM executions '
                                 "WHERE scheduled_instant IS NOT NULL AND status IN ('completed','failed','cancelled','missed') "
                                 "ORDER BY claimed_at, rowid").fetchall()
        finally:
            db.close()
    except sqlite3.DatabaseError:
        print('Unreadable executions.db: repair separately before restart')
        records = []
    results = {(jid, at): (status, eid) for jid, at, status, eid in records}
    finals = {(jid, at, eid): (status, eid) for jid, at, status, eid in records}

    def receipt(row):
        # A second intent can share a scheduled instant with a completed run.
        if row.cause in ('manual', 'replay', 'requeue'):
            return finals.get((row.job_id, row.due_at, row.execution_id))
        return results.get((row.job_id, row.due_at))

    latest = {}
    for jid, at in results:
        latest[jid] = max(at, latest.get(jid, ''))
    held = []
    with jobs._jobs_lock():
        all_jobs = jobs.load_jobs()
        by_id = {j['id']: j for j in all_jobs}
        with runtime_state.transaction(live) as conn:
            rows = occurrence_store.open_for(conn, None)
            pending = {r.job_id for r in rows if r.cause in ('manual', 'replay', 'requeue')
                       and not receipt(r)}
            for row in rows:
                jid = row.job_id
                if jid not in by_id:
                    continue
                job = by_id[jid]
                once = job['schedule']['kind'] == 'once'
                manual = row.cause in ('manual', 'replay', 'requeue')
                status, eid = receipt(row) or (None, None)
                if once and not manual and row.due_at != scheduled_instant(job['schedule']['run_at']):
                    # The live definition was re-armed after the snapshot.
                    if not occurrence_store.move(conn, row.id, expect=row.state,
                                                 to='done' if status else 'cancelled', execution_id=eid):
                        raise RuntimeError(row.id)
                    job['next_run_at'] = job['schedule']['run_at']
                    continue
                if not status and (once or manual):
                    job.update(enabled=False, state='paused', paused_reason='verify execution before resume')
                    held.append((jid, row.id))
                    continue
                if not status and row.due_at > latest.get(jid, ''):
                    continue
                state = {'missed': 'missed', 'cancelled': 'cancelled'}.get(status, 'done' if status else 'missed')
                if not occurrence_store.move(conn, row.id, expect=row.state, to=state, execution_id=eid):
                    raise RuntimeError(row.id)
                for key in ('pending_slot', 'fire_claim', 'run_claim'):
                    job.pop(key, None)
                job.update(last_status=results[jid, latest[jid]][0], last_run_at=latest[jid])
                next_at = None if once else jobs.compute_next_run(job['schedule'], latest[jid], timezone=job.get('timezone'))
                if jid in pending:
                    job['manual_run_restore_at'] = next_at
                    continue
                for key in ('manual_run_at', 'manual_run_prompt', 'manual_run_restore_at', 'restart_requeue', 'replay_pending'):
                    job.pop(key, None)
                if once:
                    jobs._complete_job_record(job)
                else:
                    job['next_run_at'] = next_at
        jobs.save_jobs(all_jobs)
    print('Held for operator:', held)
    return held


def snapshot(home, tmp_path):
    executions.close_shared_connections()
    runtime_state.release_anchor(home / 'cron')
    return shutil.copytree(home / 'cron', tmp_path / 'backup')


def damage(home):
    runtime_state.release_anchor(home / 'cron')
    (home / 'cron/runtime_state.db').write_bytes(b'unreadable database')


def test_finished_and_unsafe_control(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'] + timedelta(hours=1)
    jid = _job(schedule=at.isoformat())
    assert not jobs.get_due_jobs()
    backup = snapshot(home, tmp_path)
    clock['now'] = at
    assert jobs.get_due_jobs()
    owner = _claim(jid)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at.isoformat())['id']
    executions.finish_execution(eid, success=True)
    assert jobs.mark_job_run(jid, True, expected_fire_owner=owner)
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == []
    assert executions.get_execution(eid)['status'] == 'completed'
    assert not jobs.get_due_jobs()
    assert not jobs.claim_job_for_fire(jid)
    # Negative control: replacing the ledger as well really does replay the one-shot.
    executions.close_shared_connections()
    runtime_state.release_anchor(home / 'cron')
    (home / 'cron').rename(tmp_path / 'rescued')
    shutil.copytree(backup, home / 'cron')
    assert executions.get_execution(eid) is None
    assert [j['id'] for j in jobs.get_due_jobs()] == [jid]


def test_recurring_resumes_after_latest(home, clock, tmp_path):
    _switch(home, 'on')
    jid = _job(schedule='every 1h')
    backup = snapshot(home, tmp_path)
    for _ in range(2):
        clock['now'] += timedelta(hours=1)
        eid = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())['id']
        executions.finish_execution(eid, success=True)
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == []
    assert not jobs.get_due_jobs()
    assert jobs.get_job(jid)['next_run_at'] == (clock['now'] + timedelta(hours=1)).isoformat()


def test_unproven_slots_are_paused(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'] + timedelta(hours=1)
    once = _job(schedule=at.isoformat())
    manual = _job(name='manual')
    jobs.trigger_job(manual)
    backup = snapshot(home, tmp_path)
    clock['now'] = at
    damage(home)
    assert {jid for jid, _ in recover(home, backup, tmp_path / 'rescue')} == {once, manual}
    assert not jobs.get_due_jobs()
    for jid in (once, manual):
        assert jobs.get_job(jid)['state'] == 'paused'
        assert not jobs.claim_job_for_fire(jid)


def test_final_receipt_survives_later_claim(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'] + timedelta(hours=1)
    jid = _job(schedule=at.isoformat())
    backup = snapshot(home, tmp_path)
    clock['now'] = at
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at.isoformat())['id']
    executions.finish_execution(eid, success=True)
    executions.create_execution(jid, source='builtin', scheduled_instant=at.isoformat())
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == []
    assert jobs.get_job(jid)['state'] == 'completed'


def test_manual_sibling_keeps_prompt_and_restore(home, clock, tmp_path):
    _switch(home, 'on')
    jid = _job(schedule='every 1h')
    jobs.trigger_job(jid, extra_prompt='review me')
    backup = snapshot(home, tmp_path)
    clock['now'] += timedelta(hours=1)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())['id']
    executions.finish_execution(eid, success=True)
    damage(home)
    assert [job for job, _ in recover(home, backup, tmp_path / 'rescue')] == [jid]
    job = jobs.get_job(jid)
    assert job['state'] == 'paused'
    assert job['manual_run_prompt'] == 'review me'
    assert job['manual_run_at'] == job['next_run_at']
    assert job['manual_run_restore_at'] == (clock['now'] + timedelta(hours=1)).isoformat()
    assert not jobs.get_due_jobs()


def test_refuse_override_loss_before_moving_files(home, clock, tmp_path, monkeypatch):
    _switch(home, 'on')
    (home / '.env').write_text('HERMES_CRON_OVERRIDES=only\nHERMES_CRON_DEFINITIONS_ONLY=1\n')
    monkeypatch.setenv('HERMES_CRON_OVERRIDES', 'only')
    monkeypatch.setenv('HERMES_CRON_DEFINITIONS_ONLY', '1')
    jid = _job()
    backup = snapshot(home, tmp_path)
    jobs.pause_job(jid)
    assert jobs.get_job(jid)['state'] == 'paused'
    damage(home)
    with pytest.raises(RuntimeError, match='override'):
        recover(home, backup, tmp_path / 'rescue')
    assert not (tmp_path / 'rescue').exists()


def test_rearmed_once_keeps_live_slot(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'] + timedelta(hours=1)
    jid = _job(schedule=at.isoformat())
    backup = snapshot(home, tmp_path)
    clock['now'] = at
    owner = _claim(jid)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at.isoformat())['id']
    executions.finish_execution(eid, success=True)
    assert jobs.mark_job_run(jid, True, expected_fire_owner=owner)
    later = at + timedelta(hours=1)
    assert jobs.rearm_oneshot(jid, later)
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == []
    assert jobs.get_job(jid)['next_run_at'] == later.isoformat()
    clock['now'] = later
    assert [j['id'] for j in jobs.get_due_jobs()] == [jid]


def test_old_final_cannot_prove_replay(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'].isoformat()
    jid = _job(schedule=at)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at)['id']
    executions.finish_execution(eid, success=True)
    with runtime_state.transaction(home / 'cron') as conn:
        original, = occurrence_store.open_for(conn, jid)
        assert occurrence_store.move(conn, original.id, expect='due', to='done', execution_id=eid)
        replay = occurrence_store.plan(conn, jid, at, 'replay', schedule_key=original.schedule_key,
                                       retry_of=original.id)
    backup = snapshot(home, tmp_path)
    executions.create_execution(jid, source='builtin', scheduled_instant=at)
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == [(jid, replay.id)]
    assert jobs.get_job(jid)['state'] == 'paused'
    assert not jobs.get_due_jobs()
