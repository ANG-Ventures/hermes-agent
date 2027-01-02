"""Mid-turn /model X, /reasoning X, /fast X as a pending setting (t_a8df7897, build note r5).

The setting is acknowledged mid-turn and runs as the command at the session's next idle moment,
after the running turn and what its drain chains. A real ``BasePlatformAdapter`` subclass (real
guards, slot, drains, session tasks) feeds a handler that sends every slash command to the REAL
``GatewayRunner._handle_message`` (busy path while a turn runs, idle path after) and runs plain text
as a real ``_run_agent`` turn with a stub agent. The command handlers are stubs that record when, how
and in which task they ran.
"""

import asyncio
import importlib
import sys
import threading
import time
import types
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import queue_mgmt as qm
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from agent.i18n import t as _t
from gateway.session import SessionSource, build_session_key
from tests.waiting import async_wait_until

HANG = 60.0  # a deadline, not a delay: only a hang ever waits this long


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

        self.command_tasks = []

        def recorder(name, reply):
            async def cmd(event):   # the idle handler: records when, how and in which task it ran
                rig.command_tasks.append(asyncio.current_task())
                rig.timeline.append((name, event.get_command_args(), runner._is_session_running(KEY)))
                return f"{reply} {event.get_command_args()}"
            return cmd

        async def reset_cmd(event):   # the real reset's two queue steps (slash_commands.py 1800, 1845)
            runner._clear_conversation_scope(KEY, reason="session_reset")
            rig.timeline.append("reset")
            return "reset" + qm.take_reset_drop_suffix(runner, KEY)

        runner._handle_model_command = recorder("model", "switched")
        runner._handle_reasoning_command = recorder("reasoning", "reasoning")
        runner._handle_fast_command = recorder("fast", "fast")
        runner._handle_reset_command = reset_cmd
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
        adapter.gateway_runner = runner

    async def start_first_turn(self):
        self.adapter._start_session_processing(_msg("first"), KEY)
        self.first_task = self.adapter._session_tasks[KEY]
        await async_wait_until(self.first_started.is_set, timeout=HANG, what="the first turn to start")

    async def busy(self, text):
        """Type *text* while the first turn runs; return what the real handler replied."""
        event = _msg(text)
        reply = await self.runner._handle_message(event)
        return reply

    async def settle(self, expect):
        """Wait for the session's tasks to end. A queued hand-off writes the delivery ledger, and each
        write scans every process's open files, so a chain takes seconds on a busy host."""
        deadline = time.monotonic() + HANG
        while (left := deadline - time.monotonic()) > 0:
            live = [t for t in self.adapter._session_tasks.values() if not t.done()]
            if live:
                await asyncio.wait(live, timeout=left)
            elif len(self.timeline) >= expect:
                return
            else:
                await asyncio.sleep(0.01)
        raise AssertionError(f"did not settle: {self.timeline}")


def _ack(name):
    return _t("gateway.busy.setting_deferred", command=name)


def _pending(rig):
    return rig.runner._session_state(KEY).conversation.deferred_settings


def _queues_empty(rig):
    conv = rig.runner._session_state(KEY).conversation
    return (KEY not in rig.adapter._pending_messages and not conv.queued_events and not conv.held_queue
            and not qm.active_items(rig.runner, KEY, rig.adapter))


async def _quiet(rig, seconds=0.3):
    await asyncio.sleep(seconds)
    await rig.settle(expect=0)


# --------------------------------------------------------------------------------------------- T1


@pytest.mark.asyncio
@pytest.mark.parametrize("text, name", [("/model fable", "model"), ("/reasoning high", "reasoning"),
                                        ("/fast on", "fast"), ("/m fable", "model")])
async def test_t1_intake_stores_acknowledges_touches_no_queue_and_does_not_interrupt(
        monkeypatch, tmp_path, text, name):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    reply = await rig.busy(text)
    assert reply == _ack(name)                         # /model too: fails if the branch sits after 2271
    assert [e.text for e in _pending(rig)] == [text]
    assert _queues_empty(rig)
    assert not rig.gate.is_set() and rig.timeline == ["first"]   # no interrupt, nothing applied yet
    rig.gate.set()
    await rig.settle(expect=2)


@pytest.mark.asyncio
async def test_t1_bare_model_and_fast_keep_mains_reply(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    for text in ("/model", "/fast", "/reasoning   "):
        reply = await rig.busy(text)
        assert reply != _ack(text.split()[0][1:]) and "/stop" in str(reply), reply
    assert _pending(rig) == []
    rig.gate.set()
    await rig.settle(expect=1)
    await _quiet(rig)
    assert rig.timeline == ["first"]


@pytest.mark.asyncio
async def test_the_english_ack_says_lost_on_restart_literally(monkeypatch, tmp_path):
    # Pinned against a literal, not the locale lookup: the person is told up front (ruling-a8df-899-r4).
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    reply = await rig.busy("/model fable")
    assert "Lost if the gateway restarts first" in str(reply), reply
    rig.gate.set()
    await rig.settle(expect=2)


# --------------------------------------------------------------------------------------------- T2


@pytest.mark.asyncio
async def test_t2_empty_queue_the_command_runs_once_in_its_own_task_via_the_idle_dispatch(
        monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    rig.gate.set()
    await rig.settle(expect=2)
    await _quiet(rig)
    assert rig.timeline == ["first", ("model", "fable", False)]   # once, idle (not running)
    assert rig.command_tasks[0] is not rig.first_task
    assert "switched fable" in rig.adapter.sent and _pending(rig) == []


# --------------------------------------------------------------------------------------------- T3


async def _scenario(monkeypatch, tmp_path, kind, with_setting):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    if with_setting:
        assert await rig.busy("/model fable") == _ack("model")
    if kind == "queued":
        await rig.busy("/queue a")
        await rig.busy("/queue b")
    elif kind == "steer":   # an unread steer left over at turn end (main's leftover path)
        rig.runner._queue_leftover_steer("steered", _source(), KEY, display_metadata={})
    elif kind == "interrupt":   # a person's message mid-turn, default busy mode
        await rig.adapter.handle_message(_msg("later"))
    rig.gate.set()
    await rig.settle(expect=1)
    await _quiet(rig, 0.5)
    return rig


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["queued", "steer", "interrupt"])
async def test_t3_the_queues_outcome_is_identical_with_a_setting_pending_then_the_setting(
        monkeypatch, tmp_path, kind):
    plain = await _scenario(monkeypatch, tmp_path, kind, with_setting=False)
    pending = await _scenario(monkeypatch, tmp_path, kind, with_setting=True)
    assert len(plain.timeline) > 1, plain.timeline           # the scenario ran something after "first"
    assert pending.timeline == plain.timeline + [("model", "fable", False)]
    assert pending.max_live == 1 and _pending(pending) == []


# --------------------------------------------------------------------------------------------- T4


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["/new", "/reset"])
async def test_t4_a_reset_mid_turn_drops_and_counts_it_and_never_applies_it(monkeypatch, tmp_path, cmd):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    await rig.busy("/fast on")
    await rig.adapter.handle_message(_msg(cmd))
    await _quiet(rig, 0.5)
    assert "model" not in [e[0] for e in rig.timeline if isinstance(e, tuple)]
    assert not any(isinstance(e, tuple) for e in rig.timeline)
    assert _pending(rig) == []
    drop_line = _t("gateway.queue.dropped_on_reset", count=2)
    assert any(drop_line in s for s in rig.adapter.sent), rig.adapter.sent


def _block_first_finally_typing_stop(rig, monkeypatch):
    """Hold the turn's task at its first typing stop after the setting was taken (the finally's, or
    an await placed between the take and the spawn) until released."""
    at_finally, release = asyncio.Event(), asyncio.Event()
    real_stop = rig.adapter._stop_typing_refresh

    async def stop(*a, **k):
        if asyncio.current_task() is rig.first_task and not _pending(rig) and not at_finally.is_set():
            at_finally.set()
            await release.wait()
        return await real_stop(*a, **k)

    monkeypatch.setattr(rig.adapter, "_stop_typing_refresh", stop)
    return at_finally, release


async def _wait_for(predicate, seconds=2.0):
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("cmd", ["/new", "/stop"])
async def test_t4b_t5b_a_reset_or_stop_while_the_turn_task_is_past_site_1(monkeypatch, tmp_path, cmd):
    # The take and the spawn have no await between them: by the time the turn task can yield (its
    # finally), the setting runs in its own task. The result equals main's "typed idle /model, then
    # /new|/stop": never popped and then lost, never applied after the clear.
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._read_user_config = lambda: {"approvals": {"destructive_slash_confirm": False}}
    await rig.start_first_turn()
    at_finally, release = _block_first_finally_typing_stop(rig, monkeypatch)
    await rig.busy("/model fable")
    rig.gate.set()
    assert await _wait_for(at_finally.is_set)
    # The setting runs in its own task while the turn's task is still held in its finally.
    assert await _wait_for(lambda: ("model", "fable", False) in rig.timeline), rig.timeline
    await rig.adapter.handle_message(_msg(cmd))
    release.set()
    await _quiet(rig, 0.5)
    models = [i for i, e in enumerate(rig.timeline) if e == ("model", "fable", False)]
    assert len(models) == 1, rig.timeline                       # not lost, not twice
    assert ("reset" in rig.timeline) is (cmd == "/new")        # the command really ran
    if "reset" in rig.timeline:
        assert models[0] < rig.timeline.index("reset")         # never applied after the clear
    assert _pending(rig) == []


# --------------------------------------------------------------------------------------------- T5


@pytest.mark.asyncio
async def test_t5_stop_mid_turn_the_setting_starts_after_the_stop_once_and_held_prompts_stay_held(
        monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/queue a")
    await rig.busy("/model fable")
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=2)
    await _quiet(rig, 0.5)
    assert rig.timeline == ["first", ("model", "fable", False)]
    held = rig.runner._session_state(KEY).conversation.held_queue
    assert [e.text for e in held] == ["a"] and _pending(rig) == []


# --------------------------------------------------------------------------------------------- T6


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_raises", [False, True])
async def test_t6_an_automatic_reset_mid_turn_carries_it(monkeypatch, tmp_path, hook_raises):
    rig = _Rig(monkeypatch, tmp_path)
    if hook_raises:
        def boom(*a, **k):
            raise RuntimeError("before_scope_clear failed")
        monkeypatch.setattr(qm, "before_scope_clear", boom)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    rig.runner._clear_conversation_scope(KEY, reason="compression_exhausted_reset")
    assert [e.text for e in _pending(rig)] == ["/model fable"]
    rig.gate.set()
    await rig.settle(expect=2)
    await _quiet(rig)
    assert rig.timeline == ["first", ("model", "fable", False)]


# --------------------------------------------------------------------------------------------- T7


@pytest.mark.asyncio
async def test_t7_all_run_in_typed_order_nothing_replaced(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    for text in ("/fast on", "/model a", "/reasoning high", "/model b"):
        await rig.busy(text)
    rig.gate.set()
    await rig.settle(expect=5)
    await _quiet(rig)
    assert rig.timeline == ["first", ("fast", "on", False), ("model", "a", False), ("reasoning", "high", False),
                            ("model", "b", False)]
    assert len(set(rig.command_tasks)) == 4 and rig.max_live == 1


# --------------------------------------------------------------------------------------------- T8


@pytest.mark.asyncio
async def test_t8_access_refused_at_application_and_nothing_stalls(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model fable")
    rig.authorized = False   # revoked before the setting applies: admission refuses it
    rig.gate.set()
    await rig.settle(expect=1)
    await _quiet(rig)
    assert rig.timeline == ["first"] and _pending(rig) == []
    assert KEY not in rig.adapter._active_sessions          # the session is idle, not wedged


@pytest.mark.asyncio
async def test_t8_a_native_slash_events_reply_at_application_is_a_plain_send(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    native = _msg("/model fable", suppress_public_echo=True)
    native.deferred_reply_text = "stale"
    assert await rig.runner._handle_message(native) == _ack("model")
    kept, = _pending(rig)
    assert kept is not native and kept.suppress_public_echo is False and kept.deferred_reply_text is None
    rig.gate.set()
    await rig.settle(expect=2)
    await _quiet(rig)
    assert "switched fable" in rig.adapter.sent


# -------------------------------------------------------------------------------------------- T10


def test_t10_with_nothing_kept_the_take_is_none_and_clear_drops_the_field(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    assert rig.runner.take_deferred_setting(KEY) is None       # no state for the session at all
    _pending(rig).append(_msg("/model fable"))
    rig.runner._session_state(KEY).conversation.clear()
    assert _pending(rig) == [] and rig.runner.take_deferred_setting(KEY) is None


# --------------------------------------------------------------------------------------------- B5


@pytest.mark.asyncio
async def test_b5_a_turn_that_ends_by_an_error_still_starts_the_setting(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    real_handler = rig.adapter._message_handler
    release = asyncio.Event()

    async def handler(event):
        if event.text != "boom":
            return await real_handler(event)
        state = rig.runner._session_state(KEY)
        state.turn.agent = object()   # running, so the setting takes the busy intake
        rig.first_started.set()
        try:
            await release.wait()
        finally:
            state.turn.agent = None
        raise RuntimeError("turn failed")

    rig.adapter.set_message_handler(handler)
    monkeypatch.setattr(rig.adapter, "_notify_turn_error", AsyncMock(return_value=None))
    rig.adapter._start_session_processing(_msg("boom"), KEY)
    assert await _wait_for(rig.first_started.is_set)
    assert await rig.busy("/model fable") == _ack("model")
    release.set()
    await rig.settle(expect=1)
    await _quiet(rig)
    assert rig.timeline == [("model", "fable", False)] and _pending(rig) == []
    assert KEY not in rig.adapter._active_sessions


# ------------------------------------------------------------------------------- fix round (#899)


def _count_live_handlers(rig):
    """Wrap the adapter's message handler: ``peak[0]`` is the most handlers that ever ran at once
    (a turn and a setting handled together = two session tasks at work)."""
    live, peak = [0], [0]
    real = rig.adapter._message_handler

    async def counted(event):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        try:
            return await real(event)
        finally:
            live[0] -= 1

    rig.adapter.set_message_handler(counted)
    return peak


@pytest.mark.asyncio
async def test_f165_a5_stop_with_a_late_message_one_task_and_the_setting_runs_once(monkeypatch, tmp_path):
    # /stop's tail released the command guard while the drain task the dying turn spawned for a
    # message that arrived after the last hold still owned the session: two session tasks.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    peak = _count_live_handlers(rig)
    real_clear = rig.runner._interrupt_and_clear_session

    async def clear_then_late(key, source, **kw):
        await real_clear(key, source, **kw)
        rig.adapter._pending_messages[KEY] = _msg("late")   # arrives after the hold

    rig.runner._interrupt_and_clear_session = clear_then_late
    await rig.busy("/model fable")
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=2)
    await _quiet(rig, 0.5)
    assert peak[0] == 1, rig.timeline
    assert rig.timeline.count(("model", "fable", False)) == 1, rig.timeline
    assert _pending(rig) == []


class _AfterSweep(Exception):
    pass


class _StopAtClear(dict):
    def clear(self):   # the line after the shutdown sweep: stop the teardown there
        raise _AfterSweep


@pytest.mark.asyncio
async def test_prism_e9a4c9b41e1e_draining_nothing_starts_nothing_is_spooled_and_the_drop_is_logged(
        monkeypatch, tmp_path, caplog):
    # A restart drain began during the turn: the turn's end starts nothing, the restart spool never
    # writes the setting (a pending setting is dropped, not replayed), and shutdown logs key + count.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/model fable") == _ack("model")
    assert await rig.busy("/fast on") == _ack("fast")
    rig.runner._draining = True
    rig.gate.set()
    await rig.settle(expect=1)
    await _quiet(rig)
    assert rig.timeline == ["first"] and [e.text for e in _pending(rig)] == ["/model fable", "/fast on"]
    runner = rig.runner
    runner._session_state(KEY).conversation.queued_events.append(_msg("a"))
    written = []

    async def preserve(key, event, source, **kw):
        written.append(event.text)
        return True

    runner._preserve_followup_across_restart = preserve
    runner._spool_one_adapter_pending = AsyncMock(return_value=0)
    runner._spool_held_queues_for_restart = AsyncMock(return_value=0)
    runner._preserve_pending_session_claims = AsyncMock()
    runner._drain_active_session_releases = AsyncMock()
    runner._active_api_run_count = lambda: 0
    runner._stop_task = runner._restart_task = None
    runner.adapters = _StopAtClear(runner.adapters)
    caplog.set_level("INFO", logger="gateway.run")
    with pytest.raises(_AfterSweep):
        await runner._stop_release_runtime_state(SimpleNamespace())
    assert written == ["a"]                                   # the real spool: queued item only
    drops = [r.getMessage() for r in caplog.records if "pending setting" in r.getMessage()]
    assert drops == [f"Shutdown: dropping 2 pending setting(s) for {KEY}"]
    assert "fable" not in drops[0] and rig.timeline == ["first"]


@pytest.mark.asyncio
async def test_no_pending_setting_no_shutdown_drop_line(monkeypatch, tmp_path, caplog):
    rig = _Rig(monkeypatch, tmp_path)
    runner = rig.runner
    runner._session_state(KEY)
    runner._spool_adapter_pending_for_restart = AsyncMock(return_value=0)
    runner._preserve_pending_session_claims = AsyncMock()
    runner._drain_active_session_releases = AsyncMock()
    runner._active_api_run_count = lambda: 0
    runner._stop_task = runner._restart_task = None
    runner.adapters = _StopAtClear(runner.adapters)
    caplog.set_level("INFO", logger="gateway.run")
    with pytest.raises(_AfterSweep):
        await runner._stop_release_runtime_state(SimpleNamespace())
    assert not [r for r in caplog.records if "pending setting" in r.getMessage()]


@pytest.mark.asyncio
async def test_f167_a_rewritten_released_event_runs_and_is_not_appended_again(monkeypatch, tmp_path):
    # A pre_gateway_dispatch "rewrite" replaces the event; the replacement keeps the released mark, so
    # the first taken setting RUNS while the second is still pending (no loop, no reorder).
    rig = _Rig(monkeypatch, tmp_path)
    import hermes_cli.lifecycle as lifecycle

    async def rewrite(name, event=None, **kw):
        if name == "pre_gateway_dispatch" and event is not None and (event.text or "").startswith("/model"):
            return [{"action": "rewrite", "text": event.text}]
        return []

    monkeypatch.setattr(lifecycle, "ainvoke_hook", rewrite)
    await rig.start_first_turn()
    await rig.busy("/model a")
    await rig.busy("/model b")
    rig.gate.set()
    await rig.settle(expect=3)
    await _quiet(rig)
    assert rig.timeline == ["first", ("model", "a", False), ("model", "b", False)], rig.timeline
    assert _pending(rig) == []


@pytest.mark.asyncio
async def test_prism_9225d1aaadcc_a_newer_idle_command_runs_after_the_kept_one(monkeypatch, tmp_path):
    # The runner released its slot; the adapter's hand-off has not run yet. A newer /reasoning in
    # that window reaches the idle dispatch with one pending: it joins the line, so it runs AFTER the
    # older one and is the end state. B(ii): fails with the idle-dispatch append removed.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    assert await rig.busy("/reasoning high") == _ack("reasoning")
    held, release = asyncio.Event(), asyncio.Event()
    real_hook = rig.adapter._run_processing_hook

    async def hook(name, event, *a, **k):
        if name == "on_processing_complete" and event.text == "first":
            held.set()
            await release.wait()
        return await real_hook(name, event, *a, **k)

    monkeypatch.setattr(rig.adapter, "_run_processing_hook", hook)
    rig.gate.set()
    assert await _wait_for(held.is_set)
    assert not rig.runner._is_session_running(KEY)
    reply = await rig.runner._handle_message(_msg("/reasoning low"))
    release.set()
    assert reply == _ack("reasoning")                     # appended behind the pending one
    await _quiet(rig, 0.5)
    ran = [e for e in rig.timeline if isinstance(e, tuple)]
    assert ran == [("reasoning", "high", False), ("reasoning", "low", False)], rig.timeline
    assert _pending(rig) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("first, second, ran_args", [
    ("/reasoning high", "/reasoning definitely-invalid", ["high", "definitely-invalid"]),  # c2bf42f0bea4
    ("/fast on", '/fast "status"', ["on", '"status"']),                                    # 34dff72eec31
    ("/fast on", "/fast status", ["on", "status"]),
    ("/model fable", "/model --refresh", ["fable", "--refresh"])])
async def test_prism_c2bf42f0bea4_34dff72eec31_each_runs_as_typed_in_order(
        monkeypatch, tmp_path, first, second, ran_args):
    # Nothing is replaced and nothing is classified: the first applies, the second runs after it (a
    # refusal or a status read) and cannot drop it.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    name = first.split()[0][1:]
    assert await rig.busy(first) == _ack(name)
    assert await rig.busy(second) == _ack(name)
    rig.gate.set()
    await rig.settle(expect=3)
    await _quiet(rig)
    assert rig.timeline == ["first"] + [(name, a, False) for a in ran_args]
    assert _pending(rig) == []


@pytest.mark.asyncio
async def test_b_ii_a_setting_typed_at_idle_with_settings_pending_joins_the_line(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    _pending(rig).append(_msg("/model a"))          # pending, nothing running (e.g. after a drain)
    assert await rig.runner._handle_message(_msg("/fast on")) == _ack("fast")
    assert [e.text for e in _pending(rig)] == ["/model a", "/fast on"] and rig.timeline == []
    await rig.start_first_turn()                     # the next idle moment runs both, in order
    rig.gate.set()
    await rig.settle(expect=3)
    await _quiet(rig)
    assert rig.timeline == ["first", ("model", "a", False), ("fast", "on", False)]


@pytest.mark.asyncio
async def test_b_ii_with_nothing_pending_an_idle_setting_runs_now_as_on_main(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    assert await rig.runner._handle_message(_msg("/fast on")) == "fast on"
    assert rig.timeline == [("fast", "on", False)] and _pending(rig) == []


@pytest.mark.asyncio
async def test_c_a_released_entry_runs_and_is_not_appended_again(monkeypatch, tmp_path):
    # Two pending: the first is taken (released) and reaches the idle dispatch while the second is
    # still pending. It must RUN, not rejoin the line (a loop). Fails with the released check removed.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    await rig.busy("/model a")
    await rig.busy("/model b")
    rig.gate.set()
    await rig.settle(expect=3)
    await _quiet(rig)
    assert rig.timeline == ["first", ("model", "a", False), ("model", "b", False)]
    assert _pending(rig) == [] and "switched a" in rig.adapter.sent and "switched b" in rig.adapter.sent


@pytest.mark.asyncio
async def test_three_pending_across_three_hand_offs_with_a_message_in_between(monkeypatch, tmp_path):
    # A person's message arriving while the first setting runs lands where main puts it (the slot):
    # it runs at that setting's hand-off, before the next setting; nothing is lost or doubled.
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    for text in ("/model a", "/reasoning high", "/fast on"):
        await rig.busy(text)
    real_model = rig.runner._handle_model_command

    async def model(event):
        await rig.adapter.handle_message(_msg("hello"))   # typed while /model a is being handled
        return await real_model(event)

    rig.runner._handle_model_command = model
    rig.gate.set()
    await rig.settle(expect=5)
    await _quiet(rig, 0.5)
    assert rig.timeline == ["first", ("model", "a", False), "hello", ("reasoning", "high", False),
                            ("fast", "on", False)], rig.timeline
    assert rig.max_live == 1 and _pending(rig) == []


# ------------------------------------------------------------------ quick commands typed mid-turn (t_5270f642)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
async def test_a_quick_command_typed_mid_turn_runs_once_as_a_command_and_the_model_never_reads_it(
        monkeypatch, tmp_path, mode):
    """It was queued or steered in as text: the model read it and nothing ran it. In a slot of the queue it would take
    a later photo with it, or strand what waits behind it."""
    rig = _Rig(monkeypatch, tmp_path)
    ran = tmp_path / "ran"
    rig.runner.config.quick_commands = {"q1": {"type": "exec", "command": f"echo x >> {ran}; echo did it"}}
    rig.runner._busy_input_mode = mode
    rig.adapter.set_busy_session_handler(rig.runner._handle_active_session_busy_message)
    await rig.start_first_turn()
    await rig.adapter.handle_message(_msg("/q1"))
    assert [e.text for e in _pending(rig)] == ["/q1"] and not rig.gate.is_set()
    assert _t("gateway.busy.command_deferred", command="q1") in rig.adapter.sent
    await rig.busy("/queue a")
    await rig.busy("/queue b")
    rig.gate.set()
    await rig.settle(expect=3)
    await _quiet(rig, 0.5)
    assert rig.timeline == ["first", "a", "b"] and ran.read_text() == "x\n"
    assert "did it" in rig.adapter.sent and _pending(rig) == [] and _queues_empty(rig)


# ------------------------------------------------------------ quick commands typed mid-turn, the rest (t_41c4d142)


def _quick(rig, tmp_path, **more):
    """``/q1`` writes a line to the returned file each time it runs."""
    ran = tmp_path / "ran"
    rig.runner.config.quick_commands = {"q1": {"type": "exec", "command": f"echo x >> {ran}; echo did it"}, **more}
    rig.adapter.set_busy_session_handler(rig.runner._handle_active_session_busy_message)
    return ran


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["interrupt", "queue", "steer"])
@pytest.mark.parametrize("target", ["/stop", "stop"])
async def test_an_alias_of_stop_typed_mid_turn_stops_the_turn(monkeypatch, tmp_path, mode, target):
    rig = _Rig(monkeypatch, tmp_path)
    _quick(rig, tmp_path, halt={"type": "alias", "target": target})
    rig.runner._busy_input_mode = mode
    await rig.start_first_turn()
    await rig.adapter.handle_message(_msg("/halt"))
    assert rig.gate.is_set() and _pending(rig) == []     # the stub's stop opens the gate; nothing waits for the end
    assert _t("gateway.busy.command_deferred", command="halt") not in rig.adapter.sent
    await rig.settle(expect=1)
    assert rig.timeline == ["first"] and KEY not in rig.adapter._active_sessions


@pytest.mark.asyncio
async def test_an_alias_of_stop_stops_a_turn_that_no_adapter_task_runs(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    _quick(rig, tmp_path, halt={"type": "alias", "target": "/stop"})
    rig.runner._session_state(KEY).turn.agent = object()
    await rig.runner._handle_message(_msg("/halt"))
    assert rig.gate.is_set() and _pending(rig) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["/compress", "/model fable", "/some-skill", "/q1", ""])
async def test_an_alias_of_what_cannot_run_mid_turn_still_waits(monkeypatch, tmp_path, target):
    """Its built-in would be refused ("wait for the response"), and a skill or a shell command is no busy command."""
    rig = _Rig(monkeypatch, tmp_path)
    _quick(rig, tmp_path, later={"type": "alias", "target": target})
    await rig.start_first_turn()
    await rig.adapter.handle_message(_msg("/later x"))
    assert [e.text for e in _pending(rig)] == ["/later x"] and not rig.gate.is_set()
    _pending(rig).clear()
    rig.gate.set()
    await rig.settle(expect=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [1, 3])
async def test_a_kept_command_runs_after_the_messages_a_turn_without_an_adapter_task_left_waiting(
        monkeypatch, tmp_path, waiting):
    """The slot's release started the kept line at once: the command ran ahead of the queue it was told to wait for."""
    rig = _Rig(monkeypatch, tmp_path)
    ran = _quick(rig, tmp_path)
    runner, real = rig.runner, rig.runner._hm_run_exec_quick_command

    async def noted(*args, **kw):
        rig.timeline.append("q1")
        return await real(*args, **kw)

    runner._hm_run_exec_quick_command = noted
    state = runner._session_state(KEY)
    state.turn.agent = object()
    assert await runner._handle_message(_msg("/q1")) == _t("gateway.busy.command_deferred", command="q1")
    texts = ["a", "b", "c"][:waiting]
    for text in texts:
        runner._queue_or_replace_pending_event(KEY, _msg(text))
    runner._release_running_agent_state(KEY)
    await rig.settle(expect=waiting + 1)
    await _quiet(rig, 0.5)
    assert rig.timeline == [*texts, "q1"] and ran.read_text() == "x\n"
    assert rig.max_live == 1 and _pending(rig) == [] and _queues_empty(rig)


# ------------------------------------------------------------ aliases by their words, the queue's order (t_72469414)


@pytest.mark.asyncio
@pytest.mark.parametrize("target, typed, waits", [
    ("/goal finish the report", "/track", True), ("/goal", "/track finish the report", True),
    ("/loop 5m check the build", "/track", True), ("/goal", "/track status", False), ("/goal pause", "/track", False),
    ("/loop", "/track stop", False)])
async def test_an_alias_of_goal_or_loop_waits_unless_its_words_act_mid_turn(monkeypatch, tmp_path, target, typed, waits):
    """New goal text is refused while a turn runs: the alias became /goal by its name alone and was refused."""
    rig = _Rig(monkeypatch, tmp_path)
    _quick(rig, tmp_path, track={"type": "alias", "target": target})
    acted = []

    async def act(event):
        acted.append(event.text)
        return "acted"

    rig.runner._handle_goal_command = rig.runner._handle_loop_command = act
    await rig.start_first_turn()
    await rig.adapter.handle_message(_msg(typed))
    kept = [e.text for e in _pending(rig)]
    _pending(rig).clear()
    rig.gate.set()
    await rig.settle(expect=1)
    assert (kept, len(acted)) == (([typed], 0) if waits else ([], 1)), rig.adapter.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [5, ["/stop"], {"a": 1}])
async def test_an_alias_whose_target_is_not_text_is_no_alias(monkeypatch, tmp_path, target):
    """It raised in the adapter's guard; at the idle moment the person is told that it has no target."""
    rig = _Rig(monkeypatch, tmp_path)
    _quick(rig, tmp_path, bad={"type": "alias", "target": target})
    await rig.start_first_turn()
    await rig.adapter.handle_message(_msg("/bad"))
    assert [e.text for e in _pending(rig)] == ["/bad"]
    rig.gate.set()
    await async_wait_until(lambda: _t("gateway.quick_command.no_target", command="bad") in rig.adapter.sent,
                           timeout=HANG, what="the reply")
    await rig.settle(expect=1)


def _internal(text, **kw):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), internal=True, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot, overflow, order", [
    (None, ["B", "C"], ["B", "C"]), (None, ["B", "C", "D"], ["B", "C", "D"]), ("wake", ["B"], ["B", "wake"]),
    ("wake", ["wake 2", "B", "C"], ["B", "C", "wake", "wake 2"])])
async def test_after_a_turn_without_an_adapter_task_the_queue_runs_as_at_any_turn_end(
        monkeypatch, tmp_path, slot, overflow, order):
    """A person before the gateway's own wakes, and people in the order they wrote, also with an empty slot: the
    orphan rescue ran C ahead of B. The kept command is last."""
    rig = _Rig(monkeypatch, tmp_path)
    ran = _quick(rig, tmp_path)
    runner = rig.runner
    state = runner._session_state(KEY)
    state.turn.agent = object()
    await runner._handle_message(_msg("/q1"))
    real = runner._hm_run_exec_quick_command

    async def noted(*args, **kw):
        rig.timeline.append("q1")
        return await real(*args, **kw)

    runner._hm_run_exec_quick_command = noted
    events = [_internal(text) if text.startswith("wake") else _msg(text) for text in overflow]
    state.conversation.queued_events.extend(events)
    if slot:
        rig.adapter._pending_messages[KEY] = _internal(slot)
    runner._release_running_agent_state(KEY)
    await rig.settle(expect=len(order) + 1)
    await _quiet(rig, 0.5)
    assert rig.timeline == [*order, "q1"] and ran.read_text() == "x\n"
    assert rig.max_live == 1 and _pending(rig) == [] and _queues_empty(rig)


@pytest.mark.asyncio
async def test_after_a_turn_without_an_adapter_task_old_wakes_run_as_one_digest(monkeypatch, tmp_path):
    from gateway.wake_kind import KANBAN
    rig = _Rig(monkeypatch, tmp_path)
    ran = _quick(rig, tmp_path)
    monkeypatch.setattr("gateway.wake_queue_fold.read_fold_after", lambda: 60)
    state = rig.runner._session_state(KEY)
    state.turn.agent = object()
    await rig.runner._handle_message(_msg("/q1"))
    old = datetime.now() - timedelta(minutes=5)
    state.conversation.queued_events.extend(_internal(f"wake {n}", wake_kind=KANBAN, timestamp=old) for n in range(3))
    rig.runner._release_running_agent_state(KEY)
    await async_wait_until(ran.exists, timeout=HANG, what="the kept command")
    await rig.settle(expect=1)
    assert len(rig.timeline) == 1 and "[wake digest]" in rig.timeline[0], rig.timeline
