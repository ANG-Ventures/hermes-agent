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
