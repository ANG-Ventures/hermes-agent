"""``records.owed_wakes`` changes while a retried wake helper runs: what the helper writes afterwards still reaches its
row, and the gateway still knows that it runs."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as bw
from tests.gateway import test_kanban_notifier_conversation as conversation_board
from tests.gateway.test_kanban_boomerang_rows import entry
from tests.gateway.test_kanban_wake_defer import _human_review_task
from tests.hermes_cli.kanban_records_board import switch
from hermes_cli import record_switch

rig = conversation_board.rig
CHANGES = pytest.mark.parametrize('before, after', [
    ('shadow', 'shadow'), ('on', 'on'), ('off', 'shadow'), ('off', 'on'), ('shadow', 'on')])


@pytest.fixture
def restart(rig, monkeypatch):
    """Two claims cut by a restart and the pass that retries both. The switch goes from *before* to *after* once the
    first retried helper runs, so the pass itself ends under *after*. Each helper's session is then recorded by the
    gateway's own code, a tick of the notifier follows, and *end* finishes the helper."""
    lines, started = [], []

    async def line(runner, row, text, **kw):
        lines.append(text)
        return True

    monkeypatch.setattr(bw, 'post_line', line)
    monkeypatch.setattr(bw, '_INFLIGHT', {})
    monkeypatch.setattr(bw, 'find_live_child', lambda did: dict(session_id=f'session of {did}', subagent_id=did, agent=None))

    def run(before, after, end=lambda row, store: None, tick=lambda: None):
        switch(rig.home, owed_wakes=before)
        other = _human_review_task()   # the files allow a card one retry
        for cut in (entry(rig, 1), dict(entry(rig, 2), task_id=other, key=bw.claim_key(None, other, 2))):
            assert bw.BoomerangWakeState().claim(cut['key'], cut)

        async def play():
            switched, noted, ticked = asyncio.Event(), asyncio.Semaphore(0), asyncio.Event()

            async def child(runner, row, store, run_entry):
                started.append(row['key'])
                store.update_claim(row['key'], state='running')
                if not switched.is_set():
                    switch(rig.home, owed_wakes=after)
                    assert record_switch.mode('owed_wakes', fresh=True) == after
                    bw.BoomerangWakeState().claims()   # another path reads while the pass goes on
                    switched.set()
                await switched.wait()
                noting = asyncio.ensure_future(bw._note_child_session(row, store, runner))
                await asyncio.sleep(0.3)
                noting.cancel()
                noted.release()
                await ticked.wait()
                await asyncio.to_thread(end, row, store)

            monkeypatch.setattr(bw.wake_queue, 'run_queued', child)
            await bw.reconcile(rig.runner())
            for _ in range(2):
                await asyncio.wait_for(noted.acquire(), 30)
            tick()
            await bw.reconcile(rig.runner())
            ticked.set()
            await asyncio.gather(*list(bw._INFLIGHT.values()))

        asyncio.run(play())
        return SimpleNamespace(started=started, lines=lines)
    return run


def rows(rig, mode):
    table = 'owed_wakes ORDER BY cause_event_id' if mode == 'on' else 'boomerang_shadow ORDER BY event'
    return [json.loads(detail) for detail, in rig.sql(f'SELECT detail FROM {table}')]


@CHANGES
def test_a_retried_helpers_session_reaches_its_row(rig, restart, caplog, before, after):
    with caplog.at_level(logging.WARNING):
        seen = restart(before, after)
        bw.BoomerangWakeState().claims()
    claims = [row['claim'] for row in rows(rig, after)]
    assert [(c['state'], c.get('restart_count')) for c in claims] == [('running', 1)] * 2
    assert all(c.get('subagent_id') == c['delegation_id'] for c in claims)
    assert all(c.get('child_session') == f"session of {c['delegation_id']}" for c in claims)
    assert len(seen.started) == 2 and not seen.lines   # no helper that runs is called lost or started again
    assert 'record_mismatch' not in caplog.text


@pytest.mark.parametrize('before', ['off', 'shadow', 'on'])
def test_a_retried_helpers_report_ends_its_row_once(rig, restart, before):
    def end(row, store):
        did, report = bw.handback_row(row, {'action': 'approve'}, turn_text='read')
        assert store.update_claim(row['key'], state='terminal', outcome='approve', handback=(did, report))

    restart(before, 'on', end)
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert [row['turn'] for row in state.handbacks().values()] == ['read'] * 2
        assert {c['outcome'] for c in state.claims().values()} == {'approve'}
    for did in state.handbacks():
        state.drop_handback(did)
    assert not bw.BoomerangWakeState().handbacks() and rig.states() == [('handled',)] * 2


@pytest.mark.parametrize('before', ['off', 'shadow', 'on'])
def test_a_retried_helper_sees_that_its_claim_was_closed(rig, restart, before):
    def close():
        state = bw.BoomerangWakeState()
        for key in state.claims():
            state.update_claim(key, state='terminal', outcome='lost')

    seen = []
    restart(before, 'on', lambda row, store: seen.append(store.get_claim(row['key'])['outcome']), close)
    assert seen == ['lost'] * 2


def test_shadow_still_reports_a_row_that_lost_a_write(rig, caplog):
    switch(rig.home, owed_wakes='shadow')
    e = entry(rig)
    assert bw.BoomerangWakeState().claim(e['key'], e)
    rig.sql("UPDATE boomerang_shadow SET detail=json_remove(detail, '$.claim.route')")
    bw.BoomerangWakeState().claims()
    assert 'record_mismatch' in caplog.text
