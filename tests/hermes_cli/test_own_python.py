"""A child started by a long-running process stays in that process's release.

The board host's ``venv`` is a link that a deploy re-points. A child started as ``sys.executable`` after that imports
the next release. Each site below names the venv's real directory instead, as the worker loop's stub already did.
"""
from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from tools import delegate_detached
from hermes_cli.own_python import own_python

_REAL_SPAWN_CHILD = delegate_detached.spawn_child     # conftest's guard replaces it for each test

pytestmark = pytest.mark.platforms("linux", "macos")


class _Started(Exception):
    """Raised by the stand-in of the launcher a site hands its argv to."""


def _release(root: Path, name: str) -> Path:
    """A real venv at ``<root>/rel-<name>/venv`` whose ``relmark`` module says which release it is."""
    home = root / f"rel-{name}" / "venv"
    venv.EnvBuilder(symlinks=True, with_pip=False).create(home)
    site, = home.glob("lib/python*/site-packages")
    (site / "relmark.py").write_text(f"NAME = {name!r}\n", encoding="utf-8")
    return home


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    """This process runs from ``venv``, a link to release a; ``move()`` is the deploy of release b."""
    a, b = _release(tmp_path, "a"), _release(tmp_path, "b")
    link = tmp_path / "venv"
    link.symlink_to(a, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(link / "bin" / "python"))

    def move():
        link.unlink()
        link.symlink_to(b, target_is_directory=True)
    return a, move


def _kanban_worker(monkeypatch, tmp_path):
    from hermes_cli import kanban_db_dispatch
    return kanban_db_dispatch._module_hermes_argv()


def _delegation_unit(monkeypatch, tmp_path):
    from gateway import systemd_scope

    def started(command, **how):
        raise _Started(command)
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv", started)
    with pytest.raises(_Started) as got:
        _REAL_SPAWN_CHILD(record={}, attempt_id="a1", profile_home=tmp_path, continuation=None,
                                      live_delegation_id=None)
    return got.value.args[0]


def _cron_worker(monkeypatch, tmp_path):
    from cron import scheduler
    from gateway import systemd_scope

    def started(command, **how):
        raise _Started(command)
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv", started)
    with pytest.raises(_Started) as got:
        scheduler._launch_external_cron_worker({"id": "j1", "execution_id": "e1"})
    return got.value.args[0]


def _managed_worker(monkeypatch, tmp_path):
    from gateway import session_managed_worker
    monkeypatch.setattr(session_managed_worker, "_worker_env", lambda authority: {})
    return session_managed_worker._worker_launch(None, {}, None)[0]


def _execute_code(mode):
    def site(monkeypatch, tmp_path):
        from tools import code_execution_env
        return [code_execution_env._resolve_child_python(mode)]
    return site


def _execute_code_bad_project_venv(monkeypatch, tmp_path):
    from agent import session_client_env
    from tools import code_execution_env
    old = tmp_path / "old-venv" / "bin"
    old.mkdir(parents=True, exist_ok=True)
    (old / "python").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (old / "python").chmod(0o755)
    monkeypatch.setattr(session_client_env, "toolchain_environ", lambda: {"VIRTUAL_ENV": str(old.parent)})
    return [code_execution_env._resolve_child_python("project")]


SITES = [_kanban_worker, _delegation_unit, _cron_worker, _managed_worker, _execute_code("strict"),
         _execute_code("project"), _execute_code_bad_project_venv]


@pytest.mark.parametrize("site", SITES, ids=["kanban_worker", "delegation_unit", "cron_worker", "managed_worker",
                                             "execute_code_strict", "execute_code_project",
                                             "execute_code_unusable_project_venv"])
def test_a_child_started_after_a_deploy_still_imports_this_release(deployed, monkeypatch, tmp_path, site):
    release, move = deployed
    python = site(monkeypatch, tmp_path)[0]
    assert python == str(release / "bin" / "python")
    move()
    assert site(monkeypatch, tmp_path)[0] == python     # Prism 2aceb86653b8: named once, not at each start

    def imported(interpreter):
        return subprocess.run([interpreter, "-c", "import relmark; print(relmark.NAME)"], check=True, timeout=60,
                              capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "")}).stdout.strip()
    assert imported(python) == "a"
    assert imported(sys.executable) == "b"                  # what the same start by the link's name runs now


def test_a_venv_that_is_a_plain_directory_keeps_its_name(tmp_path, monkeypatch):
    """Also under a linked parent: only a ``venv`` that is itself a link moves under a running process."""
    assert own_python() == sys.executable
    home = _release(tmp_path, "a")
    (tmp_path / "current").symlink_to(home.parent, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "current" / "venv" / "bin" / "python"))
    assert own_python() == sys.executable
    monkeypatch.setattr(sys, "executable", "")
    assert own_python() == ""
