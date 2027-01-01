"""Updating the bridge must install its new dependency pin before pairing."""

import json
import os
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("installed_version,installed_hash,mirror,refresh", [
    ("old", "new-hash", False, True),
    ("new", "new-hash", False, False),
    ("new", "new-hash", True, False),
    ("new", "different-hash", True, True),
])
def test_setup_refreshes_stale_dependencies_but_keeps_matching_install(
        tmp_path, monkeypatch, installed_version, installed_hash, mirror, refresh):
    from gateway.platforms.whatsapp_common import _bridge_deps_hash, write_bridge_deps_stamp
    from hermes_cli import main_platform_setup as setup

    dependency = "node_modules/@whiskeysockets/baileys"
    package_dir = tmp_path / dependency
    package_dir.mkdir(parents=True)
    (package_dir / "package.json").write_text("{}", encoding="utf-8")
    desired = {
        "packages": {
            "": {"dependencies": {"@whiskeysockets/baileys": "new"}},
            dependency: {"version": "new", "resolved": "https://example.test/new.tgz", "integrity": "new-hash"},
        }
    }
    present = dict(desired["packages"][dependency], version=installed_version, integrity=installed_hash)
    if mirror:
        present["resolved"] = "https://mirror.example.test/new.tgz"
    actual = {"packages": {dependency: present}}
    (tmp_path / "package-lock.json").write_text(json.dumps(desired), encoding="utf-8")
    (tmp_path / "node_modules" / ".package-lock.json").write_text(json.dumps(actual), encoding="utf-8")
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    write_bridge_deps_stamp(tmp_path, _bridge_deps_hash(tmp_path))
    calls = []
    npm_dir = tmp_path / "pm-bin"
    npm_dir.mkdir()
    npm = npm_dir / ("npm.cmd" if os.name == "nt" else "npm")
    npm.write_text("", encoding="utf-8")
    npm.chmod(0o755)

    def install(command, **kwargs):
        assert command[0] == str(npm)
        calls.append(command)
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["timeout"] == 450
        return SimpleNamespace(returncode=0)

    monkeypatch.setenv("WHATSAPP_NPM_INSTALL_TIMEOUT", "450")
    monkeypatch.setattr("pm.npm_command", lambda env=None, **kwargs: (str(npm), dict(env or {}, PATH=str(npm_dir))))
    monkeypatch.setattr(setup.subprocess, "run", install)
    assert setup._whatsapp_install_bridge(tmp_path)
    assert bool(calls) is refresh


@pytest.mark.parametrize("surface", ["cli", "dashboard"])
def test_pairing_reinstalls_on_lock_only_bump(tmp_path, monkeypatch, surface):
    """A transitive bump changes only the lock: direct dependencies still match and node_modules still exists."""
    from gateway.platforms.whatsapp_common import _file_content_hash, bridge_deps_current
    from hermes_cli.main_platform_setup import _whatsapp_install_bridge
    from hermes_cli.web_routers.messaging import _ensure_whatsapp_bridge_dependencies

    direct = {"node_modules/baileys": {"version": "1", "integrity": "same"}}
    (tmp_path / "node_modules" / "baileys").mkdir(parents=True)
    (tmp_path / "node_modules" / "baileys" / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "node_modules" / ".package-lock.json").write_text(
        json.dumps({"packages": {**direct, "node_modules/ws": {"version": "8.23.3"}}}), encoding="utf-8")
    package = tmp_path / "package.json"
    package.write_text("{}", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text(json.dumps({"packages": {
        "": {"dependencies": {"baileys": "1"}}, **direct, "node_modules/ws": {"version": "8.23.4"}}}), encoding="utf-8")
    # The stamp written before the lock was part of it: the package.json hash alone.
    (tmp_path / "node_modules" / ".hermes-pkg-hash").write_text(_file_content_hash(package), encoding="utf-8")
    installs = []
    monkeypatch.setattr("pm.npm_command", lambda **kwargs: ("npm", {}))
    monkeypatch.setattr("subprocess.run", lambda argv, **kwargs: installs.append(argv) or SimpleNamespace(returncode=0))
    ensure = {"cli": _whatsapp_install_bridge, "dashboard": _ensure_whatsapp_bridge_dependencies}[surface]

    ensure(tmp_path)
    assert len(installs) == 1
    assert bridge_deps_current(tmp_path), "the gateway adapter must see this install as current"
    ensure(tmp_path)
    assert len(installs) == 1, "an unchanged package.json and lock must not reinstall"
