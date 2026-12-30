"""``gateway_restart_notification: false`` also silences the replies to a person who writes during a restart.

With it off, a message during the drain was still told "Gateway is restarting and is not accepting new work
right now" (and lost), and one during the start "Still starting up". It must get no reply and be answered by
the new process, through the restart follow-up spool. Two real ``GatewayRunner`` lives over one home with the
real base-adapter intake; only the agent run and the platform transport are stand-ins.
"""

import asyncio

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.fork_ext import restart_followups as rf
from gateway.inbound_record import display_metadata
from gateway.platforms.base import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.gateway.restart_test_helpers import RestartTestAdapter
from tests.waiting import async_wait_until


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    (tmp_path / "logs").mkdir()
    return tmp_path


def _source(chat="701", user="u1"):
    return SessionSource(platform=Platform.TELEGRAM, chat_id=chat, chat_type="dm", user_id=user)


class _Life:
    """One gateway process: ``sent`` is what its chats saw."""

    def __init__(self, home, notices):
        cfg = PlatformConfig(enabled=True, token="t", gateway_restart_notification=notices)
        self.runner = GatewayRunner(GatewayConfig(platforms={Platform.TELEGRAM: cfg}, sessions_dir=home / "sessions"))
        self.adapter = RestartTestAdapter()
        self.adapter.gateway_runner = self.runner
        self.runner._create_adapter = lambda platform, _cfg: self.adapter
        self.taken = []  # what the intake got, in order (the turn stand-in skips the queue's own hand-over)
        take = self.adapter.handle_message

        async def _take(event):
            self.taken.append(event.text)
            await take(event)

        self.adapter.handle_message = _take
        self.hold = asyncio.Event()  # a turn on one of ``held`` runs until it is set
        self.held = {"long"}
        self.unanswered = set()  # a held turn on one of these ends with its row written, before a model call
        self.cut = set()  # a turn on one of these ends before its message is in the transcript, without a reply
        self.turns = []  # the messages a turn was started for

        async def _turn(event, source, quick_key, run_generation):
            self.turns.append(event)
            if event.text in self.cut:
                return None
            if event.text in self.held:
                self.record(event)
                await self.hold.wait()
                if event.text not in self.unanswered:
                    self.record(event, "done", row=False)
                return None
            return f"answer to {event.text}"

        self.runner._handle_message_with_agent = _turn

    @property
    def sent(self):
        return self.adapter.sent

    def record(self, event, *answer, row=True):
        """What a real turn writes before its first model call, and with *answer* after it."""
        store = self.runner.session_store
        session = store.get_or_create_session(event.source).session_id
        if row:
            store.append_to_transcript(session, {"role": "user", "content": event.text, "message_id": event.message_id,
                                                 "display_metadata": display_metadata(event)})
        for text in answer:
            store.append_to_transcript(session, {"role": "assistant", "content": text})

    async def start(self):
        await asyncio.wait_for(self.runner.start(), 60)
        await async_wait_until(lambda: not self.runner._startup_restore_in_progress, what="the startup gate")

    async def stop(self):
        await asyncio.wait_for(self.runner.stop(), 60)

    async def busy(self):
        await self.adapter.handle_message(MessageEvent(text="long", source=_source(), message_id="long"))
        await async_wait_until(lambda: self.runner._running_agents, what="the running turn")

    async def write_busy(self, text):
        await self.adapter.handle_message(MessageEvent(text=text, source=_source(), message_id=text))

    def drain(self):
        self.runner._restart_requested = self.runner._draining = True

    async def write(self, text, chat="701", user="u1"):
        source = _source(chat, user)
        await self.adapter.handle_message(MessageEvent(text=text, source=source, message_id=text))
        await async_wait_until(lambda: not self.adapter._background_tasks, what="the intake of the message")

    async def answered(self, text):
        await async_wait_until(lambda: f"answer to {text}" in self.sent, what=f"the answer to {text}")


def _spooled():
    return list(rf.spool_dir().glob("*.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [False, True], ids=["idle-chat", "busy-chat"])
async def test_message_during_the_drain_is_silent_and_answered_by_the_next_process(home, busy):
    old = _Life(home, notices=False)
    await old.start()
    if busy:
        await old.busy()
        old.drain()
        await old.write_busy("hello")
    else:
        old.drain()
        await old.write("hello")
    assert old.sent == []
    assert len(_spooled()) == 1
    old.hold.set()
    await old.stop()
    assert old.sent == []

    new = _Life(home, notices=False)
    await new.start()
    await new.answered("hello")
    await async_wait_until(lambda: not _spooled(), what="the deletion of the answered message")
    await new.stop()
    assert new.sent == ["answer to hello"]


@pytest.mark.asyncio
async def test_message_during_the_drain_still_gets_the_notice_by_default(home):
    life = _Life(home, notices=True)
    await life.start()
    life.drain()
    await life.write("hello")
    assert len(life.sent) == 1 and "not accepting new work" in life.sent[0]
    assert _spooled() == []
    await life.stop()


@pytest.mark.asyncio
async def test_a_message_that_cannot_be_stored_gets_the_notice(home, monkeypatch):
    life = _Life(home, notices=False)
    await life.start()
    life.drain()
    monkeypatch.setattr(rf, "_write", lambda *a: None)
    await life.write("hello")
    assert len(life.sent) == 1 and "not accepting new work" in life.sent[0]
    await life.stop()


@pytest.mark.asyncio
async def test_a_called_off_restart_answers_the_message_in_this_process(home):
    from gateway.restart_when_idle import _reopen_after_restart

    life = _Life(home, notices=False)
    await life.start()
    life.drain()
    await life.write("hello")
    assert life.sent == []
    _reopen_after_restart(life.runner, "test")
    await life.answered("hello")
    await async_wait_until(lambda: not _spooled(), what="the deletion of the answered message")
    assert life.sent == ["answer to hello"]
    await life.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("notices", [False, True])
async def test_message_during_the_start_is_answered_and_told_only_with_notices_on(home, notices):
    life = _Life(home, notices)
    await life.start()
    life.runner._startup_restore_in_progress = True  # as from the adapters' connect to the end of the restore
    await life.write("hello")
    await async_wait_until(lambda: not life.runner._background_tasks or not notices or life.sent, what="the ack")
    assert [("Still starting up" in s) for s in life.sent] == ([True] if notices else [])
    life.runner._startup_restore_in_progress = False
    life.runner._schedule_startup_restore_queue_drain()
    await life.answered("hello")
    await life.stop()


@pytest.mark.asyncio
async def test_the_durable_queue_route_is_silent_too(home, monkeypatch):
    from tests.gateway.test_wake_during_restart_drain_authority import admissions, authority_route

    executed = []
    runner, _adapter, authority, source = await authority_route(monkeypatch, executed)
    runner.config.platforms[Platform.DISCORD] = PlatformConfig(enabled=True, gateway_restart_notification=False)
    runner._restart_requested = runner._draining = True
    event = MessageEvent(text="are you there?", source=source, message_id="B")
    assert await runner._handle_message(event) is None
    assert executed == [] and admissions(runner, authority, source) == []
    assert len(_spooled()) == 1
    # What a drain that began after the message was saved tells the chat (``pause_notice``).
    from types import SimpleNamespace

    from gateway.session_ingress import pause_notice
    for notices, said in ((False, None), (True, "your message is saved")):
        runner.config.platforms[Platform.DISCORD].gateway_restart_notification = notices
        live = SimpleNamespace(pause_notified=False, pause_notified_at=0.0, source=source)
        ref = SimpleNamespace(session_id="s")
        notice = pause_notice(SimpleNamespace(sessions={"s": live}, runner=runner), ref, "runtime_draining")
        assert notice is None if said is None else said in notice
