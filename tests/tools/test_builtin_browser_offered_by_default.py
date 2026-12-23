"""Ruling R1 (parity 2026-12-22): with ``browser.backend`` unset the fork's ``browser_*`` tools are offered and
upstream's ``browser_exec`` is not, even where its engine is importable; an explicit ``browser-use`` swaps them."""

import pytest

from tools import browser_use_cli
from tools.registry import invalidate_check_fn_cache


def _offered(monkeypatch, tmp_path, config: str) -> set[str]:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(config, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(browser_use_cli, "browser_exec_available", lambda: True)  # the engine is there
    monkeypatch.setattr("tools.browser_tool_install._find_agent_browser", lambda **kw: "agent-browser")
    monkeypatch.setattr("tools.browser_tool_install._chromium_installed", lambda: True)
    from tools.schemas import get_tool_definitions
    invalidate_check_fn_cache()
    try:
        return {t["function"]["name"] for t in get_tool_definitions(enabled_toolsets=["browser", "terminal"], quiet_mode=True)}
    finally:
        invalidate_check_fn_cache()


@pytest.mark.parametrize("config, builtin", [
    ("model: {default: m}\n", True),
    ("browser: {headed: false}\n", True),
    ("browser: {backend: browser-use}\n", False),
])
def test_the_builtin_tools_are_offered_unless_browser_use_is_chosen(monkeypatch, tmp_path, config, builtin):
    names = _offered(monkeypatch, tmp_path, config)
    assert ("browser_navigate" in names) is builtin
    assert ("browser_exec" in names) is not builtin
