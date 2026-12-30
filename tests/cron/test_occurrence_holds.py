"""C3: persistent holds and the lineage of interrupted fires."""
from datetime import datetime, timedelta

import pytest

from cron import executions, jobs, shutdown_replay
from tests.cron.test_occurrence_shadow import _claim, _dispatch, _job, _sql, _switch
from tests.cron.test_occurrence_shadow import clock, home  # noqa: F401 -- pytest fixtures


@pytest.mark.parametrize('mode', ['shadow', 'on'])
def test_quota_edit(home, clock, mode):
    _switch(home, mode)
    jid = _job(schedule='*/5 * * * *')
    clock['now'] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=3600)
    until = jobs.get_job(jid)['quota_hold_until']
    jobs.update_job(jid, {'schedule': '*/2 * * * *'})
    jobs._occ_brought_up.clear()
    clock['now'] += timedelta(minutes=3)
    assert bool(jobs.get_due_jobs()) == (mode == 'shadow')
    assert _sql(home, "SELECT not_before FROM occurrences WHERE state='held' AND hold_reason='quota'") == [(until,)]
    if mode == 'on':
        clock['now'] = datetime.fromisoformat(jobs.get_job(jid)['next_run_at'])
        assert clock['now'] >= datetime.fromisoformat(until)
        assert _dispatch() == [jid]
        assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
        assert not _sql(home, "SELECT id FROM occurrences WHERE state='held'")


@pytest.mark.parametrize('cause', ['retry', 'requeue', 'replay', 'unknown'])
def test_repeat(home, clock, cause, monkeypatch):
    _switch(home, 'on')
    once = cause in ('replay', 'unknown')
    jid = _job(schedule='2026-12-28T09:00:00+00:00' if once else '0 9 * * *')
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    if once:
        run = executions.create_execution(jid, source='tick')['id']
        assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id=run)
        if cause == 'replay':
            executions.finish_execution(run, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
        monkeypatch.setattr(shutdown_replay, 'page_alerts', lambda *a: None)
        result = shutdown_replay.consume_replay_markers()
        if cause == 'unknown':
            assert result['uncertain'] == [jid]
            assert not jobs.get_due_jobs()
            return
        assert result['replayed'] == [jid]
    else:
        assert jobs.mark_job_run(jid, False, expected_fire_owner=owner, model_unreachable=cause == 'retry')
        if cause == 'requeue':
            assert jobs.request_restart_requeue(jid, 'restart')
            assert not jobs.request_restart_requeue(jid, 'restart')
        else:
            assert _sql(home, "SELECT state, hold_reason, not_before=due_at FROM occurrences WHERE cause='retry'") == [('held', 'unreachable', 1)]
            clock['now'] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    if cause == 'requeue':
        jobs._occ_brought_up.clear()
        assert _dispatch() == [jid]  # restart between advance and claim
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert not jobs.get_due_jobs()
    assert _sql(home, 'SELECT r.cause, r.state, p.state FROM occurrences r JOIN occurrences p ON p.id=r.retry_of') == [(cause, 'done', 'done')]


def test_durable_count_before_log_dedup(home, clock, monkeypatch):
    jid = _job()
    monkeypatch.setattr(jobs, '_occurrence_mismatches', lambda *args: [('open', [], ['slot'])])
    for _ in range(2):
        jobs._write_occurrences({jid: jobs.get_job(jid)})
    assert _sql(home, 'SELECT mismatches FROM occurrence_stats') == [(2,)]

@pytest.mark.parametrize('cause', ['retry', 'replay'])
def test_restart_between_marker_and_mirror(home, clock, monkeypatch, cause):
    _switch(home, 'on')
    jid = _job(schedule='2026-12-28T09:00:00+00:00' if cause == 'replay' else '0 9 * * *')
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner = _claim(jid)
    with monkeypatch.context() as gap:
        gap.setattr(jobs, '_write_occurrences', lambda *a, **kw: None)
        if cause == 'retry':
            assert jobs.mark_job_run(jid, False, expected_fire_owner=owner, model_unreachable=True)
        else:
            run = executions.create_execution(jid, source='tick')['id']
            assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id=run)
            executions.finish_execution(run, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    jobs._occ_brought_up.clear()
    if cause == 'replay':
        assert shutdown_replay.consume_replay_markers()['replayed'] == [jid]
    else:
        clock['now'] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert _sql(home, 'SELECT r.cause, p.state FROM occurrences r JOIN occurrences p ON p.id=r.retry_of') == [(cause, 'done')]


def test_registry_reanchor_respects_quota(home, clock):
    _switch(home, 'on')
    jid = _job(schedule='*/5 * * * *')
    clock['now'] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=3600)
    until = jobs.get_job(jid)['quota_hold_until']
    path = home / 'cron' / 'jobs.json'
    path.write_text(path.read_text().replace('*/5 * * * *', '*/3 * * * *'))
    assert not jobs.get_due_jobs()
    assert jobs.get_job(jid)['next_run_at'] >= until


def test_requeue_at_natural_slot_has_one_linked_fire(home, clock):
    _switch(home, 'on')
    jid = _job(schedule='every 5m')
    clock['now'] += timedelta(minutes=5)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid))
    assert jobs.request_restart_requeue(jid, 'drain')
    clock['now'] = datetime.fromisoformat(jobs.get_job(jid)['next_run_at'])
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert not jobs.get_due_jobs()
    assert _sql(home, "SELECT state FROM occurrences WHERE cause='requeue' AND retry_of IS NOT NULL") == [('done',)]
