"""The `hermes tools` browser picker can set up the fork's built-in browser tools on a new host (ruling R1)."""

import pytest

from hermes_cli import tools_config_post_setup as post_setup
from hermes_cli.tools_config import TOOL_CATEGORIES


def _browser_rows():
    return {row["name"]: row for row in TOOL_CATEGORIES["browser"]["providers"]}


def test_the_first_row_installs_agent_browser_and_chromium(monkeypatch):
    """Row -> its declared hook -> pm.ensure, the path both the picker and the dashboard take."""
    row = TOOL_CATEGORIES["browser"]["providers"][0]
    assert row["name"] == "Local Browser"
    ensured = []
    monkeypatch.setattr("pm.ensure", lambda name, **kw: ensured.append(name))
    monkeypatch.setattr("hermes_cli.browser_runtime.chromium_executable", lambda **kw: None)
    monkeypatch.setattr("hermes_constants.is_termux", lambda: False)
    monkeypatch.setattr("tools.browser_tool_install._running_in_docker", lambda: False)
    assert row["post_setup"] in post_setup.valid_post_setup_keys()
    post_setup._run_post_setup(row["post_setup"])
    assert ensured == ["chromium", "agent-browser"]


def test_a_cloud_row_installs_the_cli_without_a_local_chromium(monkeypatch):
    ensured = []
    monkeypatch.setattr("pm.ensure", lambda name, **kw: ensured.append(name))
    monkeypatch.setattr("hermes_constants.is_termux", lambda: False)
    monkeypatch.setattr("tools.browser_tool_install._running_in_docker", lambda: False)
    post_setup._run_post_setup(_browser_rows()["Nous Subscription (Browser Use cloud)"]["post_setup"])
    assert ensured == ["agent-browser"]


@pytest.mark.parametrize("name", ["Local Browser", "Nous Subscription (Browser Use cloud)"])
def test_a_row_is_not_ready_without_the_cli(monkeypatch, name):
    def _missing(**_kw):
        raise FileNotFoundError("agent-browser CLI not found")

    monkeypatch.setattr("tools.browser_tool_install._find_agent_browser", _missing)
    assert post_setup._POST_SETUP_READY[_browser_rows()[name]["post_setup"]]() is False


def test_the_camofox_row_is_offered():
    row = _browser_rows()["Camofox"]
    assert row["browser_provider"] == "camofox" and row["post_setup"] in post_setup.valid_post_setup_keys()
