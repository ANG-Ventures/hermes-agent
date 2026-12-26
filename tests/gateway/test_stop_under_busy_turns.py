"""A signal-driven stop under busy turns ends by its own path, not on the shutdown watchdog (t_f5560468).

2026-12-25 14:42, default gateway: 15 live turns, 13 still busy when the drain ran out. The tool kill was over
at +44 s of a 50 s watchdog. The API listener then waited its 5 s for running requests, and the 15 agents were
cleaned up one after the other with 30 s each: the watchdog ended the process during the first one.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

TURNS = 13
EXIT_TIMEOUT_S = 30.0  # launchd's SIGKILL; the stop budgets for a watchdog 10 s before it, the drain gets 5 s
# With a sweep and turns that never end, the stop uses its whole budget: it ends 2 s before that watchdog, at
# 18 s, by design. The child's real watchdog fires later, so a slow host has 8 s, not 2. Every stall below is
# 30 s or more: a phase that is not held to the budget still runs past this.
WATCHDOG_SLACK_S = 6.0
STOP_BOUND_S = EXIT_TIMEOUT_S - 10.0 + WATCHDOG_SLACK_S

CHILD = textwrap.dedent(
    """
    import asyncio, json, logging, os, sys, threading, time
    from pathlib import Path
    from types import SimpleNamespace

    TURNS = int(sys.argv[1])
    OPTS = {"exit_timeout_s": 30.0, "drain_s": 30.0, "api_grace_s": 60, "memory_s": 30.0, "row_s": 0.0,
            "record_wait_s": 10.0, "sweep_hangs": True, "watchdog_slack_s": 0.0, **json.loads(sys.argv[2])}
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")
    home = Path(os.environ["HERMES_HOME"])

    from agent.usage_pricing import CanonicalUsage
    from gateway import run as gateway_run
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _exit_after_graceful_shutdown
    from gateway.run_exit_backstop import exit_after_teardown
    from gateway.session import SessionSource, SessionStore
    from plugins import blackbox
    from hermes_cli import lifecycle
    from hermes_cli.web_server_lifecycle import build_listener_server
    from tests.gateway.restart_test_helpers import make_restart_runner

    arm = gateway_run.arm_shutdown_watchdog
    gateway_run.arm_shutdown_watchdog = lambda delay, **kw: arm(delay + OPTS["watchdog_slack_s"], **kw)
    GatewayRunner._FINALIZE_TIMEOUT_S = OPTS["record_wait_s"]

    blackbox._config = lambda: {
        "enabled": True, "alerts_enabled": False, "record_subagents": True, "retention_days": 3650}

    def invoke_hook(name, **kwargs):
        if name == "on_turn_abandoned":
            time.sleep(OPTS["row_s"])
        done = blackbox._on_turn_abandoned(**kwargs) if name == "on_turn_abandoned" else None
        return [] if done is None else [done]

    lifecycle.invoke_hook = invoke_hook
    never = threading.Event()


    class BusyAgent:
        \"\"\"A turn inside a tool that ignores its interrupt, with a slow memory provider.\"\"\"
        model, platform, provider = "claude-opus-5-6", "telegram", "claude-alr"
        context_compressor = _session_messages = _memory_manager = None

        def __init__(self, session_id):
            self.session_id = session_id
            self._current_turn_id = f"{session_id}:task:turn"
            self._current_task_id = "task"
            self._blackbox_turn_calls = (self._current_turn_id, [])
            self._active_children, self._active_children_lock = [], threading.Lock()

        def interrupt(self, *_a, **_k): pass
        def get_activity_summary(self): return {"current_tool": "terminal", "api_call_count": 1}
        def shutdown_memory_provider(self, *_a): time.sleep(OPTS["memory_s"])
        def close(self): pass


    async def hanging_app(scope, receive, send):
        await asyncio.Event().wait()


    async def main():
        runner, adapter = make_restart_runner()
        adapter.disconnect = _noop
        runner.session_store = store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
        runner._restart_drain_timeout = OPTS["drain_s"]
        runner._launchd_exit_timeout_s = OPTS["exit_timeout_s"]
        runner._stop_requested_by_signal = runner._signal_initiated_shutdown = True
        runner._notify_active_sessions_of_shutdown = _noop

        # One request still running on the gateway API listener.
        config, server = build_listener_server(
            hanging_app, "127.0.0.1", 0, auth_required=False, lifespan="off",
            timeout_graceful_shutdown=OPTS["api_grace_s"])
        serving = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"GET / HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n\\r\\n")
        while not server.server_state.tasks:
            await asyncio.sleep(0.02)
        runner.session_api = SimpleNamespace(server=server, task=serving)

        for n in range(TURNS):
            entry = store.get_or_create_session(SessionSource(
                platform=Platform.TELEGRAM, chat_id=str(100 + n), chat_type="dm", user_id=str(100 + n)))
            agent = BusyAgent(entry.session_id)
            blackbox._on_session_start(session_id=entry.session_id)
            blackbox.record_api_call(
                turn_id=agent._current_turn_id, seq=0, ts=time.time(), provider=agent.provider, model=agent.model,
                usage=CanonicalUsage(input_tokens=10, output_tokens=5), api_mode="anthropic_messages", sub_key=None,
                attribution="wire", http_status=200, relay_synthetic=False, route_id=None)
            runner._running_agents[entry.session_key] = agent
            asyncio.ensure_future(runner._run_in_executor_with_context(never.wait))
        await asyncio.sleep(0.1)

        import terminal_backends.lifecycle as terminal_lifecycle
        if OPTS["sweep_hangs"]:
            terminal_lifecycle.cleanup_all_environments = never.wait  # the sweep that outlived its 6 s
        started = time.monotonic()
        print(json.dumps({"stop_begins_at": time.time()}), flush=True)
        await runner.stop()
        print(json.dumps({"stop": time.monotonic() - started}), flush=True)
        return True


    async def _noop(*_a, **_k):
        return None


    _exit_after_graceful_shutdown(0 if asyncio.run(exit_after_teardown(main)) else 1)
    """
)


def _stop_in_child(tmp_path, **opts):
    """Run CHILD to its exit; return (gateway log, exit code, seconds in stop(), seconds from stop() to exit)."""
    repo = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}  # it disarms the watchdog
    env.update(HERMES_HOME=str(tmp_path), PYTHONPATH=os.pathsep.join(filter(None, [str(repo), os.environ.get("PYTHONPATH")])))
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(TURNS), json.dumps(opts)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    ended_at = time.time()
    log = "\n".join(line for line in child.stderr.splitlines() if line.startswith("gateway"))[-6000:]
    marks: dict = {}
    for line in child.stdout.splitlines():
        if line.startswith('{"stop'):
            marks.update(json.loads(line))
    assert "stop_begins_at" in marks, child.stderr[-6000:]
    assert "Shutdown watchdog fired" not in child.stderr, log
    return log, child.returncode, marks["stop"], ended_at - marks["stop_begins_at"]


def _recorded_rows(home):
    [ledger] = home.rglob("turns.db")
    with sqlite3.connect(ledger) as conn:
        return conn.execute("SELECT COUNT(*) FROM turns WHERE interrupted = 1").fetchone()[0]


@pytest.mark.platforms("linux", "macos")
def test_a_stop_with_busy_turns_ends_before_the_watchdog(tmp_path):
    log, code, stop_s, exit_s = _stop_in_child(
        tmp_path, exit_timeout_s=EXIT_TIMEOUT_S, watchdog_slack_s=WATCHDOG_SLACK_S)

    assert code == 0, log
    assert f"with {TURNS} active agent(s)" in log, "precondition: the turns outlived the drain\n" + log
    assert "tool kill still running" in log, "precondition: the sweep was left behind\n" + log
    assert stop_s < STOP_BOUND_S, log
    assert exit_s < EXIT_TIMEOUT_S, log
    assert f"0 of {TURNS} agent(s) finalized" in log, log

    entries = json.loads((tmp_path / "sessions" / "sessions.json").read_text(encoding="utf-8"))
    assert sum(1 for e in entries.values() if isinstance(e, dict) and e.get("resume_pending")) == TURNS
    assert _recorded_rows(tmp_path) == TURNS, log


@pytest.mark.platforms("linux", "macos")
def test_the_exit_waits_for_turn_rows_the_stop_left_behind(tmp_path):
    """Rows of 1 s each: the stop gives up on them after 3 s and ends at about 9 s, the last lands at about 17 s."""
    log, code, stop_s, exit_s = _stop_in_child(
        tmp_path, exit_timeout_s=60.0, drain_s=2.0, api_grace_s=1, memory_s=0.0, sweep_hangs=False,
        row_s=1.0, record_wait_s=3.0)

    assert code == 0, log
    assert "still being recorded after 3.0s" in log, "precondition: the stop went on without the rows\n" + log
    assert stop_s < exit_s < 60.0, log
    assert _recorded_rows(tmp_path) == TURNS, log


def test_the_exit_says_how_many_turns_it_leaves_unrecorded(monkeypatch, caplog):
    from concurrent.futures import Future

    from gateway import run_exit_backstop as backstop

    monkeypatch.setattr(backstop, "_kill_deadline", None)
    monkeypatch.setattr(backstop, "_AFTER_TURN_RECORDS_S", backstop.POST_TEARDOWN_CLEANUP_TIMEOUT_S)  # no wait
    monkeypatch.setattr(backstop, "_turn_records", None)
    writing: Future = Future()
    backstop.exit_after_turn_records(writing, lambda: ["s1:t:a", "s2:t:b"])
    backstop.wait_for_turn_records()
    assert "Exiting with 2 in-flight turn(s) still unrecorded" in caplog.text
    caplog.clear()
    writing.set_result(2)
    backstop.wait_for_turn_records()
    assert not caplog.records


def test_the_watchdog_counts_a_turn_the_stop_already_recorded(monkeypatch):
    """12-25 14:43:36: "recorded 0 of 2 in-flight turn(s)", 0.4 s after the stop had written both rows."""
    from types import SimpleNamespace

    from agent import turn_finalizer

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", lambda *_a, **_k: [True])
    agent = SimpleNamespace(
        session_id="s", _current_turn_id="s:task:turn", _current_task_id="task", model="m",
        _blackbox_turn_calls=("s:task:turn", []), context_compressor=None)
    assert turn_finalizer.emit_abandoned_session_ends([agent], "gateway_shutdown") == 1
    recorded: list = []
    assert turn_finalizer.emit_abandoned_session_ends([agent], "loop_liveness_watchdog", recorded=recorded) == 0
    assert recorded == ["s:task:turn"]


def test_the_post_teardown_grace_ends_by_the_stop_deadline(monkeypatch):
    from gateway import run_exit_backstop as backstop

    monkeypatch.setattr(backstop, "_exit_deadline", None)
    monkeypatch.setattr(backstop, "_kill_deadline", None)
    assert backstop._default_grace() == backstop.POST_TEARDOWN_EXIT_GRACE_S
    backstop.exit_no_later_than(backstop.time.monotonic() + 3.0)
    assert 2.0 < backstop._default_grace() <= 3.0
    backstop.exit_no_later_than(backstop.time.monotonic() - 5.0)
    assert backstop._default_grace() == 1.0
    backstop.exit_no_later_than(backstop.time.monotonic(), backstop.time.monotonic() + 8.0)
    assert 7.0 < backstop._default_cleanup_timeout() <= 8.0, "queued message writes may use launchd's last seconds"


@pytest.mark.asyncio
async def test_busy_housekeeping_workers_do_not_cancel_the_turn_records(monkeypatch):
    """Prism 69f923bbad05: queued behind four busy workers, the 1 s wait cancelled the write before it began."""
    import asyncio
    import threading

    from gateway import run_exit_backstop as backstop
    from gateway.run import GatewayRunner
    from tests.waiting import async_wait_until

    monkeypatch.setattr(backstop, "_turn_records", None)
    runner, release, recorded = object.__new__(GatewayRunner), threading.Event(), threading.Event()
    runner._abandonable_agents = lambda _active: [object()]
    monkeypatch.setattr("agent.turn_finalizer.emit_abandoned_session_ends", lambda *_a: recorded.set() or 1)
    started: list = []
    busy = [asyncio.ensure_future(runner._run_housekeeping_in_executor(lambda: started.append(1) or release.wait()))
            for _ in range(4)]
    try:
        await async_wait_until(lambda: len(started) == 4, timeout=10.0)
        await runner._finalize_shutdown_agents({})
        assert recorded.is_set()
    finally:
        release.set()
        await asyncio.gather(*busy)


@pytest.mark.asyncio
async def test_a_stalled_transcript_flush_does_not_hold_back_the_turn_records(monkeypatch):
    import threading

    from gateway import run_exit_backstop as backstop
    from gateway.run import GatewayRunner

    monkeypatch.setattr(backstop, "_turn_records", None)
    runner, recorded, seen = object.__new__(GatewayRunner), threading.Event(), []
    runner._abandonable_agents = lambda _active: [object()]
    monkeypatch.setattr("agent.turn_finalizer.emit_abandoned_session_ends", lambda *_a: recorded.set() or 1)
    # The flush runs on the loop: it returns only once the rows are written, or after 10 s.
    monkeypatch.setattr(GatewayRunner, "_flush_agent_transcript_at_shutdown",
                        staticmethod(lambda _agent: seen.append(recorded.wait(10.0))))

    async def nothing(*_a, **_k):
        return None

    for name in ("_finalize_session_off_loop", "_deliver_session_end_messages", "_cleanup_agent_resources_off_loop"):
        monkeypatch.setattr(GatewayRunner, name, nothing)
    await runner._finalize_shutdown_agents({"k": object()})
    assert seen == [True]
