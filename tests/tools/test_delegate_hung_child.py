"""Hung-child detection keys on PROGRESS, not liveness (Argus QA t_86717544 F2).

A child blocked inside one API call (non-streaming wait ticker, streaming
wait ticker / keepalive ping) or inside one tool call (tool-activity
heartbeat, ``touch_activity_if_due``) keeps ``last_activity_ts`` fresh
forever. Those ticks prove the process is alive; they are not progress. The
hung-child verdict reads ``last_progress_event_ts`` instead, and the ceiling
(``delegation.hung_child_seconds``) applies with ``child_timeout_seconds: 0``.

Real imports against a temp fleet home. The children run the REAL
``AIAgent._touch_activity`` / ``get_activity_summary`` and, for the tool
shape, the real tool heartbeat + activity-callback helpers; only the blocking
call itself is a stub.
"""
from __future__ import annotations

import threading
import time
import uuid
import weakref
from types import SimpleNamespace

import pytest


@pytest.fixture
def fleet_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("DELEGATION_CHILD_TIMEOUT_SECONDS", raising=False)
    return home


@pytest.fixture(autouse=True)
def _clean_registry():
    from agent.subagents import spawn as delegate_tool

    def _clear():
        with delegate_tool._active_subagents_lock:
            delegate_tool._active_subagents.clear()
        with delegate_tool._late_results_lock:
            delegate_tool._late_results.clear()

    _clear()
    yield
    _clear()


class _Pool:
    def __init__(self):
        self.released = []

    def acquire_lease(self):
        return "cred-1"

    def current(self):
        return None

    def release_lease(self, cred_id):
        self.released.append(cred_id)


def _real_agent_cls():
    from run_agent import AIAgent

    class _Child:
        """Stub agent whose activity clocks are the real AIAgent methods."""

        _touch_activity = AIAgent._touch_activity
        _persist_session_activity_if_due = AIAgent._persist_session_activity_if_due
        get_activity_summary = AIAgent.get_activity_summary

        def __init__(self, sid, parent=None, behavior=None, depth=1):
            self._subagent_id = sid
            self._parent_subagent_id = getattr(parent, "_subagent_id", None)
            self._delegate_parent_ref = weakref.ref(parent) if parent is not None else None
            self._delegate_depth = depth
            self._delegate_role = "leaf"
            self.model = "test/model"
            self.session_id = f"sess-{sid or 'root-' + uuid.uuid4().hex[:8]}"
            self._behavior = behavior
            self._current_tool = None
            self._api_call_count = 1
            self.max_iterations = 10
            self.iteration_budget = SimpleNamespace(used=1, max_total=10)
            now = time.time()
            self._last_activity_ts = now
            self._last_progress_ts = now
            self._last_progress_event_ts = now
            self._last_activity_desc = "init"
            self.interrupt_seen = threading.Event()
            self._pending_steer = None
            self.tool_progress_callback = None

        def hard_interrupt(self, message=None, **_kw):
            self.interrupt_seen.set()

        def steer(self, text):
            return False

        def _drain_pending_steer(self):
            return None

        def close(self):
            pass

        def run_conversation(self, user_message, task_id=None, stream_callback=None):
            return self._behavior(self)

    return _Child


TICK = 0.05
HUNG = 0.6
HANG_BOUND = 8.0  # a missing detector lets the hang run this long, then "complete"


def _blocked_api_nonstreaming(agent):
    """direct_api_call's mid-request ticker (progress=False)."""
    agent._touch_activity("starting API call #2")
    end = time.monotonic() + HANG_BOUND
    while time.monotonic() < end and not agent.interrupt_seen.is_set():
        agent._touch_activity("waiting for non-streaming API response", progress=False)
        time.sleep(TICK)
    return {"final_response": "late", "completed": True, "api_calls": 2}


def _blocked_api_streaming(agent):
    """Streaming wait ticker + keepalive ping, no content chunk ever arrives."""
    agent._touch_activity("waiting for provider response (streaming)")
    end = time.monotonic() + HANG_BOUND
    while time.monotonic() < end and not agent.interrupt_seen.is_set():
        agent._touch_activity("waiting for stream response (3s, no chunks yet)", heartbeat=True)
        agent._touch_activity("receiving stream response", heartbeat=True)  # ping
        agent._touch_activity("⏳ waiting on test/model", progress=False)  # _emit_wait_notice
        time.sleep(TICK)
    return {"final_response": "late", "completed": True, "api_calls": 2}


def _blocked_tool(agent):
    """One long tool call: real tool heartbeat thread + real activity callback."""
    from agent.tool_executor import _heartbeat_touch_fn, _run_tool_activity_heartbeat
    from terminal_backends.environment import set_activity_callback, touch_activity_if_due

    agent._current_tool = "terminal"
    agent._touch_activity("executing tool: terminal")
    stop = threading.Event()
    hb = threading.Thread(
        target=_run_tool_activity_heartbeat,
        args=(agent, stop, "tool running: terminal"),
        kwargs={"interval": TICK},
        daemon=True,
    )
    hb.start()
    set_activity_callback(_heartbeat_touch_fn(agent))
    state = {"last_touch": 0.0, "start": time.monotonic(), "interval": TICK}
    try:
        end = time.monotonic() + HANG_BOUND
        while time.monotonic() < end and not agent.interrupt_seen.is_set():
            touch_activity_if_due(state, "terminal command running")
            time.sleep(TICK / 2)
    finally:
        stop.set()
        set_activity_callback(None)
        agent._current_tool = None
    return {"final_response": "late", "completed": True, "api_calls": 1}


@pytest.mark.parametrize(
    "behavior",
    [_blocked_api_nonstreaming, _blocked_api_streaming, _blocked_tool],
    ids=["hangapi-nonstreaming", "hangapi-streaming", "hangtool"],
)
def test_blocked_child_is_reaped_at_hung_child_seconds_with_no_budget(
    fleet_home, monkeypatch, behavior
):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr(delegate_tool, "_get_hung_child_seconds", lambda: HUNG)
    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child("sa-0-blocked", parent=parent, behavior=behavior)
    pool = _Pool()
    child._credential_pool = pool

    t0 = time.monotonic()
    entry = delegate_tool._run_single_child(0, "blocked goal", child, parent)
    took = time.monotonic() - t0

    s = child.get_activity_summary()
    # Liveness kept flowing the whole time; progress stopped.
    assert time.time() - s["last_activity_ts"] < HUNG, s
    assert time.time() - s["last_progress_event_ts"] >= HUNG, s
    assert entry["status"] == "timeout", entry
    assert entry["timeout_phase"] == "no_progress", entry
    assert "hung_child_seconds" in entry["error"]
    assert child.interrupt_seen.is_set(), "blocked child was never stopped"
    assert pool.released == ["cred-1"]
    assert took < HANG_BOUND / 2, f"reaped only after {took:.1f}s"


def test_progressing_child_is_not_reaped(fleet_home, monkeypatch):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr(delegate_tool, "_get_hung_child_seconds", lambda: HUNG)

    def _streaming_tokens(agent):
        end = time.monotonic() + 4 * HUNG
        while time.monotonic() < end:
            agent._touch_activity("receiving stream response")
            time.sleep(TICK)
        return {"final_response": "done", "completed": True, "api_calls": 1}

    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child("sa-0-progress", parent=parent, behavior=_streaming_tokens)
    entry = delegate_tool._run_single_child(0, "progress goal", child, parent)
    assert entry["status"] == "completed", entry
    assert not child.interrupt_seen.is_set()


def test_wall_cap_still_applies_when_child_timeout_is_set(fleet_home, monkeypatch):
    """child_timeout>0: a child that keeps progressing is still stopped at the wall."""
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: 0.3)
    monkeypatch.setattr(delegate_tool, "_get_hung_child_seconds", lambda: 60.0)
    monkeypatch.setattr(delegate_tool, "_get_child_max_wall_seconds", lambda _c: 1.0)

    def _forever(agent):
        end = time.monotonic() + HANG_BOUND
        while time.monotonic() < end and not agent.interrupt_seen.is_set():
            agent._touch_activity("receiving stream response")
            time.sleep(TICK)
        return {"final_response": "", "completed": False, "api_calls": 1}

    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child("sa-0-forever", parent=parent, behavior=_forever)
    entry = delegate_tool._run_single_child(0, "forever goal", child, parent)
    assert entry["status"] == delegate_tool.TIMED_OUT_RUNNING, entry
    assert child.interrupt_seen.wait(HANG_BOUND / 2), "wall cap never stopped the child"


def test_heartbeat_ticks_are_liveness_not_progress_events():
    _Child = _real_agent_cls()
    a = _Child("sa-x")
    a._last_activity_ts = a._last_progress_ts = a._last_progress_event_ts = 0.0
    a._touch_activity("tool running: terminal", heartbeat=True)
    assert a._last_activity_ts > 0 and a._last_progress_ts > 0  # kanban: still progress
    assert a._last_progress_event_ts == 0.0
    a._touch_activity("waiting for non-streaming API response", progress=False)
    assert a._last_progress_event_ts == 0.0
    a._touch_activity("tool completed: terminal (1.0s)")
    assert a._last_progress_event_ts == a._last_activity_ts > 0
    assert a.get_activity_summary()["last_progress_event_ts"] == a._last_progress_event_ts


def test_tool_heartbeat_survives_agents_without_the_kwarg():
    from agent.tool_executor import _touch_heartbeat

    seen = []

    class _Old:
        def _touch_activity(self, desc):
            seen.append(desc)

    _touch_heartbeat(_Old(), "tick")
    assert seen == ["tick"]


@pytest.mark.parametrize(
    "cfg,want",
    [
        ({}, "default"),
        ({"child_timeout_seconds": 0}, "default"),
        ({"hung_child_seconds": 0}, None),
        ({"hung_child_seconds": -5}, None),
        ({"hung_child_seconds": 10}, "floor"),
        ({"hung_child_seconds": 1200}, 1200.0),
        ({"hung_child_seconds": "soon"}, "default"),
    ],
)
def test_hung_child_seconds_config(fleet_home, monkeypatch, cfg, want):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setattr("agent.subagents.config._load_config", lambda: cfg)
    got = delegate_tool._get_hung_child_seconds()
    expected = {
        "default": delegate_tool.DEFAULT_HUNG_CHILD_SECONDS,
        "floor": delegate_tool._CHILD_TIMEOUT_FLOOR_S,
    }.get(want, want)
    assert got == expected


class _Clock:
    """``spawn``'s ``time`` with a hand-moved ``monotonic``; it stands still until the child is stuck."""

    def __init__(self):
        self.now = 1000.0
        self.epoch = time.time() - self.now
        self.stuck = threading.Event()
        self.on_advance = lambda: None

    def monotonic(self):
        return self.now

    def time(self):
        return self.epoch + self.now

    def __getattr__(self, name):
        return getattr(time, name)


class _ClockedFuture:
    """A real turn future whose timed-out waits move the clock instead of taking that long."""

    def __init__(self, inner, clock):
        self._inner, self._clock = inner, clock

    def result(self, timeout=None):
        try:
            return self._inner.result(timeout=0.002)
        except TimeoutError:
            if self._clock.stuck.is_set():
                self._clock.now += timeout
                self._clock.on_advance()
            raise

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _stuck_before_first_call(agent):
    agent._touch_activity("starting new turn")
    agent.stuck.set()
    agent.interrupt_seen.wait(HANG_BOUND)
    return {"final_response": "late", "completed": True, "api_calls": 0}


def _stuck_building_the_client(agent):
    """Past the loop's dispatch edge, in the real non-streaming transport, before anything is sent."""
    return _stuck_in_transport(agent, make_client=lambda _reason: _stuck_before_first_call(agent))


def _stuck_in_the_send(agent):
    create = lambda **_kw: _stuck_before_first_call(agent)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return _stuck_in_transport(agent, make_client=lambda _reason: client)


def _stuck_in_transport(agent, make_client):
    from agent.chat_completion_helpers import _dispatch_nonstreaming_api_request
    from agent.interrupt_control import note_model_dispatch

    agent.api_mode, agent.provider = "chat_completions", "test"
    note_model_dispatch(agent)
    return _dispatch_nonstreaming_api_request(agent, {"messages": []}, make_client=make_client)


def test_child_with_no_model_call_ends_as_error_naming_its_last_step(fleet_home, monkeypatch):
    """Default config: 600 s without a first call is an error, also after the iteration counter moved or while the
    request's client is built; a child whose request went out keeps the 900 s hang ceiling."""
    from agent.subagents import spawn as delegate_tool

    clock, submit = _Clock(), delegate_tool._submit_turn
    monkeypatch.setattr(delegate_tool, "time", clock)
    monkeypatch.setattr(delegate_tool, "_submit_turn", lambda *a, **k: _ClockedFuture(submit(*a, **k), clock))
    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)

    notices = []

    def _run(calls, behavior):
        child = _Child(f"sa-{calls}-{behavior.__name__}", parent=parent, behavior=behavior)
        child._api_call_count = calls
        clock.stuck.clear()
        child.stuck = clock.stuck
        child.tool_progress_callback = lambda event, *a, **k: notices.append((event, k.get("preview")))
        entry = delegate_tool._run_single_child(0, "stuck goal", child, parent)
        assert child.interrupt_seen.is_set()
        return entry

    steps, last_step = [], delegate_tool.last_step
    monkeypatch.setattr(delegate_tool, "last_step", lambda *a: steps.append(a) or last_step(*a))
    step = "'starting new turn', in _stuck_before_first_call (tests/tools/"
    for calls, behavior in ((0, _stuck_before_first_call), (1, _stuck_before_first_call), (1, _stuck_building_the_client)):
        entry = _run(calls, behavior)
        assert entry["status"] == entry["exit_reason"] == "error", entry
        assert 600 <= entry["duration_seconds"] < 620, entry
        assert entry["timeout_phase"] == "before_first_llm_call" and entry["api_calls"] == 0, entry
        assert step in entry["error"], entry
        assert notices[-1][0] == "subagent.complete" and step in notices[-1][1], notices

    assert len(steps) == 3
    entry = _run(1, _stuck_in_the_send)
    assert len(steps) == 3  # an ordinary hang does not print the step, so it is not read
    assert entry["status"] == "timeout" and entry["timeout_phase"] == "no_progress", entry
    assert 900 <= entry["duration_seconds"] < 920, entry


class _MonitorDone(threading.Event):
    """The stream monitor's stop event; its waits hand the turn back to the clock, one monitor pass per advance."""

    def __init__(self, clock):
        super().__init__()
        self._go, self._passed, self._clock = threading.Semaphore(0), threading.Semaphore(0), clock
        clock.on_advance = self._one_pass

    def set(self):
        self._clock.stuck.clear()  # the call is over: what follows takes real time only
        super().set()

    def _one_pass(self):
        if not self.is_set():
            self._go.release()
            self._passed.acquire(timeout=5)

    def wait(self, timeout=None):
        self._go.acquire(timeout=5)
        self._passed.release()
        return self.is_set()


def _streaming_child(monkeypatch, make_client, stale_timeout=100000):
    """A child in the real streaming call; the clock drives the real stream monitor and its 30 s wait heartbeat.

    ``make_client(child, clock)`` stands in for building the request's client. Returns the result entry, the child
    and the wait-heartbeat labels."""
    from agent import chat_completion_stream_monitor as monitor
    from agent.subagents import spawn as delegate_tool
    from run_agent import AIAgent

    clock, submit, beats = _Clock(), delegate_tool._submit_turn, []
    monkeypatch.setenv("HERMES_STREAM_STALE_TIMEOUT", str(stale_timeout))
    monkeypatch.setattr(delegate_tool, "time", clock)
    monkeypatch.setattr(delegate_tool, "_submit_turn", lambda *a, **k: _ClockedFuture(submit(*a, **k), clock))
    monkeypatch.setattr(monitor, "time", clock)
    real = AIAgent(api_key="test-key", base_url="https://example.com/v1", model="test/model",
                   quiet_mode=True, skip_context_files=True, skip_memory=True)
    real.api_mode = "chat_completions"
    touch = real._touch_activity

    def _touch(desc, **kw):
        if desc.startswith("waiting for stream response"):
            beats.append(desc)
        touch(desc, **kw)

    real._touch_activity = _touch
    call_cls = next(c for c in vars(monitor).values() if isinstance(c, type) and "_poll_until_done" in vars(c))
    poll = call_cls._poll_until_done

    def _poll_until_done(call):
        done, call._call_done = call._call_done, _MonitorDone(clock)
        if done.is_set():
            call._call_done.set()
        clock.stuck.set()
        poll(call)

    monkeypatch.setattr(call_cls, "_poll_until_done", _poll_until_done)

    def behavior(child):
        child.get_activity_summary = real.get_activity_summary
        monkeypatch.setattr(real, "_create_request_openai_client", lambda *a, **k: make_client(child, clock))
        monkeypatch.setattr(real, "_close_request_openai_client", lambda *a, **k: None)
        real._interruptible_streaming_api_call({"model": "test/model", "messages": []})
        return {"final_response": "done", "completed": True, "api_calls": 1}

    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child("sa-stream", parent=parent, behavior=behavior)
    return delegate_tool._run_single_child(0, "stream goal", child, parent), child, beats


def test_wait_heartbeats_do_not_keep_a_child_with_no_model_call_alive(fleet_home, monkeypatch):
    """Client construction hangs; only the stream monitor's wait heartbeat ticks. It ends at 600 s all the same."""

    def stuck_client(child, clock):
        while not child.interrupt_seen.wait(0.01) and clock.now < 1000 + 1500:  # without the limit, give up here
            pass
        raise RuntimeError("the client was never built")

    entry, child, beats = _streaming_child(monkeypatch, stuck_client)
    assert len(beats) >= 10, beats
    assert child.interrupt_seen.is_set(), entry
    assert entry["status"] == "error" and entry["timeout_phase"] == "before_first_llm_call", entry
    assert "started no model call in 600s" in entry["error"] and "Last step reached: " in entry["error"], entry
    assert 600 <= entry["duration_seconds"] < 620, entry


def test_long_first_stream_with_heartbeats_and_tokens_is_not_failed(fleet_home, monkeypatch):
    """Once the request is out the limit is over: 1,500 s of tokens with wait heartbeats between them completes."""

    def client(child, clock):
        def tokens(**_kw):
            for n in range(1, 16):
                while clock.now < 1000 + 100 * n and not child.interrupt_seen.wait(0.002):
                    pass
                yield _chat_chunk(content="tok")
            yield _chat_chunk(finish_reason="stop")

        return SimpleNamespace(
            base_url="https://example.com/v1", chat=SimpleNamespace(completions=SimpleNamespace(create=tokens)))

    entry, child, beats = _streaming_child(monkeypatch, client)
    assert len(beats) >= 10, beats
    assert entry["status"] == "completed" and not child.interrupt_seen.is_set(), entry
    assert entry["duration_seconds"] >= 1500, entry


@pytest.mark.parametrize("stale_timeout", [100000, 400])
def test_a_silent_stream_is_ended_at_the_hang_limit(fleet_home, monkeypatch, stale_timeout):
    """The request is out and the provider never answers: the 30 s wait heartbeat is liveness, not progress.
    Nor is a stale kill (at 400 s) that the blocked call does not unwind from."""

    def client(child, clock):
        def silent(**_kw):
            while not child.interrupt_seen.wait(0.01) and clock.now < 1000 + 2000:  # without the limit, give up here
                pass
            raise RuntimeError("no answer")

        return SimpleNamespace(
            base_url="https://example.com/v1", chat=SimpleNamespace(completions=SimpleNamespace(create=silent)))

    entry, child, beats = _streaming_child(monkeypatch, client, stale_timeout)
    assert len(beats) >= 10, beats
    assert entry["status"] == "timeout" and entry["timeout_phase"] == "no_progress", entry
    assert 900 <= entry["duration_seconds"] < 1000, entry


@pytest.mark.parametrize(
    "frame, status",
    [({"type": "keepalive"}, "timeout"), ({"type": "response.reasoning_summary_text.delta", "delta": "hm"}, "completed")],
    ids=["keepalives-only", "reasoning"],
)
def test_a_codex_stream_of_keepalives_is_ended_at_the_hang_limit(fleet_home, monkeypatch, frame, status):
    """1,500 s of Codex frames in the real stream loop: reasoning keeps the child, keepalives alone do not."""
    from agent.codex_runtime import run_codex_stream
    from agent.subagents import spawn as delegate_tool
    from run_agent import AIAgent

    clock, submit = _Clock(), delegate_tool._submit_turn
    monkeypatch.setattr(delegate_tool, "time", clock)
    monkeypatch.setattr(delegate_tool, "_submit_turn", lambda *a, **k: _ClockedFuture(submit(*a, **k), clock))
    real = AIAgent(api_key="test-key", base_url="https://example.com/v1", model="test/model",
                   quiet_mode=True, skip_context_files=True, skip_memory=True)

    def behavior(child):
        child.get_activity_summary = real.get_activity_summary

        def events(**_kw):
            yield {"type": "response.created", "response": {"id": "r", "status": "in_progress"}}
            clock.stuck.set()
            while clock.now < 1000 + 1500 and not child.interrupt_seen.wait(0.001):
                yield dict(frame)
            yield {"type": "response.output_text.delta", "delta": "done"}
            yield {"type": "response.completed", "response": {"id": "r", "status": "completed"}}

        client = SimpleNamespace(base_url="https://example.com/v1", responses=SimpleNamespace(create=events))
        result = run_codex_stream(real, {"model": "test/model", "input": []}, client=client)
        return {"final_response": result.output_text, "completed": True, "api_calls": 1}

    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child("sa-codex-stream", parent=parent, behavior=behavior)
    entry = delegate_tool._run_single_child(0, "codex goal", child, parent)
    assert entry["status"] == status, entry
    if status == "timeout":
        assert entry["timeout_phase"] == "no_progress" and 900 <= entry["duration_seconds"] < 1000, entry


def test_a_stale_kill_of_a_non_streaming_call_is_not_progress():
    from agent.chat_completion_helpers import _touch_stale_kill_activity
    from run_agent import AIAgent

    real = AIAgent(api_key="test-key", base_url="https://example.com/v1", model="test/model",
                   quiet_mode=True, skip_context_files=True, skip_memory=True)
    real._touch_activity("request sent")
    sent = real._last_progress_event_ts, real._last_progress_ts
    _touch_stale_kill_activity(real, 300)
    assert "killed after 300s" in real._last_activity_desc
    assert (real._last_progress_event_ts, real._last_progress_ts) == sent


def test_a_compaction_summary_request_counts_as_a_model_call(monkeypatch):
    """A child whose summary request is out is calling a model, before the summary's first token."""
    from agent import auxiliary_client as aux
    from agent.conversation_compression import _run_summary_dispatch
    from agent.subagents.hang import started_no_call

    child, seen = _real_agent_cls()("sa-compact"), []
    child.context_compressor = SimpleNamespace()

    def create(**_kw):
        seen.append(started_no_call(child))
        raise ValueError("no token yet")

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(
        aux, "_call_llm_impl",
        lambda **_kw: aux._create_with_progress_once(client, {"model": "m", "messages": []}, force_stream=True))

    def compress(messages, **_kw):
        seen.append(started_no_call(child))
        latency = {}
        with pytest.raises(ValueError, match="no token yet"):
            aux.call_llm("compression", messages=[], latency_info=latency)
        assert "provider_dispatch_ms" in latency
        return messages

    _run_summary_dispatch(
        child, [], compress, {}, commit_fence=None, attempt_generation=None, hard_cancel_event=None)
    assert seen == [True, False]


@pytest.mark.parametrize("api_mode", ["chat_completions", "anthropic_messages", "codex_responses"])
def test_streaming_wires_start_the_call_at_the_send(monkeypatch, api_mode):
    """Building the request client is still "no call"; the SDK send is the call."""
    from agent.subagents.hang import started_no_call
    from run_agent import AIAgent

    agent = AIAgent(api_key="test-key", base_url="https://example.com/v1", model="test/model",
                    quiet_mode=True, skip_context_files=True, skip_memory=True)
    agent.api_mode, seen = api_mode, []

    def send(*_a, **_kw):
        seen.append(("send", started_no_call(agent)))
        raise ValueError("stop here")

    def build(*_a, **_kw):
        seen.append(("build", started_no_call(agent)))
        return SimpleNamespace(
            base_url="https://example.com/v1", responses=SimpleNamespace(create=send),
            chat=SimpleNamespace(completions=SimpleNamespace(create=send)),
            messages=SimpleNamespace(stream=lambda **_kw: SimpleNamespace(__enter__=send)))

    for wire in ("openai", "anthropic"):
        monkeypatch.setattr(agent, f"_create_request_{wire}_client", build)
        monkeypatch.setattr(agent, f"_close_request_{wire}_client", lambda *a, **k: None)
    with pytest.raises(ValueError, match="stop here"):
        agent._interruptible_streaming_api_call({"model": "test/model", "messages": [], "input": []})
    assert seen[:2] == [("build", True), ("send", False)]


def test_codex_app_server_turn_counts_as_a_started_call(monkeypatch):
    """That runtime skips the generic loop, so its child must not look like one that never called the model."""
    from agent import codex_runtime
    from agent.subagents.hang import started_no_call

    child, seen = _real_agent_cls()("sa-codex"), []

    def run_turn(**_kw):
        seen.append(started_no_call(child))
        raise RuntimeError("stop here")

    child._codex_session = SimpleNamespace(run_turn=run_turn)
    for name in ("_ensure_codex_session", "_start_codex_thread", "_close_codex_session"):
        monkeypatch.setattr(codex_runtime, name, lambda *a, **k: None)
    monkeypatch.setattr(codex_runtime, "_consume_user_interrupt", lambda *a, **k: (False, None))
    assert started_no_call(child)
    codex_runtime.run_codex_app_server_turn(
        child, user_message="hi", original_user_message="hi", messages=[], effective_task_id="t")
    assert seen == [False]


def test_the_first_request_of_a_child_is_logged_once_with_its_seconds(fleet_home, monkeypatch, caplog):
    from agent.stream_diag import api_timing_start
    from agent.subagents import hang
    from agent.subagents import spawn as delegate_tool

    clock = _Clock()
    monkeypatch.setattr(hang, "time", clock)

    def behavior(child):
        for _ in range(2):
            clock.now += 42
            api_timing_start(child)
        return {"final_response": "done", "completed": True, "api_calls": 2}

    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    with caplog.at_level("INFO", logger="agent.subagents.hang"):
        delegate_tool._run_single_child(0, "goal", _Child("sa-first", parent=parent, behavior=behavior), parent)
    lines = [r.getMessage() for r in caplog.records if "first_request" in r.getMessage()]
    assert lines == ["delegate_task first_request: subagent=sa-first seconds=42.0"]


def test_last_step_touches_no_file(monkeypatch):
    """On a dead mount a path lookup hangs, and the child is stopped only after this."""
    import os

    from agent.subagents.hang import last_step

    def dead_mount(*_a, **_kw):
        raise AssertionError("filesystem access")

    child = _real_agent_cls()("sa-mount")
    with monkeypatch.context() as patched:
        for name in ("stat", "lstat", "readlink"):
            patched.setattr(os, name, dead_mount)
        step = last_step(child, threading.current_thread())
    assert step.startswith("'init', in last_step (agent/subagents/hang.py:"), step


def test_last_step_survives_a_deleted_working_directory(tmp_path, monkeypatch):
    """A relative code name ("<frozen ...>") is not resolved: that reads the cwd, and an error here skips the stop."""
    from agent.subagents.hang import last_step

    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    entered, release = threading.Event(), threading.Event()
    code = compile("entered.set(); release.wait(30)", "<frozen x>", "exec")
    worker = threading.Thread(target=exec, args=(code, {"entered": entered, "release": release}), daemon=True)
    worker.start()
    try:
        assert entered.wait(10)
        assert last_step(_real_agent_cls()("sa-cwd"), worker) == "'init'"
    finally:
        release.set()
        worker.join(10)


@pytest.mark.parametrize("raw,want", [(None, 600.0), (0, None), (10, 60.0), (1200, 1200.0), ("soon", 600.0)])
def test_first_call_seconds_config(monkeypatch, raw, want):
    from agent.subagents import hang

    monkeypatch.setattr("agent.subagents.config._load_config", lambda: {} if raw is None else {"first_call_seconds": raw})
    assert hang.first_call_seconds() == want


# ── Real Chat Completions streaming loop (Argus QA r2 C1, t_4a74b712) ──────


def _chat_chunk(content=None, finish_reason=None):
    delta = SimpleNamespace(
        content=content, tool_calls=None, reasoning_content=None, reasoning=None,
    )
    choice = SimpleNamespace(index=0, delta=delta, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], model=None, usage=None)


def _real_stream_behavior(token: str | None, duration: float):
    """Child behavior: run the REAL ``_interruptible_streaming_api_call`` loop.

    The provider stream trickles one chunk every TICK. ``token=None`` sends the
    content-free ``{"delta": {}}`` shape a stuck relay emits; a string sends a
    real token. The real AIAgent's activity touches land on the child's clocks.
    """
    from unittest.mock import MagicMock, patch

    from run_agent import AIAgent

    # Built up front: AIAgent construction alone can outlast HUNG.
    real = AIAgent(
        api_key="test-key",
        base_url="https://example.com/v1",
        model="test/model",
        quiet_mode=True,
        skip_context_files=True,
        skip_memory=True,
    )
    real.api_mode = "chat_completions"
    real._interrupt_requested = False

    def behavior(child):
        real._touch_activity = child._touch_activity

        def _trickle():
            end = time.monotonic() + duration
            while time.monotonic() < end and not child.interrupt_seen.is_set():
                yield _chat_chunk(content=token)
                time.sleep(TICK)
            yield _chat_chunk(content=token or None, finish_reason="stop")

        client = MagicMock()
        client.chat.completions.create.side_effect = lambda *a, **kw: _trickle()
        # A delegated chat_completions child normally takes the inline
        # non-streaming path; force the streaming loop (the shape Argus's
        # QA_STREAM=1 harness forces, and every streaming child runs).
        with patch.object(AIAgent, "_create_request_openai_client", return_value=client), \
                patch.object(AIAgent, "_close_request_openai_client"), \
                patch("agent.chat_completion_helpers.should_use_direct_api_call", return_value=False):
            try:
                real._interruptible_streaming_api_call({})
            except Exception:
                pass
        return {"final_response": "late", "completed": True, "api_calls": 2}

    return behavior


def test_empty_delta_trickle_is_reaped_through_real_stream_loop(fleet_home, monkeypatch):
    """A stream that only trickles content-free chunks is hung (C1)."""
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setenv("HERMES_STREAM_RETRIES", "0")
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr(delegate_tool, "_get_hung_child_seconds", lambda: HUNG)
    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child(
        "sa-0-empty", parent=parent, behavior=_real_stream_behavior(None, HANG_BOUND)
    )

    t0 = time.monotonic()
    entry = delegate_tool._run_single_child(0, "empty trickle", child, parent)
    took = time.monotonic() - t0

    assert entry["status"] == "timeout", entry
    assert entry["timeout_phase"] == "no_progress", entry
    assert child.interrupt_seen.is_set()
    assert took < HANG_BOUND / 2, f"reaped only after {took:.1f}s"


def test_token_trickle_through_real_stream_loop_is_not_reaped(fleet_home, monkeypatch):
    from agent.subagents import spawn as delegate_tool

    monkeypatch.setenv("HERMES_STREAM_RETRIES", "0")
    monkeypatch.setattr("agent.subagents.child_run._get_child_timeout", lambda: None)
    monkeypatch.setattr(delegate_tool, "_get_hung_child_seconds", lambda: HUNG)
    _Child = _real_agent_cls()
    parent = _Child(None, depth=0)
    child = _Child(
        "sa-0-tokens", parent=parent, behavior=_real_stream_behavior("tok", 4 * HUNG)
    )
    entry = delegate_tool._run_single_child(0, "token trickle", child, parent)
    assert entry["status"] == "completed", entry
    assert not child.interrupt_seen.is_set()


@pytest.mark.parametrize(
    "chunk,want",
    [
        (_chat_chunk(), False),
        (SimpleNamespace(choices=[], model=None, usage=None), False),
        (_chat_chunk(content="x"), True),
        (_chat_chunk(finish_reason="stop"), True),
        (SimpleNamespace(choices=[], model=None, usage={"total_tokens": 3}), True),
        (
            SimpleNamespace(
                choices=[SimpleNamespace(
                    delta=SimpleNamespace(content=None, tool_calls=[object()]),
                    finish_reason=None,
                )],
                usage=None,
            ),
            True,
        ),
        (
            SimpleNamespace(
                choices=[SimpleNamespace(
                    delta=SimpleNamespace(content="", reasoning_content="r"),
                    finish_reason=None,
                )],
                usage=None,
            ),
            True,
        ),
    ],
)
def test_chat_chunk_is_progress(chunk, want):
    from agent.chat_completion_helpers import _chat_chunk_is_progress

    assert _chat_chunk_is_progress(chunk) is want
