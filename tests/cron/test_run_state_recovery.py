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
    import json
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
    for name in ('jobs.json', runtime_state.RUNTIME_MIRROR_NAME, 'executions.db', 'executions.db-wal', 'executions.db-shm', 'executions.db-journal'):
        if (live / name).exists():
            shutil.copy2(live / name, rescue / name)
    mirror = rescue / (runtime_state.RUNTIME_MIRROR_NAME if runtime_state.definitions_only() else 'jobs.json')
    current = {j['id']: j for j in json.loads(mirror.read_text(encoding='utf-8-sig'))['jobs']}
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
    finals = {(jid, at, eid): (status, eid) for jid, at, status, eid in records}
    held = []
    extras = ('manual', 'replay', 'requeue')
    intent = ('manual_run_at', 'manual_run_prompt', 'manual_run_restore_at', 'restart_requeue', 'replay_pending')

    def hold(job, slot):
        job.update(enabled=False, state='paused', paused_reason='verify execution before resume')
        held.append((job['id'], slot))

    with jobs._jobs_lock():
        all_jobs = jobs.load_jobs()
        with runtime_state.transaction(live) as conn:
            rows = occurrence_store.open_for(conn, None)
            # At a shared instant only an exact execution id identifies a sibling.
            shared = {(r.job_id, r.due_at) for r in rows if r.cause in extras}
            shared.update((jid, scheduled_instant(saved['manual_run_at']))
                          for jid, saved in current.items() if saved.get('manual_run_at'))
            results = {(jid, at): (status, eid) for jid, at, status, eid in records
                       if (jid, at) not in shared}
            latest = {}
            for jid, at in results:
                latest[jid] = max(at, latest.get(jid, ''))
            for job in all_jobs:
                jid = job['id']
                saved = current.get(jid, {})
                once = job['schedule']['kind'] == 'once'
                key = jobs._slots_of({'schedule': job['schedule']}).key
                pending = False
                settled = False
                changed = False
                finished_extra = False
                outcome = None
                for row in (r for r in rows if r.job_id == jid):
                    at = row.due_at
                    result = finals.get((jid, at, row.execution_id)) if row.execution_id else results.get((jid, at))
                    extra = row.cause in extras
                    obsolete = not extra and row.schedule_key != key
                    if obsolete:
                        changed = True
                    elif not result and (once or extra or (jid, at) in shared or row.execution_id):
                        hold(job, row.id)
                        pending = True
                        continue
                    elif not result and at > latest.get(jid, ''):
                        continue
                    status, eid = result or ('cancelled' if obsolete else 'missed', None)
                    state = status if status in ('missed', 'cancelled') else 'done'
                    if not occurrence_store.move(conn, row.id, expect=row.state, to=state, execution_id=eid):
                        raise RuntimeError(row.id)
                    if extra:
                        finished_extra = True
                    elif not obsolete:
                        settled = True
                        if at >= latest.get(jid, ''):
                            outcome = status
                        latest[jid] = max(at, latest.get(jid, ''))
                owed = saved.get('manual_run_at') or saved.get('restart_requeue') or saved.get('replay_pending')
                if owed and any(saved.get(k) != job.get(k) for k in intent):
                    for field in intent:
                        job.pop(field, None)
                    job.update({k: saved[k] for k in intent if k in saved})
                    if saved.get('manual_run_at'):
                        job['next_run_at'] = saved['manual_run_at']
                    hold(job, saved.get('manual_run_at') or 'restart intent')
                    pending = True
                if finished_extra and not pending:
                    if job.get('manual_run_at'):
                        job['next_run_at'] = job.get('manual_run_restore_at')
                    for field in intent:
                        job.pop(field, None)
                if changed and not settled:
                    next_at = saved.get('manual_run_restore_at') or saved.get('next_run_at')
                    if once:
                        next_at = job['schedule']['run_at']
                        replacement = scheduled_instant(next_at)
                        # A receipt names no cause: it cannot prove an elapsed replacement ran.
                        if not replacement or replacement <= scheduled_instant(jobs._hermes_now().isoformat()):
                            hold(job, next_at)
                    elif not next_at:
                        hold(job, 'missing live cursor')
                    job['manual_run_restore_at' if pending else 'next_run_at'] = next_at
                    continue
                if not settled:
                    continue
                for field in ('pending_slot', 'fire_claim', 'run_claim'):
                    job.pop(field, None)
                job.update(last_status=outcome or results[jid, latest[jid]][0], last_run_at=latest[jid])
                next_at = None if once else jobs.compute_next_run(job['schedule'], latest[jid], timezone=job.get('timezone'))
                if pending:
                    job['manual_run_restore_at'] = next_at
                    continue
                for field in intent:
                    job.pop(field, None)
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

@pytest.mark.parametrize('definitions_only', [False, True])
def test_new_manual_after_snapshot(home, clock, tmp_path, monkeypatch, definitions_only):
    _switch(home, 'on')
    monkeypatch.setenv('HERMES_CRON_DEFINITIONS_ONLY', str(int(definitions_only)))
    jid = _job(schedule='every 1h')
    backup = snapshot(home, tmp_path)
    clock['now'] += timedelta(hours=1)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())['id']
    executions.finish_execution(eid, success=True)
    clock['now'] += timedelta(minutes=5)
    jobs.trigger_job(jid, extra_prompt='review me')
    jobs.maybe_flush_runtime_mirror(force=True)
    damage(home)
    assert [job for job, _ in recover(home, backup, tmp_path / 'rescue')] == [jid]
    assert jobs.get_job(jid)['manual_run_prompt'] == 'review me'
    assert jobs.get_job(jid)['manual_run_at'] == clock['now'].isoformat()
    assert not jobs.get_due_jobs()


def test_changed_interval(home, clock, tmp_path):
    _switch(home, 'on')
    jid = _job(schedule='every 1h')
    backup = snapshot(home, tmp_path)
    clock['now'] += timedelta(hours=1)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())['id']
    executions.finish_execution(eid, success=True)
    clock['now'] += timedelta(hours=1)
    jobs.update_job(jid, {'schedule': 'every 2h'})
    jobs.maybe_flush_runtime_mirror(force=True)
    expected = jobs.get_job(jid)['next_run_at']
    assert expected == (clock['now'] + timedelta(hours=2)).isoformat()
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == []
    assert jobs.get_job(jid)['next_run_at'] == expected


def test_manual_final_does_not_finish_scheduled_sibling(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'].isoformat()
    jid = _job(schedule=at)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at)['id']
    with runtime_state.transaction(home / 'cron') as conn:
        original, = occurrence_store.open_for(conn, jid)
        manual = occurrence_store.plan(conn, jid, at, 'manual', schedule_key=original.schedule_key)
        assert occurrence_store.move(conn, manual.id, expect='due', to='running', execution_id=eid)
    backup = snapshot(home, tmp_path)
    executions.finish_execution(eid, success=True)
    damage(home)
    assert (jid, original.id) in recover(home, backup, tmp_path / 'rescue')
    assert jobs.get_job(jid)['state'] == 'paused'
    assert not jobs.get_due_jobs()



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


@pytest.mark.parametrize('started', [False, True])
def test_rearmed_once_keeps_live_slot(home, clock, tmp_path, started):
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
    if started:
        clock['now'] = later
        attempt = executions.create_execution(jid, source='builtin', scheduled_instant=later.isoformat())
        executions.mark_execution_running(attempt['id'])
        damage(home)
        assert [job for job, _ in recover(home, backup, tmp_path / 'rescue')] == [jid]
        assert not jobs.get_due_jobs()
        return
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


def test_a_receipt_of_the_scheduled_run_does_not_finish_a_manual_sibling(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'].isoformat()
    jid = _job(schedule=at)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=at)['id']
    with runtime_state.transaction(home / 'cron') as conn:
        original, = occurrence_store.open_for(conn, jid)
        assert occurrence_store.move(conn, original.id, expect='due', to='running', execution_id=eid)
        manual = occurrence_store.plan(conn, jid, at, 'manual', schedule_key=original.schedule_key)
    backup = snapshot(home, tmp_path)
    executions.finish_execution(eid, success=True)
    damage(home)
    assert recover(home, backup, tmp_path / 'rescue') == [(jid, manual.id)]


def test_a_manual_run_does_not_finish_a_moved_once(home, clock, tmp_path):
    _switch(home, 'on')
    at = clock['now'] + timedelta(hours=1)
    jid = _job(schedule=at.isoformat())
    backup = snapshot(home, tmp_path)
    later = at + timedelta(hours=1)
    jobs.update_job(jid, {'schedule': later.isoformat()})
    jobs.maybe_flush_runtime_mirror(force=True)
    clock['now'] = later
    eid = executions.create_execution(jid, source='manual', scheduled_instant=later.isoformat())['id']
    executions.finish_execution(eid, success=True)
    damage(home)
    assert [job for job, _ in recover(home, backup, tmp_path / 'rescue')] == [jid]
    assert jobs.get_job(jid)['state'] == 'paused'


def test_an_owed_restart_requeue_is_held(home, clock, tmp_path):
    _switch(home, 'on')
    jid = _job(schedule='every 1h')
    backup = snapshot(home, tmp_path)
    clock['now'] += timedelta(hours=1)
    eid = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())['id']
    executions.finish_execution(eid, success=False, error='drain')
    assert jobs.request_restart_requeue(jid, 'drain')
    jobs.maybe_flush_runtime_mirror(force=True)
    damage(home)
    assert [job for job, _ in recover(home, backup, tmp_path / 'rescue')] == [jid]
    job = jobs.get_job(jid)
    assert job['state'] == 'paused' and job['restart_requeue']
    jobs.resume_job(jid)
    clock['now'] += timedelta(hours=1)
    assert [j['id'] for j in jobs.get_due_jobs()] == [jid]
