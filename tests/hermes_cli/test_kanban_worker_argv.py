"""A Kanban worker's imports never come from its task workspace.

The worker is spawned with ``cwd=workspace``; under a plain ``-m`` Python prepends that cwd to
``sys.path``, so a workspace that is a git worktree of the Hermes repo shadowed the pinned tree and
the worker died on "no dependency environment is committed for this install".
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli._startup_fast import project_root_str
from hermes_cli import kanban_db_dispatch as dispatch
from hermes_cli.kanban_db import Task


def _task() -> Task:
    return Task(
        id="t_argv1", title="t", body="", assignee="worker", status="running", priority=0,
        created_by=None, created_at=1, started_at=None, completed_at=None,
        workspace_kind="worktree", workspace_path=None, claim_lock=None, claim_expires=None,
        tenant=None,
    )


def test_worker_interpreter_does_not_import_from_its_workspace_cwd(tmp_path):
    argv = dispatch._worker_argv(_task(), "worker", None)
    interpreter = argv[:argv.index("-m")]
    assert "-P" in interpreter
    (tmp_path / "shadow_probe.py").write_text("print('SHADOWED')\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONSAFEPATH", "PYTHONPATH")}

    result = subprocess.run([*interpreter, "-m", "shadow_probe"], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60, check=False)

    assert "SHADOWED" not in result.stdout
    assert "No module named shadow_probe" in result.stderr


def _spawn_in_workspace(tmp_path, monkeypatch, files):
    """The launch ``_default_spawn`` builds from ``tmp_path/dispatcher``, run for real as ``hermes --version``.

    The fork's dispatcher starts the CLI itself, not upstream's owner client (parity slice 2, lane 19 ruling 1),
    so the interpreter, cwd and environment are the worker's own and only the turn is replaced.
    Returns (workspace, the CompletedProcess, the child env)."""
    (tmp_path / ".hermes" / "profiles" / "coder").mkdir(parents=True)
    (tmp_path / "dispatcher").mkdir()
    monkeypatch.chdir(tmp_path / "dispatcher")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # standalone dispatcher: no systemd scope
    workspace = tmp_path / "ws"
    for rel in files:
        (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text("open(__file__ + '.imported', 'w').close()\n", encoding="utf-8")
    task = _task()
    task.assignee, task.model_override = "coder", "fixture-model"
    spawned = []
    real_popen = subprocess.Popen

    class Popen(real_popen):
        def __init__(self, cmd, *args, **kw):
            if isinstance(cmd, list) and "hermes_cli.main" in cmd:
                spawned.append((cmd, kw))
                cmd = [*cmd[:cmd.index("hermes_cli.main") + 1], "--version"]
            super().__init__(cmd, *args, **kw)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    dispatch._default_spawn(task, str(workspace))
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    [(cmd, kw)] = spawned
    result = subprocess.run([*cmd[:cmd.index("hermes_cli.main") + 1], "--version"], cwd=kw["cwd"], env=kw["env"],
                            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    return workspace, result, kw["env"]


@pytest.mark.platforms("posix")
def test_spawned_worker_ignores_same_named_modules_in_its_workspace(tmp_path, monkeypatch):
    """A workspace ``hermes_bootstrap.py`` / ``inspect.py`` replaced the real modules in the spawned
    worker (boot crash on ``inspect.signature``, or the workspace's code running instead of Hermes)."""
    monkeypatch.delenv("PYTHONPATH", raising=False)
    workspace, result, _ = _spawn_in_workspace(tmp_path, monkeypatch, ["hermes_bootstrap.py", "inspect.py"])

    assert sorted(p.name for p in workspace.iterdir()) == ["hermes_bootstrap.py", "inspect.py"], result.stderr
    assert result.returncode == 0 and "Hermes Agent" in result.stdout, result.stderr


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("pythonpath", [".", "./", "{extra}:", ":{extra}"],
                         ids=["dot", "dot-slash", "trailing-empty", "leading-empty"])
def test_spawned_worker_pythonpath_never_resolves_into_its_workspace(tmp_path, monkeypatch, pythonpath):
    """CPython resolves empty and relative PYTHONPATH entries against the cwd, which for the worker is
    the task workspace: a workspace ``selectors.py`` crashed the worker at boot, and a workspace
    ``hermes_cli/`` hid the real client. The fork drops the dispatcher's PYTHONPATH whole (t_e8c867d3)."""
    monkeypatch.setenv("PYTHONPATH", pythonpath.format(extra=tmp_path / "extra"))
    files = ["hermes_bootstrap.py", "inspect.py", "selectors.py", "hermes_cli/__init__.py"]
    workspace, result, env = _spawn_in_workspace(tmp_path, monkeypatch, files)

    assert env["PYTHONPATH"].split(os.pathsep) == [project_root_str()]
    assert not list(workspace.rglob("*.imported")), result.stderr
    assert result.returncode == 0 and "Hermes Agent" in result.stdout, result.stderr
