"""A wake its sender marked as a parent wake (control socket ``parent_wake: true``, t_915d6d0c).

The one fact under test: queued on a busy session behind N machine wakes, a parent wake runs before
those machine wakes and after every person item already queued; with zero parent wakes every queue
outcome is main's. Driven through the real adapter door and the real turn loop
(``tests.gateway.test_queue_release_real_adapter._Rig``); the oracle is what the model was handed,
turn by turn.
"""
from __future__ import annotations

import asyncio
import re

import pytest

from gateway import queue_mgmt as qm
from gateway.platforms.base import MessageEvent, MessageType
from gateway.wake_kind import CARD_ID_KEY, KANBAN, WATCHER
from tests.gateway.test_queue_release_real_adapter import KEY, _msg, _Rig, _source

TOKEN = re.compile(r"person-\d\d|parent-\d\d|machine-[MB]\d\d")


def _machine(token, card=None):
    return MessageEvent(text=f"[kanban] {token} moved", message_type=MessageType.TEXT, source=_source(),
                        internal=True, wake_kind=KANBAN, message_id=token,
                        metadata={CARD_ID_KEY: card} if card else {})


def _parent(i):
    ev = MessageEvent(text=f"[main] ruling parent-{i:02d}\nsecond line", message_type=MessageType.TEXT,
                      source=_source(), internal=True, wake_kind=WATCHER, message_id=f"parent-{i:02d}")
    ev._parent_wake = True
    return ev


def _arrivals(machines, parents, people=3):
    """N machine wakes (every third names a card) first, then the people with a parent wake after
    each, the remaining parent wakes last."""
    items = [_machine(f"machine-M{i:02d}", card=f"t_{i:08x}" if i % 3 == 0 else None) for i in range(machines)]
    for i in range(max(people, parents)):
        if i < people:
            items.append(_msg(f"person-{i:02d}"))
        if i < parents:
            items.append(_parent(i))
    return items


async def _quiesce(rig, *, polls=30):
    stable, seen = 0, -1
    for _ in range(3000):
        busy = any(not t.done() for t in list(rig.adapter._session_tasks.values()))
        if not busy and len(rig.calls) == seen:
            stable += 1
            if stable >= polls:
                return
        else:
            stable, seen = 0, len(rig.calls)
        await asyncio.sleep(0.01)
    raise AssertionError(f"the queue never settled: {len(rig.calls)} turns")


async def _busy_drain(monkeypatch, tmp_path, items):
    rig = _Rig(monkeypatch, tmp_path)
    rig.gate_completes.add("first")
    await rig.start_first_turn()
    for ev in items:
        rig.runner._queue_or_replace_pending_event(KEY, ev)
    rig.block_first.set()
    await _quiesce(rig)
    assert rig.max_live == 1
    return [TOKEN.findall(call) for call in rig.calls if TOKEN.findall(call)]


def _drop(turns, prefix):
    out = [[t for t in turn if not t.startswith(prefix)] for turn in turns]
    return [turn for turn in out if turn]


# Main's outcome with no parent wake, asserted as delivered tokens (Prism a796a1611c66): the people
# first, then the machine wakes in order; past the wake budget (8) the rest are one [wake digest] turn.
_PEOPLE = [["person-00"], ["person-01"], ["person-02"]]
MAIN = {
    0: _PEOPLE,
    3: _PEOPLE + [["machine-M00"], ["machine-M01"], ["machine-M02"]],
    8: _PEOPLE + [[f"machine-M{i:02d}"] for i in range(8)],
    12: _PEOPLE + [[f"machine-M{i:02d}"] for i in range(8)]
    + [["machine-M09", "machine-M08", "machine-M10", "machine-M11"]],   # digest: card lines, then the rest
}


@pytest.mark.asyncio
@pytest.mark.parametrize("parents", (0, 1, 3, 5))
@pytest.mark.parametrize("machines", sorted(MAIN))
async def test_parent_wake_runs_after_every_person_and_before_machine_wakes(monkeypatch, tmp_path, machines,
                                                                            parents):
    turns = await _busy_drain(monkeypatch, tmp_path / f"{machines}-{parents}", _arrivals(machines, parents))
    # zero parent wakes: exactly main; with N: remove them and what is left is exactly main
    assert _drop(turns, "parent-") == MAIN[machines]
    kinds = [{t.split("-")[0] for t in turn} for turn in turns]
    assert all(len(k) == 1 for k in kinds), turns          # a parent wake is in no one else's turn
    order = [k.pop() for k in kinds]
    rank = {"person": 0, "parent": 1, "machine": 2}
    assert [rank[k] for k in order] == sorted(rank[k] for k in order), order
    assert [t for turn in turns for t in turn if t.startswith("parent-")] == [f"parent-{i:02d}" for i in range(parents)]


@pytest.mark.asyncio
async def test_deliver_wake_marks_only_a_parent_wake(monkeypatch):
    from gateway import wake

    seen = []

    class _Push:
        supports_async_delivery = True

        async def handle_message(self, event):
            seen.append(event)
            event._gateway_accepted = True

    monkeypatch.setattr(wake, "adapter_supports_push", lambda adapter: True)
    await wake.deliver_wake(_Push(), text="plain", source=_source())
    await wake.deliver_wake(_Push(), text="ruling", source=_source(), parent_wake=True)
    assert [qm.is_parent_wake(e) for e in seen] == [False, True]
