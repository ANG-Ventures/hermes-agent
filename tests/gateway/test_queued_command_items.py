"""Queued command items (t_a8df7897, rebuilt from t_77ff55e8): /model, /reasoning, /fast and /boomerang with
arguments, typed mid-turn, get the normal queue ack and become a queue item; at release the item is handed to the REAL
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
from agent.i18n import t as _t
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


def _acked(reply):
    """The normal busy /queue ack, as a plain /queue gets it (the person ack, or the plain one)."""
    heads = (_t("gateway.queue.queued"), _t("gateway.queue.ack_next", age="").split("{")[0][:12],
             _t("gateway.queue.ack_behind", age="", count=1)[:12])
    return isinstance(reply, str) and reply.startswith(heads)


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

        def recorder(name):
            async def cmd(event):
                rig.timeline.append((name, event.get_command_args(), runner._is_session_running(KEY)))
                return f"{name} {event.get_command_args()}"
            return cmd

        runner._handle_model_command = model_cmd
        runner._handle_reasoning_command = recorder("reasoning")
        runner._handle_fast_command = recorder("fast")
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
    ("/fast on", True), ("/fast status", True), ("/fast STATUS", True), ("/model status", True),
    ("/reasoning status", True), ("/boomerang fix it", True), ("/MODEL x", True), (" /model x", True),
    ("/model@OtherBot x", True), ("/model\tx", True), ("//model x", False), ("/model", False),
    ("/model   ", False), ("/fast", False), ("/m", False), ("/boomerang", False), ("/new", False),
    ("/stop", False), ("/new@Bot", False), ("/new@Bot now", False), ("/reset x", False), ("hello", False),
    ("/not-a-command x", False), ("/Users/x/file", False), ("\uff0fmodel x", False),
])
def test_the_one_predicate(text, item):
    # A command item is one of the four with argument text, read by idle_command_word (ruling step1-go: no
    # status exclusion). Every other slash text as on main.
    assert qm.is_command_item(_msg(text)) is item
    assert qm.queueable_command(text) is item
    assert qm.is_command_item(_msg(text, internal=True)) is False   # a wake is never a command item
    # An event that may not control the gateway starts a same-text turn at idle: never a command item.
    assert qm.is_command_item(_msg(text, allow_gateway_control=False)) is False


# ------------------------------------------------------------------------------- busy side + release

@pytest.mark.asyncio
async def test_mid_turn_model_gets_one_line_and_runs_through_the_handler_after_the_turn(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    reply = await rig.busy("/model fable")
    assert _acked(reply), reply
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
    assert _acked(await rig.busy("/queue /model fable"))
    rig.gate.set()
    await rig.settle(expect=2)
    assert rig.timeline == ["first", ("model", "fable", False)]


@pytest.mark.asyncio
async def test_unauthorised_at_release_is_refused_and_the_item_behind_still_runs(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert _acked(await rig.busy("/model fable"))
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
    await rig.settle(expect=5)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", "a", ("reasoning", "high", False), ("model", "fable", False), "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_mid_turn_boomerang_becomes_an_item_and_runs_after_the_turn(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert _acked(await rig.busy("/boomerang check the logs"))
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
    assert not any(_acked(s) for s in rig.adapter.sent)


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
    assert not _acked(reply) and "/stop" in str(reply)
    assert not _acked(await rig.busy("/fast"))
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
    # F149 H1: "/queue /new@Bot" and a leftover steer "/new@Bot" are not command items. On main (#888)
    # "/queue /new@Bot" is refused; the leftover steer's silent discard misses "new@bot" (main's code), so
    # that text is a turn's input.
    rig = _Rig(monkeypatch, tmp_path)
    resets = []
    rig.runner._handle_reset_command = AsyncMock(side_effect=lambda *a, **k: resets.append(a))
    await rig.start_first_turn()
    assert not _acked(await rig.busy("/queue /new@Bot"))
    rig.runner._queue_leftover_steer("/new@Bot", _source(), KEY, display_metadata={})
    rig.gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert resets == []
    assert rig.timeline == ["first", "/new@Bot"]


@pytest.mark.asyncio
async def test_model_at_bot_mid_turn_queues_and_runs_as_model(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert _acked(await rig.busy("/model@Bot fable"))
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
        rig.timeline.append(("turn", event.text))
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
    for _ in range(200):   # the plain item behind it runs after the boomerang turn, once
        if "later" in rig.timeline:
            break
        await asyncio.sleep(0.01)
    assert rig.timeline == ["first", ("turn", "BOOM seed"), "later"], rig.timeline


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
    assert _acked(await rig.busy("/model fable"))
    assert _active_texts(rig) == ["head", "text", "/model fable"]
    rig.gate.set()
    await rig.settle(expect=1)


# ------------------------------------------------------------------------------------- T1, T2, T3

@pytest.mark.asyncio
async def test_t1_drain_put_back_keeps_the_successor_the_dequeue_staged(monkeypatch, tmp_path):
    # K4 on the drain path: the slot holds the command item, the dequeue stages "b" into the slot; a
    # direct slot write of the command would replace "b" and drop it (ruling step1-go T1).
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    await rig.busy("/queue b")
    await rig.busy("/queue c")
    assert _active_texts(rig) == ["/model fable", "b", "c"]
    rig.gate.set()
    await rig.settle(expect=4)
    await asyncio.sleep(0.2)
    assert rig.timeline == ["first", ("model", "fable", False), "b", "c"]
    assert _active_texts(rig) == []


@pytest.mark.asyncio
async def test_t2_edit_by_another_person_to_a_command_form_is_refused(monkeypatch, tmp_path):
    # Prism d4789d2e09e3, ruling step1-go T2: "/queue edit N <command>" stays refused as 888 refuses it,
    # whoever edits; A's item still runs as A typed it.
    rig = _Rig(monkeypatch, tmp_path)
    ran_as = []
    model_cmd = rig.runner._handle_model_command

    async def recording(event):
        ran_as.append(event.source.user_id)
        return await model_cmd(event)

    rig.runner._handle_model_command = recording
    await rig.start_first_turn()
    assert _acked(await rig.busy("/model fable"))           # A (u1)
    other = SessionSource(platform=Platform.TELEGRAM, chat_id="777", chat_type="dm", user_id="u2")
    assert build_session_key(other) == KEY
    reply = await rig.runner._handle_message(MessageEvent(
        text="/queue edit 1 /model y", message_type=MessageType.TEXT, source=other, message_id="e"))
    assert reply == _t("gateway.queue.refused_command", command="model"), reply
    assert _active_texts(rig) == ["/model fable"]
    rig.gate.set()
    await rig.settle(expect=2)
    await asyncio.sleep(0.2)
    assert ("model", "fable", False) in rig.timeline and ("model", "y", False) not in rig.timeline
    assert ran_as == ["u1"]


# The command rows of the step-1 table (tests/gateway/test_queue_idle_parity.py ROWS), each with the leaf
# the idle dispatch runs.
T3_COMMANDS = {
    "/model x": ("model", "x"), "/MODEL x": ("model", "x"), " /model x": ("model", "x"),
    "/model@Bot x": ("model", "x"), "/model@OtherBot x": ("model", "x"), "/m x": ("model", "x"),
    "/reasoning high": ("reasoning", "high"), "/fast on": ("fast", "on"), "/fast status": ("fast", "status"),
    "/boomerang do it": ("boomerang", "do it"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", sorted(T3_COMMANDS))
async def test_t3_a_command_row_queued_mid_turn_runs_once_in_typed_order(monkeypatch, tmp_path, text):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/queue before")
    assert _acked(await rig.busy(text)), text
    await rig.busy("/queue after")
    rig.gate.set()
    await rig.settle(expect=4)
    await asyncio.sleep(0.2)
    name, args = T3_COMMANDS[text]
    assert rig.timeline == ["first", "before", (name, args, False), "after"], rig.timeline


T3_OTHERS = ("//model x", "/fast", "/model", "/boomerang", "//new", "/notacommand x",
             "/Users/x/file", "plain text", "/m", "/reasoning", "/queue /new@Bot", "/queue /notacommand x",
             "/queue /Users/x/file", "/queue edit 1 /model x")


@pytest.mark.asyncio
@pytest.mark.parametrize("text", T3_OTHERS)
async def test_t3_a_row_that_is_not_a_command_item_behaves_as_on_main(monkeypatch, tmp_path, text):
    # Differential: the same row with the predicate forced off (every feature branch keys on it) is main.
    results = []
    for feature in (True, False):
        mp = pytest.MonkeyPatch()
        try:
            if not feature:
                mp.setattr(qm, "queueable_command", lambda *_a, **_k: False)
            rig = _Rig(mp, tmp_path)
            await rig.start_first_turn()
            await rig.busy("/queue a")
            reply = await rig.busy(text)
            results.append((reply, _active_texts(rig)))
            rig.gate.set()
            await rig.settle(expect=1)
            await asyncio.sleep(0.2)
            results.append(list(rig.timeline))
        finally:
            mp.undo()
    assert results[:2] == results[2:], results


@pytest.mark.asyncio
async def test_no_room_in_the_queue_is_handled_exactly_as_main(monkeypatch, tmp_path):
    # Ruling step1-go (3): no new refusal. Not queued (cap) -> main's own reply for that path.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    monkeypatch.setattr(qm, "cap_reply", lambda *_a, **_k: "FULL")
    assert rig.runner._BUSY_REJECT_TEXT["model"] and await rig.busy("/model fable") == _t(
        rig.runner._BUSY_REJECT_TEXT["model"])
    assert await rig.busy("/fast on") == _t("gateway.busy.slash_rejected", command="fast")
    assert await rig.busy("/queue /model fable") == _t("gateway.queue.refused_command", command="model")
    assert _active_texts(rig) == []
    rig.gate.set()
    await rig.settle(expect=1)


# ------------------------------------------------------------------------------------ fix round (F159)

def _from(user, text, **kw):
    src = SessionSource(platform=Platform.TELEGRAM, chat_id="777", chat_type="dm", user_id=user)
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=src, message_id=f"{user}:{text}", **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("flushed_by", ["timer", "second_message"])
async def test_a_message_during_a_released_command_queues_behind_the_earlier_items(monkeypatch, tmp_path, flushed_by):
    # F159 L5: while a released /model awaits, the slot holds the overflow head, so "later" (typed then, in
    # queue text mode) runs after "earlier". At a85b256fc9ca the slot was empty: /model, later, earlier.
    rig = _Rig(monkeypatch, tmp_path)
    rig.adapter.gateway_runner = rig.runner
    rig.adapter._busy_text_mode = "queue"
    entered, release = asyncio.Event(), asyncio.Event()

    async def awaiting_model(event):
        rig.timeline.append(("model", event.get_command_args(), rig.runner._is_session_running(KEY)))
        entered.set()
        await release.wait()
        return "switched"

    rig.runner._handle_model_command = awaiting_model
    await rig.start_first_turn()
    assert _acked(await rig.busy("/model fable"))
    await rig.runner._handle_message(_from("u2", "/queue earlier"))
    rig.gate.set()
    await asyncio.wait_for(entered.wait(), 5)
    if flushed_by == "timer":
        rig.adapter._busy_text_debounce_seconds = 0.01
        await rig.adapter.handle_message(_msg("later"))
        await asyncio.sleep(0.2)                      # the debounce timer fires during the await
        expected = ["first", ("model", "fable", False), "earlier", "later"]
    else:
        rig.adapter._busy_text_debounce_seconds = 60.0
        await rig.adapter.handle_message(_msg("later"))
        await rig.adapter.handle_message(_from("u2", "x"))   # another sender's message flushes "later"
        expected = ["first", ("model", "fable", False), "earlier\nx", "later"]   # x: main's merge into u2's
    # The invariant, read during the await: the earlier item heads the queue (the orphan rescue would
    # repair the end order in this rig, so the head is read here, where a85b256fc9ca has "later").
    assert _active_texts(rig)[0].startswith("earlier"), _active_texts(rig)
    release.set()
    await rig.settle(expect=4)
    await asyncio.sleep(0.3)
    assert rig.timeline == expected, rig.timeline
    assert _active_texts(rig) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["default", "debounce_flush"])
async def test_behind_a_command_item_below_the_cap_a_fifo_place_at_the_cap_mains_path(monkeypatch, tmp_path, path):
    # F159 L3: the base.py arms queue behind a command item below the cap. At the cap (Prism 0dff65638cca)
    # nothing merges past the command and nothing is dropped: b takes ONE slot past the cap, and the
    # next follow-up c merges into b, so the queue stays bounded at cap + 1.
    for cap, expected in ((3, ["a", "/model fable", "b"]), (2, ["a", "/model fable", "b"])):
        mp = pytest.MonkeyPatch()
        try:
            rig = _Rig(mp, tmp_path)
            rig.adapter.gateway_runner = rig.runner
            rig.runner._BUSY_QUEUE_MAX_PENDING = cap
            await rig.start_first_turn()
            rig.runner._enqueue_fifo(KEY, _msg("a"), rig.adapter)
            rig.runner._enqueue_fifo(KEY, _msg("/model fable"), rig.adapter)
            if path == "default":
                await rig.adapter.handle_message(_msg("b"))
            else:
                rig.adapter._busy_text_debounce_seconds = 60.0
                await rig.adapter._queue_text_debounce(KEY, _msg("b"))
                assert await rig.adapter._flush_text_debounce_now(KEY) is True
            assert _active_texts(rig) == expected, (cap, _active_texts(rig))
            if cap == 2:
                await rig.adapter.handle_message(_msg("c"))
                assert _active_texts(rig) == ["a", "/model fable", "b\nc"], _active_texts(rig)
            rig.gate.set()
            await rig.settle(expect=1)
        finally:
            mp.undo()


@pytest.mark.asyncio
@pytest.mark.parametrize("behind", [(), ("a",)], ids=["command_tail", "prompt_tail"])
@pytest.mark.parametrize("arm", ["debounce_flush", "photo", "default", "merge_for_source"])
async def test_at_the_cap_a_command_head_is_never_a_merge_target(monkeypatch, tmp_path, arm, behind):
    # Prism da5e1333bc56 / 06a60c8d2a42 / 2c28463a09bf / 0dff65638cca: a full queue with a command item at
    # the head; a follow-up arrives. The command later runs with its own arguments and the follow-up is
    # not dropped: it merges into the newest queued prompt, or (the newest is the command) takes one slot
    # past the cap.
    rig = _Rig(monkeypatch, tmp_path)
    rig.adapter.gateway_runner = rig.runner
    rig.runner._BUSY_QUEUE_MAX_PENDING = 1 + len(behind)
    await rig.start_first_turn()
    rig.runner._enqueue_fifo(KEY, _msg("/model fable"), rig.adapter)
    for text in behind:
        rig.runner._enqueue_fifo(KEY, _msg(text), rig.adapter)
    photo = MessageEvent(text="look", message_type=MessageType.PHOTO, source=_source(), message_id="p1",
                         media_urls=["/tmp/p.jpg"], media_types=["image/jpeg"])
    if arm == "debounce_flush":
        rig.adapter._busy_text_debounce_seconds = 60.0
        await rig.adapter._queue_text_debounce(KEY, _msg("look"))
        assert await rig.adapter._flush_text_debounce_now(KEY) is True
    elif arm == "photo":
        await rig.adapter.handle_message(photo)
    elif arm == "default":
        await rig.adapter.handle_message(_msg("look"))
    else:
        rig.runner._hm_merge_pending_for_source(_source(), KEY, photo)
    head = rig.adapter._pending_messages[KEY]
    assert (head.text, head.media_urls) == ("/model fable", [])
    items = qm.active_items(rig.runner, KEY, rig.adapter)
    assert [e.text for e in items] == ["/model fable", "a\n\nlook" if arm in ("photo", "merge_for_source")
                                       else "a\nlook"] if behind else ["/model fable", "look"], items
    assert len(items) == rig.runner._BUSY_QUEUE_MAX_PENDING + (0 if behind else 1)
    if arm in ("photo", "merge_for_source"):
        assert items[-1].media_urls == ["/tmp/p.jpg"]
    rig.gate.set()
    await rig.settle(expect=3)
    await asyncio.sleep(0.2)
    assert rig.timeline[:2] == ["first", ("model", "fable", False)], rig.timeline
    assert len(rig.timeline) == 3 and "look" in str(rig.timeline[2]), rig.timeline


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/queue /model fable", "/model fable"])
async def test_an_event_without_gateway_control_never_queues_a_command_item(monkeypatch, tmp_path, text):
    # Prism a7e480c2f3d9: both intake arms read the event's allow_gateway_control.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.runner._handle_message(_msg(text, allow_gateway_control=False))
    assert not any(qm.is_command_item(e) for e in qm.active_items(rig.runner, KEY, rig.adapter))
    rig.gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.2)
    assert not any(isinstance(t, tuple) for t in rig.timeline), rig.timeline
