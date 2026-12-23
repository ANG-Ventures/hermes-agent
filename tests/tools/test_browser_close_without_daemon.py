"""t_f4bb5b6b: ``agent-browser close`` starts a daemon and a browser when the session has none, so cleanup must
not issue it. A fake ``agent-browser`` executable on PATH records every argv it is started with."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from types import SimpleNamespace

import pytest

from tools import browser_tool as bt
from tools import browser_tool_cloud as cloud
from tools import browser_tool_install as install
from tools import browser_tool_lifecycle as lifecycle
from tools import browser_tool_real_profile as real_profile
from tools import browser_tool_session as bts

pytestmark = pytest.mark.skipif(os.name == "nt", reason="unix control socket")


@pytest.fixture
def cli(monkeypatch, tmp_path):
    """Calls recorded by the fake CLI, and a short tmpdir holding the per-session socket dirs."""
    log = tmp_path / "argv.log"
    exe = tmp_path / "bin" / "agent-browser"
    exe.parent.mkdir()
    exe.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\necho '{{\"success\":true,\"data\":{{}}}}'\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(exe.parent), prepend=os.pathsep)
    root = tempfile.mkdtemp(prefix="ab", dir="/tmp")  # AF_UNIX path cap: tmp_path is too deep
    monkeypatch.setattr(bt, "_socket_safe_tmpdir", lambda: root)
    monkeypatch.setattr(bt, "_is_camofox_mode", lambda: False)
    monkeypatch.setattr(bts, "_browser_in_sandbox", lambda: False)
    monkeypatch.setattr(bts, "_agent_browser_command_env", lambda _dir: dict(os.environ))
    monkeypatch.setattr(bts, "_browser_command_preflight", lambda: {"browser_cmd": shutil.which("agent-browser")})
    monkeypatch.setattr(install, "_find_agent_browser", lambda *a, **k: shutil.which("agent-browser"))
    monkeypatch.setattr(cloud, "_get_browser_engine", lambda: "auto")
    monkeypatch.setattr(lifecycle, "_start_browser_cleanup_thread", lambda: None)
    monkeypatch.setattr(bt, "_active_sessions", {})
    yield SimpleNamespace(calls=lambda: log.read_text(encoding="utf-8").splitlines() if log.exists() else [], root=root)
    shutil.rmtree(root, ignore_errors=True)


def _daemon(root: str, session: str, name: str) -> socket.socket:
    """A listening control socket where the CLI's daemon puts it."""
    d = os.path.join(root, f"agent-browser-{session}")
    os.makedirs(d, exist_ok=True)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(os.path.join(d, f"{name}.sock"))
    s.listen(4)
    return s


def _open_session(name: str, cdp_url=None) -> None:
    bt._active_sessions["t"] = {"session_name": name, "bb_session_id": None, "cdp_url": cdp_url, "features": {}}


def test_cleanup_of_a_never_opened_session_makes_no_cli_call(cli):
    _open_session("h_a")
    lifecycle.cleanup_browser("t")
    assert cli.calls() == []
    assert "t" not in bt._active_sessions


def test_cleanup_after_the_daemon_exited_makes_no_cli_call(cli):
    _open_session("h_a")
    _daemon(cli.root, "h_a", "h_a").close()  # the socket file stays behind, nobody listens
    lifecycle.cleanup_browser("t")
    assert cli.calls() == []
    assert not os.path.exists(os.path.join(cli.root, "agent-browser-h_a"))


@pytest.mark.parametrize("cdp_url,daemon,argv", [
    (None, "h_a", "--session h_a --json close"),
    ("ws://127.0.0.1:9/x", "default", "--cdp ws://127.0.0.1:9/x --json close"),  # --cdp runs as session "default"
])
def test_cleanup_with_a_live_daemon_closes_exactly_once(cli, cdp_url, daemon, argv):
    _open_session("h_a", cdp_url)
    with _daemon(cli.root, "h_a", daemon):
        lifecycle.cleanup_browser("t")
    assert cli.calls() == [argv]


def test_real_profile_close_needs_a_live_daemon(cli, monkeypatch):
    monkeypatch.setattr(bts, "_browser_in_sandbox", lambda: True)  # this daemon is on the host either way
    real_profile._agent_browser_close_session("rp")
    assert cli.calls() == []
    with _daemon(cli.root, "rp", "rp"):
        real_profile._agent_browser_close_session("rp")
    assert cli.calls() == ["--session rp close"]


@pytest.fixture
def sandbox(monkeypatch, tmp_path):
    """The terminal backend's sandbox, played by local subprocesses."""
    from tools.bot_desktop import runtime, sandbox_host
    from tools.environments import streams
    ran: list = []

    def run_in(_env, argv, **_kw):
        ran.append(argv)
        return subprocess.run(argv, capture_output=True) if argv[0] == "bash" else SimpleNamespace(returncode=0)

    monkeypatch.setattr(bts, "_browser_in_sandbox", lambda: True)
    monkeypatch.setattr(runtime, "_sandbox_env", lambda create=False: object())
    monkeypatch.setattr(sandbox_host, "_user_for", lambda _env: None)
    monkeypatch.setattr(bts, "_sandbox_socket_dir", lambda _env, lease="": str(tmp_path))
    monkeypatch.setattr(streams, "run_in", run_in)
    return SimpleNamespace(dir=tmp_path, clis=lambda: [a for a in ran if a[0] != "bash"], run_in=run_in, streams=streams)


def test_sandbox_daemon_is_looked_up_in_the_sandbox(sandbox, monkeypatch):
    info = {"session_name": "h_a"}
    assert bts._browser_daemon_absent(info)
    bts._sandbox_close_daemon("h_a")
    assert sandbox.clis() == []

    (sandbox.dir / "h_a.pid").write_text(str(os.getpid()), encoding="utf-8")
    assert not bts._browser_daemon_absent(info)
    assert bts._browser_daemon_absent({"session_name": "h_a", "cdp_url": "ws://x"})  # looks for default.pid
    bts._sandbox_close_daemon("h_a")
    assert sandbox.clis() == [["agent-browser", "--session", "h_a", "close"]]

    # An unreachable sandbox proves nothing: keep closing.
    monkeypatch.setattr(sandbox.streams, "run_in", lambda *a, **k: SimpleNamespace(returncode=255))
    assert not bts._browser_daemon_absent({"session_name": "h_gone"})
