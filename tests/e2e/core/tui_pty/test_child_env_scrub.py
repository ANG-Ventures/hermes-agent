"""A TUI launched from a module-scoped fixture must not see credentials or terminal overrides.

Module fixtures run before the function-scoped ``_hermetic_environment`` blanks them, so the
ambient values are still in ``os.environ`` when ``TmuxTui`` starts (Prism 2a9d928660c9,
t_50fc8d17). This reads the environment tmux hands the pane.
"""

from __future__ import annotations

import os

import pytest

from tests.e2e.core.tui_pty._helpers import TmuxTui, require_tui

LEAKS = {"XAI_API_KEY": "sk-leak-probe", "T50PROBE_API_KEY": "sk-leak-probe",
         "GH_TOKEN": "ghp-leak-probe", "TERMINAL_ENV": "ssh"}


@pytest.fixture(scope="module")
def pane_env(tmp_path_factory) -> dict[str, str]:
    require_tui()
    saved = {k: os.environ.get(k) for k in LEAKS}
    os.environ.update(LEAKS)  # what a configured shell exports; the hermetic fixture has not run yet
    try:
        tui = TmuxTui(tmp_path_factory.mktemp("envscrub"), "http://127.0.0.1:9/v1", args=())
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    try:
        out = tui.tmux("show-environment", "-g")
    finally:
        tui.close()
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


@pytest.mark.parametrize("name", sorted(LEAKS))
def test_module_fixture_tui_does_not_inherit(pane_env: dict[str, str], name: str) -> None:
    assert "HOME" in pane_env, "tmux global environment not read"
    assert name not in pane_env, f"{name}={pane_env[name]!r} reached the TUI pane"
