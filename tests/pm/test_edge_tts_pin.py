"""An installed edge-tts older than the pin is upgraded at the next speech call (t_81ec6aa3).

Microsoft answers edge-tts 7.2.7 with 403 while the pinned version works. ``ensure_import`` used to
accept any importable edge-tts, so a host that once installed 7.2.7 kept it for good.
"""
from __future__ import annotations

import importlib
import logging
import sys
import tomllib
from pathlib import Path

import pytest

import pm
from pm import client, extras
from tools import tts_tool

ROOT = Path(__file__).resolve().parents[2]
PIN = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
    "project"]["optional-dependencies"]["edge-tts"][0]
PINNED = PIN.partition("==")[2]


def _install(site: Path, version: str) -> None:
    package = site / "edge_tts"
    package.mkdir(exist_ok=True)
    (package / "__init__.py").write_text(f"__version__ = {version!r}\n", encoding="utf-8")
    for old in site.glob("edge_tts-*.dist-info"):
        (old / "METADATA").unlink()
        old.rmdir()
    info = site / f"edge_tts-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: edge-tts\nVersion: {version}\n", encoding="utf-8")
    importlib.invalidate_caches()


@pytest.fixture
def site(tmp_path, monkeypatch):
    """An import path that holds only what the test installs as edge-tts."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for name in [name for name in sys.modules if name.partition(".")[0] == "edge_tts"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(extras, "_UPGRADE_TRIED", set(), raising=False)
    monkeypatch.setattr(extras, "_EXPLAINED", set(), raising=False)
    monkeypatch.setattr("pm.install.python_move", lambda: None)
    path = tmp_path / "site"
    path.mkdir()
    monkeypatch.syspath_prepend(str(path))
    yield path
    for name in [name for name in sys.modules if name.partition(".")[0] == "edge_tts"]:
        del sys.modules[name]


@pytest.fixture
def syncs(monkeypatch):
    calls = []
    monkeypatch.setattr(client, "sync_venv", lambda names=None: calls.append(names))
    return calls


def _refuse(calls):
    def sync(names=None):
        calls.append(names)
        raise pm.InstallError("venv", "lazy installs are disabled")
    return sync


def test_a_speech_call_upgrades_an_older_edge_tts(site, monkeypatch):
    _install(site, "7.2.7")
    calls = []
    monkeypatch.setattr(client, "sync_venv", lambda names=None: (calls.append(names), _install(site, PINNED)))
    assert tts_tool._import_edge_tts().__version__ == PINNED
    assert calls == [["edge-tts"]]


@pytest.mark.parametrize("version", [PINNED, "999.0"])
def test_the_pinned_or_a_newer_edge_tts_is_left_alone(site, syncs, version):
    _install(site, version)
    extras.ensure_import("edge-tts")
    assert syncs == []


def test_an_edge_tts_without_package_metadata_is_left_alone(site, syncs):
    _install(site, "7.2.7")
    (site / "edge_tts-7.2.7.dist-info" / "METADATA").unlink()
    extras.ensure_import("edge-tts")
    assert syncs == []


def test_only_edge_tts_is_version_checked(site, syncs):
    """Other extras also lag their pins on long-lived hosts; a sync for each is not this change."""
    (site / "fal_client").mkdir()
    info = site / "fal_client-0.0.1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: fal-client\nVersion: 0.0.1\n", encoding="utf-8")
    extras.ensure_import("fal")
    assert syncs == []


@pytest.mark.parametrize("installed", ["7.2.7", None])
def test_a_refused_install_logs_one_line_naming_the_command(site, monkeypatch, caplog, installed):
    if installed:
        _install(site, installed)
    else:
        monkeypatch.setitem(sys.modules, "edge_tts", None)  # absent, whatever this environment holds
        monkeypatch.setattr(extras, "available", lambda _extra: False)
    monkeypatch.setattr(client, "sync_venv", _refuse([]))
    with caplog.at_level(logging.WARNING, logger="pm.extras"):
        for _ in range(3):
            try:
                assert tts_tool._import_edge_tts().__version__ == installed  # the old one stays in use
            except ImportError:
                assert installed is None
    lines = [record.getMessage() for record in caplog.records if record.name == "pm.extras"]
    assert len(lines) == 1, lines
    assert "hermes pm install --extra edge-tts" in lines[0] and PINNED in lines[0]
    assert (installed or "is not installed") in lines[0]
    # The command publishes a new generation, which this process does not load.
    assert lines[0].endswith(", then restart Hermes")


def test_a_refused_upgrade_is_not_retried_on_every_speech_call(site, monkeypatch):
    _install(site, "7.2.7")
    calls = []
    monkeypatch.setattr(client, "sync_venv", _refuse(calls))
    for _ in range(3):
        tts_tool._import_edge_tts()
    assert calls == [["edge-tts"]]


def test_an_install_pm_would_move_to_another_python_is_told_the_in_place_command(site, syncs, monkeypatch, caplog):
    """``hermes pm install`` would build an environment for the lock's Python that gateways on the
    install's current Python never load."""
    from pm.environments import selected_venv, venv_python

    _install(site, "7.2.7")
    monkeypatch.setattr("pm.install.python_move", lambda: ("3.11", "3.14"))
    with caplog.at_level(logging.WARNING, logger="pm.extras"):
        tts_tool._import_edge_tts()
    assert syncs == []  # refused before a PM worker starts
    (line,) = [record.getMessage() for record in caplog.records if record.name == "pm.extras"]
    assert f"uv pip install --python {venv_python(selected_venv(ROOT))} {PIN}" in line
    assert "hermes pm install" not in line


@pytest.mark.parametrize("installed", ["7.2.7", None])
def test_a_supervised_checkout_is_told_the_in_place_command(site, syncs, monkeypatch, caplog, installed):
    """Such a process always imports from its supervisor's venv, so a sync would publish an environment
    nothing loads and report success. An old version it goes on to import also needs a restart."""
    venv = site.parent / "venv"
    monkeypatch.setattr("pm.environments._checkout_venv", lambda _root: venv)
    if installed:
        _install(site, installed)
    else:
        monkeypatch.setattr(extras, "available", lambda _extra: False)
    with caplog.at_level(logging.WARNING, logger="pm.extras"), pytest.raises(pm.InstallError):
        extras.ensure_import("edge-tts")
    assert syncs == []
    (line,) = [record.getMessage() for record in caplog.records if record.name == "pm.extras"]
    assert f"uv pip install --python {venv}" in line and PIN in line
    assert ("restart Hermes" in line) is bool(installed)


@pytest.mark.parametrize("selected", [None, "7.2.7", "no metadata", PINNED])
@pytest.mark.parametrize("running", [None, "7.2.7"])
def test_only_a_selected_generation_that_holds_the_pin_is_worth_a_restart(
        site, tmp_path, monkeypatch, caplog, running, selected):
    """Another process published a generation after this one started. A restart loads whatever that
    generation holds, so it is the remedy only when edge-tts at the pin is in there."""
    from pm.environments import site_packages

    venv = tmp_path / "generation" / "venv"
    site_packages(venv).mkdir(parents=True)
    if selected == "no metadata":
        (site_packages(venv) / f"edge_tts-{PINNED}.dist-info").mkdir()
    elif selected:
        _install(site_packages(venv), selected)
    if running:
        _install(site, running)
    else:
        monkeypatch.setattr(extras, "available", lambda _extra: False)
    monkeypatch.setattr("pm.environments.selected_venv", lambda _root: venv)
    monkeypatch.setattr("pm.environments_adopt.restart_needed", lambda _root: "a newer generation was published")
    monkeypatch.setattr(client, "sync_venv", _refuse([]))
    with caplog.at_level(logging.WARNING, logger="pm.extras"), pytest.raises(pm.InstallError):
        extras.ensure_import("edge-tts")
    (line,) = [record.getMessage() for record in caplog.records if record.name == "pm.extras"]
    if selected == PINNED:
        assert "restart Hermes" in line and "run:" not in line
    else:
        assert line.endswith("run: hermes pm install --extra edge-tts, then restart Hermes")
    assert "edge_tts" not in sys.modules  # the other generation is read, never imported


@pytest.mark.parametrize("broken, error", [
    ("install_command", RuntimeError("the committed selection is broken")),
    ("_selected_holds_pin", PermissionError("the selected environment is unreadable")),
])
def test_a_failed_explanation_never_replaces_the_install_error(site, monkeypatch, caplog, broken, error):
    def fail(_extra):
        raise error

    _install(site, "7.2.7")
    refused = pm.InstallError("venv", "lazy installs are disabled")

    def sync(_names=None):
        raise refused

    monkeypatch.setattr(client, "sync_venv", sync)
    monkeypatch.setattr("pm.environments_adopt.restart_needed",
                        lambda _root: "newer" if broken == "_selected_holds_pin" else None)
    monkeypatch.setattr(extras, broken, fail)
    with caplog.at_level(logging.WARNING, logger="pm.extras"), pytest.raises(pm.InstallError) as raised:
        extras.ensure_import("edge-tts")
    assert raised.value is refused
    (record,) = [record for record in caplog.records if record.name == "pm.extras"]
    assert record.levelno == logging.WARNING
    line = record.getMessage()
    assert "edge-tts 7.2.7 is older" in line and "lazy installs are disabled" in line


def test_the_tool_error_names_the_same_command_as_the_log(site, monkeypatch):
    monkeypatch.setattr(tts_tool, "_import_edge_tts", lambda: importlib.import_module("no_such_edge_tts"))
    monkeypatch.setattr(tts_tool, "_check_neutts_available", lambda: False)
    monkeypatch.setattr("pm.install.python_move", lambda: ("3.11", "3.14"))
    _engine, error = tts_tool._select_builtin_engine("edge")
    assert extras.install_command("edge-tts") in error and "uv pip install" in error
