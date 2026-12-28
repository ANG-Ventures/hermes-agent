"""Tests for the SSH remote execution environment backend."""

import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent import execution
from terminal_backends.ssh import SSHEnvironment
from terminal_backends import ssh as ssh_env
from tests.waiting import wait_until

# A real sshd to run against: scripts/ci/start_test_sshd.sh starts a throwaway one
# and prints these (the remote-backends CI lane exports them). HERMES_TEST_* rather
# than the product's TERMINAL_SSH_* so the hermetic conftest, which blanks
# TERMINAL_SSH_KEY as a credential, cannot strip them before the tests read them.
_SSH_HOST = os.getenv("HERMES_TEST_SSH_HOST", "")
_SSH_USER = os.getenv("HERMES_TEST_SSH_USER", "")
_SSH_PORT = int(os.getenv("HERMES_TEST_SSH_PORT", "22"))
_SSH_KEY = os.getenv("HERMES_TEST_SSH_KEY", "")

_has_ssh = bool(_SSH_HOST and _SSH_USER)
_REAL_POPEN = subprocess.Popen  # TestBuildSSHCommand mocks subprocess.Popen/run module-wide

requires_ssh = pytest.mark.skipif(
    not _has_ssh,
    reason="HERMES_TEST_SSH_HOST / HERMES_TEST_SSH_USER not set (scripts/ci/start_test_sshd.sh)",
)


def _run(command, task_id="ssh_test", **kwargs):
    from tools.terminal_tool import terminal_tool
    return json.loads(terminal_tool(command, task_id=task_id, **kwargs))


def _cleanup(task_id="ssh_test"):
    # The env is cached under the resolved key ("default" without a session key), not
    # the raw task id: cleaning the raw id was a no-op that let one test's env leak
    # into the next.
    from tools.terminal_tool import _resolve_container_task_id
    from terminal_backends.lifecycle import cleanup_vm
    cleanup_vm(_resolve_container_task_id(task_id))


class TestBuildSSHCommand:

    @pytest.fixture(autouse=True)
    def _mock_connection(self, monkeypatch):
        monkeypatch.setattr("terminal_backends.ssh.subprocess.run",
                            lambda *a, **k: subprocess.CompletedProcess([], 0))
        monkeypatch.setattr("terminal_backends.ssh.subprocess.Popen",
                            lambda *a, **k: MagicMock(stdout=iter([]),
                                                      stderr=iter([]),
                                                      stdin=MagicMock()))
        monkeypatch.setattr("terminal_backends.environment.time.sleep", lambda _: None)

    @pytest.mark.platforms("posix")
    def test_base_flags(self, monkeypatch):
        # ControlMaster (a Unix-socket per-uid control dir) is POSIX-only (#73927);
        # Windows is covered by test_controlmaster_gated_off_on_windows.
        monkeypatch.setattr(ssh_env, "_SSH_MULTIPLEX", True)
        env = SSHEnvironment(host="h", user="u")
        cmd = " ".join(env._build_ssh_command())
        for flag in ("ControlMaster=auto", "ControlPersist=300",
                      "BatchMode=yes", "StrictHostKeyChecking=accept-new",
                      # A silent peer drops the master instead of hanging every command.
                      "ServerAliveInterval=5", "ServerAliveCountMax=2"):
            assert flag in cmd

    @pytest.mark.parametrize("multiplex", [True, False])
    def test_keepalive_flags(self, monkeypatch, multiplex):
        """t_c20e3ec8: a host that dies mid-command sends no RST/FIN; without ServerAlive* the call
        hangs to the tool timeout. With multiplexing this argv also starts the ControlMaster, the
        process that owns the TCP connection, so the flags must ride every built command."""
        monkeypatch.setattr(ssh_env, "_SSH_MULTIPLEX", multiplex)
        env = SSHEnvironment(host="h", user="u")
        argv = env._build_ssh_command()
        for opt in ("ServerAliveInterval=5", "ServerAliveCountMax=2"):
            assert argv[argv.index(opt) - 1] == "-o"
        assert argv.index("ServerAliveInterval=5") < argv.index("u@h")

    def test_controlmaster_gated_off_on_windows(self, monkeypatch):
        """#73927: Windows OpenSSH has no Unix-domain ControlMaster, so the
        ControlPath/ControlMaster/ControlPersist options must be omitted —
        passing them fails the connection with 'getsockname failed'."""
        monkeypatch.setattr(ssh_env, "_SSH_MULTIPLEX", False)
        env = SSHEnvironment(host="h", user="u")
        cmd = " ".join(env._build_ssh_command())
        assert "ControlMaster" not in cmd
        assert "ControlPath" not in cmd
        assert "ControlPersist" not in cmd
        # Non-multiplex flags must still be present — the backend works,
        # just without connection pooling.
        assert "BatchMode=yes" in cmd
        assert "StrictHostKeyChecking=accept-new" in cmd
        assert "ServerAliveInterval=5" in cmd
        assert env._build_ssh_command()[-1] == "u@h"

    def _capture_run_bash(self, monkeypatch, env, cmd="echo ok"):
        captured = {}

        def _fake_popen(cmd, stdin_data=None, **kwargs):
            captured["cmd"], captured["env"] = cmd, kwargs.get("env")
            return MagicMock()

        monkeypatch.setattr(ssh_env, "_popen_bash", _fake_popen)
        env._run_bash(cmd)
        return captured

    def test_run_bash_forwards_passthrough_by_sendenv_never_in_remote_argv(self, monkeypatch):
        """#14091: allowlisted names travel as ``-o SendEnv=NAME`` with values only in the ssh client env;
        provider credentials on the allowlist stay behind; a .env value fills an unset shell var."""
        from terminal_backends import env_passthrough

        env = SSHEnvironment(host="h", user="u")
        monkeypatch.setenv("NEXTCLOUD_URL", "https://next.example")
        monkeypatch.delenv("NEXTCLOUD_PASS", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-forward")
        monkeypatch.setattr(env_passthrough, "get_all_passthrough",
                            lambda: frozenset({"NEXTCLOUD_URL", "NEXTCLOUD_PASS", "OPENAI_API_KEY"}))
        monkeypatch.setattr(ssh_env, "load_hermes_env_vars", lambda: {"NEXTCLOUD_PASS": "from-dotenv"})

        captured = self._capture_run_bash(monkeypatch, env)

        sent = {a.split("=", 1)[1] for a in captured["cmd"] if a.startswith("SendEnv=")}
        assert sent == {"NEXTCLOUD_URL", "NEXTCLOUD_PASS"}
        assert captured["env"]["NEXTCLOUD_URL"] == "https://next.example"
        assert captured["env"]["NEXTCLOUD_PASS"] == "from-dotenv"
        remote_text = " ".join(captured["cmd"])
        assert "https://next.example" not in remote_text and "from-dotenv" not in remote_text
        assert "sk-must-not-forward" not in remote_text

    def test_run_bash_without_passthrough_inherits_env_unchanged(self, monkeypatch):
        from terminal_backends import env_passthrough

        monkeypatch.setattr(env_passthrough, "get_all_passthrough", lambda: frozenset())
        captured = self._capture_run_bash(monkeypatch, SSHEnvironment(host="h", user="u"))
        assert not any(a.startswith("SendEnv=") for a in captured["cmd"])
        assert captured["env"] is None

    def test_run_bash_skips_passthrough_when_disabled_under_multiplex(self, monkeypatch):
        """Regression for #166472: ``passthrough_env=False`` never touches secret_scope or SendEnv."""
        from agent import secret_scope
        from terminal_backends import env_passthrough

        monkeypatch.setattr(env_passthrough, "get_all_passthrough", lambda: frozenset({"MY_SERVICE_KEY"}))
        secret_scope.set_multiplex_active(True)
        try:
            env = SSHEnvironment(host="h", user="u", sync_files=False, passthrough_env=False)
            captured = self._capture_run_bash(monkeypatch, env)
        finally:
            secret_scope.set_multiplex_active(False)

        assert not any(a.startswith("SendEnv=") for a in captured["cmd"])
        assert captured["env"] is None
        assert env._snapshot_excluded_passthrough_names() == ()
    def _run_remote_text_locally(self, captured, tmp_path):
        """Run the remote ``bash -c`` text the way the pool host's shell would, with a bare env."""
        remote = " ".join(captured["cmd"][captured["cmd"].index("u@h") + 1:])
        with _REAL_POPEN(["sh", "-c", remote], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                         env={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}) as proc:
            return proc.communicate(timeout=20)[0].strip()

    def test_placed_worker_shell_carries_task_and_host_workspace(self, monkeypatch, tmp_path):
        """t_dad3fadc: a placed worker's remote shell had HERMES_KANBAN_TASK/WORKSPACE empty on every
        pool host (kanbanw and owner login alike): ssh carries no env. The task id and the HOST
        workspace (the placement's TERMINAL_CWD, not the Studio path) ride the command, with an owner
        marker no remote pid can equal, so a remote ``hermes`` never takes the grant."""
        monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps(
            {"host": "ace-media", "env": {"TERMINAL_CWD": "/Volumes/fleet-scratch/workspaces/default/t_abc"}}))
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
        monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "/Users/x/.hermes/kanban/workspaces/t_abc")
        monkeypatch.setenv("HERMES_KANBAN_DB", "/Users/x/.hermes/kanban.db")
        env = SSHEnvironment(host="h", user="u")
        captured = self._capture_run_bash(
            monkeypatch, env,
            'echo "$HERMES_KANBAN_TASK|$HERMES_KANBAN_WORKSPACE|$HERMES_KANBAN_OWNER_PID|${HERMES_KANBAN_DB-unset}"')
        task, ws, owner, db = self._run_remote_text_locally(captured, tmp_path).split("|")
        assert (task, ws, db) == ("t_abc", "/Volumes/fleet-scratch/workspaces/default/t_abc", "unset")
        with pytest.raises(ValueError):
            int(owner)  # owns_kanban_worker_authority() refuses a non-pid marker
        assert owner

    def test_unplaced_or_delegated_shell_gets_no_kanban_identity(self, monkeypatch, tmp_path):
        """No placement (a plain ssh backend) or a delegate_task child: nothing is exported."""
        from agent import delegation_context

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
        monkeypatch.setattr(execution, "_PROCESS", execution.from_process_env())  # as every entry point does at start
        probe = 'echo "[${HERMES_KANBAN_TASK-}]"'
        monkeypatch.delenv("KANBAN_WORKER_PLACEMENT", raising=False)
        captured = self._capture_run_bash(monkeypatch, SSHEnvironment(host="h", user="u"), probe)
        assert self._run_remote_text_locally(captured, tmp_path) == "[]"
        monkeypatch.setenv("KANBAN_WORKER_PLACEMENT", json.dumps({"host": "h", "env": {"TERMINAL_CWD": "/w"}}))
        monkeypatch.setattr(delegation_context, "is_delegated_child_process_context", lambda: True)
        captured = self._capture_run_bash(monkeypatch, SSHEnvironment(host="h", user="u"), probe)
        assert self._run_remote_text_locally(captured, tmp_path) == "[]"

    def test_run_bash_tags_remote_command_with_its_run_token(self, monkeypatch):
        """t_44017fbc: the remote ``bash -c`` records its pid where the kill path can find it."""
        env = SSHEnvironment(host="h", user="u")
        proc = MagicMock()
        captured = {}
        monkeypatch.setattr(ssh_env, "_popen_bash", lambda cmd, stdin_data=None, **kw: captured.update(cmd=cmd) or proc)
        assert env._run_bash("echo ok") is proc
        token = proc._hermes_run_token
        assert token and len(token) == 32
        assert captured["cmd"][-7:-4] == ["exec", "sh", "-c"]
        remote = shlex.split(captured["cmd"][-1])[0]
        assert ssh_env._run_preamble(token, "_vr_runtime") in remote
        assert ssh_env._run_pidfile(token) in remote

    @pytest.mark.parametrize("kill, signals", [("_kill_process", "TERM KILL"), ("_force_kill_process", "KILL")])
    def test_kill_reaches_the_remote_group_and_the_client(self, monkeypatch, kill, signals):
        """t_44017fbc: killing only the local ssh client left the remote tree running for 30+ h. The
        remote kill is launched, not waited for (``launch_remote_kill``); a hard exit sends KILL only."""
        env = SSHEnvironment(host="h", user="u")
        launched = []
        monkeypatch.setattr(ssh_env, "launch_remote_kill", lambda argv, **kw: launched.append(argv))
        proc = MagicMock(_hermes_run_token="ab12")
        getattr(env, kill)(proc)
        proc.kill.assert_called_once()
        (argv,) = launched
        assert argv[-2] == "u@h" and argv[-1].startswith("sh -c ")
        assert ssh_env._run_pidfile("ab12") in argv[-1] and f"for sig in {signals};" in argv[-1]


def _group_sleeps(pgid):
    import psutil
    out = []
    for p in psutil.process_iter(["name"]):
        try:
            if p.info["name"] == "sleep" and os.getpgid(p.pid) == pgid:
                out.append(p)
        except (ProcessLookupError, psutil.Error):
            pass
    return out


def _pidfile(token):
    return os.path.expandvars(ssh_env._run_pidfile(token))


@pytest.fixture(autouse=True)
def _isolate_pidfile_env(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("HERMES_SSH_RUNTIME_PIDFILES", raising=False)


@pytest.fixture
def runtime_dir(monkeypatch):
    """Use a private directory on Linux tmpfs, not pytest's disk-backed tmp_path."""
    import tempfile

    if not os.path.isdir("/dev/shm") or not os.access("/dev/shm", os.W_OK):
        pytest.skip("requires writable Linux tmpfs")
    with tempfile.TemporaryDirectory(prefix="hermes pidfiles '", dir="/dev/shm") as directory:
        monkeypatch.setenv("XDG_RUNTIME_DIR", directory)
        yield Path(directory)


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
@pytest.mark.parametrize("location", ["runtime", "missing", "wrong-mode", "wrong-owner", "disabled"])
def test_pidfile_location(location, monkeypatch, tmp_path, runtime_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    setup = ""
    if location == "missing":
        monkeypatch.delenv("XDG_RUNTIME_DIR")
    if location == "wrong-mode":
        runtime_dir.chmod(0o755)
    if location == "wrong-owner":
        # Unprivileged CI cannot chown a private directory to another user. Inject only
        # the failed ownership result; the real cwd, tmpfs and 0700 checks still run.
        setup = 'function [ { if [[ $1 == -O && $2 == . ]]; then return 1; fi; builtin [ "$@"; }\n'
    if location == "disabled":
        monkeypatch.setenv("HERMES_SSH_RUNTIME_PIDFILES", "0")

    token = uuid.uuid4().hex
    legacy = _pidfile(token)
    runtime_pid = runtime_dir / os.path.basename(legacy)
    if location == "runtime":
        expected, unexpected = runtime_pid, tmp_path / ".hermes-run"
    else:
        expected, unexpected = legacy, runtime_pid
    body = f'[ -f {shlex.quote(str(expected))} ] && [ ! -e {shlex.quote(str(unexpected))} ]'
    subprocess.run(["bash", "-c", setup + ssh_env._run_preamble(token) + body],
                   stdin=subprocess.DEVNULL, check=True, timeout=10)
    assert not os.path.exists(expected)


@pytest.mark.parametrize("outer_runtime", [False, True], ids=["absent", "valid"])
@pytest.mark.parametrize("login_shell", ["sh", "fish"])
def test_runtime_dir_lookup_ignores_bash_startup_override(
    login_shell, outer_runtime, monkeypatch, tmp_path, runtime_dir,
):
    shell = shutil.which(login_shell)
    if shell is None:
        pytest.skip(f"requires {login_shell}")
    shell_argv = [shell, "--no-config", "-c"] if login_shell == "fish" else [shell, "-c"]
    monkeypatch.setenv("HOME", str(tmp_path))
    alternate = runtime_dir / "from-bash"
    alternate.mkdir(mode=0o700)
    if not outer_runtime:
        monkeypatch.delenv("XDG_RUNTIME_DIR")
    startup = tmp_path / "bash-env"
    startup.write_text(f"export XDG_RUNTIME_DIR={shlex.quote(str(alternate))}\n")
    monkeypatch.setenv("BASH_ENV", str(startup))
    monkeypatch.setattr(SSHEnvironment, "_establish_connection", lambda self: None)
    env = SSHEnvironment(host="h", user="u", probe_only=True)

    def spawn(argv, stdin_data, **kwargs):
        command = " ".join(argv[argv.index("u@h") + 1:])
        return _REAL_POPEN([*shell_argv, command], start_new_session=True, stdin=subprocess.DEVNULL)

    def kill_remote(command, timeout):
        return subprocess.run([*shell_argv, command], timeout=timeout,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False)

    monkeypatch.setattr(ssh_env, "_popen_bash", spawn)
    monkeypatch.setattr(env, "_run_ssh", kill_remote)
    tree = env._run_bash("exec sleep 60")
    token = tree._hermes_run_token
    runtime_pid = runtime_dir / os.path.basename(_pidfile(token))
    alternate_pid = alternate / runtime_pid.name
    expected = runtime_pid if outer_runtime else Path(_pidfile(token))
    try:
        deadline = time.monotonic() + 5
        while not any(p.exists() for p in (expected, alternate_pid)) and time.monotonic() < deadline:
            time.sleep(.01)
        assert expected.is_file() and not alternate_pid.exists()
        assert env._remote_group_kill(token, grace=False)
        tree.wait(timeout=5)
        assert not any(p.exists() for p in (runtime_pid, alternate_pid, Path(_pidfile(token))))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(tree.pid, signal.SIGKILL)
        tree.wait()


def test_failed_runtime_write_removes_empty_file_before_fallback(monkeypatch, tmp_path, runtime_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    token = uuid.uuid4().hex
    legacy = _pidfile(token)
    runtime_pid = runtime_dir / os.path.basename(legacy)
    # Redirection really creates the file; simulate a write failure only on tmpfs.
    setup = 'echo() { if [ "$PWD" = "$XDG_RUNTIME_DIR" ]; then return 1; fi; builtin echo "$@"; }\n'
    result = subprocess.run(["bash", "-c", setup + ssh_env._run_preamble(token)
                             + f'[ -s {shlex.quote(legacy)} ]'], stdin=subprocess.DEVNULL, timeout=10, check=False)
    assert result.returncode == 0
    assert not runtime_pid.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
@pytest.mark.parametrize("body", ["(sleep 600 &); sleep 601 & sleep 602; true", "sleep 601 & exec sleep 602"],
                         ids=["background-grandchild", "top-level-exec"])
@pytest.mark.parametrize("use_runtime", [False, True], ids=["legacy", "runtime"])
def test_remote_group_kill_reaps_the_whole_tree(body, use_runtime, request, monkeypatch, tmp_path):
    """t_44017fbc: run the real remote kill script against a ``bash -c`` started the way sshd starts
    it (own session). Every sleep in its group dies, incl. a ``(cmd &)`` grandchild re-parented to
    init and a top-level ``exec`` that replaced the tagged bash; the pidfile is removed."""
    import stat
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    runtime = request.getfixturevalue("runtime_dir") if use_runtime else None
    monkeypatch.delenv("HERMES_SSH_RUNTIME_PIDFILES", raising=False)
    if not use_runtime:
        # Start in the legacy location, then present XDG to the new kill command.
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    token = uuid.uuid4().hex
    pidfile = runtime / os.path.basename(_pidfile(token)) if use_runtime else _pidfile(token)
    tree = subprocess.Popen(["bash", "-c", ssh_env._run_preamble(token) + body], start_new_session=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    want = 3 if body.startswith("(") else 2
    try:
        deadline = time.monotonic() + 10
        while len(_group_sleeps(tree.pid)) < want and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(_group_sleeps(tree.pid)) == want
        assert os.path.exists(pidfile)
        assert stat.S_IMODE(os.stat(os.path.dirname(pidfile)).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(pidfile).st_mode) == 0o600
        if not use_runtime:
            monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "other-runtime"))
        monkeypatch.setenv("HERMES_SSH_RUNTIME_PIDFILES", "0")
        rc = subprocess.run(["sh", "-c", ssh_env._remote_group_kill_command(token)], timeout=30, check=False).returncode
        assert rc == 0
        tree.wait(timeout=5)
        deadline = time.monotonic() + 5
        while _group_sleeps(tree.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _group_sleeps(tree.pid) == []
        assert not os.path.exists(pidfile)
    finally:
        for p in _group_sleeps(tree.pid):
            p.kill()
        tree.kill()
        tree.wait()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(pidfile)


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
def test_runtime_dir_case_arms_parse_inside_command_substitution():
    """t_4786c7b1: the kill command nests ``_enter_runtime_dir()`` in ``$( )``. macOS /bin/sh is
    bash 3.2, which reads a bare ``pattern)`` there as the closing paren: rc 2, no kill, and every
    timed-out command on a Mac host lived on. Every arm must use the ``(pattern)`` form."""
    import re

    snippet = ssh_env._enter_runtime_dir()
    arms = re.findall(r'(?:" in |;; )(\S+)', snippet)
    assert arms[-1] == "esac" and len(arms) >= 3
    assert all(a.startswith("(") for a in arms[:-1]), arms
    for shell in ("sh", "bash", "/bin/bash", "dash", "zsh"):
        if shutil.which(shell):
            r = subprocess.run([shell, "-n", "-c", f"p=$({{ {snippet}; }} && echo x)"], capture_output=True,
                               text=True, timeout=10, check=False)
            assert r.returncode == 0, (shell, r.stderr)


def _pgrep(pattern: str) -> list[str]:
    out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True, check=False).stdout
    return out.split()


@pytest.mark.skipif(os.name == "nt" or not shutil.which("pgrep"), reason="POSIX remote shell")
def test_remote_deadline_hangs_up_the_command_and_spares_nohup(monkeypatch, default_sighup):
    """t_4786c7b1: the plain-ssh wrapper, started the way sshd starts a command (own session): after
    the deadline the command's group gets SIGHUP within 5 s; a nohup'd job in that group lives on."""
    monkeypatch.setenv("SHELL", "/bin/sh")
    tag = f"{uuid.uuid4().int % 10**7}"
    cmd = f"nohup sleep 71.{tag} >/dev/null 2>&1 & sleep 70.{tag}"
    t0 = time.monotonic()
    proc = subprocess.Popen(["sh", "-c", ssh_env.remote_deadline_command(cmd, 1)], start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert proc.wait(timeout=6) in (128 + signal.SIGHUP, -signal.SIGHUP)  # login shell may be HUPed too
        assert time.monotonic() - t0 < 6
        deadline = time.monotonic() + 5
        while _pgrep(f"slee[p] 70.{tag}") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _pgrep(f"slee[p] 70.{tag}") == []
        assert len(_pgrep(f"slee[p] 71.{tag}")) == 1
    finally:
        subprocess.run(["pkill", "-f", f"slee[p] 7[01].{tag}"], check=False)
        proc.kill()
        proc.wait()


@pytest.mark.skipif(os.name == "nt" or not shutil.which("pgrep"), reason="POSIX remote shell")
def test_remote_deadline_passes_stdin_and_status_and_leaves_no_watchdog(monkeypatch):
    monkeypatch.setenv("SHELL", "/bin/sh")
    timeout = f"3{uuid.uuid4().int % 10**6}.5"
    r = subprocess.run(["sh", "-c", ssh_env.remote_deadline_command("cat; [ \"it's\" = \"it's\" ] && exit 7", float(timeout))],
                       input="it's =here\n", capture_output=True, text=True, start_new_session=True, timeout=10, check=False)
    assert (r.returncode, r.stdout) == (7, "it's =here\n")
    deadline = time.monotonic() + 3
    while _pgrep(f"slee[p] {timeout}") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _pgrep(f"slee[p] {timeout}") == []


@pytest.mark.skipif(os.name == "nt" or not shutil.which("pgrep"), reason="POSIX remote shell")
def test_remote_deadline_leaves_no_watchdog_when_the_sleep_misses_its_term(monkeypatch, tmp_path):
    """A TERM that reaches the watchdog's sleep between fork and exec is lost, so a command that ended at once
    left a sleep of the whole timeout behind. Here the sleep never takes a TERM."""
    monkeypatch.setenv("SHELL", "/bin/sh")
    timeout, up = f"3{uuid.uuid4().int % 10**6}.5", tmp_path / "up"
    shim = tmp_path / "sleep"
    shim.write_text(f"#!/bin/sh\ntrap '' TERM\n: > '{up}'\nexec {shutil.which('sleep')} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    command = ssh_env.remote_deadline_command(f"until [ -e '{up}' ]; do :; done; exit 7", float(timeout))
    try:
        r = subprocess.run(["sh", "-c", command], stdin=subprocess.DEVNULL, start_new_session=True, timeout=30,
                           check=False)
        assert r.returncode == 7
        wait_until(lambda: not _pgrep(f"slee[p] {timeout}"), timeout=10, what="the watchdog's sleep gone")
    finally:
        subprocess.run(["pkill", "-9", "-f", f"slee[p] {timeout}"], check=False)


@pytest.mark.parametrize("timeout", [0, 0.0, -1, 1e-9, float("nan"), float("inf"), None])
def test_remote_deadline_without_a_positive_timeout_sets_no_deadline(timeout):
    """Prism 7573b7439bbf: ``sleep 0`` hung the command up as it started. No positive finite
    deadline = the command, unwrapped, as plain ``ssh host cmd`` runs it."""
    assert ssh_env.remote_deadline_command("echo hi", timeout) == "echo hi"


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
def test_finished_command_leaves_no_pidfile_and_kill_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    token = uuid.uuid4().hex
    subprocess.run(["bash", "-c", ssh_env._run_preamble(token) + "true"], check=True, timeout=10)
    assert not os.path.exists(_pidfile(token))
    assert subprocess.run(["sh", "-c", ssh_env._remote_group_kill_command(token)], timeout=10, check=False).returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
@pytest.mark.parametrize("body,rc", [
    # write_file's atomic-write script sets its own EXIT trap, then clears it (t_70090b16: one
    # leaked pidfile per write_file/patch on every pool host).
    ("trap 'rm -f /nonexistent' EXIT; true; trap - EXIT", 0),
    ("trap 'true' EXIT; exit 4", 4),
    ("exec true", 0),
    ("kill -KILL $$", -9),
], ids=["user-trap-cleared", "user-trap-exit", "top-level-exec", "command-sigkilled"])
def test_next_command_sweeps_a_pidfile_the_command_left(body, rc, monkeypatch, tmp_path):
    """t_70090b16: a command that takes the EXIT trap, ``exec``s or is SIGKILLed leaves its pidfile;
    the next command on the host removes it, and keeps its own."""
    monkeypatch.setenv("HOME", str(tmp_path))
    token = uuid.uuid4().hex
    res = subprocess.run(["bash", "-c", ssh_env._run_preamble(token) + body], timeout=10,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    assert res.returncode == rc
    nxt = uuid.uuid4().hex
    seen = subprocess.run(["bash", "-c", ssh_env._run_preamble(nxt) + f'[ -f "{_pidfile(nxt)}" ] && echo own; '
                           'echo "vars=${_vr_f-}${_vr_p-}"'],
                          timeout=10, capture_output=True, text=True, check=True).stdout.split()
    assert seen == ["own", "vars="]
    assert not os.path.exists(_pidfile(token))


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
def test_kill_dollar_dollar_still_ends_the_command(monkeypatch, tmp_path):
    """``kill $$`` must stop the command itself, not a wrapper around it (Prism 8f40170a101e on #480:
    a subshell wrapper let the body run on, orphaned and out of the kill path's reach)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    marker = tmp_path / "survived"
    res = subprocess.run(["bash", "-c", ssh_env._run_preamble(uuid.uuid4().hex) + f"kill $$; sleep 1; touch {marker}"],
                         timeout=10, check=False)
    time.sleep(1.5)
    assert res.returncode == -15
    assert not marker.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
@pytest.mark.parametrize("both_dirs", [False, True], ids=["legacy", "both"])
def test_stale_pidfile_sweep_removes_dead_keeps_live_and_foreign(both_dirs, request, monkeypatch, tmp_path):
    """t_70090b16: a wrapper killed outright cannot clean up; the next start sweeps files whose pid
    is dead, and touches nothing outside its own name pattern."""
    monkeypatch.setenv("HOME", str(tmp_path))
    run_dir = tmp_path / ".hermes-run"
    run_dir.mkdir(mode=0o700)
    dead = subprocess.Popen(["true"])
    dead.wait()
    live = subprocess.Popen(["sleep", "60"])
    try:
        files = {
            "dead": (f"hermes-run-{uuid.uuid4().hex}.pid", f"{dead.pid}\n"),
            "live": (f"hermes-run-{uuid.uuid4().hex}.pid", f"{live.pid}\n"),
            "empty": (f"hermes-run-{uuid.uuid4().hex}.pid", ""),  # pid not written yet
            "foreign_name": (f"other-{uuid.uuid4().hex}.pid", f"{dead.pid}\n"),
            "short_token": ("hermes-run-abc.pid", f"{dead.pid}\n"),
        }
        dirs = [run_dir, request.getfixturevalue("runtime_dir")] if both_dirs else [run_dir]
        for directory in dirs:
            for name, content in files.values():
                (directory / name).write_text(content)
        # Even with writes rolled back, sweep leftover files from both versions.
        monkeypatch.setenv("HERMES_SSH_RUNTIME_PIDFILES", "0")
        subprocess.run(["bash", "-c", ssh_env._run_preamble(uuid.uuid4().hex) + "true"],
                       stdin=subprocess.DEVNULL, check=True, timeout=10)
        for directory in dirs:
            left = {k for k, (name, _) in files.items() if (directory / name).exists()}
            assert left == {"live", "empty", "foreign_name", "short_token"}
    finally:
        live.kill()
        live.wait()


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
def test_stale_pidfile_sweep_without_dir_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert subprocess.run(["bash", "-c", ssh_env._stale_pidfile_sweep()], timeout=10, check=False).returncode == 0
    assert not (tmp_path / ".hermes-run").exists()


class TestControlSocketPath:
    """Regression tests for issue #11840.

    macOS caps Unix domain socket paths at 104 bytes (sun_path). SSH
    appends a 16-byte random suffix to the control socket path when
    operating in ControlMaster mode. An IPv6 host embedded in the
    filename plus the deeply-nested macOS $TMPDIR easily blows past
    the limit, causing every tool call to fail immediately.
    """

    @pytest.fixture(autouse=True)
    def _mock_connection(self, monkeypatch):
        monkeypatch.setattr("terminal_backends.ssh.subprocess.run",
                            lambda *a, **k: subprocess.CompletedProcess([], 0))
        monkeypatch.setattr("terminal_backends.ssh.subprocess.Popen",
                            lambda *a, **k: MagicMock(stdout=iter([]),
                                                      stderr=iter([]),
                                                      stdin=MagicMock()))
        monkeypatch.setattr("terminal_backends.environment.time.sleep", lambda _: None)

    # SSH appends ``.XXXXXXXXXXXXXXXX`` (17 bytes) to the ControlPath in
    # ControlMaster mode; the macOS sun_path field is 104 bytes including
    # the NUL terminator, so the usable path length is 103 bytes.
    _SSH_CONTROLMASTER_SUFFIX = 17
    _MAX_SUN_PATH = 103

    @pytest.mark.platforms("posix")  # sun_path budget: Windows has no ControlMaster socket
    @pytest.mark.parametrize("fake_tmp", [
        # macOS $TMPDIR shape from #11840: ``/var/folders/XX/YYYYYYYYY/T``.
        "/var/folders/2t/wbkw5yb158jc3zhswgl7tz9c0000gn/T",
        # Named-profile scratch TMPDIR from #133436.
        "/home/raffymontemayor/.hermes/profiles/video-agent/cache/scratch",
    ], ids=["macos-tmpdir", "profile-scratch"])
    def test_fits_under_macos_socket_limit_with_ipv6_host(self, monkeypatch, fake_tmp):
        """A deep $TMPDIR + IPv6 host must still produce a control socket
        path that fits once SSH appends its ControlMaster suffix
        (issues #11840, #133436)."""
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.setattr("terminal_backends.ssh.tempfile.gettempdir",
                            lambda: fake_tmp)
        # Path arithmetic only: never create the control dir on the test host.
        monkeypatch.setattr("terminal_backends.ssh.ensure_owned_private_dir", os.fspath)

        env = SSHEnvironment(
            host="9373:9b91:4480:558d:708e:e601:24e8:d8d0",
            user="hermes",
            port=22,
        )

        total_len = len(str(env.control_socket)) + self._SSH_CONTROLMASTER_SUFFIX
        assert total_len <= self._MAX_SUN_PATH, (
            f"control socket path would exceed the {self._MAX_SUN_PATH}-byte "
            f"Unix domain socket limit once SSH appends its 16-byte suffix: "
            f"{env.control_socket} (+{self._SSH_CONTROLMASTER_SUFFIX} = {total_len})"
        )

    def test_path_is_deterministic_across_instances(self):
        """Same (user, host, port) must yield the same control socket so
        ControlMaster reuse works across reconnects."""
        first = SSHEnvironment(host="example.com", user="alice", port=2222)
        second = SSHEnvironment(host="example.com", user="alice", port=2222)
        assert first.control_socket == second.control_socket

    def test_path_differs_for_different_targets(self):
        """Different (user, host, port) triples must produce different paths."""
        base = SSHEnvironment(host="h", user="u", port=22).control_socket
        assert SSHEnvironment(host="h", user="u", port=23).control_socket != base
        assert SSHEnvironment(host="h", user="v", port=22).control_socket != base
        assert SSHEnvironment(host="g", user="u", port=22).control_socket != base


class TestTerminalToolConfig:
    @pytest.mark.parametrize("scoped", [False, True])
    @pytest.mark.parametrize("settings, sync, forward", [
        ("", True, True),
        ("  ssh_sync_files: false", False, True),
        ("  ssh_passthrough_env: false", True, False),
        ("  ssh_sync_files: false\n  ssh_passthrough_env: false", False, False),
    ])
    def test_ssh_transfer_settings(self, tmp_path, monkeypatch, _mock_ssh_runtime, scoped, settings, sync, forward):
        from hermes_cli.config import apply_terminal_config_to_env
        from terminal_backends.lifecycle import _create_configured_env
        from terminal_backends.terminal_scope import install_and_reset_profile_terminal_scope
        from tools import terminal_tool

        home = tmp_path / "profile"
        home.mkdir()
        (home / "config.yaml").write_text(
            f"terminal:\n  backend: ssh\n  ssh_host: example.invalid\n  ssh_user: alice\n{settings}\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(terminal_tool, "_terminal_config_bridge_attempted", True)
        resolver = MagicMock(return_value=({}, set()))
        monkeypatch.setattr(ssh_env, "resolve_passthrough_env", resolver)
        monkeypatch.setattr(ssh_env, "_popen_bash", MagicMock())
        with patch.dict(os.environ, HERMES_HOME=str(home)):
            os.environ.pop("TERMINAL_SSH_SYNC_FILES", None)
            os.environ.pop("TERMINAL_SSH_PASSTHROUGH_ENV", None)
            if scoped:
                with install_and_reset_profile_terminal_scope(home):
                    config = terminal_tool._get_env_config()
            else:
                apply_terminal_config_to_env()
                config = terminal_tool._get_env_config()
        env = _create_configured_env(config, "ssh", image="", cwd="~", timeout=30,
                                     task_id="ssh-settings", host_cwd=None)
        try:
            env._before_execute()
            env._run_bash("true")
        finally:
            env.cleanup()
        manager = _mock_ssh_runtime["sync_factory"].return_value
        assert manager.sync.called is sync
        assert manager.sync_back.called is sync
        assert resolver.called is forward

    def test_ssh_persistent_respects_config(self, monkeypatch):
        """TERMINAL_PERSISTENT_SHELL=false disables SSH persistent by default."""
        monkeypatch.delenv("TERMINAL_SSH_PERSISTENT", raising=False)
        monkeypatch.setenv("TERMINAL_PERSISTENT_SHELL", "false")
        from tools.terminal_tool import _get_env_config
        assert _get_env_config()["ssh_persistent"] is False

    @requires_ssh
    @pytest.mark.parametrize("setting, expected", [(None, True), ("false", False)])
    def test_ssh_persistent_reaches_the_environment(self, monkeypatch, setting, expected):
        """terminal.persistent_shell (bridged to TERMINAL_PERSISTENT_SHELL) reaches SSHEnvironment."""
        from tools.terminal_tool import _get_env_config
        from terminal_backends.lifecycle import _create_configured_env
        _setup_ssh_env(monkeypatch, persistent=True)
        monkeypatch.delenv("TERMINAL_SSH_PERSISTENT")
        if setting is None:
            monkeypatch.delenv("TERMINAL_PERSISTENT_SHELL", raising=False)
        else:
            monkeypatch.setenv("TERMINAL_PERSISTENT_SHELL", setting)
        config = _get_env_config()
        env = _create_configured_env(config, "ssh", image="", cwd="~", timeout=30,
                                     task_id="ssh-persist-config", host_cwd=None)
        try:
            assert env._persist_env is expected
        finally:
            env.cleanup()


class TestSSHPreflight:
    def test_ensure_ssh_available_raises_clear_error_when_missing(self, monkeypatch):
        monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: None)

        with pytest.raises(RuntimeError, match="SSH is not installed or not in PATH"):
            ssh_env._ensure_ssh_available()

    def test_ssh_environment_can_skip_agent_file_sync(self, monkeypatch):
        monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
        monkeypatch.setattr(ssh_env.SSHEnvironment, "_establish_connection", lambda self: None)
        monkeypatch.setattr(ssh_env.SSHEnvironment, "_detect_remote_home", lambda self: "/home/alice")
        monkeypatch.setattr(ssh_env.SSHEnvironment, "init_session", lambda self: None)
        monkeypatch.setattr(
            ssh_env.SSHEnvironment,
            "_ensure_remote_dirs",
            lambda self: pytest.fail("workspace browsing must not mutate the SSH target"),
        )
        monkeypatch.setattr(
            ssh_env,
            "FileSyncManager",
            lambda **_kw: pytest.fail("workspace browsing must not start agent file sync"),
        )

        env = ssh_env.SSHEnvironment(
            host="example.com",
            user="alice",
            sync_files=False,
        )

        assert env._sync_manager is None
        env._before_execute()


@pytest.fixture
def _mock_ssh_runtime(monkeypatch, tmp_path):
    hooks = {
        "_establish_connection": MagicMock(),
        "_detect_remote_home": MagicMock(return_value="/home/alice"),
        "_ensure_remote_dirs": MagicMock(),
        "init_session": MagicMock(),
    }
    monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(ssh_env.shutil, "which", lambda _name: "/usr/bin/ssh")
    for name, hook in hooks.items():
        monkeypatch.setattr(ssh_env.SSHEnvironment, name, hook)
    hooks["sync_factory"] = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(ssh_env, "FileSyncManager", hooks["sync_factory"])
    return hooks


class TestSSHProbeOnly:
    def test_probe_only_skips_state_sync_and_session_setup(self, _mock_ssh_runtime):
        env = ssh_env.SSHEnvironment(host="example.com", user="alice", probe_only=True)
        env._before_execute()
        env.cleanup()

        _mock_ssh_runtime["_establish_connection"].assert_called_once_with()
        _mock_ssh_runtime["_detect_remote_home"].assert_not_called()
        _mock_ssh_runtime["_ensure_remote_dirs"].assert_not_called()
        _mock_ssh_runtime["sync_factory"].assert_not_called()
        _mock_ssh_runtime["init_session"].assert_not_called()

    def test_probe_only_control_socket_is_isolated(self, monkeypatch, _mock_ssh_runtime):
        control_exit_calls = []

        def _fake_run(*args, **kwargs):
            control_exit_calls.append(args[0])
            return subprocess.CompletedProcess([], 0)

        monkeypatch.setattr(ssh_env.subprocess, "run", _fake_run)

        normal = ssh_env.SSHEnvironment(host="example.com", user="alice")
        first_probe = ssh_env.SSHEnvironment(host="example.com", user="alice", probe_only=True)
        second_probe = ssh_env.SSHEnvironment(host="example.com", user="alice", probe_only=True)

        assert first_probe.control_socket != normal.control_socket
        assert second_probe.control_socket != first_probe.control_socket
        assert len(first_probe.control_socket.name) == len(normal.control_socket.name)

        normal.control_socket.touch()
        first_probe.control_socket.touch()
        first_probe.cleanup()

        assert normal.control_socket.exists()
        assert not first_probe.control_socket.exists()
        assert len(control_exit_calls) == 1


def _setup_ssh_env(monkeypatch, persistent: bool):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", _SSH_HOST)
    monkeypatch.setenv("TERMINAL_SSH_USER", _SSH_USER)
    monkeypatch.setenv("TERMINAL_SSH_PERSISTENT", "true" if persistent else "false")
    if _SSH_PORT != 22:
        monkeypatch.setenv("TERMINAL_SSH_PORT", str(_SSH_PORT))
    if _SSH_KEY:
        monkeypatch.setenv("TERMINAL_SSH_KEY", _SSH_KEY)


@requires_ssh
class TestOneShotSSH:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        _setup_ssh_env(monkeypatch, persistent=False)
        yield
        _cleanup()


    def test_state_does_not_persist(self):
        """Exports stay in their own command; cwd still carries (file tools rely on it)."""
        home = _run("pwd")["output"].strip()
        _run("mkdir -p oneshot && cd oneshot && export HERMES_ONESHOT_TEST=yes")
        r = _run("echo ${HERMES_ONESHOT_TEST:-unset}; pwd")
        assert r["output"].split() == ["unset", f"{home}/oneshot"]


@requires_ssh
class TestPersistentSSH:

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        _setup_ssh_env(monkeypatch, persistent=True)
        yield
        _cleanup()

    def test_env_var_persists(self):
        _run("export HERMES_PERSIST_TEST=works")
        r = _run("echo $HERMES_PERSIST_TEST")
        assert r["output"].strip() == "works"


    def test_large_output(self):
        r = _run("seq 1 1000")
        assert r["exit_code"] == 0
        lines = r["output"].strip().splitlines()
        assert len(lines) == 1000
        assert lines[0] == "1"
        assert lines[-1] == "1000"


class TestIdleReaperSparesARunningCommand:
    """t_db3261ec: the idle reaper (TERMINAL_LIFETIME_SECONDS=300, checked every 60 s) timed an env
    from its LAST CALL START, so a foreground command still running at 300-360 s had its env torn
    down under it: SSHEnvironment.cleanup() sends ``ssh -O exit`` to the master, the call returns
    255 with no output and the remote command runs on unowned. 209 of 209 such drops in the logged
    24 h sat within 3 s of 'Cleaned up inactive environment'."""

    @pytest.fixture
    def stale_env(self, monkeypatch):
        import time
        import tools.terminal_tool as tt
        from terminal_backends import environment_foreground as base
        env = MagicMock()
        monkeypatch.setitem(tt._active_environments, "t_reap", env)
        monkeypatch.setitem(tt._last_activity, "t_reap", time.time() - 340)
        yield env, base
        tt._active_environments.pop("t_reap", None)
        tt._last_activity.pop("t_reap", None)

    def test_env_with_a_live_foreground_command_is_not_reaped(self, stale_env, monkeypatch):
        from terminal_backends.lifecycle import _cleanup_inactive_envs
        import tools.terminal_tool as tt
        env, base = stale_env
        proc = MagicMock()
        monkeypatch.setitem(base._live_foreground, id(proc), (env, proc))
        _cleanup_inactive_envs(300)
        env.cleanup.assert_not_called()
        assert tt._active_environments.get("t_reap") is env

    def test_idle_env_sharing_a_busy_envs_master_is_not_reaped(self, stale_env, monkeypatch):
        """Prism b928ca3e4fd8: cleanup() ends the ControlMaster, which every env on the same target and
        control scope shares (a delegate_task child in the same worker): reaping the idle one would drop
        the busy one's call."""
        from terminal_backends.lifecycle import _cleanup_inactive_envs
        env, base = stale_env
        env.control_socket = "/tmp/hermes-ssh/abc.sock"
        busy = MagicMock(control_socket="/tmp/hermes-ssh/abc.sock")
        proc = MagicMock()
        monkeypatch.setitem(base._live_foreground, id(proc), (busy, proc))
        _cleanup_inactive_envs(300)
        env.cleanup.assert_not_called()

    def test_idle_env_without_a_command_is_still_reaped(self, stale_env):
        from terminal_backends.lifecycle import _cleanup_inactive_envs
        import tools.terminal_tool as tt
        env, _ = stale_env
        _cleanup_inactive_envs(300)
        env.cleanup.assert_called_once()
        assert "t_reap" not in tt._active_environments


class TestLostConnectionIsNamedAndTheRemoteCommandDecided:
    """t_db3261ec: an ssh client that exits 255 while its remote command still runs (master gone)
    must not hand back a bare empty 255 and leave the command running: the remote group is killed
    and the result says so. A command that itself exited 255 is left alone."""

    @pytest.fixture
    def env(self, monkeypatch):
        monkeypatch.setattr("terminal_backends.ssh.subprocess.run",
                            lambda *a, **k: subprocess.CompletedProcess([], 0))
        monkeypatch.setattr("terminal_backends.ssh.subprocess.Popen",
                            lambda *a, **k: MagicMock(stdout=iter([]), stderr=iter([]), stdin=MagicMock()))
        return SSHEnvironment(host="h", user="u", sync_files=False)

    def _wait(self, env, monkeypatch, output, rc, remote_stdout):
        from terminal_backends.environment import BaseEnvironment
        monkeypatch.setattr(BaseEnvironment, "_wait_for_process",
                            lambda self, proc, timeout=120, **kw: {"output": output, "returncode": rc})
        calls = []

        def fake_run_ssh(remote, timeout):
            calls.append(remote)
            if isinstance(remote_stdout, Exception):
                raise remote_stdout
            return subprocess.CompletedProcess([], 0, stdout=remote_stdout, stderr="")
        monkeypatch.setattr(env, "_run_ssh", fake_run_ssh)
        return env._wait_for_process(MagicMock(_hermes_run_token="ab12"), timeout=600), calls

    def test_dropped_connection_kills_the_remote_command_and_names_it(self, env, monkeypatch):
        r, calls = self._wait(env, monkeypatch, "02:37:04\n", 255, ssh_env._KILLED_MARK + "\n")
        assert len(calls) == 1 and ssh_env._run_pidfile("ab12") in calls[0]
        assert r["returncode"] == 255 and r["hermes_connection_lost"] is True
        assert r["output"].startswith("02:37:04\n")
        assert "ssh connection to u@h closed" in r["output"] and "has been killed" in r["output"]

    def test_unreachable_host_still_names_the_failure(self, env, monkeypatch):
        r, _ = self._wait(env, monkeypatch, "", 255, subprocess.TimeoutExpired("ssh", 5))
        assert r["hermes_connection_lost"] is True
        assert r["output"].startswith("[ssh connection to u@h closed") and "could not be checked" in r["output"]

    def test_no_marker_and_nothing_running_is_named_without_claiming_a_lost_link(self, env, monkeypatch):
        """Prism dbd92286d045: a chatty command SIGPIPEd by the drop leaves no pidfile, just like a command
        that ran ``exit 255``; neither prints the completion marker. Say which two it can be, never bare."""
        r, calls = self._wait(env, monkeypatch, "tick 31\n", 255, "")
        assert len(calls) == 1 and r["returncode"] == 255 and "hermes_connection_lost" not in r
        assert r["output"].startswith("tick 31\n[exit 255 without the completion marker")
        assert "no remote process is left" in r["output"]

    def test_completed_command_with_cwd_marker_costs_no_probe(self, env, monkeypatch):
        out = f"x\n{env._cwd_marker}/tmp{env._cwd_marker}git: seq=1\n"
        r, calls = self._wait(env, monkeypatch, out, 255, ssh_env._KILLED_MARK)
        assert calls == [] and "hermes_connection_lost" not in r

    def test_other_exit_codes_cost_no_probe(self, env, monkeypatch):
        r, calls = self._wait(env, monkeypatch, "", 1, ssh_env._KILLED_MARK)
        assert calls == [] and r == {"output": "", "returncode": 1}


@pytest.mark.skipif(os.name == "nt", reason="POSIX remote shell")
def test_remote_group_kill_reports_whether_it_killed_a_live_command(monkeypatch, tmp_path):
    """The kill script prints the marker only when it signalled a live group, so the lost-connection
    path can tell 'still running, now killed' from 'already finished'."""
    import time
    monkeypatch.setenv("HOME", str(tmp_path))
    token = uuid.uuid4().hex
    tree = subprocess.Popen(["bash", "-c", ssh_env._run_preamble(token) + "sleep 603; true"], start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while not os.path.exists(_pidfile(token)) and time.monotonic() < deadline:
            time.sleep(0.05)
        out = subprocess.run(["sh", "-c", ssh_env._remote_group_kill_command(token)], capture_output=True,
                             text=True, timeout=30, check=False).stdout
        assert ssh_env._KILLED_MARK in out
        tree.wait(timeout=5)
        out = subprocess.run(["sh", "-c", ssh_env._remote_group_kill_command(token)], capture_output=True,
                             text=True, timeout=30, check=False).stdout
        assert ssh_env._KILLED_MARK not in out
    finally:
        tree.kill()
        tree.wait()


@requires_ssh
class TestRealSSHBackend:
    """terminal_tool and the file tools over a real sshd, with the default (persistent) config."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        _setup_ssh_env(monkeypatch, persistent=True)
        yield
        _cleanup()

    def test_exit_code_and_stderr_come_back(self):
        r = _run("echo out; echo err >&2; exit 3")
        assert r["exit_code"] == 3
        assert "out" in r["output"] and "err" in r["output"]

    def test_cwd_persists_and_workdir_does_not(self):
        home = _run("pwd")["output"].strip()
        assert home.startswith("/")
        _run("mkdir -p 'proj/with space' && cd 'proj/with space'")
        assert _run("pwd")["output"].strip() == f"{home}/proj/with space"
        assert _run("pwd", workdir="/usr")["output"].strip() == "/usr"
        assert _run("pwd")["output"].strip() == f"{home}/proj/with space"

    def test_quoting_survives_the_ssh_hop(self):
        # One quoting layer for bash -c, one for the remote login shell sshd runs it under.
        payload = "it's \"quoted\" $HOME `tick` \\back; echo injected"
        r = _run(f"printf '%s\\n' {shlex.quote(payload)}")
        assert r["output"].rstrip("\n") == payload

    def test_passthrough_env_reaches_remote_via_sendenv(self, monkeypatch):
        """#14091 end to end: the name rides SendEnv, the value the ssh client env, and the
        test sshd's ``AcceptEnv HERMES_RB_*`` hands it to the remote shell."""
        from terminal_backends import env_passthrough

        monkeypatch.setenv("HERMES_RB_PASS", "through-sendenv")
        monkeypatch.setenv("HERMES_RB_PRIVATE", "stays-local")
        env_passthrough.register_env_passthrough(["HERMES_RB_PASS"])
        try:
            r = _run('echo "p=$HERMES_RB_PASS q=${HERMES_RB_PRIVATE:-unset}"')
        finally:
            env_passthrough.clear_env_passthrough()
        assert r["output"].strip() == "p=through-sendenv q=unset"

    def test_file_tools_write_and_read_on_the_remote(self):
        from tools.builtin.files.tool import read_file_tool, write_file_tool

        home = _run("pwd")["output"].strip()
        path = f"{home}/notes/remote.txt"
        content = "alpha\nbeta: ünïcödé ✓\n"
        wrote = json.loads(write_file_tool(path, content, task_id="ssh_test"))
        assert "error" not in wrote, wrote
        assert _run(f"wc -c < {shlex.quote(path)}")["output"].strip() == str(len(content.encode()))
        read = json.loads(read_file_tool(path, task_id="ssh_test"))
        assert "beta: ünïcödé ✓" in read["content"], read


# A stand-in for a mux client: "send fds failed" and rc 255 while FAKE_LOSE runs remain, else the command runs.
_FAKE_SSH = """#!/usr/bin/env python3
import os, subprocess, sys
a, log = sys.argv[1:], None
if "-O" in a:  # an environment's cleanup, not a command
    sys.exit(0)
while a[0].startswith("-"):
    log = a[1] if a[0] == "-E" else log
    a = a[2:]
d = os.environ["FAKE_DIR"]
with open(d + "/spawns", "a") as f:
    f.write("x")
if os.path.getsize(d + "/spawns") <= int(os.environ["FAKE_LOSE"]):
    msg = "mm_send_fd: sendmsg(2): Message too long\\nmux_client_request_session: send fds failed\\n"
    open(log, "a").write(msg) if log else sys.stderr.write(msg)
    sys.exit(255)
sys.exit(subprocess.run(["sh", "-c", " ".join(a[1:])]).returncode)
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX ssh ControlMaster")
class TestCommandTheMuxClientNeverSent:
    """t_3d2e8cc7: from 2026-12-22 the wrapped size of an ordinary 24-72 byte command fell just under macOS's
    8192-byte unix socket buffer; ssh could not pass its descriptors to the master and exited 255 unrun."""

    @pytest.fixture
    def make_env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(SSHEnvironment, "_establish_connection", lambda self: None)
        monkeypatch.setattr(ssh_env.tempfile, "gettempdir", lambda: str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))

        def make(log_file=""):
            env = SSHEnvironment(host="h", user="u", cwd=str(tmp_path), probe_only=True, log_file=log_file)
            env._snapshot_ready = True
            env.control_socket.touch()  # a master is up: this ssh will be its client
            return env
        return make

    @pytest.fixture
    def fake_ssh(self, monkeypatch, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        (bindir / "ssh").write_text(_FAKE_SSH)
        (bindir / "ssh").chmod(0o755)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_DIR", str(tmp_path))
        monkeypatch.setenv("FAKE_LOSE", "0")
        return lambda: len((tmp_path / "spawns").read_text())

    def test_no_command_length_ends_at_the_socket_buffer_edge(self, make_env, monkeypatch):
        env, argvs = make_env(), []
        monkeypatch.setattr(ssh_env, "_popen_bash", lambda cmd, *a, **k: argvs.append(cmd) or MagicMock())
        for n in range(1, 3 * 8192, 16):
            env._run_bash("x" * n)
        sizes = [len(" ".join(argv[argv.index("u@h") + 1:])) for argv in argvs]
        assert max(sizes) > 3 * 8192
        assert [s for s in sizes if s % 8192 > 8192 - 1024] == []

    def test_padding_never_pushes_a_command_past_the_argument_limit(self):
        assert ssh_env._mux_padding(8100) == 92
        assert ssh_env._mux_padding(128 * 1024 - 50) == 0

    def test_padded_command_runs_unchanged(self, make_env, fake_ssh):
        env = make_env()
        for n in range(0, 8192, 511):
            r = env.execute(f"printf '%s|' '{'y' * n}' 'a  b '", timeout=20)
            assert (r["returncode"], r["output"]) == (0, "y" * n + "|a  b |")

    @pytest.mark.parametrize("run_log", [True, False])
    def test_lost_command_is_retried_once_and_runs_once(self, run_log, make_env, fake_ssh, monkeypatch, tmp_path):
        monkeypatch.setenv("FAKE_LOSE", "1")
        log = tmp_path / "run.log"
        env = make_env(str(log) if run_log else "")
        r = env.execute(f"echo ran | tee -a {tmp_path}/ran", timeout=20)
        assert (r["returncode"], r["output"].strip(), fake_ssh()) == (0, "ran", 2)
        assert (tmp_path / "ran").read_text() == "ran\n"
        assert "ssh_not_started" not in r
        assert not run_log or "send fds failed" in log.read_text()
        assert list(env.control_dir.glob("*.log")) == []

    def test_second_loss_says_the_command_never_started(self, make_env, fake_ssh, monkeypatch, tmp_path):
        monkeypatch.setenv("FAKE_LOSE", "9")
        r = make_env(str(tmp_path / "run.log")).execute("echo ran", timeout=20)
        assert r["returncode"] == 255 and fake_ssh() == 2
        assert "never started" in r["output"] and "Message too long" in r["output"] and "tried twice" in r["output"]
        assert "ssh_not_started" not in r

    def test_a_255_that_may_have_run_is_not_retried(self, make_env, fake_ssh, tmp_path):
        """A sibling's loss in the shared run log, or the words in the command's own output, prove nothing."""
        log = tmp_path / "run.log"
        env = make_env(str(log))
        lost = ssh_env._MUX_NOT_STARTED
        r = env.execute(f"echo x >> {tmp_path}/ran; echo '{lost}' | tee -a {log}; exec sh -c 'exit 255'", timeout=20)
        assert r["returncode"] == 255 and "never started" not in r["output"]
        assert (tmp_path / "ran").read_text() == "x\n"
