"""A desktop on an ssh host stops with its last user, and a finished sub-agent's agent-browser daemon is ended
(t_f593fad7: both ran for days on pool hosts). Real processes: the real ``launcher.sh`` on stub X/Xfce binaries, and the
watcher started the way the gateway starts it, with its text on stdin."""
from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
import threading
from pathlib import Path

import pytest

from bots.desktop import host_watch, runtime, sandbox_host
from terminal_backends import streams
from tests.bots.desktop.test_bot_desktop_idle_self_stop import _STUBS
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux"), pytest.mark.live_system_guard_bypass]


def _running(proc: subprocess.Popen) -> bool:
    return proc.poll() is None


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The ssh host: its HOME, a desktop root, ``spawn`` for processes on it."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    (tmp_path / "root").mkdir()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in _STUBS.items():
        (stubs / name).write_text(body, encoding="utf-8")
        (stubs / name).chmod(0o755)
    started: list[subprocess.Popen] = []

    class Host:
        root, workspaces = tmp_path / "root", tmp_path / "workspaces"

        def spawn(self, argv, cwd=tmp_path, **env):
            proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **env}, start_new_session=True,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            started.append(proc)
            threading.Thread(target=proc.wait, daemon=True).start()  # reaped at once, as init does on the host
            return proc

        def desktop(self, profile="default", num=4711) -> tuple[Path, subprocess.Popen]:
            d = self.root / profile
            d.mkdir()
            (d / "launcher.sh").write_bytes(Path(sandbox_host.__file__).with_name("launcher.sh").read_bytes())
            proc = self.spawn(["bash", "launcher.sh"], cwd=d, PATH=f"{stubs}:{os.environ['PATH']}",
                              HERMES_BD_PROFILE=profile, HERMES_BD_DISPLAY_NUM=str(num), HERMES_BD_SOCKET=f"{d}/rfb.sock",
                              HERMES_BD_XAUTH=f"{d}/Xauthority", HERMES_BD_ENV_FILE=f"{d}/env", HERMES_BD_CONFIG_HOME=f"{d}/xdg")
            (d / "launcher.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
            wait_until((d / "env").exists, timeout=20, what="the desktop to publish its display")
            return d, proc

        def watch(self):
            subprocess.run(["bash", "-c", f"{host_watch.command(str(self.root))} 1 0.1"], input=host_watch.source(), text=True,
                           check=True, timeout=20)

    yield Host()
    for proc in started:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only test


@pytest.mark.parametrize("user", ["browser", "viewer"])
def test_a_desktop_stays_up_for_its_user_and_stops_after_the_last_one(host, user):
    d, desktop = host.desktop()
    if user == "browser":
        last = host.spawn(["sleep", "600"], XAUTHORITY=f"{d}/Xauthority", DISPLAY=":4711")
    else:
        last = host.spawn(["bash", "-c", "sleep 600; :", f"{d}/rfb.sock"])
    _unused_dir, unused = host.desktop("other", num=4712)
    host.watch()
    wait_until(lambda: not _running(unused), timeout=30, what="the desktop nobody uses to stop")
    assert _running(desktop), "stopped under a live user"
    os.killpg(last.pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only test
    wait_until(lambda: not _running(desktop) and not (d / "launcher.pid").exists(), timeout=30,
               what="the unused desktop to stop")
    assert sandbox_host.parse_published((d / "env").read_text() if (d / "env").exists() else "") == {}


def test_a_desktop_run_elsewhere_or_by_a_service_is_not_a_candidate(host, monkeypatch):
    """The worker setup publishes its service's desktop under the same root, with the service's own directory as cwd."""
    d, desktop = host.desktop("daedalus")
    procs = host_watch.own_processes()
    assert list(host_watch.desktops(str(host.root), procs)) == [str(d)]
    procs[desktop.pid].cgroup = "/user.slice/app.slice/hermes-worker-desktop@daedalus.service"
    assert host_watch.desktops(str(host.root), procs) == {}
    procs[desktop.pid].cgroup = "/user.slice/session-1.scope"
    published = host.root / "published"
    published.mkdir()
    (published / "launcher.pid").write_text(str(desktop.pid), encoding="utf-8")
    assert list(host_watch.desktops(str(host.root), procs)) == [str(d)]


@pytest.mark.parametrize(("runs", "workspace", "job", "ends"), [
    (["dlg-sa-0-a"], "dated", False, True),
    (["dlg-sa-0-a"], "there", False, False),              # still running
    (["dlg-sa-0-a"], "dated", True, False),               # a job it left in the scope may drive the browser
    (["dlg-sa-0-a", "run7-t_x"], "dated", False, False),  # the scope also served a kanban run
    ([], "dated", False, False),                          # nobody's
    (["dlg-sa-0-a"], "absent", False, False),             # maybe another gateway's live child
    (["dlg-sa-0-a"], "absent for days", False, True),
])
def test_only_a_finished_delegations_browser_daemon_is_ended(host, monkeypatch, runs, workspace, job, ends):
    path = host.workspaces / "delegate-sa-0-a"
    host.workspaces.mkdir()
    if workspace in ("dated", "there"):
        path.mkdir()
    if workspace == "dated":
        Path(f"{path}{host_watch.KEEP_SUFFIX}").write_text("{}", encoding="utf-8")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    for run in runs:
        register = Path.home() / ".hermes-run" / "scopes" / run
        register.mkdir(parents=True)
        scope = register / f"{boot}_session-9.scope"
        scope.touch()
        if workspace == "absent for days":
            os.utime(scope, (1, 1))
    daemon = host.spawn(["sleep", "600"], AGENT_BROWSER_DAEMON="1")
    in_scope = {daemon.pid, host.spawn(["sleep", "600"]).pid if job else None}
    real = host_watch.own_processes

    def own_processes():
        procs = real()
        for p in procs.values():
            p.cgroup = "/user.slice/session-9.scope" if p.pid in in_scope else "/other.scope"
        return procs
    monkeypatch.setattr(host_watch, "own_processes", own_processes)
    wait_until(lambda: daemon.pid in real() and real()[daemon.pid].comm == "sleep", timeout=10, what="the daemon to exec")
    assert host_watch.end_helpers(str(host.workspaces), str(host.root)) is job
    assert _running(daemon) is not ends


@pytest.mark.parametrize(("ssh", "idle_s", "watched"), [(True, 1800.0, True), (False, 1800.0, False), (True, 0.0, False)])
def test_a_desktop_started_or_adopted_over_ssh_gets_a_watcher(monkeypatch, tmp_path, ssh, idle_s, watched):
    sent = []

    def run_in(env, argv, *, stdin=None, **_kw):
        if stdin is not None:
            sent.append((shlex.split(argv[-1]), stdin))
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    monkeypatch.setattr(streams, "run_in", run_in)
    monkeypatch.setattr(streams, "shell_joined", lambda env: ssh)
    monkeypatch.setattr(runtime, "idle_stop_seconds", lambda: idle_s)
    monkeypatch.setattr(sandbox_host, "_published", lambda env, rdir: {"DISPLAY": ":20"})
    env = type("Env", (), {"user": "ace", "get_temp_dir": lambda self: "/t"})()
    sandbox_host.start(env, "default", geometry="1x1")
    root = ["python3", "-", host_watch.NAME, "/t/hermes-bot-desktop-ace", ""]
    assert sent == ([(root, host_watch.source().encode())] if watched else [])
