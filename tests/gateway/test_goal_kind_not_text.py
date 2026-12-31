"""Gateway queue provenance survives wording changes and restart."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway import queue_mgmt
from gateway.fork_ext import restart_followups as spool
from gateway.platforms.event import MessageEvent
from gateway.run_busy import _wake_notice_kind
from gateway.session import SessionSource, build_session_key
from gateway.wake_kind import DEADMAN_WAKE_NAME, control_wake_identity
from hermes_cli.goals import GOAL_REPORT_PREFIX, is_goal_synthetic_event
from hermes_cli.goals.manager import GOAL_GATE_FAILED_PREFIX, GoalManager
from session_rules.automation import goal_round_key
from tests.gateway.test_goal_continuation_drain import _DrainProbeAdapter, _slack_thread_source
from tests.gateway.test_goal_resume_restart import (
    _GW_KEY, _GW_SID, _exhaust_budget, _make_runner, _resume_event, hermes_home,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('header', [
    '[Continuing toward your standing goal]\nGoal:', GOAL_GATE_FAILED_PREFIX,
    '[Goal check-in 1/3]', GOAL_REPORT_PREFIX,
])
async def test_pasted_header_survives_clear_and_is_answered(header):
    runner, _ = _make_runner()
    adapter, source = _DrainProbeAdapter(), _slack_thread_source()
    key = build_session_key(source)
    pasted = MessageEvent(text=header + ' explain this', source=source)
    runner._enqueue_fifo(key, pasted, adapter)
    assert runner._clear_goal_pending_continuations(key, adapter) == 0
    assert queue_mgmt.is_person_item(runner, pasted)
    assert not await runner._status_due_turn(None, pasted, '', True)

    async def answer(event):
        return 'answer: ' + event.text

    adapter.set_message_handler(answer)
    await adapter._process_message_background(adapter._pending_messages.pop(key), key)
    assert adapter.sent == ['answer: ' + pasted.text]


@pytest.mark.asyncio
async def test_resume_round_trips_without_prompt_identity(hermes_home):
    runner, adapter = _make_runner()
    _exhaust_budget(_GW_SID)
    await runner._handle_goal_command(_resume_event())
    pending = adapter._pending_messages[_GW_KEY]
    fields, refused = spool.event_fields(pending)
    assert refused is None
    assert spool.spool_followup(_GW_KEY, pending.text, pending.source.to_dict(), home=hermes_home, event=fields)
    [record], stale = spool.take_followups(hermes_home)
    assert not stale
    restored = MessageEvent(text='different wording', source=SessionSource.from_dict(record['source']),
                            **spool.event_kwargs(record['event']))
    assert restored.wake_kind == 'goal'
    assert restored._goal_round and restored._goal_round == pending._goal_round
    assert is_goal_synthetic_event(restored)
    restored.wake_kind = None
    assert is_goal_synthetic_event(restored)


@pytest.mark.asyncio
async def test_continuation_producers_and_kickoff(hermes_home):
    runner, adapter = _make_runner()
    command = _resume_event()
    runner._enqueue_goal_turn(command, 'start', label='test', kickoff=True)
    assert not is_goal_synthetic_event(adapter._pending_messages.pop(_GW_KEY))
    mgr = GoalManager(_GW_SID)
    mgr.set('ship it')
    await runner._queue_goal_continuation(command.source, 'new wording', mgr.state, None)
    queued = adapter._pending_messages.pop(_GW_KEY)
    assert (queued.wake_kind, queued._goal_round) == ('goal', goal_round_key(mgr.state))

    # Durable automation reconstructs its identity from the committed request id at execution.
    queued.message_id = f'["goal-continuation", "route", "{queued._goal_round}:nonce"]'
    queued.wake_kind = queued._goal_round = None
    assert await runner._goal_continuation_is_current(queued, SimpleNamespace(session_id=_GW_SID))
    assert (queued.wake_kind, queued._goal_round) == ('goal', goal_round_key(mgr.state))


@pytest.mark.asyncio
async def test_report_uses_goal_subkind():
    runner, _ = _make_runner()
    mgr = Mock()
    event = runner._synthetic_prompt_event(_resume_event().source, 'new wording', internal=True,
                                           wake_kind='goal', wake_sub='status due')
    assert is_goal_synthetic_event(event)
    assert await runner._status_due_turn(mgr, event, 'reply', True)
    mgr.note_status_turn.assert_called_once_with('reply', True)
    event.wake_kind = 'watcher'
    assert not await runner._status_due_turn(mgr, event, 'reply', True)


@pytest.mark.parametrize('sub,text,label', [
    ('deadman', 'FAILSAFE in title', 'review deadman'),
    ('deadman-failsafe', 'ordinary title', 'review deadman FAILSAFE'),
])
def test_deadman_fields_win(sub, text, label):
    params = dict(wake_name=DEADMAN_WAKE_NAME, wake_sub=sub)
    _, detail = control_wake_identity(params, 'Card t_abcdabcd')
    assert 'card_id' not in detail
    kind, detail = control_wake_identity(dict(params, card_id='t_12345678'), text)
    assert detail['card_id'] == 't_12345678'
    event = MessageEvent(text=text, source=_resume_event().source, wake_kind=kind, metadata=detail)
    assert _wake_notice_kind(event) == label


@asynccontextmanager
async def _local_goal(tmp_path, monkeypatch):
    """A local session with an active goal and the ``/goal resume`` a Desktop or TUI client gets back to send."""
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection
    from persistence_assembly import close_stores_under
    from tests.gateway.test_local_source_labels import _authority, _create

    owner, store = await _authority(tmp_path, monkeypatch)
    conn = AuthorityConnection(owner, SimpleNamespace(write=lambda frame: None), {'user_id': 'owner'})
    try:
        sid = await _create(conn, owner, store, 'cli', 'chat')

        async def call(method, **params):
            reply = await conn.dispatch({'id': 1, 'method': method, 'params': {'session_id': sid, **params}})
            assert 'result' in reply, reply
            return reply['result']

        await call('slash.exec', command='goal ship it')
        await call('session.control', action='goal.pause')
        resume = await call('slash.exec', command='goal resume')
        yield SimpleNamespace(owner=owner, ref=SessionRef(owner.profile_id, sid), call=call, resume=resume)
    finally:
        await conn.close()
        close_stores_under(owner.persistence.scope.profile_dir)


async def _claimed_event(rig, monkeypatch):
    """Claim the queue head and run it up to the turn handler; the event that handler is given."""
    from gateway.session_finite import execute_finite_admission
    seen = []

    async def handle(event):
        seen.append(event)
        return ''

    row, _ = await rig.owner._claim_next(rig.ref, rig.owner.sessions[rig.ref.session_id])
    assert row
    monkeypatch.setattr(rig.owner.runner, '_handle_message', handle, raising=False)
    await execute_finite_admission(rig.owner, rig.ref, row)
    [event] = seen
    return event


async def _judged(rig, event, monkeypatch):
    """What the post-turn judge is told about *event*'s turn: (a real event, a person spoke)."""
    from gateway.run_goals import _goal_reply
    judge = Mock(return_value={})
    monkeypatch.setattr(GoalManager, 'evaluate_after_turn', judge)
    await rig.owner.runner._post_turn_goal_continuation(
        session_entry=SimpleNamespace(session_id=rig.ref.session_id), source=event.source,
        final_response='worked a bit', event=event, user_message=_goal_reply(event, False))
    return judge.call_args.kwargs['real_event'], judge.call_args.kwargs['human_message']


@pytest.mark.asyncio
async def test_local_resume_is_the_goal_loops_turn(tmp_path, monkeypatch):
    async with _local_goal(tmp_path, monkeypatch) as rig:
        text, token = rig.resume['message'], rig.resume['goal_resume']
        await rig.call('prompt.submit', submission_id='resume', text=text, goal_resume=token)
        event = await _claimed_event(rig, monkeypatch)
        assert event.text == text
        assert is_goal_synthetic_event(event)
        assert await _judged(rig, event, monkeypatch) == (False, False)


@pytest.mark.asyncio
@pytest.mark.parametrize('how', ['edited', 'file reference', 'image', 'pasted', 'batched with a message'])
async def test_local_resume_a_person_changed_is_theirs(tmp_path, monkeypatch, how):
    async with _local_goal(tmp_path, monkeypatch) as rig:
        text, token = rig.resume['message'], {'goal_resume': rig.resume['goal_resume']}
        text = {'edited': text + ' and be brief', 'file reference': '@file:notes\n\n' + text}.get(how, text)
        extra = {} if how == 'pasted' else token
        if how == 'image':
            from gateway.platforms.base import get_image_cache_dir
            image = get_image_cache_dir().resolve() / 'shot.png'
            image.write_bytes(b'\x89PNG\r\n\x1a\nadded')
            extra = {**token, 'attachments': [{'path': str(image), 'mime': 'image/png'}]}
        await rig.call('prompt.submit', submission_id='resume', text=text, **extra)
        if how == 'batched with a message':
            await rig.call('prompt.submit', submission_id='person', text='what is left?')
        event = await _claimed_event(rig, monkeypatch)
        assert 'Goal: ship it' in event.text and ('what is left?' in event.text) == (how == 'batched with a message')
        assert not is_goal_synthetic_event(event)
        assert await _judged(rig, event, monkeypatch) == (True, True)


@pytest.mark.asyncio
async def test_local_resume_is_marked_again_after_a_returned_claim_and_a_restart(tmp_path, monkeypatch):
    from tests.gateway.test_local_source_labels import _authority
    async with _local_goal(tmp_path, monkeypatch) as rig:
        await rig.call('prompt.submit', submission_id='resume', text=rig.resume['message'],
                       goal_resume=rig.resume['goal_resume'])
        row, _ = await rig.owner._claim_next(rig.ref, rig.owner.sessions[rig.ref.session_id])
        await rig.owner._return_claim(rig.owner.persistence, rig.owner.claimed.pop(row['admission_id']))
        [stored] = rig.owner.persistence.admissions.list(session_id=rig.ref.session_id)
        held = stored.payload['cli_turn_v1']
        assert held['goal_resume'] == rig.resume['goal_resume'] and 'goal_turn' not in held
        rig.owner, _ = await _authority(tmp_path, monkeypatch)
        assert is_goal_synthetic_event(await _claimed_event(rig, monkeypatch))


def test_native_envelope_carries_a_resume_without_a_round(monkeypatch):
    import json
    from gateway import session_envelope
    source = _resume_event().source
    monkeypatch.setattr(session_envelope, '_validate_native', lambda *a, **k: {**source.to_dict(), 'is_bot': False})
    runner = SimpleNamespace(session_store=SimpleNamespace(_generate_session_key=lambda source: _GW_KEY),
                             _adapter_for_source=lambda source: None)
    turn = MessageEvent(text='new wording', source=source, inherit_channel_pin=True, wake_kind='goal')
    for kind, is_goal in (('goal', True), (None, False)):
        turn.wake_kind = kind
        stored = json.loads(json.dumps(session_envelope._snapshot_native(runner, turn, None)))
        assert is_goal_synthetic_event(session_envelope.restore_native(stored)) is is_goal


@pytest.mark.parametrize('sub,text,tier,filed', [
    ('deadman', '[kanban review deadman] tier 1: card t_12345678 "drop the FAILSAFE text read"', 'tier1', 0),
    ('deadman-failsafe', '[kanban review deadman] tier 2: card t_12345678 "an ordinary title"', 'tier2', 1),
])
def test_suppressed_deadman_episode_takes_its_tier_from_the_field(monkeypatch, sub, text, tier, filed):
    file_item = Mock()
    monkeypatch.setattr('gateway.wake.record_deadman_suppression', file_item)
    runner, adapter = _make_runner()
    source = _resume_event().source
    waiting = MessageEvent(text='card t_12345678 completed', source=source, internal=True, wake_kind='kanban',
                           metadata={'card_id': 't_12345678'})
    adapter._pending_messages[_GW_KEY] = waiting
    kind, detail = control_wake_identity(
        dict(wake_name=DEADMAN_WAKE_NAME, wake_sub=sub, card_id='t_12345678'), text)
    page = MessageEvent(text=text, source=source, internal=True, wake_kind=kind, metadata=detail)
    assert runner._coalesce_card_wake(_GW_KEY, page, adapter)
    assert adapter._pending_messages[_GW_KEY] is waiting
    assert waiting.metadata['deadman_suppressed'] == tier
    assert file_item.call_count == filed
