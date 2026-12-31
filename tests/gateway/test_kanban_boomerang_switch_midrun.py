"""What ``records.owed_wakes: shadow`` reported on 2026-12-31. A switch that changes while a retried wake helper runs:
what the helper writes afterwards still reaches its row, and the gateway still knows that it runs. And the owner's scan
of an event another path had first."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as bw, kanban_owner_wake as owner
from tests.gateway import test_kanban_notifier_conversation as conversation_board
from tests.gateway.test_kanban_boomerang_rows import entry
from tests.gateway.test_kanban_wake_defer import _human_review_task, _tick
from tests.hermes_cli.kanban_records_board import switch
from hermes_cli import record_switch

rig = conversation_board.rig
MODES = pytest.mark.parametrize('mode', ['off', 'shadow', 'on'])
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
                written, loop, write = asyncio.Event(), asyncio.get_running_loop(), store.update_claim

                def writing(key, **fields):
                    found = write(key, **fields)
                    if key == row['key'] and 'child_session' in fields:
                        loop.call_soon_threadsafe(written.set)
                    return found

                monkeypatch.setattr(store, 'update_claim', writing)
                noting = asyncio.ensure_future(bw._note_child_session(row, store, runner))
                await written.wait()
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


def test_the_archived_claim_that_was_cut_keeps_its_own_helper(rig, monkeypatch):
    """The rows know the event by its retry only: what the retried helper writes must not rename the archived first one."""
    switch(rig.home, owed_wakes='off')
    state, cut = bw.BoomerangWakeState(), entry(rig)
    retry = dict(cut, key=cut['key'] + '#restart1', delegation_id='del-new')
    assert state.claim(cut['key'], cut) and state.claim(retry['key'], retry)
    state.update_claim(cut['key'], state='terminal', outcome='redispatched_after_restart', redispatched_as=retry['key'])
    archived = state.get_claim(cut['key'])
    monkeypatch.setattr(bw, '_INFLIGHT', {retry['key']: SimpleNamespace(done=lambda: False)})
    switch(rig.home, owed_wakes='on')
    bw.BoomerangWakeState().claims()
    assert state.update_claim(retry['key'], child_session='child')
    assert bw.read_keyed_jsonl(state.archive_path, 'key')[cut['key']] == archived == state.get_claim(cut['key'])
    assert archived['delegation_id'] == cut['delegation_id']


def test_shadow_still_reports_a_row_that_lost_a_write(rig, caplog):
    switch(rig.home, owed_wakes='shadow')
    e = entry(rig)
    assert bw.BoomerangWakeState().claim(e['key'], e)
    rig.sql("UPDATE boomerang_shadow SET detail=json_remove(detail, '$.claim.route')")
    bw.BoomerangWakeState().claims()
    assert 'record_mismatch' in caplog.text


# --- the owner's scan after another path had the event (gateway/kanban_owner_wake.py) ---


@pytest.fixture
def gateway(rig):
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter
    runner._active_profile_name = lambda: 'default'
    runner._running = True
    return runner


def homed(rig, boomerang):
    rig.sql(f"UPDATE tasks SET boomerang_wake={boomerang}, session_id='{rig.entry.session_key}', "
            f"home_kind='conversation', home_conversation_id='{rig.cid}'")


def notify(monkeypatch, runner):
    """The notifier's tick alone."""
    with monkeypatch.context() as m:
        m.setattr(owner, 'resolve_settings', lambda: (False, ()))
        asyncio.run(_tick(m, runner))


@MODES
def test_an_event_a_helper_has_is_no_mismatch_of_the_owners_scan(rig, monkeypatch, gateway, caplog, mode):
    switch(rig.home, owed_wakes=mode)
    homed(rig, 1)
    rig.sql("UPDATE tasks SET status='blocked', assignee='worker'")
    rig.sql("""UPDATE task_events SET kind='blocked', payload='{"kind":"needs_input","reason":"A or B?"}'
               WHERE kind='review_requested'""")
    started = []

    async def child(runner, row, store, run):
        started.append(row['key'])

    monkeypatch.setattr(bw.wake_queue, 'run_queued', child)
    monkeypatch.setattr(bw, '_INFLIGHT', {})
    monkeypatch.setattr(bw.wake_queue, 'reconcile_tick', lambda runner: asyncio.sleep(0))
    notify(monkeypatch, gateway)
    assert len(started) == 1
    assert asyncio.run(owner.tick(gateway, use_default_pr_health=False)) == 0
    assert not rig.adapter.handled and len(started) == 1
    assert 'record_mismatch' not in caplog.text


@MODES
@pytest.mark.parametrize('carried', [False, True])
def test_a_pr_found_red_after_the_notifiers_wake_reaches_the_owner_once(rig, monkeypatch, gateway, caplog, mode, carried):
    switch(rig.home, owed_wakes=mode)
    homed(rig, 0)
    rig.sql("UPDATE tasks SET assignee='human:apollo'")
    rig.sql("""UPDATE task_events SET payload='{"summary":"PR ANG-Ventures/hermes-agent#1712 ready"}'
               WHERE kind='review_requested'""")
    rig.sql("UPDATE kanban_notify_subs SET user_id='member', chat_type='group', delivery_metadata=NULL")
    health = dict(state='open', mergeable_state='dirty', failing=[])
    if carried:
        monkeypatch.setattr(owner, 'default_pr_health', lambda: lambda repo, number: health)
    notify(monkeypatch, gateway)
    texts = [event.text for event in rig.adapter.handled]
    assert len(texts) == 1 and ('cannot land' in texts[0]) == carried
    for _ in range(2):
        asyncio.run(owner.tick(gateway, pr_health=lambda repo, number: health))
        gateway._kanban_owner_wake_state.last_wake.clear()
    assert len(rig.adapter.handled) == (1 if carried else 2)
    assert 'cannot land' in rig.adapter.handled[-1].text
    assert 'record_mismatch' not in caplog.text


@MODES
def test_a_pr_found_red_after_a_wake_moved_to_the_alerts_home_reaches_it_once(rig, monkeypatch, gateway, mode):
    """That wake is the notifier's too, sent under a claim of the home's own row."""
    from gateway.config import Platform
    from gateway.session import SessionSource
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, HUMAN
    from hermes_cli import conversations

    switch(rig.home, owed_wakes=mode)
    source = SessionSource(Platform.DISCORD, ALERTS, chat_type='group', user_id=HUMAN)
    home = rig.store.get_or_create_session(source)
    cid = conversations.upsert(source, profile='default', session_key=home.session_key, session_id=home.session_id)
    gateway.adapters[Platform.DISCORD] = rig.adapter
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, assignee='human:apollo', session_id='{home.session_key}', "
            f"home_kind='conversation', home_conversation_id='{cid}'")
    rig.sql("""UPDATE task_events SET payload='{"summary":"PR ANG-Ventures/hermes-agent#1712 ready"}'
               WHERE kind='review_requested'""")
    rig.sql("UPDATE kanban_notify_subs SET user_id='member', chat_type='group', delivery_metadata=NULL")
    notify(monkeypatch, gateway)
    assert [event.source.chat_id for event in rig.adapter.handled] == [ALERTS]
    health = dict(state='open', mergeable_state='dirty', failing=[])
    for _ in range(2):
        asyncio.run(owner.tick(gateway, pr_health=lambda repo, number: health))
        gateway._kanban_owner_wake_state.last_wake.clear()
    assert [event.source.chat_id for event in rig.adapter.handled] == [ALERTS] * 2
    assert 'cannot land' in rig.adapter.handled[-1].text
