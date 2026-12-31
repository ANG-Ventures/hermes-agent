"""A wake refused during drain stays with its producer for retry."""

import pytest

from gateway.fork_ext import restart_followups as rf
from gateway.platforms.base import MessageEvent, MessageType
from gateway.wake import WakeRefused, deliver_wake
from tests.gateway.restart_test_helpers import (
    RestartTestAdapter,
    make_restart_runner,
    make_restart_source,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    (tmp_path / "logs").mkdir()
    return tmp_path


def _draining_runner(*, restart_requested: bool, mode: str = "queue"):
    adapter = RestartTestAdapter()
    runner, adapter = make_restart_runner(adapter)
    adapter.set_message_handler(runner._handle_message)
    adapter.gateway_runner = runner  # as the running gateway wires it
    runner._busy_input_mode = mode
    runner._draining = True
    runner._restart_requested = restart_requested
    return runner, adapter


@pytest.mark.asyncio
async def test_idle_session_wake_during_restart_drain_is_refused(home):
    runner, adapter = _draining_runner(restart_requested=True)
    src = make_restart_source(chat_id="4242")

    with pytest.raises(WakeRefused, match="gateway is draining"):
        await deliver_wake(adapter, text="kanban: t_x done", source=src)
    assert rf.take_followups()[0] == []
    # The user-facing refusal is not posted for a system wake.
    assert not any("not accepting new work" in s for s in adapter.sent), adapter.sent


@pytest.mark.asyncio
async def test_idle_internal_event_direct_handle_message_returns_none_and_spools(home):
    runner, _adapter = _draining_runner(restart_requested=True, mode="steer")
    event = MessageEvent(
        text="wake", message_type=MessageType.TEXT,
        source=make_restart_source(chat_id="7"), internal=True,
    )
    assert await runner._handle_message(event) is None
    records, _ = rf.take_followups()
    assert [r["text"] for r in records] == ["wake"]


@pytest.mark.asyncio
async def test_user_message_to_idle_session_during_drain_still_refused(home):
    """Scope guard: only internal events are spooled on the idle path."""
    runner, _adapter = _draining_runner(restart_requested=True)
    event = MessageEvent(
        text="hello", message_type=MessageType.TEXT, source=make_restart_source(chat_id="8"),
    )
    reply = await runner._handle_message(event)
    assert "not accepting new work" in str(reply)
    assert rf.take_followups()[0] == []


@pytest.mark.asyncio
async def test_internal_event_not_spooled_when_stopping_not_restarting(home):
    """Plain stop (no restart) has no next boot to replay into: refused, and the chat is not told."""
    runner, _adapter = _draining_runner(restart_requested=False)
    event = MessageEvent(
        text="wake", message_type=MessageType.TEXT,
        source=make_restart_source(chat_id="9"), internal=True,
    )
    assert await runner._handle_message(event) is None
    assert rf.take_followups()[0] == []
