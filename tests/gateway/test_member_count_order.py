"""Which source may change whether a stored DM is shared: the newest member count wins, however it arrives."""

import dataclasses
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.inbound_record import recounted
from gateway.platforms.base import MessageEvent, MessageType
from gateway.queue_mgmt import merge_user_events
from gateway.relay.ws_transport import _event_from_wire
from gateway.session import SessionSource, SessionStore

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
