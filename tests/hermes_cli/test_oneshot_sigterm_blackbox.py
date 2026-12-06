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
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TID = "20261204_120902_e5cb39:0762d427-67d5-4df7-8eaa-e59de5ca6ed0:62877a5f"

_CHILD = textwrap.dedent(
    """
    import os, signal, sys, threading, time
    from types import SimpleNamespace
    from agent.usage_pricing import CanonicalUsage
    from plugins import blackbox
    from plugins.blackbox import store
    from hermes_cli import lifecycle
    import hermes_cli.main as cli_main
    import hermes_cli.oneshot as oneshot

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

    def run_oneshot(*a, **k):
        # A turn in flight: the agent is published, then the stop arrives.
        oneshot._LIVE_AGENT = SimpleNamespace(
            session_id=tid.split(":")[0], _current_turn_id=tid, _current_task_id=tid.split(":")[1],
            model="claude-fable-5-2", platform="cli", provider="claude-alr", context_compressor=None,
            _blackbox_turn_calls=(tid, []), _session_messages=None, _chat_id=None,
            _active_children=[], _active_children_lock=threading.Lock(),
        )
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(30)
        return 0

    oneshot.run_oneshot = run_oneshot
    cli_main._run_and_exit_oneshot("q")
    """
)


@pytest.mark.skipif(not hasattr(signal, "SIGTERM") or os.name != "posix", reason="POSIX signals")
def test_sigterm_mid_turn_writes_an_interrupted_turns_row(tmp_path):
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(REPO)}
    env.pop("PYTEST_CURRENT_TEST", None)
    proc = subprocess.run([sys.executable, "-c", _CHILD, TID], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, proc.stderr[-2000:])

    db = tmp_path / "blackbox" / "turns.db"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM turn_api_calls WHERE turn_id = ?", (TID,)).fetchone()[0] == 1
        row = conn.execute("SELECT interrupted FROM turns WHERE turn_id = ?", (TID,)).fetchone()
    assert row == (1,)
