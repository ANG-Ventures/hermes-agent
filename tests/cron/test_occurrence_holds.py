"""C3: persistent holds and the lineage of interrupted fires."""
from datetime import datetime, timedelta, timezone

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
    until = jobs.get_job(jid)['quota_hold_deadline']['at']
    assert until < jobs.get_job(jid)['quota_hold_until']  # parked on the next slot of */5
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
    until = jobs.get_job(jid)['quota_hold_deadline']['at']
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


def _fires_after_edits(home, clock, monkeypatch, edits, *, tool=False, hold=7200, at='11:01:00', scans=None,  # health: allow F811 -- pytest fixtures
                       schedule='0 9 * * *', ran=0):
    """The 09:00 run ends (after *ran* minutes, with a scan every ten) on a quota hold with its deadline at 11:01. Then each (HH:MM, expression) edit, with a new
    process after it, and a scan every quarter of an hour until 21:00 (or only the *scans*). Returns when the job
    fired."""
    jid = _job(schedule=schedule)
    clock['now'] += timedelta(hours=1)
    slot = clock['now'].astimezone(timezone.utc).isoformat()  # as the due scan spells it
    assert _dispatch() == [jid]
    owner = _claim(jid)
    for _ in range(ran // 10):
        clock['now'] += timedelta(minutes=10)
        jobs.heartbeat_fire_claim(jid, expected_owner=owner)
        _dispatch()
    assert jobs.mark_job_run(jid, False, expected_fire_owner=owner, quota_hold_seconds=hold,
                             recover_consumed_fire=True, failed_slot=slot)
    assert jobs.get_job(jid)['next_run_at'].startswith(f'2026-12-28T{at}')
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
    ([('09:01', '0 9 * * 1-5')], ['11:01']),  # a Monday: the slot that failed is one of the new schedule too
    ([('09:01', '0 20 * * *'), ('09:31', '0 9 * * 1-5')], ['11:01']),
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


HOURLY = '0 * * * *'  # the hold that ends at 11:01 moves it to 12:00
MOVED = [
    ([('09:01', '30 10 * * *')], ['11:01']),  # its slot is in the closed window: owed, once, at the deadline
    ([('09:01', '0 9 * * *')], ['11:01']),  # the slot that failed
    ([('09:01', '0 20 * * *')], ['20:01']),
    ([('09:01', '0 8 * * *')], []),
    ([('09:01', '15 9-23/2 * * *')], ['11:16', '13:16', '15:16', '17:16', '19:16']),  # not held until 12:00
    ([('09:01', '0 20 * * *'), ('09:31', '30 10 * * *')], ['11:01']),
    ([('11:16', '30 11 * * *')], ['11:31']),  # the provider is open again: an ordinary edit
]


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('edits, fires', MOVED)
def test_an_edit_goes_by_the_deadline_of_a_hold_that_moved_the_job_further(home, clock, monkeypatch, mode, edits, fires):  # health: allow F811 -- pytest fixtures
    _switch(home, mode)
    assert _fires_after_edits(home, clock, monkeypatch, edits, at='12:00:00', schedule=HOURLY) == fires


@pytest.mark.parametrize('edits, fires', MOVED)
def test_a_tool_edit_goes_by_the_deadline_of_a_hold_that_moved_the_job_further(home, clock, monkeypatch, edits, fires):  # health: allow F811 -- pytest fixtures
    _switch(home, 'on')
    assert _fires_after_edits(home, clock, monkeypatch, edits, tool=True, at='12:00:00', schedule=HOURLY) == fires


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('hold, deadline', [(10200, '11:51'), (7200, '11:01')])  # near its next slot, and far from it
def test_an_expression_edited_away_and_back_keeps_its_own_next_slot(home, clock, monkeypatch, mode, hold, deadline):  # health: allow F811 -- pytest fixtures
    """The deadline is no slot of the hourly job: it runs at 12:00, as without the edits."""
    _switch(home, mode)
    assert _fires_after_edits(
        home, clock, monkeypatch, [('09:01', '0 20 * * *'), ('09:31', HOURLY)], hold=hold, at='12:00:00',
        schedule=HOURLY, scans=['09:02', '09:32', deadline, '11:55', '12:00']) == ['12:00']


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('scans, fires', [
    (['11:59', '12:01', '12:02'], ['12:02']),  # the deadline and the 12:00 slot fall between two scans
    (['11:59', '12:00', '12:01'], ['12:01'])])
def test_a_slot_soon_after_the_deadline_is_not_lost_to_an_edit_away_and_back(home, clock, monkeypatch, mode, scans, fires):  # health: allow F811 -- pytest fixtures
    """The refused recovery fire goes on with the first slot after the deadline (11:59:50), not after the scan."""
    _switch(home, mode)
    assert _fires_after_edits(
        home, clock, monkeypatch, [('09:01', '0 20 * * *'), ('09:31', HOURLY)], hold=10730, at='12:00:00',
        schedule=HOURLY, scans=['09:02', '09:32', *scans]) == fires


@pytest.mark.parametrize('mode, tool', [('off', False), ('shadow', False), ('on', False), ('on', True)])
@pytest.mark.parametrize('expr, fires', [
    ('0 9 * * *', ['11:02']),  # the slot that failed
    ('0 10 * * *', ['11:02']),  # the slot its run swallowed
    ('0 8 * * *', [])])
@pytest.mark.parametrize('offset', [0, -8])
def test_the_failed_slot_is_the_one_the_run_was_for(home, clock, monkeypatch, mode, tool, expr, fires, offset):  # health: allow F811 -- pytest fixtures
    """The hourly 09:00 run ends at 10:10, after the next slot; the provider opens at 11:02."""
    clock['now'] = clock['now'].replace(tzinfo=timezone(timedelta(hours=offset)))
    _switch(home, mode)
    assert _fires_after_edits(
        home, clock, monkeypatch, [('10:15', expr)], tool=tool, hold=3060, at='12:00:00', schedule=HOURLY,
        ran=70, scans=['10:16', '11:01', '11:02', '11:03', '12:00']) == fires


@pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
@pytest.mark.parametrize('edit, scans, expr, fires', [
    ('11:00', ['10:59', '11:01', '11:02'], '0 9 * * *', ['11:02']),
    ('11:00', ['10:59', '11:40', '11:41'], '0 9 * * *', ['11:41']),  # the scheduler was down over the deadline
    ('11:00', ['10:59', '11:01', '11:02', '11:16', '11:17'], '15 11 * * *', ['11:16']),  # nothing owed
    ('11:03', ['10:59', '11:02', '11:04', '11:05'], '0 9 * * *', [])])  # the 11:02 scan saw the old expression
def test_an_edit_no_scan_saw_before_the_deadline_is_judged_by_the_deadline(
        home, clock, monkeypatch, mode, edit, scans, expr, fires):  # health: allow F811 -- pytest fixtures
    _switch(home, mode)
    assert _fires_after_edits(home, clock, monkeypatch, [(edit, expr)], at='12:00:00', schedule=HOURLY,
                              scans=scans) == fires


@pytest.mark.parametrize('mode, tool', [('off', False), ('shadow', False), ('on', False), ('on', True)])
def test_an_edit_in_a_window_longer_than_the_period(home, clock, monkeypatch, mode, tool):  # health: allow F811 -- pytest fixtures
    """Closed until 19:02 the next day, so the daily 09:00 job waits for the day after. Edited to 20:30, it runs at the
    first 20:30 after the deadline: not in the closed window, and not a day late."""
    _switch(home, mode)
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=34 * 3600 + 60,
                             recover_consumed_fire=True)
    assert jobs.get_job(jid)['next_run_at'] == '2026-12-30T09:00:00+00:00'
    if tool:
        jobs.update_job(jid, {'schedule': '30 20 * * *'})
    else:
        path = home / 'cron' / 'jobs.json'
        path.write_text(path.read_text().replace('0 9 * * *', '30 20 * * *'))
    fired = []
    while len(fired) < 2:
        if _dispatch():
            fired.append(f"{clock['now']:%d %H:%M}")
            assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
        clock['now'] += timedelta(minutes=15)
    assert fired == ['29 20:30', '30 20:30']
    assert not jobs.get_job(jid).get('quota_hold_deadline')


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


@pytest.mark.parametrize('offset', [0, -8])
@pytest.mark.parametrize('schedule', ['0 9 * * *', HOURLY])  # a recovery fire at the deadline, a job moved past it
@pytest.mark.parametrize('expr, fires', [
    ('30 10 * * *', ['28 11:01', '29 10:31']), ('0 20 * * *', ['28 20:01', '29 20:01']),
    ('0 9 * * 1-5', ['28 11:01', '29 09:01'])])  # a Monday: the slot that failed is one of the new schedule too
def test_a_tool_edit_in_shadow_then_the_switch_to_on_loses_no_run(
        home, clock, monkeypatch, schedule, expr, fires, offset):  # health: allow F811 -- pytest fixtures
    """In shadow `cron edit` ends the hold in the fields; the row keeps the deadline, and on goes by the row."""
    clock['now'] = clock['now'].replace(tzinfo=timezone(timedelta(hours=offset)))
    _switch(home, 'shadow')
    jid = _job(schedule=schedule)
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=7200,
                             recover_consumed_fire=True)
    clock['now'] += timedelta(minutes=1)
    jobs.update_job(jid, {'schedule': expr})
    assert _dispatch() == []
    _switch(home, 'on')
    monkeypatch.setattr(jobs, '_occ_brought_up', set())
    fired = []
    while len(fired) < 2 and clock['now'].day < 31:
        if _dispatch():
            fired.append(f"{clock['now']:%d %H:%M}")
            assert jobs.mark_job_run(jid, True, expected_fire_owner=_claim(jid))
        clock['now'] += timedelta(minutes=15)
    assert fired == fires


def test_a_tool_edit_in_off_then_the_switch_to_on_runs_the_slot_of_the_closed_window(home, clock, monkeypatch):  # health: allow F811 -- pytest fixtures
    """No row tells the expression of the failed run: the edited one must not be taken for it."""
    _switch(home, 'off')
    jid = _job()
    clock['now'] += timedelta(hours=1)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=7200,
                             recover_consumed_fire=True)
    jobs.update_job(jid, {'schedule': '30 10 * * *'})
    _switch(home, 'on')
    monkeypatch.setattr(jobs, '_occ_brought_up', set())
    clock['now'] += timedelta(hours=2)
    assert _dispatch() == []
    clock['now'] += timedelta(minutes=1)
    assert _dispatch() == [jid]


@pytest.mark.parametrize('before, edit_at, after', [
    ('0 * * * *', (1, 45), '50 1 * * *'),  # parked on a later slot of its schedule
    ('0 1 * * *', (1, 45), '50 1 * * *'),  # parked on the recovery fire
    ('every 60m', (1, 10), '40 1 * * *'),  # an interval made a cron job: 01:40 PDT is in the closed window
])
def test_an_edit_in_the_hour_the_clocks_go_back_keeps_the_hold(home, clock, before, edit_at, after):  # health: allow F811 -- pytest fixtures
    """The window closes at 01:00 PDT and ends at 01:30 PST, 90 minutes later. On the wall 01:45 PDT is past 01:30."""
    from zoneinfo import ZoneInfo

    zone = ZoneInfo('America/Los_Angeles')
    _switch(home, 'on')
    clock['now'] = datetime(2026, 11, 1, 0, 0, tzinfo=zone)
    jid = _job(schedule=before)
    clock['now'] = datetime(2026, 11, 1, 1, 0, tzinfo=zone)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), quota_hold_seconds=5340,
                             recover_consumed_fire=True)
    until = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
    assert jobs.get_job(jid)['quota_hold_deadline']['at'] == until.isoformat()
    clock['now'] = datetime(2026, 11, 1, *edit_at, tzinfo=zone)
    jobs.update_job(jid, {'schedule': after})
    job = jobs.get_job(jid)
    assert job.get('quota_hold_until')
    assert datetime.fromisoformat(job['next_run_at']) >= until.astimezone(timezone.utc)
