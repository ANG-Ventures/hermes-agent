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
EXIT_TIMEOUT_S = 30.0  # launchd's SIGKILL
WATCHDOG_S = EXIT_TIMEOUT_S - 10.0  # the child's real watchdog, unmoved
# With a sweep and turns that never end, the stop uses its whole budget and ends 2 s before the watchdog, by
# design: too close for a slow host. The child keeps more back, so it ends at about 13 s. Every stall below is
# 30 s or more: a phase that is not held to the budget still runs into the watchdog.
RESERVE_S = 8.0

CHILD = textwrap.dedent(
    """
    import asyncio, json, logging, os, sys, threading, time
    from pathlib import Path
    from types import SimpleNamespace

    TURNS = int(sys.argv[1])
    OPTS = {"exit_timeout_s": 30.0, "drain_s": 30.0, "api_grace_s": 60, "memory_s": 30.0, "row_s": 0.0,
            "record_wait_s": 10.0, "sweep_hangs": True, "reserve_s": None, "busy": None, "snapshot_s": None,
            "wall": True, "commit_s": 0.0, "late_raise": False, **json.loads(sys.argv[2])}
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s %(message)s")
    home = Path(os.environ["HERMES_HOME"])

    from agent.conversation_compression import CompressionCommitFence
    from agent.interrupt_control import InterruptControlMixin
    from agent.usage_pricing import CanonicalUsage
    from gateway import run_shutdown
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner, _exit_after_graceful_shutdown
    from gateway.run_exit_backstop import exit_after_teardown
    from gateway.session import SessionSource, SessionStore
    from plugins import blackbox
    from hermes_cli import lifecycle
    from hermes_cli.web_server_lifecycle import build_listener_server
    from tests.gateway.restart_test_helpers import make_restart_runner

    if OPTS["reserve_s"] is not None:
        run_shutdown._POST_QUIESCE_RESERVE_S = OPTS["reserve_s"]
        run_shutdown._POST_ADAPTER_TEARDOWN_RESERVE_S = OPTS["reserve_s"] + 1.0  # as shipped: 2 s and 3 s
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


    class CommittingAgent(InterruptControlMixin, BusyAgent):
        \"\"\"The real interrupt path, over a compaction commit that is in flight when the stop begins.\"\"\"
        quiet_mode, _execution_thread_id, _interrupt_requested = True, None, False

        def __init__(self, session_id):
            super().__init__(session_id)
            self._pending_redirect_lock = threading.Lock()
            self._hard_interrupt_requested = threading.Event()
            self._active_compression_commit_fence = fence = CompressionCommitFence()
            committing = threading.Event()

            def commit():
                fence.begin_commit()
                committing.set()
                time.sleep(OPTS["commit_s"])
                fence.finish_commit()

            threading.Thread(target=commit, daemon=True).start()
            committing.wait()


    if OPTS["snapshot_s"] is not None:  # the store refuses every transcript, and its snapshot is slow to publish
        from gateway import shutdown_flush
        BusyAgent._flush_messages_to_session_db = lambda _self, _messages: False
        publish = shutdown_flush._write_payload

        def slow_publish(*args):
            time.sleep(OPTS["snapshot_s"])
            return publish(*args)

        shutdown_flush._write_payload = slow_publish


    async def hanging_app(scope, receive, send):
        await asyncio.Event().wait()


    async def main():
        runner, adapter = make_restart_runner()
        adapter.disconnect = _noop
        runner.session_store = store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
        runner._restart_drain_timeout = OPTS["drain_s"]
        if OPTS["busy"]:
            runner._busy_drain_turns, runner._busy_drain_timeout = OPTS["busy"]
        runner._launchd_exit_timeout_s = OPTS["exit_timeout_s"] if OPTS["wall"] else None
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

        turn_ids = []
        for n in range(TURNS):
            entry = store.get_or_create_session(SessionSource(
                platform=Platform.TELEGRAM, chat_id=str(100 + n), chat_type="dm", user_id=str(100 + n)))
            agent = (CommittingAgent if OPTS["commit_s"] and n == 0 else BusyAgent)(entry.session_id)
            if OPTS["snapshot_s"] is not None:
                agent._session_messages = [{"role": "tool", "content": entry.session_id}]
            turn_ids.append(agent._current_turn_id)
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
        if OPTS["late_raise"]:
            async def refuse(*_a):
                raise RuntimeError("late phase failed")
            GatewayRunner._stop_persist_exit_state = refuse
        started = time.monotonic()
        print(json.dumps({"stop_begins_at": started, "stop_turn_ids": turn_ids}), flush=True)
        try:
            await runner.stop()
        except RuntimeError:  # as start_gateway: it waits for the shutdown event, then exits on its own path
            if not OPTS["late_raise"]:
                raise
            await runner.wait_for_shutdown()
        print(json.dumps({"stop": time.monotonic() - started}), flush=True)
        return True


    async def _noop(*_a, **_k):
        return None


    _exit_after_graceful_shutdown(0 if asyncio.run(exit_after_teardown(main)) else 1)
    """
)


def _stop_in_child(tmp_path, **opts):
    """Run CHILD to its exit; return (gateway log, exit code, its marks): ``stop`` (seconds in stop()), ``exit``
    (seconds from stop() to the exit) and ``stop_turn_ids``."""
    repo = Path(__file__).resolve().parents[2]
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}  # it disarms the watchdog
    env.update(HERMES_HOME=str(tmp_path), PYTHONPATH=os.pathsep.join(filter(None, [str(repo), os.environ.get("PYTHONPATH")])))
    child = subprocess.run(
        [sys.executable, "-c", CHILD, str(TURNS), json.dumps(opts)],
        cwd=repo, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    ended_at = time.monotonic()  # one clock for every process on the host
    log = "\n".join(line for line in child.stderr.splitlines() if line.startswith("gateway"))[-6000:]
    marks: dict = {}
    for line in child.stdout.splitlines():
        if line.startswith('{"stop'):
            marks.update(json.loads(line))
    assert "Shutdown watchdog fired" not in child.stderr, log
    assert "stop" in marks, "stop() did not return\n" + child.stderr[-6000:]
    return log, child.returncode, {**marks, "exit": ended_at - marks["stop_begins_at"]}


def _resume_marks(home) -> int:
    """How many routes the next start finds marked to resume."""
    db = sqlite3.connect(home / "state.db")
    try:
        rows = db.execute("SELECT entry_json FROM gateway_routing").fetchall()
    finally:
        db.close()
    return sum(1 for (entry,) in rows if json.loads(entry).get("resume_pending"))


def _recorded_rows(home):
    [ledger] = home.rglob("turns.db")
    with sqlite3.connect(ledger) as conn:
        return sorted(row[0] for row in conn.execute("SELECT turn_id FROM turns WHERE interrupted = 1"))


@pytest.mark.platforms("linux", "macos")
def test_a_stop_with_busy_turns_ends_before_the_watchdog(tmp_path):
    log, code, marks = _stop_in_child(tmp_path, exit_timeout_s=EXIT_TIMEOUT_S, drain_s=1.0, reserve_s=RESERVE_S)

    assert code == 0, log
    assert f"with {TURNS} active agent(s)" in log, "precondition: the turns outlived the drain\n" + log
    assert "tool kill still running" in log, "precondition: the sweep was left behind\n" + log
    assert marks["stop"] < WATCHDOG_S, log
    assert marks["exit"] < EXIT_TIMEOUT_S, log
    assert f"0 of {TURNS} agent(s) finalized" in log, log

    assert _resume_marks(tmp_path) == TURNS
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.platforms("linux", "macos")
def test_a_busy_stop_leaves_15_s_before_the_watchdog(tmp_path):
    """12-27 to 12-28, default gateway: five of five busy stops ended 1 to 4 s before the 50 s watchdog. This is that
    gateway's own budget (launchd 60 s, drain 30 s) with turns, a sweep and cleanups that use all they are given."""
    log, code, marks = _stop_in_child(tmp_path, exit_timeout_s=60.0, drain_s=30.0, busy=[0, 0.0])

    assert code == 0, log
    assert f"with {TURNS} active agent(s)" in log, "precondition: the turns outlived the drain\n" + log
    assert marks["stop"] <= 50.0 - 15.0, log
    assert _resume_marks(tmp_path) == TURNS
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.parametrize(("exit_timeout_s", "last_teardown_s", "by_signal", "armed_s", "planned_s"), [
    (60.0, None, True, 50.0, 35.0),
    (60.0, 16.0, True, 50.0, 35.0),
    (60.0, 40.0, True, 50.0, 45.0),  # a slow last teardown keeps half of the 10 s its drain had
    (30.0, None, True, 20.0, 17.5),  # so does a short ExitTimeOut
    (60.0, None, False, 90.0, 90.0),  # an in-band restart, and a host without launchd: no supervisor's clock
    (None, None, True, 90.0, 90.0),
])
def test_the_planned_end_of_a_stop(exit_timeout_s, last_teardown_s, by_signal, armed_s, planned_s):
    from types import SimpleNamespace

    from gateway.restart import planned_stop_end_s

    runner = SimpleNamespace(_launchd_exit_timeout_s=exit_timeout_s, _last_shutdown_teardown_s=last_teardown_s,
                             _stop_requested_by_signal=by_signal)
    assert planned_stop_end_s(runner, armed_s) == planned_s


@pytest.mark.platforms("linux", "macos")
def test_a_stop_during_a_compaction_commit_ends_before_the_watchdog(tmp_path):
    """12-27 09:16:55: the interrupt after the drain waited on the event loop for one chat's compaction commit, until
    the watchdog ended the process. The commit here outlives the watchdog."""
    log, code, marks = _stop_in_child(
        tmp_path, exit_timeout_s=EXIT_TIMEOUT_S, drain_s=1.0, reserve_s=RESERVE_S, api_grace_s=1, memory_s=0.0,
        sweep_hangs=False, commit_s=60.0)

    assert code == 0, log
    assert f"with {TURNS} active agent(s)" in log, "precondition: the turns outlived the drain\n" + log
    assert marks["stop"] < WATCHDOG_S, log
    assert _resume_marks(tmp_path) == TURNS
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.platforms("linux", "macos")
def test_the_exit_waits_for_turn_rows_the_stop_left_behind(tmp_path):
    """Rows of 1 s each: the stop gives up on them after 3 s and ends at about 9 s, the last lands at about 17 s."""
    log, code, marks = _stop_in_child(
        tmp_path, exit_timeout_s=60.0, drain_s=2.0, api_grace_s=1, memory_s=0.0, sweep_hangs=False,
        row_s=1.0, record_wait_s=3.0)

    assert code == 0, log
    assert "still being recorded after 3.0s" in log, "precondition: the stop went on without the rows\n" + log
    assert marks["stop"] < marks["exit"] < 60.0, log
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.platforms("linux", "macos")
def test_the_exit_waits_for_turn_rows_after_a_late_phase_raised(tmp_path):
    """Prism b0df195e1279 on 2208: such a stop sets no kill deadline. Rows of 2 s each need about 30 s; the exit
    gave them 1 s after the stop's end at about 11 s."""
    log, code, marks = _stop_in_child(
        tmp_path, exit_timeout_s=60.0, drain_s=2.0, api_grace_s=1, memory_s=0.0, sweep_hangs=False,
        row_s=2.0, record_wait_s=3.0, late_raise=True)

    assert code == 0, log
    assert "Gateway stop failed after the shutdown began" in log, "precondition: a late phase raised\n" + log
    assert marks["exit"] < 60.0, log
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("wall", [True, False], ids=["launchd", "foreground"])
def test_the_exit_waits_for_the_recovery_snapshots_the_stop_left_behind(tmp_path, wall):
    """Prism on 1665: the store refuses every transcript and each snapshot, then its only copy, takes 15 s. The stop
    goes on without them after 0.3 s each."""
    log, code, marks = _stop_in_child(
        tmp_path, exit_timeout_s=60.0, drain_s=1.0, api_grace_s=1, memory_s=0.0, sweep_hangs=False,
        record_wait_s=0.3, snapshot_s=15.0, wall=wall)

    assert code == 0, log
    assert marks["stop"] < 15.0, "precondition: the stop was over before any snapshot\n" + log
    kept = [json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "pending_messages").glob("pending-*.json")]
    assert {k["session_id"] for k in kept} == {turn_id.split(":")[0] for turn_id in marks["stop_turn_ids"]}, log


@pytest.mark.asyncio
@pytest.mark.parametrize("launchd_s", [None, 70.0], ids=["foreground", "launchd"])
async def test_a_transcript_may_be_written_until_the_watchdog_would_have_fired(monkeypatch, launchd_s):
    """Prism b3b971fbae42 on 1665: with no launchd the exit gave up at the adapter teardown's deadline, 3 s before
    the stop's watchdog, and kept 1 s more of it for the logs. Under launchd a stop whose later phase raised has only
    this bound too (39e1f99fa57f on 2208): the spare that stop plans to leave is not taken from it."""
    import threading
    from types import SimpleNamespace

    from gateway import run_exit_backstop as backstop
    from gateway.run import GatewayRunner
    from gateway.run_shutdown import GatewayShutdownMixin

    for name, value in (("_kill_deadline", None), ("_turn_records", None), ("_transcript_writes", []),
                        ("_writes_deadline", 0.0)):
        monkeypatch.setattr(backstop, name, value)
    release, waits, agent = threading.Event(), [], _RecordingAgent("s")
    agent._flush_messages_to_session_db = lambda _messages: release.wait(30.0)
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)
    runner._restart_requested, runner.adapters, runner._armed_shutdown_deadline_s = False, {}, 60.0
    runner._launchd_exit_timeout_s, runner._stop_requested_by_signal = launchd_s, launchd_s is not None
    monkeypatch.setattr(GatewayRunner, "_FINALIZE_TIMEOUT_S", 0.1)
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at, ctx.active_agents = backstop.time.monotonic(), {"k": agent}

    def wait(writes, timeout):
        waits.append((bool(writes), backstop.time.monotonic() + timeout))
        return SimpleNamespace(not_done=set())

    monkeypatch.setattr(backstop, "wait", wait)
    try:
        await GatewayRunner._stop_finalize_agents_and_adapters(runner, ctx)
        backstop.wait_for_shutdown_writes()
    finally:
        release.set()
    assert waits == [(True, pytest.approx(ctx.started_at + 60.0, abs=0.5))]


@pytest.mark.platforms("linux", "macos")
def test_a_stop_with_many_turns_cuts_its_drain(tmp_path):
    """12-25 14:42: 13 turns at the drain's start, none finished in its last 16 s, 2 s left before the watchdog."""
    log, code, marks = _stop_in_child(
        tmp_path, exit_timeout_s=60.0, drain_s=15.0, api_grace_s=1, memory_s=0.0, sweep_hangs=False,
        busy=[TURNS, 1.0])

    assert code == 0, log
    assert log.count(f"Shutdown drain cut to 1.0s (from 15.0s): {TURNS} turn(s) running at its start") == 1, log
    assert f"with {TURNS} active agent(s)" in log, "the turns are interrupted as after a full drain\n" + log
    assert marks["stop"] < 30.0, log
    assert _resume_marks(tmp_path) == TURNS
    assert _recorded_rows(tmp_path) == sorted(marks["stop_turn_ids"]), log


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "cron", "expected"), [
    (3, 0, (0.2, 0.2)), (3, 1, (0.2, 0.2)), (4, 0, (0.5, 0.7)), (4, 1, (0.5, 0.7)), (0, 0, (0.5, 0.7))])
async def test_only_a_busy_stop_cuts_its_drain(monkeypatch, tmp_path, caplog, limit, cron, expected):
    """Three turns run, through the real stop: a higher limit, or 0, leaves its drain as it was. A cut stop's
    teardown is not kept as what the next stop must reserve: that would shorten every later drain."""
    from unittest.mock import AsyncMock, MagicMock

    from gateway import run_exit_backstop as backstop
    from gateway.lifecycle_ledger import get_teardown_timing_path
    from gateway.run import GatewayRunner
    from tests.gateway.restart_test_helpers import make_restart_runner

    for name in ("_exit_deadline", "_kill_deadline"):  # the real stop sets them for the whole process
        monkeypatch.setattr(backstop, name, None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._stop_requested_by_signal, runner._launchd_exit_timeout_s = True, 60.0
    runner._restart_drain_timeout, runner._cron_drain_timeout = 0.5, 0.7
    runner._busy_drain_turns, runner._busy_drain_timeout = limit, 0.2
    runner._active_cron_job_count = lambda: cron
    runner._running_agents = {f"agent:main:telegram:dm:{n}": MagicMock(_session_messages=None) for n in range(3)}
    drains, drain = [], runner._drain_active_agents

    async def spy(timeout, cron_timeout=None):
        drains.append((timeout, cron_timeout))
        return await drain(timeout, cron_timeout)

    monkeypatch.setattr(runner, "_drain_active_agents", spy)
    monkeypatch.setattr(GatewayRunner, "_post_interrupt_grace_timeout", lambda _self: 0.0)
    await runner.stop()
    assert drains == [expected]
    cut = expected[0] == 0.2
    was = "0.7" if cron else "0.5"
    assert (f"Shutdown drain cut to 0.2s (from {was}s): 3 turn(s) running" in caplog.text) == cut
    assert ("Shutdown drain cut" in caplog.text) == cut
    assert get_teardown_timing_path().exists() == (not cut)


@pytest.mark.parametrize(("agent_yaml", "expected"), [
    ("", (12, 12.0)), ("  busy_drain_turns: 20\n  busy_drain_timeout: 7.5\n", (20, 7.5)),
    ("  busy_drain_turns: 0\n", (0, 12.0)), ("  busy_drain_turns: many\n  busy_drain_timeout: -1\n", (12, 12.0))])
def test_the_drain_cut_is_read_from_config_yaml(monkeypatch, tmp_path, agent_yaml, expected):
    import gateway.run as gateway_run

    (tmp_path / "config.yaml").write_text("agent:\n  max_turns: 9\n" + agent_yaml, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    assert gateway_run.GatewayRunner._load_busy_drain() == expected


@pytest.mark.parametrize("ending", ["still running", "over", "failed"])
def test_the_exit_says_how_many_turns_it_leaves_unacknowledged(monkeypatch, caplog, ending):
    from concurrent.futures import Future

    from gateway import run_exit_backstop as backstop

    monkeypatch.setattr(backstop, "_kill_deadline", None)
    monkeypatch.setattr(backstop, "_AFTER_TURN_RECORDS_S", backstop.POST_TEARDOWN_CLEANUP_TIMEOUT_S)  # no wait
    monkeypatch.setattr(backstop, "_turn_records", None)
    monkeypatch.setattr(backstop, "_writes_deadline", 0.0)
    writing: Future = Future()
    backstop.exit_after_turn_records(writing, lambda: ["s1:t:a", "s2:t:b"])
    if ending == "over":
        writing.set_result(0)
    elif ending == "failed":
        writing.set_exception(OSError("ledger is gone"))
    backstop.wait_for_shutdown_writes()
    assert "Exiting with 2 in-flight turn(s) still unacknowledged" in caplog.text
    assert f"(write {ending}): s1:t:a s2:t:b" in caplog.text
    assert ("ledger is gone" in caplog.text) == (ending == "failed")


def test_the_exit_is_quiet_when_every_turn_has_its_row(monkeypatch, caplog):
    from concurrent.futures import Future

    from gateway import run_exit_backstop as backstop

    monkeypatch.setattr(backstop, "_turn_records", None)
    written: Future = Future()
    written.set_result(2)
    backstop.exit_after_turn_records(written, list)
    backstop.wait_for_shutdown_writes()
    assert not caplog.records


def test_the_exit_names_the_transcripts_it_leaves_unwritten(monkeypatch, caplog):
    from concurrent.futures import Future

    from gateway import run_exit_backstop as backstop

    for name, value in (("_kill_deadline", None), ("_turn_records", None), ("_transcript_writes", []),
                        ("_writes_deadline", 0.0)):
        monkeypatch.setattr(backstop, name, value)
    written, writing = Future(), Future()
    written.set_result(None)
    backstop.shutdown_writes_may_run_until(backstop.time.monotonic() + 30.0)
    backstop.exit_after_transcripts([written])
    assert backstop._default_cleanup_timeout() == backstop.POST_TEARDOWN_CLEANUP_TIMEOUT_S, "nothing to wait for"
    backstop.exit_after_transcripts([writing])
    assert 20.0 < backstop._default_cleanup_timeout() - backstop._AFTER_TURN_RECORDS_S <= 30.0
    monkeypatch.setattr(backstop, "_AFTER_TURN_RECORDS_S", 60.0)  # no wait
    backstop.wait_for_shutdown_writes()
    assert "Exiting with 1 transcript write(s) still running" in caplog.text


def test_the_exit_gives_unwritten_turn_rows_what_the_watchdog_had_left(monkeypatch):
    """Prism b0df195e1279 on 2208: every transcript is written, the rows are not, and a later phase of the stop raised."""
    from concurrent.futures import Future

    from gateway import run_exit_backstop as backstop

    for name, value in (("_kill_deadline", None), ("_turn_records", None), ("_transcript_writes", []),
                        ("_writes_deadline", 0.0)):
        monkeypatch.setattr(backstop, name, value)
    transcript, rows = Future(), Future()
    transcript.set_result(None)
    backstop.exit_after_transcripts([transcript])
    backstop.exit_after_turn_records(rows, list)
    backstop.shutdown_writes_may_run_until(backstop.time.monotonic() + 30.0)
    assert 20.0 < backstop._default_cleanup_timeout() - backstop._AFTER_TURN_RECORDS_S <= 30.0
    rows.set_result(1)
    assert backstop._default_cleanup_timeout() == backstop.POST_TEARDOWN_CLEANUP_TIMEOUT_S, "nothing to wait for"


def test_a_turn_that_wrote_its_own_row_is_not_reported_missing(monkeypatch):
    """It ended by itself while the stop was recording the others, so the stop's write skips it."""
    from types import SimpleNamespace

    from gateway import run_exit_backstop as backstop
    from gateway.run import GatewayRunner

    monkeypatch.setattr(backstop, "_turn_records", None)
    monkeypatch.setattr("agent.turn_finalizer.emit_abandoned_session_ends", lambda *_a: 0)
    finishes, stuck = SimpleNamespace(_current_turn_id="a"), SimpleNamespace(_current_turn_id="b")
    runner = object.__new__(GatewayRunner)
    runner._abandonable_agents = lambda _active: [finishes, stuck]
    runner._start_turn_records({}).result(10.0)
    _future, missing = backstop._turn_records
    assert missing() == ["a", "b"]
    finishes._session_end_emitted_turn_id = finishes._session_end_done_turn_id = "a"
    assert missing() == ["a", "b"], "its hook returned, but nothing said the row was written"
    finishes._session_end_row_turn_id = "a"
    assert missing() == ["b"]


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
    monkeypatch.setattr(backstop, "_writes_deadline", 0.0)
    assert backstop._default_grace() == backstop.POST_TEARDOWN_EXIT_GRACE_S
    backstop.exit_no_later_than(backstop.time.monotonic() + 3.0)
    assert 2.0 < backstop._default_grace() <= 3.0
    backstop.exit_no_later_than(backstop.time.monotonic() - 5.0)
    assert backstop._default_grace() == 0.0
    backstop.exit_no_later_than(backstop.time.monotonic(), backstop.time.monotonic() + 8.0)
    assert 7.0 < backstop._default_cleanup_timeout() <= 8.0, "queued message writes may use launchd's last seconds"
    backstop.exit_no_later_than(backstop.time.monotonic(), backstop.time.monotonic() - 1.0)
    assert backstop._default_cleanup_timeout() == 0.0
    backstop.exit_no_later_than(backstop.time.monotonic())
    assert backstop._default_cleanup_timeout() == backstop.POST_TEARDOWN_CLEANUP_TIMEOUT_S


@pytest.mark.asyncio
@pytest.mark.parametrize(("configured", "expected"), [(0, 0), (2, 2), (60, 5.0), (None, 5.0)])
async def test_the_api_stop_grace_only_shortens_the_configured_one(configured, expected):
    import asyncio
    from types import SimpleNamespace

    from gateway.run_api import stop_gateway_api

    config = SimpleNamespace(timeout_graceful_shutdown=configured)
    server = SimpleNamespace(config=config, should_exit=False)
    await stop_gateway_api(SimpleNamespace(server=server, task=asyncio.ensure_future(asyncio.sleep(0))), grace=5.0)
    assert config.timeout_graceful_shutdown == expected
    assert server.should_exit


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
    # The flush returns only once the rows are written, or after 10 s.
    monkeypatch.setattr(GatewayRunner, "_flush_agent_transcript_at_shutdown",
                        staticmethod(lambda _agent: seen.append(recorded.wait(10.0))))

    async def nothing(*_a, **_k):
        return None

    for name in ("_finalize_session_off_loop", "_deliver_session_end_messages", "_cleanup_agent_resources_off_loop"):
        monkeypatch.setattr(GatewayRunner, name, nothing)
    await runner._finalize_shutdown_agents({"k": _RecordingAgent("s")})
    assert seen == [True]


class _RecordingAgent:
    """Its transcript, and what of it each flush put in the session store."""

    def __init__(self, session_id):
        self.session_id, self._session_messages, self.flushes = session_id, [{"role": "user"}], []

    def _flush_messages_to_session_db(self, messages):
        self.flushes.append(len(messages))


def _runner_that_cleans_up(monkeypatch, on_finalize):
    from gateway.run import GatewayRunner

    async def finalize(_self, *, session_id, **_kwargs):
        on_finalize(session_id)

    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(GatewayRunner, "_finalize_session_off_loop", finalize)
    for name in ("_deliver_session_end_messages", "_cleanup_agent_resources_off_loop"):
        monkeypatch.setattr(GatewayRunner, name, nothing)
    runner = object.__new__(GatewayRunner)
    runner._abandonable_agents = lambda _active: []
    return runner


@pytest.mark.asyncio
async def test_a_tool_round_recorded_during_another_agents_cleanup_is_flushed_before_its_own(monkeypatch):
    first, second = _RecordingAgent("first"), _RecordingAgent("second")
    flushed_when_finalized = {}

    def on_finalize(session_id):
        if session_id == "first":
            second._session_messages.append({"role": "tool"})
        else:
            flushed_when_finalized["second"] = list(second.flushes)

    runner = _runner_that_cleans_up(monkeypatch, on_finalize)
    assert await runner._finalize_shutdown_agents({"a": first, "b": second}) == 2
    assert flushed_when_finalized == {"second": [1, 2]}
    assert first.flushes == [1], "an unchanged transcript is not written again"


@pytest.mark.asyncio
@pytest.mark.parametrize("swapped", ["during the flush", "after the flush"])
async def test_a_closing_row_that_replaces_a_retry_marker_is_kept(monkeypatch, swapped):
    """The turn swaps its retry marker for the real closing row while the stop flushes, or once it has."""
    from agent.session_persistence import SessionPersistenceMixin

    class Marker(dict):
        def get(self, key, default=None):
            if swapped == "during the flush" and key == "_empty_terminal_sentinel":
                agent._session_messages[-1] = closing  # the turn's thread, between the check and the pop
            return super().get(key, default)

    class Agent(_RecordingAgent):
        _drop_trailing_empty_response_scaffolding = SessionPersistenceMixin._drop_trailing_empty_response_scaffolding

        def _flush_messages_to_session_db(self, messages):
            self.flushes.append(list(messages))

    first, agent = _RecordingAgent("first"), Agent("s")
    tool, closing = {"role": "tool"}, {"role": "assistant", "finish_reason": "interrupt_close"}
    agent._session_messages = [tool, Marker(role="assistant", _empty_terminal_sentinel=True)]

    def on_finalize(session_id):
        if session_id == "first" and swapped == "after the flush":
            agent._session_messages[-1] = closing

    runner = _runner_that_cleans_up(monkeypatch, on_finalize)
    await runner._finalize_shutdown_agents({"a": first, "b": agent})
    assert agent._session_messages == [tool, closing]
    assert agent.flushes == [[tool], [tool, closing]]


@pytest.mark.asyncio
async def test_a_tool_round_of_an_agent_the_budget_skips_is_flushed(monkeypatch):
    from gateway.run_shutdown_agent_cleanup import GatewayAgentCleanupMixin

    _done, changed, replaced, _idle = agents = [_RecordingAgent(str(n)) for n in range(4)]
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)

    async def out_of_time(_deadline, _label, steps):
        await steps[0]()
        changed._session_messages.append({"role": "tool"})
        replaced._session_messages = [{"role": "user", "content": "compacted"}]  # same count, another list
        return 1

    monkeypatch.setattr(GatewayAgentCleanupMixin, "_clean_up_until", staticmethod(out_of_time))
    assert await runner._finalize_shutdown_agents({a.session_id: a for a in agents}, deadline=0.0) == 1
    assert [a.flushes for a in agents] == [[1], [1, 2], [1, 1], [1]]


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_first", [True, False])
async def test_a_stalled_second_flush_holds_up_neither_the_loop_nor_the_other_transcripts(monkeypatch, stalled_first):
    import threading

    from gateway import run_shutdown_agent_cleanup as cleanup

    stalled, waiting = _RecordingAgent("stalled"), _RecordingAgent("waiting")
    release, write = threading.Event(), stalled._flush_messages_to_session_db
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)

    async def out_of_time(_deadline, _label, _steps):
        for agent in (stalled, waiting):
            agent._session_messages.append({"role": "tool"})
        stalled._flush_messages_to_session_db = lambda messages: (release.wait(), write(messages))
        return 0

    monkeypatch.setattr(cleanup.GatewayAgentCleanupMixin, "_clean_up_until", staticmethod(out_of_time))
    agents = [stalled, waiting] if stalled_first else [waiting, stalled]
    try:  # returns at all only if the stalled write is off the loop and bounded
        assert await runner._finalize_shutdown_agents({a.session_id: a for a in agents}, deadline=0.0) == 0
        assert (stalled.flushes, waiting.flushes) == ([1], [1, 2])
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_late_flush_does_not_wait_for_a_turn_worker(monkeypatch):
    """Turns that outlived the drain can hold every worker of a capped turn pool."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    first, second = _RecordingAgent("first"), _RecordingAgent("second")
    runner = _runner_that_cleans_up(monkeypatch, lambda session_id: (
        second._session_messages.append({"role": "tool"}) if session_id == "first" else None))
    release, runner._executor = threading.Event(), ThreadPoolExecutor(1)
    runner._executor.submit(release.wait)
    monkeypatch.setattr(type(runner), "_get_executor", lambda self: self._executor)
    monkeypatch.setattr(type(runner), "_FINALIZE_TIMEOUT_S", 2.0)
    try:
        await runner._finalize_shutdown_agents({"a": first, "b": second})
        assert second.flushes == [1, 2]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_a_transcript_the_store_refused_is_kept_and_tried_again(monkeypatch):
    """The real flush answers False, it does not raise, when the store is locked."""
    kept: list = []
    monkeypatch.setattr("gateway.shutdown_flush.flush_agent_history_to_file", lambda sid, m: kept.append((sid, len(m))))
    agent = _RecordingAgent("s")
    write, answers = agent._flush_messages_to_session_db, [False, True]
    agent._flush_messages_to_session_db = lambda messages: (write(messages), answers.pop(0))[1]
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)
    await runner._finalize_shutdown_agents({"k": agent})
    assert agent.flushes == [1, 1]
    assert kept == [("s", 1)]


@pytest.mark.asyncio
async def test_a_stalled_recovery_snapshot_holds_back_no_other_first_flush(monkeypatch):
    """Prism on 1620: a refused flush wrote its snapshot on the loop, before the next agent's first flush."""
    import threading

    refused, second = _RecordingAgent("refused"), _RecordingAgent("second")
    second_flushed, release, waited = threading.Event(), threading.Event(), []
    write, write_second = refused._flush_messages_to_session_db, second._flush_messages_to_session_db
    refused._flush_messages_to_session_db = lambda messages: (write(messages), False)[1]
    second._flush_messages_to_session_db = lambda messages: (write_second(messages), second_flushed.set())[0]

    def stalled_snapshot(_session_id, _messages):
        waited.append(second_flushed.wait(5.0))
        waited.append(release.wait(5.0))

    monkeypatch.setattr("gateway.shutdown_flush.flush_agent_history_to_file", stalled_snapshot)
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)
    monkeypatch.setattr(type(runner), "_FINALIZE_TIMEOUT_S", 0.3)
    try:
        assert await runner._finalize_shutdown_agents({"a": refused, "b": second}) == 2
        assert waited[0] is True, "the second transcript waited for the first one's snapshot"
        assert False not in waited, "the stop waited for the stalled snapshot"
        assert second.flushes == [1]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_transcripts_are_flushed_without_a_thread_to_spare(monkeypatch):
    def no_thread(*_a, **_k):
        raise RuntimeError("can't start new thread")

    agents = [_RecordingAgent(str(n)) for n in range(2)]
    runner = _runner_that_cleans_up(monkeypatch, lambda _session_id: None)
    monkeypatch.setattr(type(runner), "_get_or_create_pool", no_thread)
    await runner._finalize_shutdown_agents({a.session_id: a for a in agents})
    assert [a.flushes for a in agents] == [[1], [1]]
