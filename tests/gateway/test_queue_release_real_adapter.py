"""End-to-end /queue release through the REAL adapter door and REAL turns (spec I9/I14, Momus p3 B4').

A real ``BasePlatformAdapter`` subclass (real guards, slot, drains, session tasks) feeds a thin
message handler that does what ``GatewayRunner._handle_message`` does at its core for these cases:
/queue → the real ``_busy_queue_command`` / ``_hm_cmd_queue``; /stop → the real
``_busy_stop_command``; anything else → a fresh run generation + the real ``_run_agent`` with a stub
agent. The runner's ``_interrupt_and_clear_session`` is stubbed to its queue-relevant effects (bump
the generation, then ``hold_user_items`` — the exact order the real function now uses) plus releasing
the blocked turn. Each case must run a → b → c exactly once, one turn at a time, with NO further
inbound message needed to trigger dispatch.
"""

import asyncio
import importlib
import sys
import threading
import time
import types
from types import SimpleNamespace

import pytest

from gateway import queue_mgmt as qm
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent, MessageType, SendResult
from gateway.session import SessionSource, build_session_key


class _Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.TELEGRAM)
        self.sent = []
        self.block_text, self.send_entered, self.send_gate = None, None, None   # hold one final send

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        if self.block_text and self.block_text in str(content):
            self.send_entered.set()
            await self.send_gate.wait()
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
    return SessionSource(platform=Platform.TELEGRAM, chat_id="314", chat_type="dm", user_id="u1")


KEY = build_session_key(_source())
_WAIT_S = 45  # a deadline, not a delay: only a lost turn waits this long; a loaded host needs more than 5 s


def _msg(text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id=text)


class _Rig:
    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_TOOL_PROGRESS_MODE", "off")
        fake_dotenv = types.ModuleType("dotenv")
        fake_dotenv.load_dotenv = lambda *a, **k: None
        monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)
        self.calls, self.live, self.max_live = [], 0, 0
        self.lock = threading.Lock()
        self.block_first = threading.Event()
        self.first_started = threading.Event()
        self.gates = {"first": self.block_first}   # message -> turn blocks until /stop sets it
        self.pause_on_stop = False                  # opt-in: model the real /stop's automatic pause
        self.truncated = set()                      # messages whose turn ends partial (truncated reply)
        self.gate_completes = set()                 # gated messages that end completed, not interrupted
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
                    rig.calls.append(message)
                try:
                    if message in rig.gates:
                        rig.first_started.set()
                        rig.gates[message].wait(_WAIT_S)
                        if message in rig.gate_completes:
                            return {"final_response": f"answer {message}", "messages": [], "api_calls": 1,
                                    "completed": True}
                        return {"final_response": "", "messages": [], "api_calls": 1, "interrupted": True}
                    if message in rig.truncated:   # the result the 4x finish_reason="length" path ends with
                        from agent.turn_truncation import partial_result
                        return partial_result([], 5, f"partial {message}",
                                              "Response remained truncated after 4 continuation attempts")
                    return {"final_response": f"answer {message}", "messages": [], "api_calls": 1, "completed": True}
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
        runner._session_run_generation = {}
        runner.hooks = SimpleNamespace(loaded_hooks=False)
        runner.config = SimpleNamespace(thread_sessions_per_user=False, group_sessions_per_user=False,
                                        stt_enabled=False)
        runner._delivery_adapter_for = lambda source: adapter
        runner._queue_release_mode = "per_item"

        async def interrupt_and_clear(key, source, *, interrupt_reason, invalidation_reason,
                                      release_running_state=True):
            runner._invalidate_session_run_generation(key, reason=invalidation_reason)
            if rig.pause_on_stop and invalidation_reason == "stop_command":  # as the real /stop does
                runner._session_state(key).conversation.automatic_turns_paused = True
            qm.hold_user_items(runner, key, adapter)            # same order as the real function
            for gate in rig.gates.values():
                gate.set()

        runner._interrupt_and_clear_session = interrupt_and_clear
        runner.session_store = SimpleNamespace(            # the /stop marker the resume gate clears
            _entries={}, lookup_by_session_key=lambda key: None,
            snapshot_stop_targets=lambda *_a, **_k: [],   # no durable recovery marker here
            clear_user_stopped=lambda key, generation=None: True)
        self.runner = runner
        self.turn_running = 0

        async def handler(event):
            text = event.text or ""
            if text.startswith("/queue"):
                if self.turn_running:
                    return await runner._busy_queue_command(event, KEY, _source())
                handled, reply = await runner._hm_cmd_queue(event, _source(), KEY)
                if handled:
                    return reply
                text = event.text
            if text.startswith("/stop"):
                reply = await runner._busy_stop_command(event, KEY, _source())
                return getattr(reply, "text", None) or str(reply)
            # The real _handle_message runs the FIFO orphan rescue right before claiming the turn;
            # thread it here so a release's item 2 (in overflow by design) is not misread as an
            # orphan and run ahead of item 1 (live E2E 2026-10-13 01:45: c ran before b).
            event, _src, _internal = runner._hm_rescue_orphaned_fifo(event, _source(), False, KEY)
            if await qm.gate_stopped_event(runner, KEY, event, adapter):   # the real stopped-session gate
                return None
            text = event.text or ""
            generation = runner._begin_turn_run_generation(KEY)   # as _handle_message does
            self.turn_running += 1
            try:
                await runner._run_agent(message=text, context_prompt="", history=[], source=_source(),
                                        session_id="sess-i14", session_key=KEY, run_generation=generation)
            finally:
                self.turn_running -= 1
            return None

        adapter.set_message_handler(handler)

    async def start_first_turn(self):
        self.adapter._start_session_processing(_msg("first"), KEY)
        deadline = time.monotonic() + _WAIT_S
        while time.monotonic() < deadline:
            if self.first_started.is_set():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("first turn never started")

    async def settle(self, expect):
        deadline = time.monotonic() + _WAIT_S
        while time.monotonic() < deadline:
            if len(self.calls) >= expect and not any(
                    not t.done() for t in list(self.adapter._session_tasks.values())):
                return
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_busy_queue_run_releases_each_item_once_in_order(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b", "/queue c"):
        await rig.adapter.handle_message(_msg(text))
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=4)
    assert rig.calls == ["first", "a", "b", "c"]
    assert rig.max_live == 1
    assert any("releasing 3 queued" in s for s in rig.adapter.sent), rig.adapter.sent


@pytest.mark.asyncio
async def test_idle_queue_run_releases_held_items_without_another_message(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    assert qm.rewrite_active(rig.runner, KEY, rig.adapter, [_msg("a"), _msg("b"), _msg("c")])
    qm.hold_user_items(rig.runner, KEY, rig.adapter)                        # state after a /stop
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=3)
    assert rig.calls == ["a", "b", "c"]
    assert rig.max_live == 1
    assert rig.runner._session_state(KEY).conversation.held_queue == []


@pytest.mark.asyncio
async def test_knob_on_stop_releases_each_item_once_in_order(monkeypatch, tmp_path):
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._stop_releases_queue = True
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b", "/queue c"):
        await rig.adapter.handle_message(_msg(text))
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=4)
    assert rig.calls == ["first", "a", "b", "c"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_default_stop_holds_and_nothing_runs(monkeypatch, tmp_path):
    """D12 end to end: after /stop's tail and the stopped turn's unwind, nothing has run."""
    rig = _Rig(monkeypatch, tmp_path)
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b"):
        await rig.adapter.handle_message(_msg(text))
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["first"]
    assert [e.text for e in rig.runner._session_state(KEY).conversation.held_queue] == ["a", "b"]
    assert any("2 queued prompt(s) held" in s for s in rig.adapter.sent), rig.adapter.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, expected", [("per_item", ["first", "ping", "a", "b", "c"]),
                                            ("merged", ["first", "ping", "a\n\nb\n\nc"])])
async def test_plain_message_after_stop_releases_held_items_when_it_completes(monkeypatch, tmp_path, caplog,
                                                                             mode, expected):
    """D5 (Ace 2026-11-26, Discord 1575714860740907081): after /stop a plain message runs as its own
    turn; when it completes, the held a, b, c run next, oldest first, one turn at a time."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    rig.runner._queue_release_mode = mode
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b", "/queue c"):
        await rig.adapter.handle_message(_msg(text))
    with caplog.at_level("INFO", logger="gateway.queue_mgmt"):
        await rig.adapter.handle_message(_msg("/stop"))
        await rig.settle(expect=1)
        assert rig.calls == ["first"]
        await rig.adapter.handle_message(_msg("ping"))
        await rig.settle(expect=len(expected))
        await asyncio.sleep(0.3)
    assert rig.calls == expected
    assert rig.max_live == 1
    assert rig.runner._session_state(KEY).conversation.held_queue == []
    assert "trigger=turn_end" in caplog.text
    assert caplog.text.count("queue_mgmt item op=hold ") == 3 and "msg_id=/queue c kind=user" in caplog.text


@pytest.mark.asyncio
async def test_stopped_second_turn_releases_nothing_and_the_next_one_does(monkeypatch, tmp_path):
    """D5: a turn that is itself stopped releases nothing; the next completed turn releases."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b"):
        await rig.adapter.handle_message(_msg(text))
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=1)
    rig.gates["ping"] = threading.Event()
    rig.first_started.clear()
    await rig.adapter.handle_message(_msg("ping"))
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        if rig.first_started.is_set():
            break
        await asyncio.sleep(0.01)
    await rig.adapter.handle_message(_msg("/stop"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.3)
    assert rig.calls == ["first", "ping"]
    assert [e.text for e in rig.runner._session_state(KEY).conversation.held_queue] == ["a", "b"]
    await rig.adapter.handle_message(_msg("pong"))
    await rig.settle(expect=5)
    assert rig.calls == ["first", "ping", "pong", "a", "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_truncated_reply_releases_nothing_and_the_next_complete_turn_does(monkeypatch, tmp_path):
    """Prism bc69cb1f1b99: a turn that ends completed=False, partial=True (reply still truncated after
    four finish_reason="length" continuations) is not a completed turn; held items wait for the next."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.truncated.add("long")
    rig.runner._session_state(KEY).conversation.held_queue.extend([_msg("a"), _msg("b")])
    await rig.adapter.handle_message(_msg("long"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["long"]
    assert [e.text for e in rig.runner._session_state(KEY).conversation.held_queue] == ["a", "b"]
    await rig.adapter.handle_message(_msg("pong"))
    await rig.settle(expect=4)
    assert rig.calls == ["long", "pong", "a", "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_restored_held_items_release_after_the_first_completed_turn(monkeypatch, tmp_path):
    """D22 + D5: items restored HELD after a restart (no /stop in this process) release when the
    first turn completes."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._session_state(KEY).conversation.held_queue.extend([_msg("a"), _msg("b")])
    await rig.adapter.handle_message(_msg("ping"))
    await rig.settle(expect=3)
    assert rig.calls == ["ping", "a", "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_busy_queue_run_dispatches_when_interrupted_turn_exits_mid_interrupt(monkeypatch, tmp_path):
    """Prism af8c050c090f: the real interrupt awaits (platform typing RPC) after holding the queue. If
    the stopped turn unwinds during that await, its drains find nothing and it releases the guard;
    the released items must still run without another inbound message."""
    rig = _Rig(monkeypatch, tmp_path)
    runner, adapter = rig.runner, rig.adapter

    async def interrupt_and_clear(key, source, *, interrupt_reason, invalidation_reason,
                                  release_running_state=True):
        runner._invalidate_session_run_generation(key, reason=invalidation_reason)
        qm.hold_user_items(runner, key, adapter)
        rig.block_first.set()
        deadline = time.monotonic() + _WAIT_S
        while time.monotonic() < deadline:                         # suspended in e.g. Signal's sendTyping RPC
            if KEY not in adapter._active_sessions:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("interrupted turn never released the guard")

    runner._interrupt_and_clear_session = interrupt_and_clear
    await rig.start_first_turn()
    for text in ("/queue a", "/queue b"):
        await rig.adapter.handle_message(_msg(text))
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=3)
    assert rig.calls == ["first", "a", "b"]
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_merged_mode_releases_all_held_items_as_one_turn(monkeypatch, tmp_path):
    """Follow-up D3: display.queue_release_mode=merged -> ONE agent call carrying a, b, c in order."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = "merged"
    assert qm.rewrite_active(rig.runner, KEY, rig.adapter, [_msg("a"), _msg("b"), _msg("c")])
    qm.hold_user_items(rig.runner, KEY, rig.adapter)
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["a\n\nb\n\nc"]
    assert any("Released 3" in s for s in rig.adapter.sent), rig.adapter.sent


@pytest.mark.asyncio
async def test_merged_mode_keeps_system_wake_as_its_own_turn_after_the_people(monkeypatch, tmp_path):
    """The wake keeps its own turn. Since t_1eb0a176 (owner's ruling R1, Apollo's ruling on the held
    release) it runs AFTER the released person prompts; it used to run first."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = "merged"
    rig.runner._is_goal_continuation_event = lambda e: False
    wake = _msg("[wake] batch done")
    wake.internal = True
    assert qm.rewrite_active(rig.runner, KEY, rig.adapter, [_msg("a"), _msg("b")])
    qm.hold_user_items(rig.runner, KEY, rig.adapter)
    rig.runner._session_state(KEY).conversation.queued_events.append(wake)
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=2)
    assert rig.calls == ["a\n\nb", "[wake] batch done"]


@pytest.mark.asyncio
async def test_stop_during_reply_send_puts_released_batch_back_into_held(monkeypatch, tmp_path, caplog):
    """Prism 50373862d991 / Apollo rulings on PR 573: held=[a, b] merged; `ping` completes and
    releases them; /stop lands while ping's reply is still sending. The merged event goes back to
    held as ONE item; `/queue edit 1 X` edits it and the next completed turn runs X once."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    rig.runner._queue_release_mode = "merged"
    rig.runner._session_state(KEY).conversation.held_queue.extend([_msg("a"), _msg("b")])
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await rig.adapter.handle_message(_msg("ping"))
    await _wait(rig.adapter.send_entered)
    with caplog.at_level("INFO", logger="gateway.queue_mgmt"):
        await rig.adapter.handle_message(_msg("/stop"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["a\n\nb"]
    assert any("1 queued prompt(s) held" in s for s in rig.adapter.sent), rig.adapter.sent
    assert "from=inflight" in caplog.text and caplog.text.count("queue_mgmt item op=hold ") == 1
    rig.adapter.block_text = None
    await rig.adapter.handle_message(_msg("/queue edit 1 X"))
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert _held(rig) == ["X"], rig.adapter.sent[-1:]
    await rig.adapter.handle_message(_msg("pong"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping", "pong", "X"]
    assert _held(rig) == []
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_stop_during_reply_send_puts_ordinary_queued_prompt_into_held(monkeypatch, tmp_path):
    """Same window on main, nothing held: `/queue z` during ping; /stop during ping's reply send."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue z"))
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await rig.adapter.handle_message(_msg("/stop"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert [e.text for e in rig.runner._session_state(KEY).conversation.held_queue] == ["z"]
    assert any("1 queued prompt(s) held" in s for s in rig.adapter.sent), rig.adapter.sent
    rig.adapter.block_text = None
    await rig.adapter.handle_message(_msg("pong"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping", "pong", "z"]
    assert rig.max_live == 1


async def _wait(flag):
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        if flag.is_set():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never set")


def _block_drain_on(monkeypatch, text, *, swallow_cancel=True):
    """Hold the drain's ``drop_stale`` await for ``text`` (after the pop, before the follow-up claims
    it). ``swallow_cancel`` keeps the task alive through a cancel: the claim then runs uncancelled."""
    import gateway.kanban_wake_freshness as kwf
    entered, gate, real = asyncio.Event(), asyncio.Event(), kwf.drop_stale

    async def drop_stale(event):
        if (getattr(event, "text", "") or "") == text and not gate.is_set():
            entered.task = asyncio.current_task()
            entered.set()
            while not gate.is_set():
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    if not swallow_cancel:
                        raise
        return await real(event)

    monkeypatch.setattr(kwf, "drop_stale", drop_stale)
    return entered, gate


async def _queue_a_then_block_drain(rig, monkeypatch):
    rig.pause_on_stop = True
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    entered, gate = _block_drain_on(monkeypatch, "a")
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue a"))
    rig.gates["ping"].set()
    await _wait(entered)
    await rig.adapter.handle_message(_msg("/stop"))
    return gate, entered.task


def _held(rig):
    return [e.text for e in rig.runner._session_state(KEY).conversation.held_queue]


async def _wait_stopped_task(task, timeout=10.0):
    """Wait for the drain task /stop left running (the rig swallows its cancel), not a fixed sleep."""
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        raise AssertionError(f"stopped drain task still running after {timeout}s")


@pytest.mark.asyncio
async def test_stop_while_drain_awaits_after_pop_holds_once_and_never_runs(monkeypatch, tmp_path):
    """Apollo send-back on fa32b6eb (1): /stop reclaims `a` while the drain still awaits; the drain's
    return must not re-mark it, so the uncancelled chain never runs it and held is exactly [a]."""
    rig = _Rig(monkeypatch, tmp_path)
    gate, task = await _queue_a_then_block_drain(rig, monkeypatch)
    gate.set()
    await rig.settle(expect=1)
    await _wait_stopped_task(task)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["a"]
    state = rig.runner._session_state(KEY).conversation
    assert state.inflight_followup is None   # the reclaim cleared the mark: the old chain cannot claim it
    # (3) a later completed turn releases `a` and it runs exactly once.
    await rig.adapter.handle_message(_msg("pong"))
    await rig.settle(expect=3)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping", "pong", "a"]
    assert _held(rig) == []
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_stop_while_drain_awaits_then_cancel_after_drain_holds_once(monkeypatch, tmp_path):
    """(2) Same, the task is cancelled as the drain returns: the finally reclaim must not insert `a` a
    second time. The stopped drain hands out nothing (#126167), so no follow-up lane sends the reply."""
    rig = _Rig(monkeypatch, tmp_path)
    gate, task = await _queue_a_then_block_drain(rig, monkeypatch)
    gate.set()
    await asyncio.sleep(0)
    task.cancel()
    await rig.settle(expect=1)
    await _wait_stopped_task(task)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["a"]


@pytest.mark.asyncio
async def test_busy_queue_run_during_first_reply_send_runs_each_item_once(monkeypatch, tmp_path):
    """(4) /queue run while ping's reply is being sent after the drain popped `a`."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    for text in ("/queue a", "/queue b"):
        await rig.adapter.handle_message(_msg(text))
    rig.gates["ping"].set()
    await _wait(rig.adapter.send_entered)
    await rig.adapter.handle_message(_msg("/queue run"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=3)
    await asyncio.sleep(0.5)
    assert rig.calls == ["ping", "a", "b"]
    assert _held(rig) == []
    assert rig.max_live == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,cap", [("merged", None), ("per_item", None), ("merged", 0)])
async def test_reclaimed_item_released_again_with_a_later_prompt_runs(monkeypatch, tmp_path, mode, cap):
    """Apollo send-back on 54715102: `a` is reclaimed into held; a later completed turn releases it
    together with `/queue b` and the batch runs once. cap=0: the claimed batch is popped at the
    recursion cap, put back in the slot once, and runs once."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = mode
    gate, task = await _queue_a_then_block_drain(rig, monkeypatch)
    gate.set()
    await rig.settle(expect=1)
    await _wait_stopped_task(task)
    assert _held(rig) == ["a"]
    if cap is not None:
        rig.runner._MAX_INTERRUPT_DEPTH = cap
    rig.gates["pong"] = threading.Event()
    rig.gate_completes.add("pong")
    rig.first_started.clear()
    await rig.adapter.handle_message(_msg("pong"))
    await _wait(rig.first_started)
    await rig.adapter.handle_message(_msg("/queue b"))
    rig.gates["pong"].set()
    await rig.settle(expect=3)
    await asyncio.sleep(0.5)
    expected = ["ping", "pong", "a\n\nb"] if mode == "merged" else ["ping", "pong", "a", "b"]
    assert rig.calls == expected
    assert _held(rig) == []
    assert rig.max_live == 1


@pytest.mark.asyncio
async def test_reclaimed_event_at_the_recursion_cap_is_not_put_back(monkeypatch, tmp_path):
    """Recursion cap: /stop reclaims `a` while the drain awaits after the pop; the cap branch must
    not put the reclaimed event back in the slot (it is in held already)."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._MAX_INTERRUPT_DEPTH = 0
    gate, task = await _queue_a_then_block_drain(rig, monkeypatch)
    gate.set()
    await rig.settle(expect=1)
    await _wait_stopped_task(task)
    assert rig.calls == ["ping"]
    assert _held(rig) == ["a"]
    assert rig.adapter._pending_messages.get(KEY) is None


def _voice_rig(monkeypatch, tmp_path):
    """ping runs; a queued voice note waits in the slot. STT and the post-stop hand-off are the
    runner's own seams (``_enrich_message_with_transcription``, ``_hand_off_voice_after_stop``)."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.pause_on_stop = True
    rig.gates = {"ping": threading.Event()}
    rig.gate_completes.add("ping")
    rig.stt_entered, rig.stt_gate, rig.handoffs = asyncio.Event(), asyncio.Event(), []

    async def enrich(text, audio_paths, *, notes_out=None, clip_memo=None):
        rig.stt_entered.set()
        await rig.stt_gate.wait()
        return "voice words", ["voice words"]

    async def hand_off(event, *args, **kwargs):
        rig.handoffs.append(event)

    rig.runner._enrich_message_with_transcription = enrich
    rig.runner._hand_off_voice_after_stop = hand_off
    rig.voice = MessageEvent(text="", message_type=MessageType.VOICE, source=_source(), message_id="v1",
                             media_urls=["/cache/audio/v1.ogg"], media_types=["audio/ogg"])
    return rig


async def _start_ping_with_queued_voice(rig):
    rig.adapter._start_session_processing(_msg("ping"), KEY)
    await _wait(rig.first_started)
    rig.adapter._pending_messages[KEY] = rig.voice
    rig.gates["ping"].set()


@pytest.mark.asyncio
async def test_stop_during_queued_voice_stt_hands_off_once_and_holds_nothing(monkeypatch, tmp_path):
    """Apollo read of PR 573 at 036bbae1 (1): /stop while the drain's STT of a queued voice note is
    blocked. The STT hand-off owns it: one hand-off, held empty, nothing runs."""
    rig = _voice_rig(monkeypatch, tmp_path)
    await _start_ping_with_queued_voice(rig)
    await _wait(rig.stt_entered)
    await rig.adapter.handle_message(_msg("/stop"))
    rig.stt_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    assert _held(rig) == []
    assert rig.handoffs == [rig.voice]
    assert rig.runner._session_state(KEY).conversation.inflight_followup is None


@pytest.mark.asyncio
async def test_stop_after_queued_voice_stt_during_reply_send_holds_it_once(monkeypatch, tmp_path):
    """(2) STT finished, /stop during ping's reply send: the mark owns it again, so held is exactly
    the voice note once and the STT hand-off never ran."""
    rig = _voice_rig(monkeypatch, tmp_path)
    rig.stt_gate.set()
    rig.adapter.block_text, rig.adapter.send_entered = "answer ping", asyncio.Event()
    rig.adapter.send_gate = asyncio.Event()
    await _start_ping_with_queued_voice(rig)
    await _wait(rig.adapter.send_entered)
    await rig.adapter.handle_message(_msg("/stop"))
    rig.adapter.send_gate.set()
    await rig.settle(expect=1)
    await asyncio.sleep(0.3)
    assert rig.calls == ["ping"]
    held = rig.runner._session_state(KEY).conversation.held_queue
    assert len(held) == 1 and held[0] is rig.voice
    assert rig.handoffs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["per_item", "merged"])
async def test_held_wakes_release_as_one_digest_turn_after_the_user(monkeypatch, tmp_path, mode):
    """Operator 2026-12-07 19:53 (t_fae510f4): `release trigger=turn_end` released 33 held items (1 user,
    32 system) and the 32 wakes ran as 32 turns after the owner's one. Held wakes released together are
    ONE [wake digest] turn behind the user's prompt, one line per card (deduped)."""
    rig = _Rig(monkeypatch, tmp_path)
    rig.runner._queue_release_mode = mode
    rig.runner._is_goal_continuation_event = lambda e: False
    cards = [f"t_{i:08x}" for i in range(31)] + ["t_00000000"]     # 32 wakes, 31 cards (one twice)
    wakes = []
    for n, card in enumerate(cards):
        w = _msg(f"[kanban] {card} notice {n}")
        w.internal, w.wake_kind, w.metadata = True, "kanban", {"card_id": card, "wake_sub": "handback"}
        wakes.append(w)
    held = rig.runner._session_state(KEY).conversation.held_queue
    held.extend([_msg("a")] + wakes)
    await rig.adapter.handle_message(_msg("/queue run"))
    await rig.settle(expect=2)
    await asyncio.sleep(0.3)
    assert len(rig.calls) == 2, rig.calls
    assert rig.calls[0] == "a"
    digest = rig.calls[1]
    assert digest.startswith("[wake digest] 31 more cards need you: "), digest
    assert all(digest.count(f"- {c} (") == 1 for c in set(cards))
    assert "- t_00000000 (handback, handback): [kanban] t_00000000 notice 31" in digest
