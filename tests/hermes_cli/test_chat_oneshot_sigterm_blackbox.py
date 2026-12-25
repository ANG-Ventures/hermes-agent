"""``hermes chat --oneshot`` stopped at its caller's deadline must still leave a blackbox ``turns`` row.

2026-12-11 02:37: a ``timeout 420 hermes chat --oneshot -Q`` Gemini probe run through the terminal
tool hit the tool's 420 s deadline while retrying after two HTTP 502s. The terminal tool stops a
command with ``_kill_process_group_posix``: SIGTERM, then SIGKILL 1 s later. The single-query
SIGTERM handler slept a 1.5 s interrupt grace before anything wrote the turn, so SIGKILL landed
first and turn ``20261211_023007_1ae447:...:080446ec`` kept two ``turn_api_calls`` with no
``turns`` row (blackbox-orphan-guard 12-10/12-11, t_6d360c1b).

Since the v0.23.0 merge the turn runs on the shared gateway, which outlives the kill and writes the
row itself, after the caller is gone. The dying client names its signal on ``session.interrupt``
(``terminal_error``), so the row still says ``signal_15`` and a killed run is told from a stopped one
(t_b687e9bd). A kanban worker's in-process turn: tests/cli/test_kanban_signal_blackbox_turn.py.

RED: drop ``terminal_error`` from ``GatewayAgent.interrupt`` (quiet), the ``_stop_turn_on_kill`` call in
``GatewayChatView.run`` (stream-json, -z), or the stamp in ``SessionAuthority.interrupt`` (all).

A real one-shot child talks to a loopback provider that answers 502 twice and
then holds the retry open; the parent stops it with the terminal tool's own kill function.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


class _Provider(BaseHTTPRequestHandler):
    hits: list = []
    release = threading.Event()

    def log_message(self, *_a):
        pass

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("content-length") or 0))
        if "chat/completions" not in self.path:
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.hits.append(self.path)
        if len(self.hits) <= 2:
            out = json.dumps({"error": {"message": "agy worker deadline exceeded", "type": "server_error"}}).encode()
            self.send_response(502)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        self.release.wait(120)  # the retry the caller's deadline cuts

    do_GET = do_POST


@pytest.mark.skipif(os.name != "posix" or not hasattr(signal, "SIGHUP"), reason="POSIX signals")
@pytest.mark.parametrize("argv", [
    pytest.param(["chat", "-q", "say hi", "--oneshot", "-Q"], id="quiet"),
    pytest.param(["chat", "-q", "say hi", "--format", "stream-json"], id="stream-json"),
    pytest.param(["-z", "say hi"], id="z"),
])
def test_caller_deadline_kill_mid_retry_leaves_an_interrupted_turns_row(tmp_path, argv):
    from plugins.blackbox import orphans
    from terminal_backends.local import _kill_process_group_posix

    handler = type("_P", (_Provider,), {"hits": [], "release": threading.Event()})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default: loopback-model\n  provider: custom\n"
        f"  base_url: http://127.0.0.1:{srv.server_address[1]}/v1\n  api_key: dummy\n"
        "plugins:\n  enabled:\n    - blackbox\n"
        "blackbox:\n  enabled: true\n  alerts_enabled: false\n  retention_days: 3650\n"
    )
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("HERMES_KANBAN") and k not in ("PYTEST_CURRENT_TEST", "HERMES_SIGTERM_GRACE")}
    env.update(HERMES_HOME=str(home), PYTHONPATH=str(REPO), HERMES_DISABLE_LAZY_INSTALLS="1")
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "hermes"), *argv],
        cwd=home, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 120
        while len(handler.hits) < 3 and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert len(handler.hits) >= 3 and proc.poll() is None, (handler.hits, proc.poll())
        _kill_process_group_posix(proc)  # the terminal tool's deadline kill: TERM, 1 s, KILL
        proc.wait(timeout=10)
    finally:
        handler.release.set()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        srv.shutdown()
    db = home / "blackbox" / "turns.db"
    deadline = time.monotonic() + 30
    while True:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            calls = conn.execute("SELECT turn_id, http_status FROM turn_api_calls ORDER BY seq").fetchall()
            turns = conn.execute("SELECT turn_id, interrupted, terminal_error FROM turns").fetchall()
        if turns or time.monotonic() > deadline:
            break
        time.sleep(0.1)
    assert [status for _tid, status in calls] == [502, 502], calls
    assert turns == [(calls[0][0], 1, "signal_15")], (turns, proc.stderr.read()[-2000:])
    assert orphans.scan([str(db)], since=0, settle_before=1e12) == {str(db): []}


def test_a_gateway_older_than_the_field_still_gets_the_stop():
    """New CLI code on disk, the gateway not restarted yet: it refuses ``terminal_error``, the turn must still stop."""
    from types import SimpleNamespace

    from hermes_cli.gateway_agent import GatewayAgent
    from hermes_cli.gateway_client import GatewayRPCError

    calls = []

    def call(method, **params):
        calls.append(params)
        if "terminal_error" in params:
            raise GatewayRPCError("invalid_params", 4001)

    agent = GatewayAgent.__new__(GatewayAgent)
    agent.__dict__.update(connection=SimpleNamespace(call=call), _generation=3, _interrupt_sent_at=None)
    agent.session_id = "s"
    agent._turn_terminal_error = ("", "signal_15")
    agent.interrupt()
    plain = {"session_id": "s", "execution_generation": 3, "timeout": 5}
    assert calls == [{**plain, "terminal_error": "signal_15"}, plain]
