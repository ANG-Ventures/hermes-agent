"""Gateway queue provenance survives wording changes and restart."""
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
