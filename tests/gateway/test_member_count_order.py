"""Which source may change whether a stored DM is shared: the newest member count wins, however it arrives."""

import asyncio
import dataclasses
import time
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.inbound_record import recounted
from gateway.platforms.base import MessageEvent, MessageType
from gateway.queue_mgmt import merge_user_events
from gateway.relay.ws_transport import _event_from_wire
from gateway.session import SessionSource, SessionStore
from tests.plugins.platforms.matrix.test_multi_member_dm_shared import ROOM, _adapter

THREE = SessionSource(platform=Platform.MATRIX, chat_id="!r:example.org", chat_type="dm", user_id="@dana:example.org",
                      user_name="Dana", message_id="$1", shared_session=True)


def _counted(members, at):
    return dataclasses.replace(THREE, message_id=f"${at}", shared_session=members > 2, members_counted_at=at)


@pytest.fixture
def shared(tmp_path):
    """``shared(source, ...)``: what the route says after each of them resolved it."""
    store = SessionStore(tmp_path / "sessions", GatewayConfig(sessions_dir=tmp_path / "sessions"))

    def after(*sources):
        return [store.get_or_create_session(source).origin.shared_session for source in sources]
    yield after
    store.close_all_db_handles()


def test_a_restored_shared_turn_does_not_override_a_newer_count_of_two(shared):
    """The hooks after a turn resolve its route again, on the source its queue row restored."""
    first = _counted(3, 1.0)
    assert shared(first, _counted(2, 2.0), SessionSource.from_dict(first.to_dict())) == [True, False, False]


def test_an_older_count_of_three_does_not_override_a_newer_count_of_two(shared):
    assert shared(_counted(2, 2.0), _counted(3, 1.0), _counted(3, 3.0)) == [False, False, True]


def test_a_source_nobody_counted_still_marks_a_route_nobody_counted(shared):
    """A Slack group DM, and a restored turn behind a restart: there is no count to go by."""
    alone = dataclasses.replace(THREE, platform=Platform.SLACK, shared_session=False)
    assert shared(alone, dataclasses.replace(alone, shared_session=True)) == [False, True]


@pytest.mark.parametrize("batch, late, after", [
    ([(3, 1.0), (3, 3.0)], (2, 2.0), True),    # the batch saw three at 3.0: the late message is old news
    ([(2, 1.0), (3, 3.0)], (2, 2.0), True),
    ([(3, 1.0), (2, 3.0)], (2, 3.0), False),   # its newest count is two: the next message of that count says so
])
def test_a_batch_is_as_new_as_the_count_it_goes_by(shared, batch, late, after):
    merged = merge_user_events([MessageEvent(text="hi", message_type=MessageType.TEXT, source=_counted(*count)) for count in batch])
    assert shared(merged.source, _counted(*late)) == [True, after]


def _relayed(number, **flag):
    return _event_from_wire({"text": "hi", "source": {
        "platform": "matrix", "chat_id": "!r:example.org", "chat_type": "dm", "user_id": "@dana:example.org",
        "message_id": number, **flag}}).source


def test_a_relay_frame_that_says_not_shared_clears_the_flag(shared):
    first = _relayed("$1", shared_session=True)
    said = shared(first, _relayed("$2"), _relayed("$3", shared_session=False), SessionSource.from_dict(first.to_dict()))
    assert said == [True, True, False, False]   # a frame without the field says nothing, a restored one nothing new


@pytest.mark.parametrize("unproven", [False, True])
@pytest.mark.parametrize("flag, after", [({}, None), ({"shared_session": None}, None),
                                         ({"shared_session": False}, (False, False)), ({"shared_session": True}, (True, False))])
def test_a_relayed_steer_without_the_flag_leaves_the_running_session_as_it_is(unproven, flag, after):
    live = SimpleNamespace(source=dataclasses.replace(THREE, shared_unproven=unproven))
    recounted(live, _relayed("$2", **flag))
    assert (live.source.shared_session, live.source.shared_unproven) == (after or (True, unproven))


@pytest.mark.parametrize("shared_at, unproven, count, after", [
    (2.0, False, (2, 1.0), (True, False)),   # older than the count of three it would end
    (2.0, False, (2, 3.0), (False, False)),
    (None, False, (2, 1.0), (False, False)),
    (2.0, True, (2, 2.0), (False, False)),   # nobody was counted since: any count ends that
    (2.0, True, (3, 2.0), (True, False)),
])
def test_a_running_session_goes_by_the_newest_count(shared_at, unproven, count, after):
    live = SimpleNamespace(source=dataclasses.replace(THREE, members_counted_at=shared_at, shared_unproven=unproven))
    recounted(live, _counted(*count))
    assert (live.source.shared_session, live.source.shared_unproven) == after


@pytest.mark.parametrize("opened, counts, after", [
    ((3, 1.0), [(3, 3.0), (2, 2.0)], (True, 3.0)),    # the newer count said the same: the older one is still old news
    ((3, 1.0), [(2, 2.0), (3, 3.0)], (True, 3.0)),
    ((2, 1.0), [(2, 3.0), (3, 2.0)], (False, 3.0)),
    ((2, 1.0), [(3, 2.0), (2, 3.0)], (False, 3.0)),
    ((3, 1.0), [(3, 2.0), (2, 2.0)], (True, 2.0)),    # nobody can tell which is newer: shared
    ((3, 1.0), [(2, 2.0), (3, 2.0)], (True, 2.0)),
])
def test_a_running_session_and_its_route_remember_the_newest_count(shared, opened, counts, after):
    live = SimpleNamespace(source=_counted(*opened))
    for count in counts:
        recounted(live, _counted(*count))
    assert (live.source.shared_session, live.source.members_counted_at) == after
    assert shared(*(_counted(*count) for count in (opened, *counts)))[-1] is after[0]


# ---- two requests for the member count in flight: message A's was sent first, then B's; C comes while the count is cached

@pytest.mark.asyncio
@pytest.mark.parametrize("answers_last", ["A", "B"])
@pytest.mark.parametrize("a, b, same_moment, room", [
    (3, 2, False, False), (2, 3, False, True),   # B's request is the newest
    (3, 2, True, True), (2, 3, True, True),      # nobody can tell: shared
    (None, 2, False, False), (None, 3, False, True),
    (2, None, False, False), (3, None, False, True),   # the newest failed: C is not proven private
])
@pytest.mark.parametrize("before", [2, 3])
async def test_a_room_goes_by_the_newest_request_whichever_answers_last(
        shared, monkeypatch, before, a, b, same_moment, room, answers_last):
    adapter, answers = _adapter(before), {"A": a, "B": b}
    clock = iter(range(1, 1000))
    monkeypatch.setattr("plugins.platforms.matrix.adapter.time", SimpleNamespace(
        time=time.time, monotonic=lambda: 1000.0 if same_moment else 1000.0 + next(clock) / 1000))

    async def source(name):
        return (await adapter._resolve_message_context(
            ROOM, "@dana:example.org", f"${name}", "hi", {"msgtype": "m.text", "body": "hi"}, {}))[5]
    first = await source("before")
    first.members_counted_at = 1.0
    shared(first)
    adapter._invalidate_room_identities()
    gates, asked = {name: asyncio.Event() for name in answers}, []

    async def count(_room):
        name = "AB"[len(asked)]
        asked.append(name)
        await gates[name].wait()
        return answers[name]
    adapter._get_room_member_count = count
    tasks = {}
    for name in "AB":
        tasks[name] = asyncio.create_task(source(name))
        while name not in asked:
            await asyncio.sleep(0)
    sources, stored = {}, []
    for name in ("B", "A") if answers_last == "A" else ("A", "B"):
        gates[name].set()
        sources[name] = await tasks[name]
        stored += shared(sources[name])
    late = await source("C")
    assert len(asked) == 2
    assert (stored[-1], late.shared_session, late.shared_unproven, *shared(late)) == (
        room, room or b is None, b is None and not room, room)
    assert sources["A"].shared_session or a == 2   # its own count, or none: this message was not proven private


@pytest.mark.asyncio
async def test_a_newer_request_that_fails_is_cached_as_before(monkeypatch):
    adapter = _adapter(2)
    await adapter._resolve_room_identity(ROOM)
    adapter._get_room_member_count = lambda _room: asyncio.sleep(0, None)
    assert (await adapter._resolve_room_identity(ROOM, force_refresh=True)).joined_member_count is None
    assert (await adapter._resolve_room_identity(ROOM)).joined_member_count is None
