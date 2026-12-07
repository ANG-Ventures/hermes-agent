"""``hermes -z`` stopped by SIGTERM mid-turn must still leave a blackbox ``turns`` row.

2026-12-04 12:09: a hand-fired plutus run (``hermes -z``) was stopped with
``detached-run --stop`` (SIGTERM to its session). The one-shot path installed no
handler, so the default disposition ended the process mid-turn and turn
``20261204_120902_e5cb39:...:62877a5f`` kept three ``turn_api_calls`` rows with no
``turns`` row (blackbox-orphan-guard 12-05 09:43, t_29caf852). The real SIGTERM is
delivered to a child process running the real ``_run_and_exit_oneshot``.
"""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TID = "20261204_120902_e5cb39:0762d427-67d5-4df7-8eaa-e59de5ca6ed0:62877a5f"

_CHILD_HEAD = textwrap.dedent(
    """
    import os, signal, sys, threading, time
    from types import SimpleNamespace
    from agent.usage_pricing import CanonicalUsage
    from plugins import blackbox
    from plugins.blackbox import store
    from hermes_cli import lifecycle
    import hermes_cli.main as cli_main
    import hermes_cli.oneshot as oneshot

    import hermes_cli.cron as cli_cron
    import tools.delegate_tool_registry as registry

    # Read by the one-shot handler at install time. Short (5 s) only where the scenario waits the whole
    # budget (lock, stalled); a 2 s bound on a record that should finish lost the row on a loaded
    # runner (assert None == (1,), t_e1695b5d).
    cli_cron._abandon_record_wait_secs = lambda: float(sys.argv[3])
    blackbox._config = lambda: {"enabled": True, "alerts_enabled": False,
                                "record_subagents": True, "retention_days": 3650}
    store._connect().close()

    def invoke_hook(name, **kwargs):
        if name == "on_session_end":
            blackbox._on_session_end(**kwargs)
        elif name == "on_turn_abandoned":
            blackbox._on_turn_abandoned(**kwargs)
        return []

    lifecycle.invoke_hook = invoke_hook
    tid = sys.argv[1]
    blackbox._on_session_start(session_id=tid.split(":")[0])
    blackbox.record_api_call(
        turn_id=tid, seq=0, ts=100.0, provider="claude-alr", model="claude-fable-5-2",
        usage=CanonicalUsage(input_tokens=10, output_tokens=5), api_mode="anthropic_messages",
        sub_key=None, attribution="wire", http_status=200, relay_synthetic=False, route_id=None,
    )

    def publish_live_agent():
        oneshot._LIVE_AGENT = SimpleNamespace(
            session_id=tid.split(":")[0], _current_turn_id=tid, _current_task_id=tid.split(":")[1],
            model="claude-fable-5-2", platform="cli", provider="claude-alr", context_compressor=None,
            _blackbox_turn_calls=(tid, []), _session_messages=None, _chat_id=None,
            _active_children=[], _active_children_lock=threading.Lock(),
        )

    scenario = sys.argv[2]
    if scenario == "repeat":
        # A second signal lands while the record holds blackbox._provisional_lock.
        real_usage = store.ledger_turn_usage

        def ledger_turn_usage(turn_id):
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.5)
            return real_usage(turn_id)

        store.ledger_turn_usage = ledger_turn_usage

    if scenario == "ignored":
        # Launched under nohup: SIGHUP arrives inherited as SIG_IGN and must stay ignored.
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    if scenario == "stalled":
        # stdout is a pipe whose reader stopped draining: flush() never returns.
        class _StalledStream:
            def write(self, data):
                return len(data)

            def flush(self):
                threading.Event().wait()

        sys.stdout = _StalledStream()

    def run_oneshot(*a, **k):
        # A turn in flight: the agent is published, then the stop arrives.
        publish_live_agent()
        if scenario == "ignored":
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.5)
            return 0
        if scenario == "lock":
            # Main thread interrupted inside delegate registration (holds _active_subagents_lock).
            registry._active_subagents_lock.acquire()
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(30)
        return 0

    oneshot.run_oneshot = run_oneshot
    cli_main._run_and_exit_oneshot("q")
    """
)


# lock and stalled wait out the whole join, so their bound stays short; the rest must finish the record.
_RECORD_WAIT = {"lock": 5.0, "stalled": 5.0}


def _run_child(tmp_path, scenario):
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(REPO)}
    env.pop("PYTEST_CURRENT_TEST", None)
    started = time.monotonic()
    try:
        argv = [sys.executable, "-c", _CHILD_HEAD, TID, scenario, str(_RECORD_WAIT.get(scenario, 15.0))]
        proc = subprocess.run(argv, cwd=REPO, env=env, capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired:
        pytest.fail(f"hermes -z hung after the signal ({scenario})")
    return proc, time.monotonic() - started


def _turns_row(tmp_path):
    db = tmp_path / "blackbox" / "turns.db"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM turn_api_calls WHERE turn_id = ?", (TID,)).fetchone()[0] == 1
        return conn.execute("SELECT interrupted FROM turns WHERE turn_id = ?", (TID,)).fetchone()


posix_only = pytest.mark.skipif(not hasattr(signal, "SIGHUP") or os.name != "posix", reason="POSIX signals")


@posix_only
def test_sigterm_mid_turn_writes_an_interrupted_turns_row(tmp_path):
    proc, _ = _run_child(tmp_path, "plain")
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, proc.stderr[-2000:])
    assert _turns_row(tmp_path) == (1,)


@posix_only
def test_second_signal_during_the_record_neither_hangs_nor_records_twice(tmp_path):
    # Before the fired-once guard + helper thread, the nested handler waited on the
    # _provisional_lock its own outer frame held, and the process hung until SIGKILL.
    proc, _ = _run_child(tmp_path, "repeat")
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, proc.stderr[-2000:])
    assert _turns_row(tmp_path) == (1,)


@posix_only
def test_signal_while_main_thread_holds_a_record_lock_exits_within_the_bound(tmp_path):
    # The record waits on _active_subagents_lock the interrupted main thread holds: the
    # handler must still exit after the bounded join (2 s in the child), not deadlock.
    proc, elapsed = _run_child(tmp_path, "lock")
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, proc.stderr[-2000:])
    assert elapsed < 20, elapsed
    # The parent is emitted before the child lookups that wait on that lock (Prism 1bca894a8f3b).
    assert _turns_row(tmp_path) == (1,)


@posix_only
def test_stalled_stdout_does_not_block_the_exit(tmp_path):
    # The flush runs inside the bounded join (Prism 9bea78ff57ed); on the main thread it hung forever.
    proc, elapsed = _run_child(tmp_path, "stalled")
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, proc.stderr[-2000:])
    assert elapsed < 20, elapsed
    assert _turns_row(tmp_path) == (1,)


@posix_only
def test_inherited_sighup_ignore_survives_the_install(tmp_path):
    # nohup-launched one-shot: SIGHUP is SIG_IGN on entry; the recorder must not replace it,
    # so a hangup mid-turn neither interrupts the turn nor exits 129.
    proc, _ = _run_child(tmp_path, "ignored")
    assert proc.returncode == 0, (proc.returncode, proc.stderr[-2000:])
