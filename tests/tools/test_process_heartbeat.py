"""Heartbeat notifications for long background processes.

A ``heartbeat`` on a background process emits a periodic "still running + output since the last
heartbeat" event on the completion queue so the agent stays current on a long bounded job (merge
train, full suite, deploy) without polling. Invariants: each heartbeat carries only NEW output,
heartbeats stop at exit, and the normal completion notice still fires.
"""
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import terminal_backends.process_registry as pr
from terminal_backends.process_registry import ProcessRegistry


def _drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def _wait_until(pred, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def _queued_beats(registry: ProcessRegistry, session_id: str) -> list:
    return [e for e in list(registry.completion_queue.queue)
            if e.get("type") == "heartbeat" and e["session_id"] == session_id]


@pytest.mark.platforms("linux")
def test_heartbeat_carries_only_new_output_and_stops_at_exit(tmp_path, monkeypatch):
    """The child blocks on files this test creates, so each line is released only after the state
    before it was observed. The timeouts are hang backstops, not part of what is asserted; the first
    beat also pays the redaction imports on the heartbeat thread, which takes seconds on a busy runner."""
    monkeypatch.setattr(pr, "HEARTBEAT_MIN_SECONDS", 1)
    monkeypatch.setattr(pr, "HEARTBEAT_TICK_SECONDS", 0.1)
    registry = ProcessRegistry()
    session = registry.spawn_local(
        "gate() { until [ -e \"$1\" ]; do sleep 0.05; done; }; "
        "gate armed; echo first; gate beat1; echo second; gate beat2",
        cwd=str(tmp_path))
    try:
        session.notify_on_complete = True
        # Output printed before arming belongs to no heartbeat, so "first" waits for the arm.
        assert registry.arm_heartbeat(session, 1) == 1
        (tmp_path / "armed").touch()
        assert _wait_until(lambda: len(_queued_beats(registry, session.id)) >= 1, timeout=45), "no first beat"
        (tmp_path / "beat1").touch()
        assert _wait_until(lambda: len(_queued_beats(registry, session.id)) >= 2, timeout=45), "no second beat"
        (tmp_path / "beat2").touch()
        assert _wait_until(lambda: any(e.get("type") == "completion" for e in list(registry.completion_queue.queue)),
                           timeout=45), "no completion"
    finally:
        registry.kill_process(session.id)  # no-op once exited; a failed wait must not leave the child gated
    events = _drain(registry.completion_queue)
    beats = [e for e in events if e["type"] == "heartbeat"]
    completion = [e for e in events if e["type"] == "completion"]

    assert len(beats) >= 2, events
    assert [b["seq"] for b in beats] == list(range(1, len(beats) + 1))
    assert all(b["session_id"] == session.id and b["interval"] == 1 for b in beats)
    # Output is a delta: every produced line appears in exactly one heartbeat, never twice.
    joined = "".join(b["output"] for b in beats)
    assert joined.count("first") == 1 and joined.count("second") == 1, [b["output"] for b in beats]
    assert len(completion) == 1
    # Heartbeats never outlive the process: nothing after the completion notice, even with output
    # pending and the interval elapsed. Two beats of a still-running witness prove that the loop
    # made a full pass over the exited session.
    assert events.index(completion[0]) > events.index(beats[-1])
    session.append_output("late\n")
    session._heartbeat_last = 0.0
    witness = pr.ProcessSession(id="proc_witness", command="sleep 600", heartbeat_seconds=1)
    with registry._lock:
        registry._running[witness.id] = witness
    for n in (1, 2):
        witness.append_output("tick\n")
        witness._heartbeat_last = 0.0
        assert _wait_until(lambda: len(_queued_beats(registry, witness.id)) >= n, timeout=45), "loop stopped"
    assert _queued_beats(registry, session.id) == []


def test_a_tick_with_no_new_output_queues_nothing():
    """Every queued heartbeat costs the owning session a full model turn, so a quiet tick is
    skipped rather than delivered as "(no new output)"; the next tick with output still carries
    exactly the delta and the sequence counts delivered beats only."""
    registry = ProcessRegistry()
    session = pr.ProcessSession(id="proc_quiet", command="sleep 600", notify_on_complete=True)
    session._heartbeat_last = 0.0

    registry._emit_heartbeat(session, now=100.0)
    registry._emit_heartbeat(session, now=200.0)
    assert _drain(registry.completion_queue) == []
    assert session._heartbeat_last == 200.0 and session._heartbeat_seq == 0

    session.output_buffer += "first line\n"
    session.total_output_chars += len("first line\n")
    registry._emit_heartbeat(session, now=300.0)
    (beat,) = _drain(registry.completion_queue)
    assert beat["type"] == "heartbeat" and beat["seq"] == 1 and beat["output"] == "first line\n"

    registry._emit_heartbeat(session, now=400.0)
    assert _drain(registry.completion_queue) == []


@pytest.mark.platforms("linux")
def test_first_heartbeat_carries_output_produced_before_arming(tmp_path, monkeypatch):
    """The terminal tool arms the heartbeat after its spawn bookkeeping; whatever the process
    printed in that gap belongs to the first heartbeat, not to nobody (CI: 'first' vanished)."""
    monkeypatch.setattr(pr, "HEARTBEAT_MIN_SECONDS", 1)
    monkeypatch.setattr(pr, "HEARTBEAT_TICK_SECONDS", 0.1)
    registry = ProcessRegistry()
    session = registry.spawn_local("echo first; sleep 3", cwd=str(tmp_path))
    session.notify_on_complete = True
    assert _wait_until(lambda: "first" in registry.poll(session.id).get("output_preview", ""), timeout=10)
    registry.arm_heartbeat(session, 1)

    assert _wait_until(lambda: any(e.get("type") == "heartbeat" for e in list(registry.completion_queue.queue)),
                       timeout=10)
    first_beat = next(e for e in _drain(registry.completion_queue) if e["type"] == "heartbeat")
    assert "first" in first_beat["output"], first_beat


def test_terminal_dispatch_heartbeat_implies_notify_and_foreground_runs_without_it(monkeypatch):
    """A foreground call carrying an explicit positive heartbeat (the shape models copy from a
    background call) runs once with the heartbeat dropped: refusing it only produced
    identical-call retry loops. Notification intent (`notify=true`) stays refused."""
    from tools import terminal_tool as tt

    captured = {}

    def fake_terminal_tool(**kwargs):
        captured.update(kwargs)
        return json.dumps({"output": "Background process started", "session_id": "proc_x", "exit_code": 0})

    monkeypatch.setattr(tt, "terminal_tool", fake_terminal_tool)
    dispatch = tt._handle_terminal
    fg = json.loads(dispatch({"command": "sleep 1", "background": False, "notify": False, "heartbeat": 120}))
    assert not fg.get("error")
    assert captured["background"] is False and captured["heartbeat"] == 0
    assert captured["notify_on_complete"] is False

    captured.clear()
    fg_notify = json.loads(dispatch({"command": "sleep 1", "notify": True}))
    assert fg_notify.get("error") and "background" in fg_notify["error"] and not captured

    bg = json.loads(dispatch({"command": "sleep 1", "background": True, "heartbeat": 120}))
    assert "error" not in bg or not bg["error"]
    assert captured["heartbeat"] == 120 and captured["notify_on_complete"] is True


def test_a_cut_tick_carries_its_omitted_count_as_a_field_and_the_marker_is_rendered_once():
    from agent.completion_notices.rendering import (
        HEARTBEAT_OUTPUT_CHARS, format_process_notification, heartbeat_output_tail)
    output, omitted = heartbeat_output_tail("x" * 5 + "y" * HEARTBEAT_OUTPUT_CHARS)
    assert (output, omitted) == ("y" * HEARTBEAT_OUTPUT_CHARS, 5)
    beat = {"type": "heartbeat", "session_id": "proc_1", "command": "make", "seq": 1, "elapsed": 60,
            "interval": 60, "output": output, "omitted": omitted}
    assert f"heartbeat:\n...(5 earlier characters omitted)\n{output}]" in format_process_notification(beat)
    # Job text that looks like a marker is output, never a count.
    literal = "...(10 earlier characters omitted)\n"
    assert heartbeat_output_tail(literal) == (literal, 0)


def _event_types(registry: ProcessRegistry) -> list:
    return [e["type"] for e in list(registry.completion_queue.queue)]


@pytest.mark.platforms("linux")
def test_a_beat_overtaken_by_the_exit_is_dropped(tmp_path, monkeypatch):
    """A beat is built while the job runs, and building it can be slow. Here the job exits and its
    completion notice is queued in that gap: the finished beat must not follow the notice."""
    registry = ProcessRegistry()
    session = registry.spawn_local(
        "echo first; until [ -e exit ]; do sleep 0.05; done", cwd=str(tmp_path))
    session.notify_on_complete = True
    redact = pr._redact_process_result

    def exit_during_redaction(event):
        if event.get("type") == "heartbeat":
            (tmp_path / "exit").touch()
            assert _wait_until(lambda: "completion" in _event_types(registry), timeout=45), "no completion"
        return redact(event)

    monkeypatch.setattr(pr, "_redact_process_result", exit_during_redaction)
    try:
        assert _wait_until(lambda: "first" in session.output_buffer, timeout=45), "no output"
        registry._emit_heartbeat(session, now=time.time())
    finally:
        registry.kill_process(session.id)
    assert _event_types(registry) == ["completion"]


def test_an_exit_during_the_queueing_of_a_beat_lands_after_it():
    """The other half of the race: the job exits after the beat's liveness check, while the beat is
    being queued. The completion path must wait for that beat, so the notice is still the last event.
    ``settled`` fires when the exiting thread either blocks on the registry lock or has run to its end,
    so the order is forced either way and no wait is timed."""
    registry = ProcessRegistry()
    session = pr.ProcessSession(id="proc_race", command="sleep 600", notify_on_complete=True)
    session.append_output("first\n")
    registry._running[session.id] = session
    settled = threading.Event()

    class ReportingLock:
        def __init__(self):
            self._inner = threading.Lock()

        def __enter__(self):
            if not self._inner.acquire(blocking=False):
                settled.set()
                self._inner.acquire()

        def __exit__(self, *exc):
            self._inner.release()

    def finish():
        registry._finish_exited(session, 0)
        settled.set()

    finisher = threading.Thread(target=finish, daemon=True)

    class ExitDuringPut(queue.Queue):
        def put(self, item, *args, **kwargs):
            if item["type"] == "heartbeat":
                finisher.start()
                assert settled.wait(45), "the exit neither blocked nor finished"
            super().put(item, *args, **kwargs)

    registry._lock = ReportingLock()
    registry.completion_queue = ExitDuringPut()
    registry._emit_heartbeat(session, now=100.0)
    finisher.join(45)
    assert _event_types(registry) == ["heartbeat", "completion"]


def test_arming_loads_the_redaction_pipeline():
    """Its first use discovers plugins, which imports hundreds of modules. That is paid when the
    heartbeat is armed, not inside the first beat. Needs a fresh interpreter: this one has them loaded."""
    code = (
        "import sys\n"
        "import tools.process_registry as pr\n"
        "def loaded():\n"
        "    plugins = sys.modules.get('hermes_cli.plugins')\n"
        "    return bool(plugins and plugins.get_plugin_manager()._discovered)\n"
        "before = loaded()\n"
        "pr.ProcessRegistry().arm_heartbeat(pr.ProcessSession(id='proc_arm', command='sleep 600'), 60)\n"
        "print('LOADED', before, loaded())\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=Path(pr.__file__).resolve().parents[1],
                         capture_output=True, text=True, timeout=120)
    assert "LOADED False True" in out.stdout, out.stdout + out.stderr


def test_schema_minimum_heartbeat_is_disabled_for_foreground(monkeypatch):
    from tools import terminal_tool as tt

    captured = {}

    def fake_terminal_tool(**kwargs):
        captured.update(kwargs)
        return json.dumps({"output": "Background process started", "session_id": "proc_x", "exit_code": 0})

    monkeypatch.setattr(tt, "terminal_tool", fake_terminal_tool)
    heartbeat_schema = tt.TERMINAL_SCHEMA["parameters"]["properties"]["heartbeat"]
    generated = {
        "command": "pwd",
        "background": False,
        "timeout": 20,
        "pty": False,
        "notify": False,
        "heartbeat": heartbeat_schema["minimum"],
    }

    result = json.loads(tt._handle_terminal(generated))

    assert not result.get("error")
    assert captured["background"] is False
    assert captured["heartbeat"] == 0
    assert captured["notify_on_complete"] is False
