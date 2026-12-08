"""Windows gateway scan lists processes through psutil, not a wmic/Get-CimInstance spawn (t_e48a44b2).

On hosted windows-latest (no wmic) the Get-CimInstance listing ran into its 15 s timeout on every
scan, and ``hermes cron create`` scanned twice: ~33 s of a 43 s create. psutil answers in-process.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import pytest

from hermes_cli import gateway as gw


def _no_spawn(*_a, **_kw):
    raise AssertionError("the process listing must not spawn wmic/powershell when psutil is importable")


def _kill_tree(pid: int) -> None:
    """Kill ``pid`` and every descendant: a Windows venv python.exe is a launcher that runs the
    real interpreter as its child, and killing the launcher alone leaves that child behind."""
    import psutil
    try:
        root = psutil.Process(pid)
        procs = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        return
    for proc in procs:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=10)


# platforms("any"): the Windows unit lane selects `platforms and not integration`, and this is the
# only test that lists a real process through psutil (Prism 61aed2aecdc8).
@pytest.mark.platforms("any")
def test_psutil_listing_returns_real_child_with_windows_quoting(monkeypatch):
    pytest.importorskip("psutil")
    monkeypatch.setattr(gw, "_windows_process_listing", _no_spawn)
    argv = [sys.executable, "-c", "import time; time.sleep(60)", "arg with space"]
    child = subprocess.Popen(argv)
    try:
        rows = dict(gw._windows_process_commands())
    finally:
        _kill_tree(child.pid)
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


@pytest.mark.platforms("any")
def test_listing_survives_a_concurrent_scan_with_other_attrs(monkeypatch):
    """Control for Prism 34dc87963f5c. psutil caches Process objects across ``process_iter`` calls
    and each iterator rewrites ``.info`` with its own attrs, so a scan for ``["name", "cmdline"]``
    (hermes_cli/browser_connect.py) could in principle swap ``.info`` between this listing's
    assignment and its ``info["pid"]`` read. The table is narrowed to this process so both iterators
    hit the same cached object on every step. It has not gone red: 0 KeyError in 61,824 calls
    (CPython 3.14.7) and 79,822 calls against 4 overlapping threads (free-threaded 3.14.8)."""
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr(gw, "_windows_process_listing", _no_spawn)
    monkeypatch.setattr(psutil, "pids", lambda: [os.getpid()])
    stop = threading.Event()

    def other_scan():
        while not stop.is_set():
            for _proc in psutil.process_iter(["name", "cmdline"]):
                pass

    thread = threading.Thread(target=other_scan, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            assert [pid for pid, _cmd in gw._windows_process_commands()] == [os.getpid()]
    finally:
        stop.set()
        thread.join(timeout=10)
