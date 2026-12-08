"""Windows gateway scan lists processes through psutil, not a wmic/Get-CimInstance spawn (t_e48a44b2).

On hosted windows-latest (no wmic) the Get-CimInstance listing ran into its 15 s timeout on every
scan, and ``hermes cron create`` scanned twice: ~33 s of a 43 s create. psutil answers in-process.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from hermes_cli import gateway as gw


def _no_spawn(*_a, **_kw):
    raise AssertionError("the process listing must not spawn wmic/powershell when psutil is importable")


def test_psutil_listing_returns_real_child_with_windows_quoting(monkeypatch):
    pytest.importorskip("psutil")
    monkeypatch.setattr(gw, "_windows_process_listing", _no_spawn)
    argv = [sys.executable, "-c", "import time; time.sleep(60)", "arg with space"]
    child = subprocess.Popen(argv)
    try:
        rows = dict(gw._windows_process_commands())
    finally:
        child.kill()
        child.wait()
    assert child.pid in rows
    assert rows[child.pid] == subprocess.list2cmdline(argv)
    assert '"arg with space"' in rows[child.pid]


def test_scan_matches_gateway_with_spaced_path_from_psutil_rows(monkeypatch):
    monkeypatch.setattr(gw, "is_windows", lambda: True)
    command = subprocess.list2cmdline(
        [r"C:\Program Files\Hermes\python.exe", "-m", "hermes_cli.main", "gateway", "run"])
    monkeypatch.setattr(gw, "_windows_process_commands", lambda: [(987654, command), (987655, "")])
    assert gw._scan_gateway_pids(set(), all_profiles=True) == [987654]


def test_without_psutil_falls_back_to_the_list_output(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)  # import psutil -> ImportError
    listing = "CommandLine=python.exe -m hermes_cli.main gateway run\nProcessId=4242\n\n"
    monkeypatch.setattr(gw, "_windows_process_listing", lambda: listing)
    assert gw._windows_process_commands() == [(4242, "python.exe -m hermes_cli.main gateway run")]
    monkeypatch.setattr(gw, "_windows_process_listing", lambda: None)
    assert gw._windows_process_commands() is None
