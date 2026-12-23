"""Importing tui_gateway.server must keep the crash hooks installed before it (`hermes gateway run` has one)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]


def _run(tmp_path: Path, script: str) -> tuple[subprocess.CompletedProcess, str]:
    home = tmp_path / "hermes"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home), "PYTHONPATH": str(REPO)}
    proc = subprocess.run([sys.executable, "-c", script], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=120, stdin=subprocess.DEVNULL)
    log = home / "logs" / "tui_gateway_crash.log"
    return proc, log.read_text(encoding="utf-8") if log.exists() else ""


@pytest.mark.parametrize("kind", ["main", "thread"])
def test_prior_hook_still_runs_and_crash_is_logged(tmp_path, kind):
    proc, log = _run(tmp_path, f"""
import sys, threading
def boom(): raise RuntimeError("boom-{kind}")
sys.excepthook = lambda t, v, tb: print("PRIOR main", v, file=sys.stderr)
threading.excepthook = lambda a: print("PRIOR thread", a.exc_value, file=sys.stderr)
import tui_gateway.server
if {kind!r} == "main": boom()
t = threading.Thread(target=boom); t.start(); t.join()
""")
    assert proc.stderr.count(f"PRIOR {kind} boom-{kind}") == 1, proc.stderr
    assert log.count(f"RuntimeError: boom-{kind}") == 1


def test_default_hooks_unchanged(tmp_path):
    """No prior hook: main thread prints one traceback; a thread crash prints only the one-line summary."""
    proc, log = _run(tmp_path, """
import threading
import tui_gateway.server
def boom(): raise RuntimeError("boom-thread")
t = threading.Thread(target=boom); t.start(); t.join()
raise RuntimeError("boom-main")
""")
    assert proc.returncode == 1
    assert proc.stderr.count("Traceback (most recent call last)") == 1, proc.stderr
    assert log.count("RuntimeError: boom-") == 2


def test_gateway_exit_marker_says_crash(tmp_path):
    """The real hook `hermes gateway run` installs: the exit marker must read crash, not clean."""
    proc, _ = _run(tmp_path, """
from hermes_cli.observability import shared_metrics_process as smp, shared_metrics_update
shared_metrics_update._collection_on = lambda: True
smp._report_dead_markers = lambda *a: None
smp.begin_process("gateway")
import tui_gateway.server
raise RuntimeError("boom")
""")
    markers = list((tmp_path / "hermes/telemetry/shared_metrics/process_markers").glob("gateway-*.json"))
    assert len(markers) == 1, proc.stderr
    marker = json.loads(markers[0].read_text(encoding="utf-8"))
    assert (marker["state"], marker["crash_class"]) == ("crash", "runtime_error"), proc.stderr
