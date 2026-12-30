"""A card's run home on a pool host uses the host's tools, dependency state and download caches.

The loop of a card runs with ``HERMES_HOME=~/.hermes-worker/runs/<run>/profiles/<name>``
(``kanban_loop_remote.make_home``). Its root is the throwaway run directory, so every card downloaded and
unpacked its own 3 GB copy of what ``~/.hermes-worker`` already held.
"""
from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from pm import environments, packages, paths

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_overrides(monkeypatch):
    for name in ("HERMES_RUNTIME_DIR", "HERMES_INSTALL_STATE_DIR"):
        monkeypatch.delenv(name, raising=False)


def _run_home(tmp_path: Path, monkeypatch, run: str = "x-1") -> Path:
    home = tmp_path / ".hermes-worker" / "runs" / run / "profiles" / "p"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _checkout(tmp_path: Path, name: str) -> Path:
    project = tmp_path / "work" / name
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (project / "uv.lock").write_text("# lock-1", encoding="utf-8")
    return project


def _assert_shared_locations(root: Path, project: Path, monkeypatch) -> None:
    """Every host-wide PM location of this process is under *root*."""
    assert environments.installs_root() == root / "installs"
    assert environments.install_state_dir(project) == root / "installs" / environments.install_key(project)
    assert environments.store_root(project) == root / "tools"
    assert environments._unstamped_store(project) == root / "tools"
    assert paths.partials_root() == root / "cache" / "partials"
    assert packages.uv_cache_path() == root / "cache" / "uv"
    assert packages.pnpm_env({}) == {f"pnpm_config_{name}_dir": str(root / "cache" / "pnpm" / name)
                                     for name in ("store", "cache", "state")}
    payload = project.parent / "payload"  # a sealed payload's own store is read-only: writes go to the root's
    payload.mkdir(exist_ok=True)
    (payload / "manifest.json").write_text("{}", encoding="utf-8")
    with monkeypatch.context() as sealed:
        sealed.setattr(paths, "store_root", lambda: payload / "tools")
        assert paths.writable_store_root() == root / "tools"


@pytest.mark.parametrize("linked", [False, True], ids=["directory", "symlink"])
def test_a_run_home_shares_the_hosts_locations_and_keeps_its_own_state(tmp_path, monkeypatch, linked):
    from hermes_cli.boot_bootstrap import record_path
    from hermes_constants import get_default_hermes_root, get_hermes_home
    from pm import plugins_state

    worker = tmp_path / ".hermes-worker"
    if linked:  # ace-ai and ace-media keep the worker root on another drive
        (tmp_path / "drive").mkdir()
        worker.symlink_to(tmp_path / "drive")
    home = _run_home(tmp_path, monkeypatch)
    project = _checkout(tmp_path, "a")
    _assert_shared_locations(worker, project, monkeypatch)

    run = home.parents[1]
    assert get_hermes_home() == home and get_default_hermes_root() == run
    assert plugins_state.dependency_homes()[0] == run and plugins_state._profiles_root() == run / "profiles"
    assert plugins_state._selection_cache_path().is_relative_to(run)
    assert record_path(project).is_relative_to(run), "another card's record must not mark this home maintained"


@pytest.mark.parametrize("home, root", [
    (".hermes", ".hermes"),
    (".hermes/profiles/p", ".hermes"),
    (".hermes-worker", ".hermes-worker"),
    (".hermes-worker/profiles/p", ".hermes-worker"),
    ("custom/profiles/p", "custom"),
    ("elsewhere/runs/x-1/profiles/p", "elsewhere/runs/x-1"),
    ("elsewhere/.hermes-worker/runs/x-1/profiles/p", "elsewhere/.hermes-worker/runs/x-1"),
])
def test_any_other_home_keeps_its_own_root(tmp_path, monkeypatch, home, root):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / home))
    _assert_shared_locations(tmp_path / root, _checkout(tmp_path, "a"), monkeypatch)


def test_explicit_locations_outrank_the_hosts(tmp_path, monkeypatch):
    _run_home(tmp_path, monkeypatch)
    project = _checkout(tmp_path, "a")
    (project / "install-stamp.json").write_text(json.dumps({"runtimeDir": str(tmp_path / "stamped")}), encoding="utf-8")
    assert environments.store_root(project) == tmp_path / "stamped"
    (project.parent / "manifest.json").write_text(json.dumps({"repo": "a", "store": "shipped"}), encoding="utf-8")
    assert environments.store_root(project) == project.parent / "shipped"
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(tmp_path / "runtime"))
    assert environments.store_root(project) == tmp_path / "runtime"
    monkeypatch.setenv("HERMES_INSTALL_STATE_DIR", str(tmp_path / "named"))
    assert environments.install_state_dir(project) == tmp_path / "named"


def test_a_daemon_of_a_run_home_is_asked_for_the_environment_it_will_select(tmp_path, monkeypatch):
    home = _run_home(tmp_path, monkeypatch)
    project = _checkout(tmp_path, "a")
    state = environments.install_state_dir(project)
    venv = state / "environments" / "g" / "venv"
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
    (state / "facts.json").write_text(json.dumps({"packages": {"venv": {"environment": str(venv)}}}), encoding="utf-8")
    assert environments.committed_venv(project) == venv.resolve()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    assert environments.committed_venv_under(project, home) == venv.resolve()


@pytest.mark.platforms("posix")  # Windows never pools (pm.operations._poolable)
def test_two_run_homes_on_one_lockfile_share_one_test_generation(tmp_path, monkeypatch):
    from pm import _uv, operations, testenv

    base = tmp_path / "python"
    base.touch()
    monkeypatch.setattr(_uv, "_toolchain", lambda **kwargs: (None, base))
    builds = []

    def build_environment(*, out, **kwargs):
        builds.append(out)
        python = operations._python(out)
        python.parent.mkdir(parents=True)
        python.touch()
        (out / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
        return python

    monkeypatch.setattr(operations, "build_environment", build_environment)
    # The worker-process hop is not under test; the operation runs here.
    monkeypatch.setattr("pm.ensure_project_environment", operations.ensure_project_environment)
    pythons = []
    for run in ("x-1", "x-2"):
        home = _run_home(tmp_path, monkeypatch, run)
        pythons.append(testenv.ensure_testenv(_checkout(tmp_path, run)))
        assert not [p for p in home.parents[1].rglob("*") if p.is_file()], "the run home holds no copy"
    assert pythons[0] == pythons[1] and len(builds) == 1


def test_a_run_recovers_the_publication_another_run_left(tmp_path, monkeypatch):
    """Two runs of one checkout share its journal: a killed run's config edit is undone by the next one."""
    from hermes_cli.runtime_state import recover_publication

    project = _checkout(tmp_path, "a")
    config = _run_home(tmp_path, monkeypatch, "x-1") / "config.yaml"
    config.write_bytes(b"after")
    _run_home(tmp_path, monkeypatch, "x-2")
    journal = environments.install_state_dir(project) / "publication.json"
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({
        "config": str(config), "previous": base64.b64encode(b"before").decode(), "facts_before": None,
        "config_after": hashlib.sha256(b"after").hexdigest()}), encoding="utf-8")
    recover_publication(project)
    assert config.read_bytes() == b"before" and not journal.exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("home, root", [
    (".hermes-worker/runs/x-1/profiles/p", ".hermes-worker"),
    (".hermes", ".hermes"),
    (".hermes/profiles/p", ".hermes"),
    (".hermes/profiles/p/", ".hermes"),
    ("custom/profiles/p", "custom"),
])
def test_activation_finds_the_python_of_the_store_pm_installs_into(tmp_path, home, root):
    """The shell looked in ``$HERMES_HOME/tools`` only, so activation failed after a complete install."""
    def store(path: Path) -> Path:
        python = path / "python-3" / "bin" / "python3"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        python.chmod(0o755)
        return python

    project = _checkout(tmp_path, "a")

    def found(**env: str) -> str:
        return subprocess.run(
            ["bash", "-c", '. "$1"; hermes_bootstrap_python "$2"', "bash",
             str(REPO / "scripts" / "_activation.sh"), str(project)],
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "HERMES_HOME": f"{tmp_path}/{home}", **env},
            capture_output=True, text=True, encoding="utf-8", check=False).stdout.strip()

    shared, own = store(tmp_path / root / "tools"), store(tmp_path / "runtime")
    assert found() == str(shared)
    assert found(HERMES_RUNTIME_DIR=str(tmp_path / "runtime")) == str(own)
