"""Person messages run before internal wakes on the adapter paths that take the queue head straight
from the pending slot, without the runner's drain (t_1eb0a176, Ace's ruling Discord
1578762217061490730, 2026-12-05).

Each case seeds a MIXED queue through the real FIFO writer (``_enqueue_fifo``): internal wakes queued
BEFORE a person message. Then it drives one real ``BasePlatformAdapter`` path, which hands the slot
to the real inbound orphan rescue and the real ``_run_agent`` (stub agent, ``_Rig`` from
test_queue_release_real_adapter). The agent call order is what ran. The person message must run
first, and every wake must still run, in its own order, with nothing left queued.
"""

import asyncio

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.base import merge_pending_message_event
from tests.gateway.test_queue_release_real_adapter import KEY, _msg, _Rig


def _wake(text):
    event = _msg(text)
    event.internal = True
    return event


def _seeded_rig(monkeypatch, tmp_path, *events):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._is_goal_continuation_event = lambda e: False
    for event in events:
        rig.runner._enqueue_fifo(KEY, event, rig.adapter)
    return rig


async def _ran(rig, expect):
    await rig.settle(expect=expect)
    await asyncio.sleep(0.2)             # nothing else may run afterwards
    return rig.calls


async def _stop_new_tail(rig):
    """/stop, /new and /reset all end in this one function: pop the slot, start a fresh task."""
    guard = asyncio.Event()
    rig.adapter._active_sessions[KEY] = guard
    await rig.adapter._drain_pending_after_session_command(KEY, guard)


async def _late_arrival(rig):
    """A finished task finds the slot occupied and no other owner: it spawns the drain task."""
    guard = asyncio.Event()
    rig.adapter._active_sessions[KEY] = guard

    async def finishing_task():
        rig.adapter._finish_session_task(KEY, guard)

    await asyncio.create_task(finishing_task())


async def _backoff_retry(rig):
    """The back-off drain sleeps, then pops whatever is in the slot by then."""
    rig.adapter._active_sessions[KEY] = asyncio.Event()
    rig.adapter._spawn_drain_task(_msg("bounced"), KEY, delay=0.05)


PATHS = {"stop-new-reset-tail": _stop_new_tail, "late-arrival": _late_arrival, "backoff-retry": _backoff_retry}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", list(PATHS))
async def test_person_message_queued_behind_wakes_runs_first_on_adapter_slot_paths(monkeypatch, tmp_path, path):
    rig = _seeded_rig(monkeypatch, tmp_path, _wake("w1"), _wake("w2"), _msg("d1"))
    await PATHS[path](rig)
    assert await _ran(rig, expect=3) == ["d1", "w1", "w2"]
    assert qm.active_items(rig.runner, KEY, rig.adapter) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", list(PATHS))
async def test_wakes_alone_still_all_run_in_order_on_adapter_slot_paths(monkeypatch, tmp_path, path):
    """Control: with no person message waiting, the paths run every wake, oldest first."""
    rig = _seeded_rig(monkeypatch, tmp_path, _wake("w1"), _wake("w2"), _wake("w3"))
    await PATHS[path](rig)
    assert await _ran(rig, expect=3) == ["w1", "w2", "w3"]
    assert qm.active_items(rig.runner, KEY, rig.adapter) == []


@pytest.mark.asyncio
async def test_queue_run_after_stop_releases_prompts_before_a_queued_wake(monkeypatch, tmp_path):
    """/queue run (restage_held + the adapter's post-command drain) used to arm the wake first."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._is_goal_continuation_event = lambda e: False
    assert qm.rewrite_active(rig.runner, KEY, rig.adapter, [_msg("a"), _msg("b")])
    qm.hold_user_items(rig.runner, KEY, rig.adapter)                       # state after a /stop
    rig.runner._session_state(KEY).conversation.queued_events.append(_wake("[wake] batch done"))
    await rig.adapter.handle_message(_msg("/queue run"))
    assert await _ran(rig, expect=3) == ["a", "b", "[wake] batch done"]
    assert rig.max_live == 1


def test_restage_held_arms_a_released_prompt_not_a_wake(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._is_goal_continuation_event = lambda e: False
    assert qm.rewrite_active(rig.runner, KEY, rig.adapter, [_wake("w1"), _msg("a"), _msg("b")])
    qm.hold_user_items(rig.runner, KEY, rig.adapter)
    assert qm.restage_held(rig.runner, KEY, rig.adapter) == 3
    assert rig.adapter._pending_messages[KEY].text == "a"
    assert [e.text for e in qm.active_items(rig.runner, KEY, rig.adapter)] == ["a", "b", "w1"]


@pytest.mark.asyncio
async def test_wake_head_that_absorbed_a_person_message_keeps_its_place(monkeypatch, tmp_path):
    """Context pin: the busy text debounce can merge a person's text into an internal head
    (Prism cbbd6b0a5f80). That head now carries the person's OLDER message, so a later person
    message must not overtake it; a later wake still goes behind both."""
    rig = _seeded_rig(monkeypatch, tmp_path, _wake("w0"))
    merge_pending_message_event(rig.adapter._pending_messages, KEY, _msg("d1"), merge_text=True)
    head = rig.adapter._pending_messages[KEY]
    assert "d1" in head.text and head.internal is True
    rig.runner._enqueue_fifo(KEY, _wake("w2"), rig.adapter)
    rig.runner._enqueue_fifo(KEY, _msg("d3"), rig.adapter)
    assert qm.active_items(rig.runner, KEY, rig.adapter)[0] is head
    assert [e.text for e in qm.active_items(rig.runner, KEY, rig.adapter)][1:] == ["d3", "w2"]
    await _stop_new_tail(rig)
    assert await _ran(rig, expect=3) == [head.text, "d3", "w2"]
