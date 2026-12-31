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


def _fires_after_edits(home, clock, monkeypatch, edits, *, tool=False, hold=7200, at='11:01:00', scans=None):
    """The 09:00 run ends on a quota hold with its deadline at 11:01. Then each (HH:MM, expression) edit, with a new
    process after it, and a scan every quarter of an hour until 21:00 (or only the *scans*). Returns when the job
    fired."""
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=hold,
                             recover_consumed_fire=True)
    assert jobs.get_job(jid)['next_run_at'] == f'2026-12-28T{at}+00:00'
    edits, path, fired = dict(edits), home / 'cron' / 'jobs.json', []
    clock['now'] += timedelta(minutes=1)
    while clock['now'].hour < 21:
        if expr := edits.pop(f"{clock['now']:%H:%M}", None):
            if tool:
                jobs.update_job(jid, {'schedule': expr})
            else:
                path.write_text(path.read_text().replace(jobs.get_job(jid)['schedule']['expr'], expr))
            if scans is None:
                _dispatch()
            monkeypatch.setattr(jobs, '_occ_brought_up', set())
        if (scans is None or f"{clock['now']:%H:%M}" in scans) and _dispatch():
            fired.append(f"{clock['now']:%H:%M}")
            assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
        clock['now'] += timedelta(minutes=15 if scans is None else 1)
    assert not edits
    assert not (fired and jobs.get_job(jid).get('quota_hold_until'))
    return fired


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('edits, fires', [
    ([('09:01', '30 10 * * *')], ['11:01']),  # its slot is in the closed window: owed, once, at the deadline
    ([('09:01', '0 20 * * *')], ['20:01']),  # after the window: its own time
    ([('09:01', '0 8 * * *')], []),  # no slot of the new schedule before tomorrow
    ([('09:01', '15 9-23/2 * * *')], ['11:16', '13:16', '15:16', '17:16', '19:16']),  # 11:15 stands for 09:15
    ([('09:01', '0 20 * * *'), ('09:31', '30 10 * * *')], ['11:01']),
    ([('09:01', '30 10 * * *'), ('09:31', '45 10 * * *')], ['11:01']),
    ([('09:01', '30 10 * * *'), ('09:31', '0 20 * * *')], ['20:01']),
])
def test_an_edit_during_a_recovery_hold_loses_no_run_and_fires_none_early(home, clock, monkeypatch, mode, edits, fires):
    _switch(home, mode)
    assert _fires_after_edits(home, clock, monkeypatch, edits) == fires


@pytest.mark.parametrize('edits, fires', [
    ([('09:01', '30 10 * * *')], ['11:01']),
    ([('09:01', '0 20 * * *')], ['20:01']),
    ([('09:01', '0 20 * * *'), ('09:31', '30 10 * * *')], ['11:01']),
])
def test_a_tool_edit_during_a_recovery_hold_loses_no_run(home, clock, monkeypatch, edits, fires):
    _switch(home, 'on')
    assert _fires_after_edits(home, clock, monkeypatch, edits, tool=True) == fires


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('expr, hold, at, scans, fires', [
    # first seen after its slot in the closed window went by
    ('30 10 * * *', 7200, '11:01:00', ['10:45', '11:01'], ['11:01']),
    # the first scan after the deadline comes after the new schedule's slot
    ('2 11 * * *', 7230, '11:01:30', ['10:45', '11:01', '11:03', '11:04'], ['11:04']),
    # a slot half a second before the deadline is inside the window
    ('1 11 * * *', 7200.5, '11:01:00.500000', ['10:45', '11:01', '11:02'], ['11:02']),
])
def test_when_the_scans_come_does_not_decide_what_an_edit_owes(
        home, clock, monkeypatch, mode, expr, hold, at, scans, fires):
    _switch(home, mode)
    assert _fires_after_edits(home, clock, monkeypatch, [('10:00', expr)], hold=hold, at=at, scans=scans) == fires


@pytest.mark.parametrize('before, after', [('shadow', 'on'), ('on', 'shadow'), ('off', 'on')])
@pytest.mark.parametrize('expr, owed, then', [
    ('30 10 * * *', True, '2026-12-29T10:30:00+00:00'), ('0 20 * * *', False, '2026-12-28T20:00:00+00:00')])
def test_an_edited_recovery_hold_survives_the_switch(home, clock, monkeypatch, before, after, expr, owed, then):
    _switch(home, before)
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=7200,
                             recover_consumed_fire=True)
    path = home / 'cron' / 'jobs.json'
    path.write_text(path.read_text().replace('0 9 * * *', expr))
    assert _dispatch() == []
    _switch(home, after)
    monkeypatch.setattr(jobs, '_occ_brought_up', set())
    clock['now'] += timedelta(hours=2)
    assert _dispatch() == []
    clock['now'] += timedelta(minutes=1)
    assert _dispatch() == ([jid] if owed else [])
    if owed:
        assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
    assert jobs.get_job(jid)['next_run_at'] == then
