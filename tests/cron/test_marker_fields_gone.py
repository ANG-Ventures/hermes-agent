"""On-mode scans take dispatch slots and expression identity from occurrences."""
import json
from datetime import timedelta, timezone

import pytest

from cron import executions, jobs, runtime_state, shutdown_replay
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


SLOT = '2026-12-28T09:00:00+00:00'


def _die_after_claim(monkeypatch, jid, *, source='builtin', instant=SLOT):
    """The gateway dies between the claim of a due slot and the start of its run. Returns the attempt's id."""
    from cron import scheduler

    def crash_before_run(*args, **kwargs):
        raise InterruptedError

    attempt = executions.create_execution(jid, source=source, scheduled_instant=instant)['id']
    monkeypatch.setattr(scheduler, 'run_one_job', crash_before_run)
    with pytest.raises(InterruptedError):
        scheduler._process_due_job({'id': jid, 'execution_id': attempt}, None, None, False)
    return attempt


@pytest.fixture
def pages(monkeypatch):
    """What the boot after the crash pages; the dead gateway owns every claim."""
    found = []
    monkeypatch.setattr(shutdown_replay, 'page_alerts', lambda key, text: found.append(key))
    monkeypatch.setattr(jobs, '_claim_owner_is_dead', lambda *_: True)
    monkeypatch.setattr(executions, '_owner_is_live', lambda *_: False)
    return found


def _set_field(jid, name, value):
    with jobs._jobs_lock():
        records = jobs.load_jobs()
        next(j for j in records if j['id'] == jid)[name] = value
        jobs.save_jobs(records)


def _other_owner(home, jid):
    with runtime_state.transaction(home / 'cron') as conn:
        assert conn.execute("UPDATE occurrences SET owner='other:1' WHERE state='claimed'").rowcount == 1


def _live_under_a_newer_attempt(monkeypatch, jid, attempt):
    """The row's attempt has a live owner, and the job's newest attempt a dead one: the check of the newest attempt
    alone would let it through."""
    executions.create_execution(jid, source='manual')
    with executions._transaction() as conn:
        assert conn.execute('UPDATE executions SET pid=4242 WHERE id=?', (attempt,)).rowcount == 1
    monkeypatch.setattr(executions, '_owner_is_live', lambda pid, *_: pid == 4242)


REFUSALS = {  # what the boot finds beside the claim, by case
    'handoff_pending': lambda home, mp, jid, attempt: executions.mark_execution_handoff_pending(attempt),
    'manual_run_at': lambda home, mp, jid, attempt: _set_field(jid, 'manual_run_at', '2026-12-28T08:30:00+00:00'),
    'restart_requeue': lambda home, mp, jid, attempt: _set_field(
        jid, 'restart_requeue', {'at': SLOT, 'reason': 'drain'}),
    'other owner': lambda home, mp, jid, attempt: _other_owner(home, jid),
    'live owner': lambda home, mp, jid, attempt: _live_under_a_newer_attempt(mp, jid, attempt),
}


@pytest.mark.parametrize('case', ['none', *REFUSALS, 'other slot', 'other source', 'one-shot'])
def test_boot_restores_only_an_exact_unstarted_attempt(home, clock, monkeypatch, pages, case):
    """Each refusal releases the claim and pages, and does not put the slot back. 'none' is the control."""
    _switch(home, 'on')
    jid = _job(schedule=SLOT) if case == 'one-shot' else _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    attempt = _die_after_claim(monkeypatch, jid, source='external' if case == 'other source' else 'builtin',
                               instant='2026-12-27T09:00:00+00:00' if case == 'other slot' else SLOT)
    REFUSALS.get(case, lambda *_: None)(home, monkeypatch, jid, attempt)
    ahead = jobs.get_job(jid)['next_run_at']
    restored = []
    monkeypatch.setattr(shutdown_replay.logger, 'warning', lambda text, *a: restored.append('.unstarted ' in text))

    assert shutdown_replay.release_orphaned_claims() == [jid]
    assert restored == [case == 'none']
    assert len(pages) == (case != 'none')
    job = jobs.get_job(jid)
    assert not job.get('fire_claim')
    if case == 'one-shot':  # its page asks for a re-run by hand, so the same save retires it
        ahead = None
        assert (job['state'], job['last_status']) == ('completed', 'unknown')
    assert job['next_run_at'] == (SLOT if case == 'none' else ahead)
    monkeypatch.setattr(executions, '_PROCESS_ID', 'the next boot')
    executions.recover_interrupted_executions()
    if case != 'restart_requeue':  # run again by its own request; still on the slot it never used
        assert _dispatch() == ([jid] if case == 'none' else [])


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('started', [False, True])
def test_a_one_shot_paged_for_a_re_run_by_hand_does_not_also_run_by_itself(home, clock, monkeypatch, pages, mode, started):  # health: allow F811 -- pytest fixtures
    from cron.scheduler_provider import InProcessCronScheduler

    _switch(home, mode)
    jid = _job(schedule=SLOT)
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    attempt = _die_after_claim(monkeypatch, jid)
    if started:
        executions.mark_execution_running(attempt)
    monkeypatch.setattr(executions, '_PROCESS_ID', 'the next boot')
    monkeypatch.setattr(jobs, '_occ_brought_up', set())
    assert InProcessCronScheduler().recover_interrupted() == 1
    assert len(pages) == 1
    job = jobs.get_job(jid)
    assert (job['state'], job['last_status']) == ('completed', 'unknown')
    assert _dispatch() == []
    clock['now'] += timedelta(minutes=5)
    jobs.rearm_oneshot(jid, clock['now'].isoformat())  # what the page says: cron resume --run-now
    assert _dispatch() == [jid]


def _boot(monkeypatch, name):
    monkeypatch.setattr(executions, '_PROCESS_ID', name)
    monkeypatch.setattr(jobs, '_occ_brought_up', set())


def _reap_from_the_cli():
    from tools import cronjob_tools

    cronjob_tools._reap_stale_executions('another job')  # the first step of `hermes cron run <any job>`


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('case', ['reconcile raises', 'killed before reconcile', '200 newer attempts', 'handoff pending',
                                  'swept before boot', 'swept by the cli'])
def test_a_paged_one_shot_is_retired_whatever_the_rest_of_the_boot_does(home, clock, monkeypatch, pages, mode, case):  # health: allow F811 -- pytest fixtures
    """The retire is in the save of the page, so it needs neither the ledger sweep nor the reconcile after it."""
    from cron.scheduler_provider import InProcessCronScheduler

    _switch(home, mode)
    jid = _job(schedule=SLOT)
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    attempt = _die_after_claim(monkeypatch, jid)
    clock['now'] += timedelta(minutes=1)
    if case == '200 newer attempts':  # the reconcile reads the newest 200
        for _ in range(201):
            executions.finish_execution(executions.create_execution('other', source='builtin')['id'], success=True)
    if case == 'handoff pending':
        executions.mark_execution_handoff_pending(attempt)
    _boot(monkeypatch, 'boot 1')
    if case == 'swept before boot':
        executions.recover_interrupted_executions()
    if case == 'swept by the cli':
        _reap_from_the_cli()
    died = {'reconcile raises': OSError, 'killed before reconcile': KeyboardInterrupt}.get(case)
    if died:
        def reconcile():
            raise died

        with monkeypatch.context() as patch:
            patch.setattr(InProcessCronScheduler, '_reconcile_jobs_after_recovery', staticmethod(reconcile))
            if died is OSError:
                InProcessCronScheduler().recover_interrupted()
            else:
                with pytest.raises(KeyboardInterrupt):
                    InProcessCronScheduler().recover_interrupted()
        _boot(monkeypatch, 'boot 2')
    InProcessCronScheduler().recover_interrupted()
    clock['now'] += timedelta(minutes=1)
    assert len(pages) == 1
    assert _dispatch() == []
    job = jobs.get_job(jid)
    assert (job['state'], job['last_status']) == ('completed', 'unknown')


def test_a_run_now_that_died_before_its_one_shot_was_due_leaves_the_slot(home, clock, monkeypatch, pages):  # health: allow F811 -- pytest fixtures
    _switch(home, 'on')
    jid = _job(schedule=SLOT)
    assert jobs.claim_job_for_fire(jid, manual=True, return_job=True)
    assert shutdown_replay.release_orphaned_claims() == [jid]
    assert len(pages) == 1
    assert jobs.get_job(jid)['next_run_at'] == SLOT
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]


def test_boot_leaves_a_claim_whose_newest_attempt_is_live(home, clock, monkeypatch, pages):
    _switch(home, 'on')
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    _die_after_claim(monkeypatch, jid)
    monkeypatch.setattr(executions, '_owner_is_live', lambda *_: True)
    assert shutdown_replay.release_orphaned_claims() == []
    assert jobs.get_job(jid)['fire_claim'] and not pages


def test_a_start_that_dies_on_every_boot_is_handed_out_twice(home, clock, monkeypatch, pages):
    _switch(home, 'on')
    jid = _job()
    clock['now'] += timedelta(hours=1)
    handed = 0
    for _ in range(6):
        if _dispatch() == [jid]:
            handed += 1
            _die_after_claim(monkeypatch, jid)
        monkeypatch.setattr(jobs, '_occ_brought_up', set())
        shutdown_replay.release_orphaned_claims()
        clock['now'] += timedelta(minutes=2)
    assert (handed, len(pages)) == (2, 1)
    assert _sql(home, 'SELECT due_at, state FROM occurrences ORDER BY due_at') == [
        (SLOT, 'cancelled'), ('2026-12-29T09:00:00+00:00', 'due')]
