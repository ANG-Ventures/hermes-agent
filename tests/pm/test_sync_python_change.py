"""Only a command about the environment itself (`hermes pm install`, `hermes update`) may move an
install to another Python. A plugin change or a lazy extra on an install whose selected environment
has another Python minor than the lock is refused before anything is built or recorded
(docs/dev/dependency-record-python-change.md).
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from pm import install, paths
from pm.environments import install_state_dir, runtime_facts_path, selected_venv
from pm.package import InstallError
from pm.plugin_inputs import Selection

pytestmark = pytest.mark.usefixtures("isolated_store")

LOCKED, OTHER = "3.14", "3.11"


class _CountingVenv:
    """The venv package with a build that only counts, and publishes an environment on the lock's Python."""

    def __init__(self, repo: Path):
        self.repo, self.builds = repo, 0

    def project_root(self) -> Path:
        return self.repo

    def expected_stamp(self, enabled, *, plugin_dirs=(), **_):
        return "+".join([*enabled, *map(str, plugin_dirs)])

    def apply(self, enabled, **_):
        self.builds += 1
        return {"environment": _venv(install_state_dir(self.repo) / "environments" / f"g{self.builds}" / "venv", LOCKED)}


def _venv(path: Path, python: str) -> Path:
    path.mkdir(parents=True)
    (path / "pyvenv.cfg").write_text(f"home = fixture\nversion = {python}.1\n", encoding="utf-8")
    return path


@pytest.fixture
def package(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    lock = tmp_path / "lock.json"
    lock.write_text(json.dumps({"schema": 1, "packages": {"python": {"version": f"{LOCKED}.9+20261021"}}}),
                    encoding="utf-8")
    monkeypatch.setattr(paths, "repo_root", lambda: repo)
    monkeypatch.setattr(paths, "lockfile_path", lambda: lock)
    monkeypatch.setattr(install, "lazy_installs_allowed", lambda: True)
    _config(tmp_path).write_text("plugins: {}\n", encoding="utf-8")
    return _CountingVenv(repo)


def _sync(package, extras=None, *, plugins=None, explicit):
    install._sync_locked(extras, package=package, plugins=plugins, repair=False, explicit=explicit,
                         shipped=None, frozen=None, evict_incompatible_plugins=False)


def _plugin_change(tmp_path) -> Selection:
    return Selection({"home": str(tmp_path / ".hermes"), "enabled": ["demo"], "disabled": [], "extra_dirs": []})


def _config(tmp_path) -> Path:
    return tmp_path / ".hermes" / "config.yaml"


def _assert_refused(package, sync) -> None:
    with pytest.raises(InstallError) as refused:
        sync()
    assert OTHER in refused.value.cause and LOCKED in refused.value.cause
    assert "hermes pm install" in refused.value.remedy
    assert package.builds == 0
    assert not runtime_facts_path(package.repo).exists()


def _assert_built_once(package) -> None:
    assert package.builds == 1
    assert selected_venv(package.repo).is_relative_to(install_state_dir(package.repo).resolve())


def test_a_plugin_change_does_not_move_the_install(package, tmp_path):
    _venv(package.repo / "venv", OTHER)
    _assert_refused(package, lambda: _sync(package, plugins=_plugin_change(tmp_path), explicit=True))
    assert _config(tmp_path).read_text(encoding="utf-8") == "plugins: {}\n"


def test_turning_off_the_last_plugin_does_not_move_the_install(package, tmp_path):
    _venv(package.repo / "venv", OTHER)
    last_off = Selection({"home": str(tmp_path / ".hermes"), "enabled": [], "disabled": ["demo"], "extra_dirs": []})
    _assert_refused(package, lambda: _sync(package, plugins=last_off, explicit=True))


def test_a_lazy_extra_does_not_move_the_install(package):
    _venv(package.repo / "venv", OTHER)
    _assert_refused(package, lambda: _sync(package, ["fal"], explicit=False))


def test_an_explicit_sync_moves_the_install(package):
    _venv(package.repo / "venv", OTHER)
    _sync(package, explicit=True)
    _assert_built_once(package)


@pytest.mark.parametrize("python", [LOCKED, None], ids=["on-the-locks-python", "no-environment"])
def test_a_plugin_change_that_moves_nothing_is_built(package, tmp_path, python):
    if python:
        _venv(package.repo / "venv", python)
    _sync(package, plugins=_plugin_change(tmp_path), explicit=True)
    _assert_built_once(package)
    assert "demo" in _config(tmp_path).read_text(encoding="utf-8")


def test_the_recorded_environment_decides_and_an_unreadable_record_is_no_refusal(package, tmp_path):
    """A 3.11 in-tree venv is not what an install that already moved selects; a record whose
    environment is gone says nothing about its Python."""
    _venv(package.repo / "venv", OTHER)
    _sync(package, explicit=True)
    _sync(package, ["fal"], explicit=False)
    assert package.builds == 2

    (selected_venv(package.repo) / "pyvenv.cfg").unlink()
    _sync(package, plugins=_plugin_change(tmp_path), explicit=True)
    assert package.builds == 3


@pytest.mark.parametrize("python", [OTHER, LOCKED])
def test_the_plugin_commands_say_when_pm_install_would_move_the_install(package, monkeypatch, python):
    from hermes_cli import plugins_admission, plugins_cmd

    def refuse(*_args, **_kwargs):
        raise plugins_admission.AdmissionRefused("refused")

    monkeypatch.setattr(plugins_admission, "admit_plugin_set_change", refuse)
    _venv(package.repo / "venv", python)
    out = io.StringIO()
    with pytest.raises(plugins_admission.AdmissionRefused):
        plugins_cmd._admit_and_save_plugin_sets({"demo"}, set(), console=Console(file=out, width=400))

    assert "hermes pm install" in out.getvalue()
    assert (f"from Python {OTHER} to {LOCKED}" in out.getvalue()) is (python == OTHER)
