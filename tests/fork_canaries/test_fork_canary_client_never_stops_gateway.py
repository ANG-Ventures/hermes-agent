"""Fork canary: no client on a newer tree stops the gateway that is running; only ``hermes gateway`` verbs do.

2026-12-23 22:22:44 (t_2f060952): the dashboard restarted on the parity tree and its session relay called
``ensure_gateway_runtime``. The default gateway, still on the old code, answered ``identify`` without
``runtime_protocol``, so ensure wrote a planned-stop marker for it and sent SIGTERM. No restart was approved.

The stand-in here is a real process that answers the control socket the way that gateway did. The clients are the
real ones, in their own processes. A signalled stand-in or a marker in its home is RED. The stand-in records SIGTERM
and stays up, and the test then kills the client, so a RED run never gets as far as starting a real gateway.

RED: default ``replace_existing`` to True in ``hermes_cli/gateway_runtime.py::ensure_gateway_runtime``.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="POSIX control socket"),
    pytest.mark.spawns_gateway_lookalike,  # the stand-in, reaped by its fixture
]

_OLD_GATEWAY = r'''
import json, os, signal, socket, sys
sys.path.insert(0, sys.argv[2])
from gateway.status import get_process_start_time
home = sys.argv[1]
me = {"protocol": 1, "kind": "hermes-gateway", "pid": os.getpid(), "hermes_home": home,
      "start_time": get_process_start_time(os.getpid()), "supervisor": "launchd"}
os.umask(0o177)
signal.signal(signal.SIGTERM, lambda *_: open(os.path.join(home, "signalled"), "w").close())
server = socket.socket(socket.AF_UNIX)
server.bind(os.path.join(home, "gateway.sock"))
server.listen(8)
print("up", flush=True)
while True:
    peer, _ = server.accept()
    with peer:
        request = json.loads(peer.makefile().readline() or "{}")
        ok = request.get("verb") == "identify"
        with open(os.path.join(home, "asked"), "a") as f:
            f.write(str(request.get("verb")) + "\n")
        peer.sendall(json.dumps({"protocol": 1, "id": request.get("id"), "ok": ok,
                                 **({"result": me} if ok else {"error": "unknown verb"})}).encode() + b"\n")
'''


@pytest.fixture
def old_gateway():
    root = Path(tempfile.mkdtemp(prefix="gwc", dir="/tmp")).resolve()  # no-tmp: ok — AF_UNIX path limit
    home = root / ".hermes"
    home.mkdir(mode=0o700)
    dist = root / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><head></head><body></body></html>", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "PYTEST_"))}
    env.update(HOME=str(root), HERMES_HOME=str(home), PYTHONPATH=str(REPO_ROOT), HERMES_WEB_DIST=str(dist))
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, "-c", _OLD_GATEWAY, str(home), str(REPO_ROOT)], env=env,
                                stdout=subprocess.PIPE, text=True)
        assert proc.stdout.readline().strip() == "up"
        yield SimpleNamespace(proc=proc, home=home, root=root, env=env)
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
        shutil.rmtree(root, ignore_errors=True)


def _signalled(gw):
    return (gw.home / "signalled").exists()


def _run_client(gw, argv, until=lambda: False, timeout=120):
    """Run a real client until it exits, *until* holds or the gateway is signalled; (its exit code, its output)."""
    out = gw.root / "client.out"
    with open(out, "wb") as sink:
        client = subprocess.Popen([sys.executable, *argv], env=gw.env, cwd=gw.root, stdin=subprocess.DEVNULL,
                                  stdout=sink, stderr=sink)
    try:
        deadline = time.monotonic() + timeout
        while client.poll() is None and not _signalled(gw) and not until():
            assert time.monotonic() < deadline, out.read_text(errors="replace")[-3000:]
            time.sleep(0.05)
        return client.poll(), out.read_text(errors="replace")
    finally:
        client.kill()
        client.wait()


def _assert_untouched(gw):
    assert "identify" in (gw.home / "asked").read_text(), "the client never reached the running gateway"
    assert not _signalled(gw), "the client sent the running gateway SIGTERM"
    assert gw.proc.poll() is None, f"the client stopped the running gateway (rc {gw.proc.returncode})"
    assert not list(gw.home.glob(".gateway-planned-stop*")), "a planned-stop marker was written for it"


_CONNECT = """
import asyncio
from hermes_cli.gateway_client import connect_gateway
async def main():
    async with connect_gateway():
        pass
asyncio.run(main())
"""
_WEBAPP = """
from hermes_constants import get_hermes_home
from hermes_cli.webapp_launcher import _ensure
_ensure(get_hermes_home())
"""


@pytest.mark.parametrize("argv", [
    ["-m", "hermes_cli.main", "gateway", "ensure", "--json", "--timeout", "20"],
    ["-m", "hermes_cli.main", "gateway", "attach", "--start", "--timeout", "20"],
    ["-m", "hermes_cli.main", "gateway", "attach", "--recover", "--timeout", "20"],
    ["-c", _CONNECT],  # chat, cron and the kanban worker
    ["-c", _WEBAPP],
], ids=["ensure", "attach-start", "attach-recover", "connect", "webapp"])
def test_a_client_command_leaves_the_running_gateway_alone(old_gateway, argv):
    code, output = _run_client(old_gateway, argv)
    _assert_untouched(old_gateway)
    assert code
    assert "hermes gateway restart" in output  # says what to do instead


def test_starting_the_dashboard_leaves_the_running_gateway_alone(old_gateway):
    log = old_gateway.home / "logs" / "gui.log"

    def relay_gave_its_verdict():  # from here on the relay only discovers
        return log.exists() and "session relay: gateway unavailable" in log.read_text(errors="replace")

    code, output = _run_client(old_gateway, ["-m", "hermes_cli.main", "dashboard", "--no-open", "--skip-build",
                                             "--host", "127.0.0.1", "--port", "0"], until=relay_gave_its_verdict)
    _assert_untouched(old_gateway)
    assert code is None and relay_gave_its_verdict(), output[-3000:]


def test_webapp_leaves_a_gateway_running_that_started_before_the_webapp_was_on(tmp_path, monkeypatch, capsys):
    """Prism ca93877ae13b: the first ``hermes webapp`` saved ``webapp.enabled`` and restarted the running gateway."""
    import argparse

    from hermes_cli import webapp_launcher as launcher
    (tmp_path / "config.yaml").write_text("model: x\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(launcher, "_build", lambda args: None)
    monkeypatch.setattr(launcher, "_ensure", lambda home: None)
    monkeypatch.setattr(launcher, "_control", lambda home, verb, params=None: (
        {"ok": True, "result": {"state": "off"}} if verb == "webapp-status" else {"ok": False, "error": "off"}))
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    args = argparse.Namespace(no_open=True, status=False, sign_out=False, build_only=False, force_build=False,
                              skip_build=True, host=None, port=None)
    assert launcher.cmd_webapp(args) == 1
    assert not [argv for argv in ran if "gateway" in argv], "hermes webapp ran a gateway command"
    assert "hermes gateway restart" in capsys.readouterr().out


def test_a_full_client_attaches_to_a_sessions_only_gateway_and_does_not_stop_it(tmp_path, monkeypatch):
    """The other stop inside ensure: Desktop and ``hermes webapp`` ended an idle ``--sessions-only`` gateway."""
    from hermes_cli import gateway_runtime as runtime, gateway_runtime_replace as replace
    ready = runtime.GatewayDiscovery("ready", runtime.GatewayEndpoint(
        profile_id="p", instance_id="i", authority_epoch=1, runtime_protocol=1, api_origin="http://127.0.0.1:1",
        supervisor="none", capabilities=frozenset({"session-authority-v1"}), sessions_only=True))
    monkeypatch.setattr(runtime, "_update_fenced", lambda homes: False)
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda home, timeout=2.0: ready)
    monkeypatch.setattr(runtime, "_owner_has_live_work", lambda home: False)
    monkeypatch.setattr(replace, "replace_incompatible_owner", lambda *a, **k: pytest.fail("stopped a running gateway"))
    assert runtime.ensure_gateway_runtime(tmp_path, timeout=5) is ready
