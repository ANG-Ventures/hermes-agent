"""Windows gateway scan lists processes through psutil, not a wmic/Get-CimInstance spawn (t_e48a44b2).

On hosted windows-latest (no wmic) the Get-CimInstance listing ran into its 15 s timeout on every
scan, and ``hermes cron create`` scanned twice: ~33 s of a 43 s create. psutil answers in-process.
"""

from __future__ import annotations

import os
import subprocess
import sys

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
    argv = [sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(60)", "arg with space"]
    child = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    try:
        # The real interpreter printed, so a Windows venv launcher has already started it: the
        # listing and _kill_tree's children() snapshot both see launcher and interpreter.
        assert child.stdout.readline().strip() == "ready"
        rows = dict(gw._windows_process_commands())
    finally:
        _kill_tree(child.pid)
        child.wait()
        child.stdout.close()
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
    """Prism 34dc87963f5c. psutil caches Process objects across ``process_iter`` calls and each
    iterator with ``attrs`` rewrites ``.info``, so a concurrent scan for ``["name", "cmdline"]``
    (hermes_cli/browser_connect.py) swapped ``.info`` under the listing: ``KeyError: 'pid'`` on
    hosted Windows (job 147391744098). The race is forced, not waited for: the wrapped
    ``process_iter`` runs the other scan on the same cached Process right before yielding it."""
    psutil = pytest.importorskip("psutil")
    monkeypatch.setattr(gw, "_windows_process_listing", _no_spawn)
    monkeypatch.setattr(psutil, "pids", lambda: [os.getpid()])
    real_iter = psutil.process_iter
    # Cache this pid's Process so both scans below get the same object.
    for _proc in real_iter():
        pass
    raced = []

    def racing_iter(attrs=None, ad_value=None):
        for proc in real_iter(attrs, ad_value):
            for other in real_iter(["name", "cmdline"]):
                # Same cached object, so its .info is now the other scan's.
                assert other is proc
                raced.append(other.pid)
            yield proc

    monkeypatch.setattr(psutil, "process_iter", racing_iter)
    assert [pid for pid, _cmd in gw._windows_process_commands()] == [os.getpid()]
    assert raced == [os.getpid()]
