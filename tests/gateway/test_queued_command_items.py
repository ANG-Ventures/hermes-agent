"""Queued command items (t_77ff55e8): /model, /reasoning, /fast with arguments and /boomerang <task>
typed mid-turn reply one line and become a queue item; at release the item is handed to the REAL
``GatewayRunner._handle_message`` exactly as if typed at idle.

A real ``BasePlatformAdapter`` subclass (real guards, slot, drains, session tasks) feeds a handler
that sends every slash command to the real ``_handle_message`` (busy path while a turn runs, idle
path after) and runs plain text as a real ``_run_agent`` turn with a stub agent, as the queue-release
rig does. The command handlers themselves are stubs that record when they ran.
"""

import asyncio
import importlib
import sys
import threading
import time
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import queue_mgmt as qm
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.run_busy import COMMAND_QUEUED_REPLY
from gateway.session import SessionSource, build_session_key


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.sent = []

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.sent.append(str(content))
        return SendResult(success=True, message_id="m1")

    async def edit_message(self, chat_id, message_id, content) -> SendResult:
        return SendResult(success=True, message_id=message_id)

    async def send_typing(self, chat_id, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


def _source():
    return SessionSource(platform=Platform.TELEGRAM, chat_id="777", chat_type="dm", user_id="u1")


KEY = build_session_key(_source())


def _msg(text, **kw):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id=text, **kw)


class _Rig:
    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "off")
        fake_dotenv = types.ModuleType("dotenv")
        fake_dotenv.load_dotenv = lambda *a, **k: None
        monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)
        self.timeline, self.live, self.max_live = [], 0, 0
        self.lock = threading.Lock()
        self.gate = threading.Event()
        self.first_started = threading.Event()
        rig = self

        class StubAgent:
            def __init__(self, **kwargs):
                self.tools = []
                self._interrupt_requested = False

            @property
            def is_interrupted(self):
                return self._interrupt_requested

            def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
                with rig.lock:
                    rig.live += 1
                    rig.max_live = max(rig.max_live, rig.live)
                    rig.timeline.append(message)
                try:
                    if message == "first":
                        rig.first_started.set()
                        rig.gate.wait(10)
                    return {"final_response": f"answer {message}", "messages": [], "api_calls": 1,
                            "completed": True}
                finally:
                    with rig.lock:
                        rig.live -= 1

        fake_run_agent = types.ModuleType("run_agent")
        fake_run_agent.AIAgent = StubAgent
        monkeypatch.setitem(sys.modules, "run_agent", fake_run_agent)
        gateway_run = importlib.import_module("gateway.run")
        monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"})

        self.adapter = adapter = _Adapter()
        runner = object.__new__(gateway_run.GatewayRunner)
        runner.adapters = {adapter.platform: adapter}
        runner._voice_mode = {}
        runner._prefill_messages = []
        runner._ephemeral_system_prompt = ""
        runner._reasoning_config = None
        runner._provider_routing = {}
        runner._fallback_model = None
        runner._session_db = None
        runner._running_agents = {}
        runner._running_agents_ts = {}
        runner._running_agent_tasks = {}
        runner._session_run_generation = {}
        runner._pending_approvals = {}
        runner._background_tasks = set()
        runner._draining = False
        runner.hooks = MagicMock()
        runner.hooks.loaded_hooks = False
        runner.hooks.emit = AsyncMock()
        runner.hooks.emit_collect = AsyncMock(return_value=[])
        runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False,
                                        stt_enabled=False)
        runner._delivery_adapter_for = lambda source: adapter
        runner._queue_release_mode = "per_item"
        runner._is_user_authorized = lambda _source: True
        runner._update_runtime_status = MagicMock()
        runner.delivery_router = MagicMock()
        self.authorized = True
        runner._is_user_authorized_for_source = lambda _source: rig.authorized
        runner._get_unauthorized_dm_behavior = lambda *a, **k: None
        runner._hm_report_ignored_dm = AsyncMock()

        async def interrupt_and_clear(key, source, *, interrupt_reason, invalidation_reason,
                                      release_running_state=True, **_kw):
            runner._invalidate_session_run_generation(key, reason=invalidation_reason)
            qm.hold_user_items(runner, key, adapter)            # same order as the real function
            rig.gate.set()

        runner._interrupt_and_clear_session = interrupt_and_clear
        runner.session_store = SimpleNamespace(
            _entries={}, lookup_by_session_key=lambda key: None,
            clear_user_stopped=lambda key, generation=None: True)

        async def model_cmd(event):   # the idle /model handler: records when and how it ran
            rig.timeline.append(("model", event.get_command_args(), runner._is_session_running(KEY)))
            return f"switched {event.get_command_args()}"

        async def boomerang_cmd(event, source, key):
            rig.timeline.append(("boomerang", event.get_command_args(), runner._is_session_running(KEY)))
            return True, "forked"

        runner._handle_model_command = model_cmd
        runner._hm_cmd_boomerang = boomerang_cmd
        self.runner = runner

        async def handler(event):
            if event.get_command():
                return await runner._handle_message(event)   # the REAL handler, busy or idle
            # A plain turn, as the queue-release rig runs it (the real handler's claim, rescue, gate).
            event, _src, _internal = runner._hm_rescue_orphaned_fifo(event, _source(), False, KEY)
            if event is None:                  # an orphaned command item went back to the slot
                return None
            if await qm.gate_stopped_event(runner, KEY, event, adapter):
                return None
            generation = runner._begin_turn_run_generation(KEY)
            state = runner._session_state(KEY)
            state.turn.agent = object()        # the session is RUNNING, as after the real claim
            state.turn.started_ts = time.time()
            try:
                await runner._run_agent(message=event.text or "", context_prompt="", history=[],
                                        source=_source(), session_id="sess-qc", session_key=KEY,
                                        run_generation=generation)
            finally:
                state.turn.agent = None
            return None

        adapter.set_message_handler(handler)

    async def start_first_turn(self):
        self.adapter._start_session_processing(_msg("first"), KEY)
        for _ in range(300):
            if self.first_started.is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("first turn never started")

    async def busy(self, text):
        """Type *text* while the first turn runs; return what the real handler replied."""
        event = _msg(text)
        reply = await self.runner._handle_message(event)
        return reply

    async def settle(self, expect):
        for _ in range(600):
            if len(self.timeline) >= expect and not any(
                    not t.done() for t in list(self.adapter._session_tasks.values())):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"did not settle: {self.timeline}")


def _active_texts(rig):
    return [e.text for e in qm.active_items(rig.runner, KEY, rig.adapter)]


# ---------------------------------------------------------------------------------------- predicate

@pytest.mark.parametrize("text, item", [
    ("/model fable", True), ("/m fable", True), ("/reasoning high", True), ("/model@Bot fable", True),
    ("/fast on", True), ("/fast status", False), ("/boomerang fix it", True),
    ("/model", False), ("/fast", False), ("/new", False), ("/stop", False), ("/new@Bot", False),
    ("/new@Bot now", False), ("/reset x", False), ("hello", False), ("/not-a-command x", False),
])
def test_the_one_predicate(text, item):
    # A command item is ONLY one of the four with arguments (F149 H1): every other slash text as on main.
    assert qm.is_command_item(_msg(text)) is item
    assert qm.queueable_command(text) is item
    assert qm.is_command_item(_msg(text, internal=True)) is False   # a wake is never a command item


# ------------------------------------------------------------------------------- busy side + release

@pytest.mark.asyncio
async def test_mid_turn_model_gets_one_line_and_runs_through_the_handler_after_the_turn(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    reply = await rig.busy("/model fable")
    assert reply == COMMAND_QUEUED_REPLY
    assert _active_texts(rig) == ["/model fable"]
    assert rig.timeline == ["first"]                  # the running turn is untouched: nothing switched
    rig.gate.set()
    await rig.settle(expect=2)
    assert rig.timeline == ["first", ("model", "fable", False)]   # idle path, after the turn
    assert "switched fable" in rig.adapter.sent
    assert _active_texts(rig) == []


@pytest.mark.asyncio
async def test_queue_slash_model_mid_turn_is_the_same_item(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/queue /model fable") == COMMAND_QUEUED_REPLY
    rig.gate.set()
    await rig.settle(expect=2)
    assert rig.timeline == ["first", ("model", "fable", False)]


@pytest.mark.asyncio
async def test_unauthorised_at_release_is_refused_and_the_item_behind_still_runs(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/model fable") == COMMAND_QUEUED_REPLY
    await rig.busy("/queue after")
    rig.authorized = False   # revoked before release: admission refuses the command item
    rig.gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", "after"]   # no model switch; the plain item did not stall


@pytest.mark.asyncio
async def test_refusing_command_hook_refuses_it_and_the_item_behind_still_runs(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner.hooks.emit_collect = AsyncMock(return_value=[{"decision": "deny", "message": "no /model"}])
    await rig.start_first_turn()
    await rig.busy("/model fable")
    await rig.busy("/queue after")
    rig.gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", "after"]
    assert "no /model" in rig.adapter.sent


@pytest.mark.asyncio
async def test_typed_order_against_plain_items_before_and_after(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/queue a")
    await rig.busy("/reasoning high")
    await rig.busy("/model fable")
    await rig.busy("/queue b")
    rig.gate.set()
    await rig.settle(expect=4)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", "a", ("model", "fable", False), "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_mid_turn_boomerang_becomes_an_item_and_runs_after_the_turn(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/boomerang check the logs") == COMMAND_QUEUED_REPLY
    assert rig.timeline == ["first"]
    rig.gate.set()
    await rig.settle(expect=2)
    assert rig.timeline == ["first", ("boomerang", "check the logs", False)]


@pytest.mark.asyncio
async def test_stop_holds_it_as_it_holds_a_plain_item(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/queue a")
    await rig.busy("/model fable")
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.timeline == ["first"]
    held = rig.runner._session_state(KEY).conversation.held_queue
    assert [e.text for e in held] == ["a", "/model fable"]
    assert any("2 queued prompt(s) held" in s for s in rig.adapter.sent), rig.adapter.sent
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", "a", ("model", "fable", False)]


@pytest.mark.asyncio
async def test_restart_spools_it_and_the_replay_runs_it_once_without_a_second_ack(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    spooled = []

    async def preserve(session_key, pending_event, pending, source, **kw):
        spooled.append(pending_event)
        return True

    rig.runner._preserve_followup_across_restart = preserve
    await rig.start_first_turn()
    await rig.busy("/model fable")
    rig.runner._draining = True          # the gateway is restarting when the turn ends
    rig.gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert [e.text for e in spooled] == ["/model fable"]   # spooled as an item, not discarded
    assert rig.timeline == ["first"]
    # Next boot: the replay meets a busy session -> re-queued in order, no second ack (ruling Q2).
    rig.runner._draining = False
    rig.gate.clear()
    rig.first_started.clear()
    rig.timeline.clear()
    await rig.start_first_turn()
    replay = spooled[0]
    replay._hermes_startup_restore_replay = True
    assert await rig.runner._handle_message(replay) is None
    assert _active_texts(rig) == ["/model fable"]
    rig.gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", ("model", "fable", False)]   # once
    assert COMMAND_QUEUED_REPLY not in rig.adapter.sent


@pytest.mark.asyncio
async def test_idle_model_is_unchanged(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    reply = await rig.runner._handle_message(_msg("/model fable"))
    assert reply == "switched fable"
    assert rig.timeline == [("model", "fable", False)]
    assert _active_texts(rig) == []


@pytest.mark.asyncio
async def test_bare_model_mid_turn_keeps_mains_reply(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    reply = await rig.busy("/model")
    assert reply != COMMAND_QUEUED_REPLY and "/stop" in str(reply)
    assert await rig.busy("/fast status") != COMMAND_QUEUED_REPLY
    assert _active_texts(rig) == []
    rig.gate.set()
    await rig.settle(expect=1)


# -------------------------------------------------------------------------------------- the guards

@pytest.mark.asyncio
async def test_merged_release_keeps_a_command_item_its_own_and_in_order(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = "merged"
    held = rig.runner._session_state(KEY).conversation.held_queue
    held.extend([_msg("a"), _msg("b"), _msg("/model fable"), _msg("c"), _msg("d")])
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["a\n\nb", ("model", "fable", False), "c\n\nd"]


def test_merged_release_without_a_command_item_is_mains_one_merge(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = "merged"
    rig.runner._session_state(KEY).conversation.held_queue.extend([_msg("a"), _msg("b"), _msg("c")])
    assert qm.restage_held(rig.runner, KEY, rig.adapter) == 3
    assert _active_texts(rig) == ["a\n\nb\n\nc"]


def test_a_photo_never_merges_into_a_command_head(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._enqueue_fifo(KEY, _msg("/model fable"), rig.adapter)
    photo = MessageEvent(text="look", message_type=MessageType.PHOTO, source=_source(), message_id="p1",
                         media_urls=["/tmp/p.jpg"], media_types=["image/jpeg"])
    rig.runner._queue_or_replace_pending_event(KEY, photo)
    assert _active_texts(rig) == ["/model fable", "look"]
    rig.runner._hm_merge_pending_for_source(_source(), KEY, MessageEvent(
        text="more", message_type=MessageType.PHOTO, source=_source(), message_id="p2",
        media_urls=["/tmp/q.jpg"], media_types=["image/jpeg"]))
    assert _active_texts(rig)[0] == "/model fable"


@pytest.mark.asyncio
async def test_debounced_text_never_merges_into_or_past_a_command_item(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.adapter.gateway_runner = rig.runner
    rig.runner._enqueue_fifo(KEY, _msg("a"), rig.adapter)
    rig.runner._enqueue_fifo(KEY, _msg("/model fable"), rig.adapter)
    rig.adapter._busy_text_debounce_seconds = 60.0
    await rig.adapter._queue_text_debounce(KEY, _msg("b"))
    assert await rig.adapter._flush_text_debounce_now(KEY) is True
    assert _active_texts(rig) == ["a", "/model fable", "b"]


@pytest.mark.asyncio
async def test_orphaned_command_head_runs_first_then_the_plain_item_then_the_new_message(monkeypatch, tmp_path):
    # F149 H2: an orphaned [command, plain] and a new message run command, plain, new; each once.
    rig = _Rig(monkeypatch, tmp_path)
    rig.adapter.gateway_runner = rig.runner
    rig.runner._session_state(KEY).conversation.queued_events.extend([_msg("/model fable"), _msg("b")])
    await rig.adapter.handle_message(_msg("new"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert rig.timeline == [("model", "fable", False), "b", "new"]
    assert _active_texts(rig) == []


@pytest.mark.asyncio
async def test_queued_new_at_bot_never_resets_and_ends_as_on_main(monkeypatch, tmp_path):
    # F149 H1: "/queue /new@Bot" and a leftover steer "/new@Bot" are not command items. On main
    # refuse_command_prompt and the safety net both miss "new@bot", so the text is a turn's input.
    rig = _Rig(monkeypatch, tmp_path)
    resets = []
    rig.runner._handle_reset_command = AsyncMock(side_effect=lambda *a, **k: resets.append(a))
    await rig.start_first_turn()
    assert await rig.busy("/queue /new@Bot") != COMMAND_QUEUED_REPLY
    rig.runner._queue_leftover_steer("/new@Bot", _source(), KEY, display_metadata={})
    rig.gate.set()
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert resets == []
    assert rig.timeline == ["first", "/new@Bot", "/new@Bot"]


@pytest.mark.asyncio
async def test_model_at_bot_mid_turn_queues_and_runs_as_model(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/model@Bot fable") == COMMAND_QUEUED_REPLY
    rig.gate.set()
    await rig.settle(expect=2)
    assert rig.timeline == ["first", ("model", "fable", False)]


@pytest.mark.asyncio
async def test_released_boomerang_turn_runs_before_the_plain_item_behind_it(monkeypatch, tmp_path):
    # Prism 64ce1945e51b: a released command that falls through to a turn keeps the release mark, so
    # the orphan rescue does not run the overflow item behind it first.
    rig = _Rig(monkeypatch, tmp_path)
    turns = []

    async def boomerang_seed(event, source, key):   # the real handler rewrites the text and falls through
        event.text = "BOOM seed"
        return False, None

    async def agent_turn(event, source, key, generation):
        turns.append(event.text)
        return None

    rig.runner._hm_cmd_boomerang = boomerang_seed
    rig.runner._handle_message_with_agent = agent_turn
    await rig.start_first_turn()
    await rig.busy("/boomerang summarize this")
    await rig.busy("/queue later")
    rig.gate.set()
    await rig.settle(expect=1)
    for _ in range(200):
        if turns:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)
    assert turns[:1] == ["BOOM seed"], (turns, rig.timeline)
    assert "later" not in rig.timeline[:2]


@pytest.mark.asyncio
async def test_handled_command_with_a_wake_and_a_person_item_behind_loses_neither(monkeypatch, tmp_path):
    # Prism 44c035aeea76: the stall promotion keeps any successor the dequeue staged in the slot.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    rig.runner._enqueue_fifo(KEY, _msg("wake", internal=True), rig.adapter)
    await rig.busy("/queue p")
    rig.gate.set()
    await rig.settle(expect=4)
    await asyncio.sleep(0.3)
    assert rig.timeline[:2] == ["first", ("model", "fable", False)]
    assert sorted(rig.timeline[2:]) == ["p", "wake"] and len(rig.timeline) == 4
    assert _active_texts(rig) == []


@pytest.mark.asyncio
async def test_debounced_text_that_cannot_merge_into_the_head_goes_before_the_command(monkeypatch, tmp_path):
    # Prism b6610d349568: order head, text, command.
    rig = _Rig(monkeypatch, tmp_path)
    rig.adapter.gateway_runner = rig.runner
    await rig.start_first_turn()
    other = SessionSource(platform=Platform.TELEGRAM, chat_id="777", chat_type="dm", user_id="u2")
    rig.runner._enqueue_fifo(KEY, MessageEvent(text="head", message_type=MessageType.TEXT, source=other,
                                               message_id="h"), rig.adapter)
    rig.adapter._busy_text_debounce_seconds = 60.0
    await rig.adapter._queue_text_debounce(KEY, _msg("text"))
    assert await rig.busy("/model fable") == COMMAND_QUEUED_REPLY
    assert _active_texts(rig) == ["head", "text", "/model fable"]
    rig.gate.set()
    await rig.settle(expect=1)
