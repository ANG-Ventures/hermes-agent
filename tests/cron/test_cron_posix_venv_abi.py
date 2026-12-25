"""POSIX cron scripts never run on a recorded dependency environment built for another Python.

``_posix_cron_script_argv`` followed the install's record blindly: a 3.11 gateway whose plugin
update recorded a 3.14 environment without PyYAML ran every scheduled ``.py`` script on 3.14, and
each died with ``No module named 'yaml'``. ``pm.environments.activate_dependencies`` already keeps
the gateway itself off such an environment; its scripts follow the same rule.
"""

import json
import sys
from pathlib import Path

import pytest

from cron import scheduler_script

pytestmark = pytest.mark.platforms("posix")

SAME = sys.version_info[:2]
OTHER = (sys.version_info[0], sys.version_info[1] + 1)


def _write_venv(venv: Path, version: tuple[int, int]) -> Path:
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(sys.executable)
    (venv / "pyvenv.cfg").write_text(
        f"home = test\nversion_info = {version[0]}.{version[1]}.0\n", encoding="utf-8")
    return venv


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """A managed-store install under a scratch home, seen from a gateway on its own venv."""
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_INSTALL_STATE_DIR", raising=False)
    monkeypatch.delenv("HERMES_CHECKOUT_VENV", raising=False)
    monkeypatch.setattr(scheduler_script, "project_root_str", lambda: str(root))
    monkeypatch.setattr("hermes_cli._launchers.resolve_store_python", lambda _root: Path(sys.executable))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "gateway-venv"))
    return root


def _record(repo: Path, version: tuple[int, int]) -> Path:
    """Commit an environment built for *version*, as PM's facts.json does; return its python."""
    from pm.environments import install_state_dir

    state = install_state_dir(repo)
    venv = _write_venv(state / "environments" / "generation" / "venv", version)
    (state / "facts.json").write_text(
        json.dumps({"schema": 1, "packages": {"venv": {"environment": str(venv)}}}), encoding="utf-8")
    return venv.resolve() / "bin" / "python"


def _bootstrapped(python: Path, repo: Path, script: Path) -> tuple[list[str], dict[str, str]]:
    return ([str(python), "-c", scheduler_script._POSIX_SCRIPT_BOOTSTRAP, str(repo), str(script)],
            {"HERMES_DISABLE_LAZY_INSTALLS": "1"})


def test_environment_recorded_for_another_python_runs_on_the_gateway_interpreter(repo, tmp_path):
    _record(repo, OTHER)
    script = tmp_path / "job.py"
    assert scheduler_script._posix_cron_script_argv(script) == (
        [sys.executable, str(script)], {"HERMES_DISABLE_LAZY_INSTALLS": "1"})


def test_environment_recorded_for_the_same_python_is_used(repo, tmp_path):
    python = _record(repo, SAME)
    script = tmp_path / "job.py"
    assert scheduler_script._posix_cron_script_argv(script) == _bootstrapped(python, repo, script)


@pytest.mark.parametrize("missing", ["record", "store_python"])
def test_without_a_record_or_a_store_python_nothing_changes(repo, tmp_path, monkeypatch, missing):
    """No record: the in-tree pre-PM venv still runs on its own interpreter, whatever its version."""
    script = tmp_path / "job.py"
    in_tree = _write_venv(repo / "venv", OTHER)
    expected = _bootstrapped(in_tree / "bin" / "python", repo, script)
    if missing == "store_python":
        monkeypatch.setattr("hermes_cli._launchers.resolve_store_python", lambda _root: None)
        expected = ([sys.executable, str(script)], {})
    assert scheduler_script._posix_cron_script_argv(script) == expected


def test_bare_store_python_still_uses_the_recorded_environment(repo, tmp_path, monkeypatch):
    """The store Python has no packages of its own, so falling back to it would fail every import."""
    monkeypatch.setattr(sys, "prefix", sys.base_prefix)
    python = _record(repo, OTHER)
    script = tmp_path / "job.py"
    assert scheduler_script._posix_cron_script_argv(script) == _bootstrapped(python, repo, script)
