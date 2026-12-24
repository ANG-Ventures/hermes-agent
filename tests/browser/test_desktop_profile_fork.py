"""The fork's parts of browser/desktop_profile.py: the AGENT_BROWSER_* fallbacks and attaching to a running browser."""
import os
import socket

import pytest

from bots.desktop import runtime
from browser import desktop_profile
from tests.browser.test_bot_desktop_browser import _browser_config


def test_agent_browser_profile_pins_the_jar_only_while_the_config_key_is_unset(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _browser_config(monkeypatch, home)
    monkeypatch.setattr(runtime, "state_dir", lambda: tmp_path / "bot-desktop")
    monkeypatch.setattr(runtime, "get_hermes_home", lambda: home)
    monkeypatch.setenv("AGENT_BROWSER_PROFILE", str(tmp_path / "from-env"))
    assert desktop_profile.profile_dir() == tmp_path / "from-env"
    monkeypatch.setenv("AGENT_BROWSER_PROFILE", "pin")
    assert desktop_profile.profile_dir() == home / "pin"
    _browser_config(monkeypatch, home, user_data_dir=str(tmp_path / "from-config"))
    assert desktop_profile.profile_dir() == tmp_path / "from-config"


def test_agent_browser_executable_path_is_used_only_while_the_config_key_is_unset(tmp_path, monkeypatch):
    paths = {}
    for name in ("from-env", "from-config", "chrome-headless-shell"):
        paths[name] = tmp_path / name
        paths[name].write_text("#!/bin/sh\n", encoding="utf-8")
        paths[name].chmod(0o755)
    monkeypatch.setattr(desktop_profile, "_managed_executable", lambda: "/packaged")
    monkeypatch.setattr(desktop_profile, "_system_executable", lambda: None)
    _browser_config(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("AGENT_BROWSER_EXECUTABLE_PATH", str(paths["from-env"]))
    assert desktop_profile.executable() == str(paths["from-env"])
    monkeypatch.setenv("AGENT_BROWSER_EXECUTABLE_PATH", str(paths["chrome-headless-shell"]))
    assert desktop_profile.executable() == "/packaged"  # it cannot open a window
    _browser_config(monkeypatch, tmp_path / "home", executable_path=str(paths["from-config"]))
    assert desktop_profile.executable() == str(paths["from-config"])


@pytest.mark.platforms("posix")
def test_a_running_browser_is_attached_to_only_while_its_pid_and_port_answer(tmp_path, monkeypatch):
    lock = tmp_path / "SingletonLock"
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert desktop_profile.running_instance_cdp_port(str(tmp_path)) is None  # never started
        (tmp_path / "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/x\n", encoding="utf-8")
        lock.symlink_to(f"some-host-{os.getpid()}")
        assert desktop_profile.running_instance_cdp_port(str(tmp_path)) == port
        # The browser our own agent-browser session launched is not one to attach to.
        monkeypatch.setattr(desktop_profile, "_launched_by_session", lambda pid: "mine")
        assert desktop_profile.running_instance_cdp_port(str(tmp_path), exclude_session="mine") is None
        assert desktop_profile.running_instance_cdp_port(str(tmp_path), exclude_session="other") == port
        monkeypatch.setattr(desktop_profile, "_pid_alive", lambda pid: False)  # crashed: both files are stale
        assert desktop_profile.running_instance_cdp_port(str(tmp_path)) is None
        monkeypatch.undo()
    assert desktop_profile.running_instance_cdp_port(str(tmp_path)) is None  # the port no longer answers
