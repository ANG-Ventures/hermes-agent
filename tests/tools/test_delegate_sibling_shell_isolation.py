"""Delegated sibling subagents must not share shell state (t_09df9eb7 / incident t_ff150f31).

Every delegate_task child of a session resolves to the parent's environment key
(``session:<key>`` with a session key, ``"default"`` without; #16177), so all of them
drive ONE cached ``LocalEnvironment``. That environment keeps one snapshot file that
every command sources and re-dumps, and the terminal tool kept one cwd record per
SESSION key. So a sibling's ``export``/``unset``/``cd`` became part of every other
sibling's next command (measured: task A's ``export CDP_PORT=9471`` sent task B's
browser calls to A's signed-in tab).

The container/backend stays shared; the shell state (exports, cwd) is per child.
A child still starts from the parent's shell, and the parent never sees a child's.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

import tools.terminal_tool as tt

SESSION_KEY = "agent:main:discord:dm:shell-isolation"
PARENT = "parent-task"


@pytest.fixture(autouse=True, params=["gateway", "cli"])
def _isolated_terminal(request, monkeypatch, tmp_path):
    """Gateway: every child carries the session key (env ``session:<key>``). CLI: no key (``"default"``)."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(work))
    if request.param == "gateway":
        monkeypatch.setenv("HERMES_SESSION_KEY", SESSION_KEY)
    else:
        monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.setattr(tt, "_session_cwd", {})
    monkeypatch.setattr(tt, "_task_env_overrides", {})
    monkeypatch.setattr(tt, "_container_aliases", {})
    monkeypatch.setattr(tt, "_active_environments", {})
    monkeypatch.setattr(tt, "_last_activity", {})
    yield work
    for env in list(tt._active_environments.values()):
        try:
            env.cleanup()
        except Exception:
            pass


def _spawn_child(child: str) -> None:
    """What delegate_task does at spawn (tools/delegate_tool.py, seed_workspace)."""
    tt.record_session_cwd(child, tt.get_session_cwd(PARENT))
    tt.register_container_alias(child, PARENT)


def _run(task_id: str, command: str) -> str:
    result = json.loads(tt.terminal_tool(command, task_id=task_id, timeout=30))
    assert result.get("exit_code") == 0, result
    return result["output"].strip()


def test_children_share_one_environment():
    """Premise: both children (and the parent) resolve to the SAME cached environment."""
    _spawn_child("child-a")
    _spawn_child("child-b")
    keys = {tt._resolve_container_task_id(t) for t in (PARENT, "child-a", "child-b")}
    assert len(keys) == 1 and keys <= {f"session:{SESSION_KEY}", "default"}
    _run("child-a", "true")
    _run("child-b", "true")
    assert len(tt._active_environments) == 1


def test_sibling_export_does_not_reach_other_sibling():
    _spawn_child("child-a")
    _spawn_child("child-b")
    nonce = uuid.uuid4().hex
    _run("child-a", f"export CANARY={nonce}")
    assert _run("child-b", "echo ${CANARY-unset}") == "unset"


def test_sibling_cd_does_not_move_other_sibling(_isolated_terminal, tmp_path):
    work = _isolated_terminal
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _spawn_child("child-a")
    _spawn_child("child-b")
    assert _run("child-b", "pwd") == str(work)
    _run("child-a", f"cd {elsewhere}")
    assert _run("child-b", "pwd") == str(work)


def test_child_keeps_its_own_exports_and_cwd(tmp_path):
    """Positive control: a child's second command still sees its own export and cd."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _spawn_child("child-a")
    _spawn_child("child-b")
    nonce = uuid.uuid4().hex
    _run("child-a", f"export CANARY={nonce} && cd {elsewhere}")
    _run("child-b", "export CANARY=from-b && cd /")
    assert _run("child-a", "echo $CANARY") == nonce
    assert _run("child-a", "pwd") == str(elsewhere)


def test_parent_unaffected_and_later_child_inherits_parent(_isolated_terminal, tmp_path):
    """The parent's shell never sees a child's export or cd; a child spawned after a
    parent export starts from it (today's inherit-at-spawn behaviour, kept)."""
    work = _isolated_terminal
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _run(PARENT, "export PARENT_VAR=from-parent")
    _spawn_child("child-a")
    assert _run("child-a", "echo ${PARENT_VAR-unset}") == "from-parent"
    assert _run("child-a", "pwd") == str(work)
    _run("child-a", f"export CHILD_VAR=from-child && unset PARENT_VAR && cd {elsewhere}")
    assert _run(PARENT, "echo ${CHILD_VAR-unset} ${PARENT_VAR-unset}") == "unset from-parent"
    assert _run(PARENT, "pwd") == str(work)
    _run(PARENT, "export LATER=yes")
    _spawn_child("child-c")
    assert _run("child-c", "echo ${LATER-unset} ${PARENT_VAR-unset}") == "yes from-parent"


def test_grandchild_starts_from_its_parent_child():
    _spawn_child("child-a")
    _run("child-a", "export FROM_A=1")
    tt.record_session_cwd("grandchild", tt.get_session_cwd("child-a"))
    tt.register_container_alias("grandchild", "child-a")
    assert _run("grandchild", "echo ${FROM_A-unset}") == "1"
    _run("grandchild", "export FROM_GRANDCHILD=1")
    assert _run("child-a", "echo ${FROM_GRANDCHILD-unset}") == "unset"


def test_cleanup_removes_child_snapshots():
    _spawn_child("child-a")
    _run("child-a", "export X=1")
    (env,) = tt._active_environments.values()
    child_snap = env._scoped_snapshot_path("child-a")
    assert child_snap != env._snapshot_path and os.path.exists(child_snap)
    env.cleanup()
    assert not os.path.exists(child_snap) and not os.path.exists(env._snapshot_path)


def test_ended_children_are_pruned_so_the_cleanup_list_stays_bounded():
    """t_c14301d5: one entry per child, never pruned, left a long-lived env unlinking ~1.5k files at shutdown."""
    for i in range(20):
        child = f"child-{i}"
        _spawn_child(child)
        _run(child, f"export N={i}")
        (env,) = tt._active_environments.values()
        snap = env._scoped_snapshot_path(child)
        assert os.path.exists(snap)
        tt.release_delegate_shell_scope(child)  # what _release_child_handles does when the child's run ends
        assert not os.path.exists(snap)
        assert len(env.__dict__.get("_scoped_snapshot_paths", ())) == 0
    assert os.path.exists(env._snapshot_path)  # the parent's own shell is untouched
    _spawn_child("live")
    _run("live", "true")
    tt.release_delegate_shell_scope("child-0")  # an already-released or unknown key is a no-op
    tt.release_delegate_shell_scope(PARENT)  # the parent has no scope of its own
    assert env._scoped_snapshot_paths == {env._scoped_snapshot_path("live")}


def test_release_child_handles_releases_the_childs_shell_scope():
    """The delegate teardown hook every path (normal end and late completion) goes through."""
    from types import SimpleNamespace

    from tools.delegate_tool import _release_child_handles

    _spawn_child("child-a")
    _run("child-a", "export X=1")
    (env,) = tt._active_environments.values()
    snap = env._scoped_snapshot_path("child-a")
    child = SimpleNamespace(_delegate_shell_key="child-a", _pool_lease=None)
    _release_child_handles(child, SimpleNamespace(), None, None, None)
    assert not os.path.exists(snap) and not env._scoped_snapshot_paths


# --- Readers that model the shell a call runs in (send-back on #640 @ 556843d33b) -----------------------
# Each must name the child's own shell, like execution does: the home-deletion guard's exports and cwd,
# the pre-tool hook's ``session_cwd`` and ``session_git_env``, and the remote background launch's cwd.


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A disposable Hermes home with a protected root, inside the terminal's start directory."""
    root = tmp_path / "work" / ".hermes"
    (root / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: False)
    return root


def _call(task_id: str, command: str) -> dict:
    return json.loads(tt.terminal_tool(command, task_id=task_id, timeout=30))


def test_guard_sees_parent_export_on_childs_first_command(fake_home):
    """Prism bba74e09a41a: before its first command a child has no snapshot of its own; the wrapper seeds it
    from the parent's, so the guard must model that one, not none."""
    _run(PARENT, 'export D="$HERMES_HOME/runtime"')
    _spawn_child("child-a")
    result = _call("child-a", 'rm -rf "$D"')
    assert result.get("blocked_by") == "home_deletion_guard", result
    assert (fake_home / "runtime").is_dir()


def test_childs_cd_does_not_move_the_parents_guard(_isolated_terminal, fake_home, tmp_path):
    """Prism 0d999f48fa06: with no parent cwd record, a child's ``cd`` must not decide the directory the
    parent's relative delete is judged against; the parent's command runs in its start directory."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _spawn_child("child-a")
    _run("child-a", f"cd {elsewhere}")
    (env,) = tt._active_environments.values()
    assert env.cwd == str(_isolated_terminal)  # the child's directory stays out of the shared field
    result = _call(PARENT, "rm -rf .hermes")
    assert result.get("blocked_by") == "home_deletion_guard", result
    assert fake_home.is_dir()


def test_hook_payload_cwd_is_the_childs_own(_isolated_terminal, tmp_path):
    """Prism a59939c1e616: the pre-tool hook payload names the directory the child's call starts in."""
    from agent.shell_hooks import _terminal_session_cwd

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _run(PARENT, "true")
    _spawn_child("child-a")
    _run("child-a", f"cd {elsewhere}")
    assert _terminal_session_cwd({"task_id": "child-a"}) == str(elsewhere)
    assert _terminal_session_cwd({"task_id": PARENT}) == str(_isolated_terminal)


def test_git_record_is_per_shell_and_seeded():
    """Prism 6a977fed1229: a sibling's later commands must not replace another shell's GIT_* record, and a
    child that has not run yet reports the record of the shell it will be seeded from."""
    from agent.shell_hooks import _terminal_session_git_env

    _spawn_child("child-a")
    _spawn_child("child-b")
    _run("child-a", "export GIT_DIR=/repo/.git")
    _run("child-b", "true")
    _run("child-b", "true")
    assert _terminal_session_git_env({"task_id": "child-a"}).get("GIT_DIR") is True
    assert _terminal_session_git_env({"task_id": "child-b"}).get("GIT_DIR") is False
    _run(PARENT, "export GIT_DIR=/parent/.git")
    _spawn_child("child-c")
    assert _terminal_session_git_env({"task_id": "child-c"}).get("GIT_DIR") is True
    assert _run("child-c", "echo $GIT_DIR") == "/parent/.git"


def test_remote_background_launch_gets_the_resolved_cwd():
    """Prism c37820bbeb8c: ``spawn_via_env`` (docker/ssh/modal background) hands the resolved cwd to
    ``env.execute``; without it the backend falls back to its shared ``env.cwd``. Unit level: no docker in CI."""
    from tools.process_registry import ProcessRegistry

    calls = []

    class _Env:
        cwd = "/shared-last-sibling"

        def get_temp_dir(self):
            return "/tmp"

        def execute(self, command, **kwargs):
            calls.append(kwargs)
            return {"output": "", "returncode": 1}

    with pytest.raises(RuntimeError, match="without a PID"):  # the fake launch fails; only its cwd matters here
        ProcessRegistry().spawn_via_env(_Env(), "pwd", cwd="/child-own", task_id="child-a")
    assert calls and calls[0].get("cwd") == "/child-own"


def test_pool_placed_child_keeps_its_own_environment_shell():
    """Prism 5ae400127ab7: a pool-placed child already has its own environment, so no child scope."""
    from tools import delegate_pool_placement as dpp

    _spawn_child("child-a")
    assert tt._delegate_shell_scope("child-a") is not None
    token = dpp._env_key_var.set("pool:lease-1")
    try:
        assert tt._delegate_shell_scope("child-a") is None
    finally:
        dpp._env_key_var.reset(token)


# --- Send-back 2 on #640 @ e01db644e1: publish the child's first snapshot atomically (Prism a3db9fccdf14) ----


def _seed_step(env) -> str:
    """The seeding line ``_wrap_command`` puts ahead of a child's command (everything before the wrapper)."""
    from tools.environments.base import shell_scope

    with shell_scope("child-a", None):
        wrapped = env._wrap_command("true", "/")
    assert wrapped.endswith(env._wrap_command("true", "/").replace(env._snapshot_path, env._scoped_snapshot_path("child-a")))
    return wrapped.split("\n", 1)[0]


def test_child_seed_never_writes_the_snapshot_path_directly():
    """A child's first commands can run at once: the seed is copied to a temporary and published with a
    no-replace link, so a racer never sources a half-written snapshot."""
    import shlex

    _run(PARENT, "true")
    (env,) = tt._active_environments.values()
    snap = shlex.quote(env._scoped_snapshot_path("child-a"))
    line = _seed_step(env)
    assert "mktemp" in line and ".tmp.XXXXXXXXXX" in line
    assert f'cp -p -- {shlex.quote(env._snapshot_path)} "$__hermes_seed_tmp"' in line
    publish = f'{{ ln -- "$__hermes_seed_tmp" {snap} || mv -n -- "$__hermes_seed_tmp" {snap}; }}'
    assert publish in line
    assert f"{shlex.quote(env._snapshot_path)} {snap}" not in line  # the seed is never copied onto it directly


def test_existing_child_snapshot_is_not_replaced_by_the_seed(tmp_path):
    """The loser of a first-command race (or any later command) keeps the file already published."""
    import subprocess

    _run(PARENT, "export SEEDED=parent")
    (env,) = tt._active_environments.values()
    child_snap = env._scoped_snapshot_path("child-a")
    with open(child_snap, "w") as f:
        f.write("export SEEDED=winner\n")
    subprocess.run(["bash", "-c", _seed_step(env)], check=True)
    with open(child_snap) as f:
        assert f.read() == "export SEEDED=winner\n"
    os.unlink(child_snap)
    subprocess.run(["bash", "-c", _seed_step(env)], check=True)
    with open(child_snap) as f:
        assert 'SEEDED="parent"' in f.read()
    import glob
    assert not glob.glob(child_snap + ".tmp.*")
    # Where hard links fail, the seed is still published (no-replace move), never skipped quietly.
    os.unlink(child_snap)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (fakebin / "ln").write_text("#!/bin/sh\nexit 1\n")
    (fakebin / "ln").chmod(0o755)
    subprocess.run(["bash", "-c", _seed_step(env)], check=True,
                   env={**os.environ, "PATH": f"{fakebin}:{os.environ['PATH']}"})
    with open(child_snap) as f:
        assert 'SEEDED="parent"' in f.read()
    assert not glob.glob(child_snap + ".tmp.*")


# --- Send-back 2 on #640 @ e01db644e1, item 2: a call's cwd is resolved ONCE to an absolute path ----------
# A relative workdir was joined onto THIS process's cwd by the guards and onto the shared env.cwd by the
# launch's `cd`; under a child scope env.cwd is the parent's directory.


@pytest.fixture
def sub_home(_isolated_terminal, tmp_path, monkeypatch):
    """Home at <work>/sub/.hermes; the hosting process's cwd is somewhere else."""
    root = _isolated_terminal / "sub" / ".hermes"
    (root / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: False)
    away = tmp_path / "process-cwd"
    away.mkdir()
    monkeypatch.chdir(away)
    seen = []
    import agent.home_deletion_guard as hdg
    real = hdg.command_deletes_protected_home

    def spy(command, env, cwd):
        seen.append(cwd)
        return real(command, env=env, cwd=cwd)

    monkeypatch.setattr(hdg, "command_deletes_protected_home", spy)
    return root, seen


def _call_wd(task_id: str, command: str, workdir: str) -> dict:
    return json.loads(tt.terminal_tool(command, task_id=task_id, timeout=30, workdir=workdir))


def test_relative_workdir_delete_is_judged_where_it_runs(_isolated_terminal, sub_home):
    """No cwd record yet: workdir "sub" is <default>/sub for the guard (never <default>/sub/sub), and the
    protected-home delete is refused."""
    root, seen = sub_home
    result = _call_wd(PARENT, "rm -rf .hermes", "sub")
    assert result.get("blocked_by") == "home_deletion_guard", result
    assert seen[-1] == str(_isolated_terminal / "sub")
    assert root.is_dir()
    assert tt._resolve_command_cwd(workdir="sub", default_cwd="/d", session_key="no-record-key") == "/d/sub"


def test_dot_workdir_from_a_recorded_cwd_is_guarded(_isolated_terminal, sub_home):
    root, seen = sub_home
    _run(PARENT, f"cd {_isolated_terminal / 'sub'}")
    result = _call_wd(PARENT, "rm -rf .hermes", ".")
    assert result.get("blocked_by") == "home_deletion_guard", result
    assert seen[-1] == str(_isolated_terminal / "sub")
    assert root.is_dir()


def test_childs_relative_workdir_runs_under_the_childs_directory(_isolated_terminal, tmp_path):
    other = tmp_path / "other"
    (other / "sub").mkdir(parents=True)
    (_isolated_terminal / "sub").mkdir()
    _run(PARENT, "true")
    _spawn_child("child-a")
    _run("child-a", f"cd {other}")
    assert json.loads(tt.terminal_tool("pwd", task_id="child-a", timeout=30, workdir="sub"))["output"].strip() \
        == str(other / "sub")
    assert json.loads(tt.terminal_tool("pwd", task_id=PARENT, timeout=30, workdir="sub"))["output"].strip() \
        == str(_isolated_terminal / "sub")


def test_workdir_controls_absolute_and_none(_isolated_terminal, tmp_path):
    absolute = tmp_path / "abs"
    absolute.mkdir()
    assert json.loads(tt.terminal_tool("pwd", task_id=PARENT, timeout=30, workdir=str(absolute)))["output"].strip() \
        == str(absolute)
    assert _run(PARENT, "pwd") == str(_isolated_terminal)
    assert tt._resolve_command_cwd(workdir="/x", default_cwd="/d", session_key="no-record-key") == "/x"


# --- Send-back 3 on #640 @ 4eed5abead: the directory the guards judge is the directory the command runs in, and
# a call's cwd is resolved once.


@pytest.fixture
def home_h(_isolated_terminal, tmp_path, monkeypatch):
    """HOME=H with the protected home at H/.hermes; the hosting process's cwd is somewhere else."""
    home = tmp_path / "h"
    (home / "proj").mkdir(parents=True)
    root = home / ".hermes"
    (root / "runtime").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("tools.process_registry._is_supervised_gateway_process", lambda: False)
    away = tmp_path / "process-cwd"
    away.mkdir()
    monkeypatch.chdir(away)
    return home


def test_tilde_workdir_on_local_is_home_not_relative(home_h):
    """Item 1: a ``~`` workdir is never joined onto the call's cwd; on local it is the shell's HOME."""
    assert _call_wd(PARENT, "pwd", "~/proj")["output"].strip() == str(home_h / "proj")
    assert _call_wd(PARENT, "pwd", "~")["output"].strip() == str(home_h)


def test_tilde_workdir_delete_is_guarded(home_h):
    result = _call_wd(PARENT, "rm -rf .hermes", "~")
    assert result.get("blocked_by") == "home_deletion_guard", result
    assert (home_h / ".hermes" / "runtime").is_dir()


def test_tilde_workdir_stays_literal_off_local_and_for_other_users():
    assert tt._resolve_command_cwd(workdir="~/x", default_cwd="/d", session_key="no-record-key",
                                   env_type="ssh") == "~/x"
    assert tt._resolve_command_cwd(workdir="~nobody/x", default_cwd="/d", session_key="no-record-key") \
        == "~nobody/x"


def test_dotdot_workdir_is_joined_not_normalised(_isolated_terminal):
    """Item 2 (Prism a63d8c3dd18d): ``..`` is left for the shell; ``~/..`` on ssh is not collapsed to ``.``."""
    assert tt._resolve_command_cwd(workdir="..", default_cwd="~", session_key="no-record-key",
                                   env_type="ssh") == "~/.."
    assert tt._resolve_command_cwd(workdir="..", default_cwd="/a/b", session_key="no-record-key") == "/a/b/.."
    deep = _isolated_terminal / "a" / "b"
    deep.mkdir(parents=True)
    _run(PARENT, f"cd {deep}")
    assert _call_wd(PARENT, "pwd", "..")["output"].strip() == str(_isolated_terminal / "a")


def _background(monkeypatch, task_id: str, workdir: str):
    """A background call with the launch replaced by a recorder; returns (result, launches, resolutions)."""
    import tools.terminal_tool_background as ttb

    launches, resolutions = [], []
    real = tt._resolve_command_cwd

    def resolver_spy(**kwargs):
        if kwargs.get("workdir"):
            resolutions.append(kwargs["workdir"])
        return real(**kwargs)

    def spawn_spy(process_registry, **kwargs):
        launches.append(kwargs["cwd"])
        raise RuntimeError("launch recorded")

    monkeypatch.setattr(tt, "_resolve_command_cwd", resolver_spy)
    monkeypatch.setattr(ttb, "_spawn", spawn_spy)
    result = json.loads(tt.terminal_tool("pwd", task_id=task_id, timeout=30, workdir=workdir, background=True))
    return result, launches, resolutions


def test_background_cwd_is_resolved_once_and_launched_as_given(_isolated_terminal, monkeypatch):
    """Item 3 (Prism 332f38dcefd3): the background path launches the call's resolved cwd, never re-resolving it."""
    target = _isolated_terminal / "bg"
    target.mkdir()
    _result, launches, resolutions = _background(monkeypatch, PARENT, str(target))
    assert resolutions == [str(target)]
    assert launches == [str(target)]


def test_missing_explicit_workdir_is_refused_on_local(_isolated_terminal, tmp_path, monkeypatch):
    """Item 4 (Prism ba07ec90da32): a local explicit workdir that does not exist is refused before the guards,
    so the background launch never falls back to a directory the guards did not judge. Foreground likewise."""
    project = tmp_path / "scratch" / "project"
    (project / ".hermes").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(project / ".hermes"))
    _run(PARENT, "true")
    _spawn_child("child-a")
    _run("child-a", f"cd {project}")
    result, launches, _ = _background(monkeypatch, "child-a", "missing")
    assert launches == [], result
    assert "not an existing directory" in (result.get("error") or ""), result
    fg = _call_wd("child-a", "pwd", "missing")
    assert "not an existing directory" in (fg.get("error") or ""), fg
    assert _call_wd("child-a", "pwd", ".")["output"].strip() == str(project)  # an existing one still runs


def test_other_users_tilde_workdir_is_refused_on_local_background(_isolated_terminal, monkeypatch):
    """Item 4 add: ``~<user>`` stays literal on local, so no launch can enter it; the background start must not
    fall back to the temp dir. Refused, nothing launched."""
    import getpass

    result, launches, _ = _background(monkeypatch, PARENT, "~" + getpass.getuser())
    assert launches == [], result
    assert "not an existing directory" in (result.get("error") or ""), result
