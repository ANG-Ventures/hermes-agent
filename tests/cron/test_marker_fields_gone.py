"""On-mode scans take dispatch slots and expression identity from occurrences."""
import json
from datetime import timedelta, timezone

import pytest

from cron import executions, jobs, shutdown_replay
from tests.cron.test_occurrence_shadow import _claim, _dispatch, _job, _sql, _switch
from tests.cron.test_occurrence_shadow import clock, home  # noqa: F401


def clean(home):
    for job in json.loads((home / 'cron/jobs.json').read_text())['jobs']:
        assert not {'next_run_expr', 'quota_hold_cron_expr'} & job.keys()
    for fields, in _sql(home, 'SELECT fields FROM job_runtime'):
        assert not {'next_run_expr', 'quota_hold_cron_expr'} & json.loads(fields).keys()


def test_edit(home, clock, monkeypatch):
    _switch(home, 'on')
    jid = _job()
    jobs.get_due_jobs()
    path = home / 'cron/jobs.json'
    path.write_text(path.read_text().replace('0 9 * * *', '30 10 * * *'))
    monkeypatch.setattr(jobs, '_reanchor_changed_cron_expr', lambda *_: pytest.fail('field repair'))
    assert not jobs.get_due_jobs()
    assert jobs.get_job(jid)['next_run_at'] == '2026-12-28T10:30:00+00:00'
    assert _sql(home, "SELECT schedule_key FROM occurrences WHERE state='due'") == [('30 10 * * *',)]
    clean(home)
    jobs.update_job(jid, {'schedule': '15 11 * * *'})
    clean(home)


def test_dispatch_gap(home, clock, monkeypatch):
    _switch(home, 'on')
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    clean(home)
    monkeypatch.setattr(jobs, '_restore_unclaimed_slot', lambda *_: pytest.fail('field repair'))
    monkeypatch.setattr(jobs, '_job_running_in_this_process', lambda *_: True)
    assert not jobs.get_due_jobs()
    monkeypatch.setattr(jobs, '_job_running_in_this_process', lambda *_: False)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert not jobs.get_due_jobs()
    clean(home)


@pytest.mark.parametrize('quota', [False, True])
@pytest.mark.parametrize('started', [False, True])
@pytest.mark.parametrize('offset', [0, -8])
def test_boot_after_claim(home, clock, monkeypatch, started, offset, quota):
    _switch(home, 'on')
    clock['now'] = clock['now'].replace(tzinfo=timezone(timedelta(hours=offset)))
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    if quota:
        assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=25 * 3600)
        clock['now'] += timedelta(days=2)
        assert jobs.get_job(jid)['quota_hold_until'] == clock['now'].isoformat()
        assert _dispatch() == [jid]
    attempt = executions.create_execution(jid, source='builtin', scheduled_instant=clock['now'].isoformat())
    from cron import scheduler

    def crash_before_run(*args, **kwargs):
        raise InterruptedError

    monkeypatch.setattr(scheduler, 'run_one_job', crash_before_run)
    with pytest.raises(InterruptedError):
        scheduler._process_due_job({'id': jid, 'execution_id': attempt['id']}, None, None, False)
    if started:
        executions.mark_execution_running(attempt['id'])
    monkeypatch.setattr(jobs, '_claim_owner_is_dead', lambda *_: True)
    monkeypatch.setattr(executions, '_owner_is_live', lambda *_: False)
    monkeypatch.setattr(shutdown_replay, 'page_alerts', lambda *_: None)
    from cron.scheduler_provider import InProcessCronScheduler

    monkeypatch.setattr(executions, '_PROCESS_ID', 'new-gateway')
    provider = InProcessCronScheduler()
    assert provider.recover_interrupted() == 1
    assert executions.get_execution(attempt['id'])['status'] == 'unknown'
    assert provider.recover_interrupted() == 0
    if not started:
        assert jobs.get_job(jid)['next_run_at'] == clock['now'].isoformat()
    assert _dispatch() == ([] if started else [jid])
    if not started:
        assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert not jobs.get_due_jobs()
    clean(home)


def test_manual_hold_restart(home, clock):
    _switch(home, 'on')
    jid = _job()
    jobs.trigger_job(jid, extra_prompt='one fire')
    clean(home)
    assert _dispatch() == [jid]
    claim = jobs.claim_job_for_fire(jid, return_job=True)
    assert claim['manual_run_prompt'] == 'one fire'
    assert jobs.mark_job_run(jid, True, expected_fire_owner=claim['fire_claim']['by'])
    clean(home)
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=3600,
                             recover_consumed_fire=True)
    assert not jobs.get_due_jobs()
    clean(home)
    assert _sql(home, "SELECT cause FROM occurrences WHERE hold_reason='quota'") == [('retry',)]
    assert jobs.request_restart_requeue(jid, 'restart')
    jobs.get_due_jobs()
    clean(home)
