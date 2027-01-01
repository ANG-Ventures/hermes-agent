"""/stop replayed by the startup-restore queue with no turn running must not park the messages queued with it.

Measured 2027-01-01 (t_7998f68e): two voice notes and a /stop arrived while the gateway was starting. The /stop
answered "No active task to stop" and still moved both notes to the held store, where they sat 22 minutes.
Real GatewayRunner, real adapter guards and drains, real ``_run_agent``; only the agent itself is a stub.
"""
import asyncio
import sys
import threading
import types
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from gateway import queue_mgmt as qm
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from tests.gateway.restart_test_helpers import RestartTestAdapter, make_restart_source

SENT = datetime(2027, 1, 1, 18, 52, tzinfo=UTC)


def _msg(text, kind=MessageType.TEXT):
    return MessageEvent(text=text, message_type=kind, source=make_restart_source(), message_id=text or "voice",
                        timestamp=SENT)


class _Chat:
    def __init__(self, monkeypatch, tmp_path):
        import gateway.run as gateway_run
        self.calls, self.started, self.gate = [], threading.Event(), threading.Event()
        chat = self

        class Agent:
            is_interrupted = False

            def __init__(self, **_kwargs):
                self.tools = []

            def interrupt(self, *_a, **_k):
                chat.gate.set()

            def run_conversation(self, message, *_a, **_k):
                chat.calls.append(message)
                if message == "long":
                    chat.started.set()
                    chat.gate.wait(30)
                return {"final_response": f"answer {message}", "messages": [], "api_calls": 1, "completed": True}

        fake = types.ModuleType("run_agent")
        fake.AIAgent = Agent
        monkeypatch.setitem(sys.modules, "run_agent", fake)
        monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})
        self.adapter = adapter = RestartTestAdapter()
        self.runner = runner = gateway_run.GatewayRunner(GatewayConfig())
        runner.chat_queue_in_process = True
        runner.adapters = {Platform.TELEGRAM: adapter}
        runner._is_user_authorized = lambda *_a, **_k: True
        runner._wire_adapter_handlers(adapter)
        self.key = runner._session_key_for_source(make_restart_source())

        async def turn(event, source, key, generation, *_a, **_k):
            await runner._run_agent(message=event.text, context_prompt="", history=[], source=source,
                                    session_id="s1", session_key=key, run_generation=generation)

        async def model(_event):   # a command that holds the chat until the /stop behind it ends it
            await asyncio.Event().wait()

        runner._handle_message_with_agent = turn
        runner._handle_model_command = model

    async def start_with(self, *events):
        self.runner._startup_restore_in_progress = True
        for event in events:
            await self.adapter.handle_message(event)
            await self.idle()
        assert self.calls == [] and len(self.runner._startup_restore_queue) == len(events)
        await self.runner._finish_startup_restore()
        await self.runner._startup_restore_replay_task

    async def idle(self, until=lambda: True):
        for _ in range(3000):
            if until() and all(task.done() for task in self.adapter._session_tasks.values()):
                return
            await asyncio.sleep(0.01)
        raise AssertionError((self.calls, self.adapter.sent))

    @property
    def held(self):
        return [e.text for e in qm.held_list(self.runner, self.key) or ()]


@pytest.fixture
def chat(monkeypatch, tmp_path):
    chat = _Chat(monkeypatch, tmp_path)
    yield chat
    chat.gate.set()
    chat.runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("/stop", "one", "two"), ("/model x", "one", "two", "/stop")],
                         ids=["queued-behind-the-stop", "queued-behind-a-command"])
async def test_messages_queued_during_startup_run_after_an_idle_stop(chat, order):
    await chat.start_with(*map(_msg, order))
    await chat.idle(lambda: len(chat.calls) >= 2)
    assert chat.calls == ["one", "two"] and chat.held == []
    assert not any("held" in s for s in chat.adapter.sent), chat.adapter.sent


@pytest.mark.asyncio
async def test_a_stop_that_ends_a_turn_still_holds_what_waited_behind_it_and_names_it(chat):
    await chat.start_with(_msg("long"))
    assert await asyncio.to_thread(chat.started.wait, 30)
    for event in (_msg("/queue check the logs"), _msg("/queue then deploy")):
        event._hermes_startup_restore_replay = True   # replayed too, but behind a running turn
        await chat.adapter.handle_message(event)
    await chat.adapter.handle_message(_msg("/stop"))
    await chat.idle()
    assert chat.calls == ["long"] and chat.held == ["check the logs", "then deploy"]
    notice = next(s for s in chat.adapter.sent if "2 queued prompt(s) held" in s)
    assert "1. check the logs\n2. then deploy" in notice


@pytest.mark.asyncio
@pytest.mark.parametrize("last_turn, held", [(1, ["one"]), (0, [])], ids=["a-turns-reply", "a-commands-reply"])
async def test_an_idle_stop_holds_only_behind_a_turn_whose_reply_was_on_its_way(chat, last_turn, held):
    event = _msg("one")
    event._hermes_startup_restore_replay = True
    qm.rewrite_active(chat.runner, chat.key, chat.adapter, [event])
    chat.runner._session_state(chat.key).persistent.last_turn_generation = last_turn
    sender = chat.adapter._session_tasks[chat.key] = asyncio.create_task(asyncio.Event().wait())
    qm.hold_idle_stop(chat.runner, chat.key, chat.adapter, reply_stopped=False)
    sender.cancel()
    assert chat.held == held


@pytest.mark.parametrize("text", ["", "(The user sent a message with no text content)"], ids=["empty", "discord-placeholder"])
def test_held_notice_names_a_voice_note_by_its_time_and_counts_wakes(chat, monkeypatch, text):
    monkeypatch.setattr(qm, "get_timezone", lambda: ZoneInfo("America/Los_Angeles"))
    wake = _msg("[a long wake text]")
    wake.internal = True
    voice = _msg(text, MessageType.VOICE)
    voice.media_urls = ["/tmp/v.ogg"]
    assert qm.held_notice(chat.runner, [wake, voice]).splitlines()[1:] == ["2. voice message 10:52", "[system] × 1"]
