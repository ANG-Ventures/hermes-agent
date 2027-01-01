"""A desktop on an ssh host stops with its last user, and a finished sub-agent's agent-browser daemon is ended
(t_f593fad7: both ran for days on pool hosts). Real processes: the real ``launcher.sh`` on stub X/Xfce binaries, and the
watcher started the way the gateway starts it, with its text on stdin."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from bots.desktop import host_watch, runtime, sandbox_host
from terminal_backends import streams
from tests.bots.desktop.test_bot_desktop_idle_self_stop import _STUBS
from tests.waiting import wait_until
from tools.delegate_pool_placement import _HAND_BACK_SCRIPT

SCOPE = "/user.slice/session-9.scope"
pytestmark = [pytest.mark.platforms("linux"), pytest.mark.live_system_guard_bypass]


def _running(proc: subprocess.Popen) -> bool:
    """As the watcher reads it, a zombie has ended. ``poll()`` says None for a dead process until the thread that reaps it
    has stored the return code."""
    return bool(host_watch.Proc(proc.pid).born)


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
    for name, body in {"xfdesktop": '[ -z "$OPEN_EDITOR" ] || exec mousepad\n', "mousepad": "sleep 600; :\n"}.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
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

        def desktop(self, profile="default", num=4711, **env) -> tuple[Path, subprocess.Popen]:
            d = self.root / profile
            d.mkdir()
            (d / "launcher.sh").write_bytes(Path(sandbox_host.__file__).with_name("launcher.sh").read_bytes())
            proc = self.spawn(["bash", "launcher.sh"], cwd=d, PATH=f"{stubs}:{os.environ['PATH']}",
                              HERMES_BD_PROFILE=profile, HERMES_BD_DISPLAY_NUM=str(num), HERMES_BD_SOCKET=f"{d}/rfb.sock",
                              HERMES_BD_XAUTH=f"{d}/Xauthority", HERMES_BD_ENV_FILE=f"{d}/env", HERMES_BD_CONFIG_HOME=f"{d}/xdg", **env)
            (d / "launcher.pid").write_text(f"{proc.pid}\n", encoding="utf-8")
            wait_until((d / "env").exists, timeout=20, what="the desktop to publish its display")
            return d, proc

        def watch(self):
            # A CI runner is itself a systemd service, and a service's desktop is never a candidate: say "login scope".
            text, main, call = host_watch.source().rpartition("if __name__")
            text += f"Proc.cgroup = property(lambda p: {SCOPE!r}, lambda p, v: None)\n{main}{call}"
            subprocess.run(["bash", "-c", f"{host_watch.command(str(self.root))} 1 0.1"], input=text, text=True,
                           check=True, timeout=20)

    yield Host()
    for proc in started:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only test


@pytest.mark.parametrize("user", ["browser", "viewer", "editor from the dock"])
def test_a_desktop_stays_up_for_its_user_and_stops_after_the_last_one(host, user):
    d, desktop = host.desktop(OPEN_EDITOR="1" if user.startswith("editor") else "")

    def editors():
        return [p.pid for p in host_watch.own_processes().values() if p.comm == "mousepad" and p.sid == desktop.pid]
    if user.startswith("editor"):
        wait_until(editors, timeout=10, what="the editor to open")
        last = None
    elif user == "browser":
        last = host.spawn(["sleep", "600"], XAUTHORITY=f"{d}/Xauthority", DISPLAY=":4711")
    else:
        last = host.spawn(["bash", "-c", "sleep 600; :", f"{d}/rfb.sock"])
    host.watch()
    _unused_dir, unused = host.desktop("other", num=4712)  # its grace starts later: a wrong stop comes first
    wait_until(lambda: not _running(unused), timeout=30, what="the desktop nobody uses to stop")
    assert _running(desktop), "stopped under a live user"
    if last is None:
        os.kill(editors()[0], signal.SIGKILL)  # windows-footgun: ok — Linux-only test
    else:
        os.killpg(last.pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only test
    wait_until(lambda: not _running(desktop) and not (d / "launcher.pid").exists(), timeout=30,
               what="the unused desktop to stop")
    assert sandbox_host.parse_published((d / "env").read_text() if (d / "env").exists() else "") == {}


def test_a_desktop_run_elsewhere_or_by_a_service_is_not_a_candidate(host, monkeypatch):
    """The worker setup publishes its service's desktop under the same root, with the service's own directory as cwd."""
    d, desktop = host.desktop("daedalus")
    procs = host_watch.own_processes()
    procs[desktop.pid].cgroup = SCOPE
    assert list(host_watch.desktops(str(host.root), procs)) == [str(d)]
    procs[desktop.pid].cgroup = "/user.slice/app.slice/hermes-worker-desktop@daedalus.service"
    assert host_watch.desktops(str(host.root), procs) == {}
    procs[desktop.pid].cgroup = SCOPE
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
    if workspace == "absent for days":
        monkeypatch.setattr(host_watch, "ABSENT_AGE_S", -1.0)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    for run in runs:
        register = Path.home() / ".hermes-run" / "scopes" / run
        register.mkdir(parents=True)
        (register / f"{boot}_session-9.scope").touch()
    daemon = host.spawn(["sleep", "600"], AGENT_BROWSER_DAEMON="1")
    _in_scope(monkeypatch, daemon, *([host.spawn(["sleep", "600"])] if job else []))
    assert host_watch.end_helpers(str(host.workspaces), str(host.root)) is False  # no run of this watcher's own
    assert _running(daemon) is not ends


def _in_scope(monkeypatch, daemon, *jobs, comm="sleep"):
    """``daemon`` and ``jobs`` are in one login scope, everything else of this machine in another."""
    real, pids = host_watch.own_processes, {p.pid for p in (daemon, *jobs)}

    def own_processes():
        procs = real()
        for p in procs.values():
            p.cgroup = SCOPE if p.pid in pids else "/other.scope"
        return procs
    monkeypatch.setattr(host_watch, "own_processes", own_processes)
    wait_until(lambda: daemon.pid in real() and real()[daemon.pid].comm == comm, timeout=10, what="the daemon to exec")


def test_a_child_that_left_no_files_still_ends_its_browser_and_frees_the_desktop(host, monkeypatch):
    """The real hand-back removes an empty workspace and its marker; the browser's scope was never registered, as when
    it rode an ssh connection no shell command used. What counts is the run in its environment."""
    d, desktop = host.desktop()
    workspace = host.workspaces / "delegate-sa-0-a"
    workspace.mkdir(parents=True)
    shown = {"AGENT_BROWSER_DAEMON": "1", "XAUTHORITY": f"{d}/Xauthority"}
    daemon = host.spawn(["sleep", "600"], **shown, **{host_watch.RUN_ENV: "dlg-sa-0-a"})
    other = host.spawn(["sleep", "600"], **shown, **{host_watch.RUN_ENV: "dlg-sa-1-b"})  # a live child's
    job = host.spawn(["sleep", "600"])
    _in_scope(monkeypatch, daemon, job)
    subprocess.run([sys.executable, "-c", _HAND_BACK_SCRIPT, str(workspace), "9"], check=True, capture_output=True, timeout=20)
    assert list(host.workspaces.iterdir()) == []

    def look():
        return host_watch.end_helpers(str(host.workspaces), str(host.root), "dlg-sa-0-a")
    assert look() is True and _running(daemon)  # kept for the job, and looked at again
    os.killpg(job.pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only test
    wait_until(lambda: not _running(job), timeout=10, what="the job to end")
    assert look() is False and not _running(daemon)
    assert _running(other)
    procs = host_watch.own_processes()
    assert [p.pid for p in host_watch.split_users(str(d), procs[desktop.pid], procs)[1]] == [other.pid]


def test_a_desktop_started_again_while_the_old_one_stops_keeps_its_files(host, monkeypatch):
    d, desktop = host.desktop()
    _in_scope(monkeypatch, desktop, comm="bash")
    real = host_watch.end

    def end(procs):
        real(procs)
        (d / "launcher.pid").write_text("999999999\n", encoding="utf-8")
    monkeypatch.setattr(host_watch, "end", end)
    screens = host_watch.Desktops(str(host.root), 0.0)
    screens.tick()
    screens.tick()
    assert not _running(desktop) and (d / "launcher.pid").exists() and (d / "env").exists()


def test_a_desktop_marked_to_stay_up_outlives_every_watcher(host, monkeypatch):
    """The mark is its profile's ``idle_stop_minutes: 0``; another profile's watcher, or a hand-back's, honours it."""
    d, marked = host.desktop()
    (d / host_watch.KEEP_UP).touch()
    _d, other = host.desktop("other", num=4712)
    daemon = host.spawn(["sleep", "600"], AGENT_BROWSER_DAEMON="1", **{host_watch.RUN_ENV: "dlg-sa-0-a"})
    _in_scope(monkeypatch, daemon)
    host_watch.watch(str(host.root), str(host.workspaces), "dlg-sa-0-a", 0.2, 0.1)  # returns: nothing left to wait for
    assert not _running(daemon) and not _running(other)
    assert _running(marked)


@pytest.mark.parametrize(("ssh", "idle_s", "does"), [(True, 1800.0, "watch"), (False, 1800.0, None), (True, 0.0, "mark")])
def test_a_desktop_started_or_adopted_over_ssh_gets_a_watcher_or_the_mark(monkeypatch, ssh, idle_s, does):
    sent = []

    def run_in(env, argv, *, stdin=None, **_kw):
        if host_watch.KEEP_UP in argv[-1]:
            sent.append((argv[-1], stdin))
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    monkeypatch.setattr(streams, "run_in", run_in)
    monkeypatch.setattr(streams, "shell_joined", lambda env: ssh)
    monkeypatch.setattr(runtime, "idle_stop_seconds", lambda: idle_s)
    monkeypatch.setattr(sandbox_host, "_published", lambda env, rdir: {"DISPLAY": ":20"})
    env = type("Env", (), {"user": "ace", "get_temp_dir": lambda self: "/t"})()
    sandbox_host.start(env, "default", geometry="1x1")
    root = "/t/hermes-bot-desktop-ace"
    mark = f"{root}/default/{host_watch.KEEP_UP}"
    assert sent == {"watch": [(f"rm -f {mark}; {host_watch.command(root)}", host_watch.source().encode())],
                    "mark": [(f"touch {mark}", None)], None: []}[does]
