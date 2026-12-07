"""A follow-up queued while a turn is still being prepared is steered into it once it goes live
(t_309612f7).

Incident (Discord, 2026-12-06 11:50): a voice note's STT ran 3.9 s. A text sent meanwhile reached
the busy handler while the voice note's turn was still a pending sentinel (no live agent to steer
into), so steer mode queued it (``path=fifo``). The turn started 19 ms later and answered without
it; the text became the NEXT turn, 90 s later.

Fix (operator design cut on #709): nothing leaves the queue at turn start. When the turn's agent
goes live (``_run_agent_track_agent``), the person's steer-mode follow-ups that had to queue are
prepared in arrival order and handed to the agent BY REFERENCE (t_e74ebaf9); each leaves the queue
only when the agent injects steers into the model input and commits it.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from agent.agent_runtime_helpers import commit_steer_refs_at_injection
from agent.interrupt_control import InterruptControlMixin
from gateway import queue_mgmt
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL
from gateway.session import SessionSource
from gateway.turn_context import TurnContext
from hermes_cli.queue_verbs import parse_queue_payload

SK = "agent:main:discord:dm:chat-1"


class _Adapter:
    def __init__(self):
        self._pending_messages: dict = {}


class _Agent(InterruptControlMixin):
    """A live agent on the real steer buffer (``accept=False``: steering closed). ``inject()`` is the
    agent loop's injection site with a current-turn tool result: it commits the references."""

    def __init__(self, accept: bool = True):
        self._pending_steer = None
        self._steer_closed = not accept
        self._execution_thread_id = None
        self._interrupt_requested = False
        self._pending_redirect = None
        self.steers: list[str] = []

    def steer(self, text: str) -> bool:
        accepted = InterruptControlMixin.steer(self, text)
        if accepted:
            self.steers.append(text)
        return accepted

    def interrupt(self, message=None, **_kw):
        return True

    def inject(self):
        commit_steer_refs_at_injection(self, True)
        return self._drain_pending_steer()


def _source(user: str = "ace") -> SessionSource:
    return SessionSource(platform=Platform.DISCORD, chat_id="chat-1", chat_type="dm", user_id=user)


def _text(text: str, mid: str, user: str = "ace") -> MessageEvent:
    return MessageEvent(text=text, source=_source(user), message_id=mid, message_type=MessageType.TEXT)


def _voice(mid: str) -> MessageEvent:
    return MessageEvent(text="", source=_source(), message_id=mid, message_type=MessageType.VOICE,
                        media_urls=[f"/tmp/{mid}.ogg"], media_types=["audio/ogg"])


def _body(steer: str) -> str:
    """The steered text without the gateway origin header."""
    return steer.split("\n\n", 1)[1] if steer.startswith("Gateway message origin") else steer


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "false")
    runner = GatewayRunner(config=GatewayConfig())
    adapter = _Adapter()
    runner.adapters = {Platform.DISCORD: adapter}
    runner._is_user_authorized_for_source = lambda _s: True
    runner._admit_bot_message_for_source = lambda _s: True
    runner._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    mode = {"value": "steer"}
    runner._effective_busy_input_mode = lambda _s: mode["value"]
    # The voice note's turn is claimed but its agent does not exist yet (STT still running).
    runner._session_state(SK).turn.agent = _AGENT_PENDING_SENTINEL
    stt = AsyncMock(return_value=("and the second voice note", ["and the second voice note"]))
    monkeypatch.setattr(runner, "_transcribe_and_echo_pending_voice", stt)
    return runner, adapter, mode


async def _arrive(runner, event):
    """The real busy path an inbound takes while the session's turn is claimed."""
    assert await runner._handle_active_session_busy_message(event, SK) is True


async def _go_live(runner, agent, run_generation=None):
    """The real promotion point: the turn's agent replaces the pending sentinel."""
    ctx = TurnContext(session_key=SK, run_generation=run_generation, agent_holder=[agent], source=_source())
    await runner._run_agent_track_agent(ctx)


def _queued(runner, adapter):
    return queue_mgmt.active_items(runner, SK, adapter)


@pytest.mark.asyncio
async def test_text_queued_during_voice_stt_is_steered_when_the_turn_goes_live(rig, caplog):
    runner, adapter, _mode = rig
    caplog.set_level(logging.INFO, logger="gateway")
    await _arrive(runner, _text("and check the logs", "m2"))
    assert [e.text for e in _queued(runner, adapter)] == ["and check the logs"]   # no live turn yet

    agent = _Agent()
    await _go_live(runner, agent)
    assert agent.steers == [] and [e.text for e in _queued(runner, adapter)] == ["and check the logs"]
    agent.inject()   # the model is given it now: only now does it leave the queue

    assert [_body(s) for s in agent.steers] == ["and check the logs"]
    assert _queued(runner, adapter) == []
    assert any("disposition=steered" in r.getMessage() and "path=steer_queued" in r.getMessage()
               and "msg_id=m2" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_several_followups_are_steered_in_arrival_order_including_a_voice_note(rig):
    runner, adapter, _mode = rig
    await _arrive(runner, _text("one", "m2"))
    await _arrive(runner, _voice("v3"))
    await _arrive(runner, _text("three", "m4"))
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert [_body(s) for s in agent.steers] == ["one", "and the second voice note", "three"]
    assert _queued(runner, adapter) == []


@pytest.mark.asyncio
async def test_stop_before_agent_launch_keeps_the_followup_queued(rig):
    runner, adapter, _mode = rig
    await _arrive(runner, _text("do not lose me", "m2"))
    generation = runner._session_state(SK).persistent.run_generation
    await runner._busy_stop_command(_text("/stop", "m3"), SK, _source())
    assert runner._session_state(SK).persistent.run_generation != generation
    agent = _Agent()
    await _go_live(runner, agent, run_generation=generation)   # the stopped turn's late promotion
    agent.inject()
    assert agent.steers == []
    assert "do not lose me" in queue_mgmt.format_list(runner, SK, adapter)


@pytest.mark.asyncio
async def test_queue_edit_before_the_steer_is_what_the_model_gets(rig):
    runner, adapter, _mode = rig
    await _arrive(runner, _text("first draft", "m2"))
    op = parse_queue_payload("edit 1 edited text")
    queue_mgmt.apply_management(runner, op, SK, adapter)
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert [_body(s) for s in agent.steers] == ["edited text"]


@pytest.mark.asyncio
async def test_audio_plus_video_followup_stays_queued_with_its_video(rig):
    runner, adapter, _mode = rig
    mixed = MessageEvent(text="look", source=_source(), message_id="m2", message_type=MessageType.VIDEO,
                         media_urls=["/tmp/a.wav", "/tmp/b.mp4"], media_types=["audio/wav", "video/mp4"])
    await _arrive(runner, mixed)
    await _arrive(runner, _text("after the video", "m3"))
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert agent.steers == []                                   # a steer cannot carry the video
    items = _queued(runner, adapter)
    assert items[0] is mixed and "/tmp/b.mp4" in items[0].media_urls
    assert [e.text for e in items[1:]] == ["after the video"]   # nothing overtakes it


@pytest.mark.asyncio
async def test_slash_command_keeps_its_own_turn_and_nothing_is_steered_past_it(rig):
    runner, adapter, _mode = rig
    await _arrive(runner, _text("one", "m2"))
    command = _text("/status", "m3")
    runner._queue_or_replace_pending_event(SK, command)
    await _arrive(runner, _text("after the command", "m4"))
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert [_body(s) for s in agent.steers] == ["one"]
    assert [e.text for e in _queued(runner, adapter)] == ["/status", "after the command"]


@pytest.mark.asyncio
async def test_queue_mode_and_slash_queue_items_are_not_steered(rig):
    runner, adapter, mode = rig
    mode["value"] = "queue"
    await _arrive(runner, _text("its own turn", "m2"))
    explicit = _text("queued with /queue", "m3")
    runner._enqueue_fifo(SK, explicit, adapter)
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert agent.steers == []
    assert [e.text for e in _queued(runner, adapter)] == ["its own turn", "queued with /queue"]


@pytest.mark.asyncio
async def test_internal_wake_keeps_its_place_and_the_person_behind_it_is_steered(rig):
    runner, adapter, _mode = rig
    wake = MessageEvent(text="[kanban] card t_1 moved", source=_source(), message_id="wake",
                        message_type=MessageType.TEXT, internal=True, wake_kind="kanban",
                        metadata={"kanban_card_id": "t_1"})
    runner._queue_or_replace_pending_event(SK, wake)
    await _arrive(runner, _text("behind the wake", "m2"))
    agent = _Agent()
    await _go_live(runner, agent)
    agent.inject()
    assert [_body(s) for s in agent.steers] == ["behind the wake"]
    assert _queued(runner, adapter) == [wake] and adapter._pending_messages[SK] is wake


@pytest.mark.asyncio
async def test_refused_steer_leaves_the_queue_exactly_as_it_was(rig):
    runner, adapter, _mode = rig
    first, second = _text("one", "m2"), _text("two", "m3")
    await _arrive(runner, first)
    await _arrive(runner, second)
    slot_before = adapter._pending_messages.get(SK)
    agent = _Agent(accept=False)
    await _go_live(runner, agent)
    agent.inject()
    assert _queued(runner, adapter) == [first, second]
    assert adapter._pending_messages.get(SK) is slot_before


@pytest.mark.asyncio
async def test_steer_after_the_turn_is_live_is_unchanged(rig, caplog):
    runner, adapter, _mode = rig
    caplog.set_level(logging.INFO, logger="gateway")
    agent = _Agent()
    await _go_live(runner, agent)
    await _arrive(runner, _text("mid-turn", "m2"))
    assert [_body(s) for s in agent.steers] == ["mid-turn"]
    assert _queued(runner, adapter) == []
    assert any("disposition=steered" in r.getMessage() and "path=steer " in r.getMessage() + " "
               for r in caplog.records)
