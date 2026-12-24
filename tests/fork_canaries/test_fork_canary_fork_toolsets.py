"""Fork canary: the fork-only toolsets still exist and offer their tools (canary round 2, item A4).

Upstream's ``toolsets.py`` has no ``messaging``, ``moa``, ``file_read``, ``skills_read`` or ``session_model``. A
merge that takes its table drops them with no error: ``resolve_toolset`` answers ``[]`` and a platform that lists the
name loses the tools. ``test_fork_canary_core_bundle.py`` stays green then, because it covers the core list only.

Each name goes where a user puts it, ``platform_toolsets`` in config.yaml, and comes out of the tool list the model
gets. ``send_message`` is deliberately not a registered model tool, so ``messaging`` is checked by name only.

RED: delete the toolset's entry in ``TOOLSETS``.
"""

import pytest

from tests.fork_canaries.test_fork_canary_core_bundle import _model_sees, open_gates  # noqa: F401  (fixture)

FORK_TOOLSETS = {
    "moa": {"mixture_of_agents"},
    "file_read": {"read_file", "search_files"},
    "skills_read": {"skills_list", "skill_view", "skill_search"},
    "session_model": {"session_model"},
}
WRITERS = {"write_file", "patch", "skill_manage", "terminal", "execute_code"}


def _enabled_from_saved_list(home, name):
    """What a session on Discord runs with when its saved toolset list is just ``name``."""
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools

    with (home / "config.yaml").open("a", encoding="utf-8") as fh:
        fh.write(f"platform_toolsets:\n  discord: [{name}]\n"
                 "tools:\n  tool_search:\n    enabled: 'off'\n")  # list every tool, no search bridge in between
    return sorted(_get_platform_tools(load_config(), "discord", include_default_mcp_servers=False))


@pytest.mark.parametrize("name", sorted(FORK_TOOLSETS))
def test_a_saved_fork_toolset_offers_the_model_its_tools(name, open_gates, monkeypatch):  # noqa: F811
    from tools.registry import invalidate_check_fn_cache
    from tools.toolsets import resolve_toolset

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-1234567890")  # moa's own gate
    invalidate_check_fn_cache()
    assert set(resolve_toolset(name, include_registry=False)) == FORK_TOOLSETS[name], f"toolset {name} is gone"
    enabled = _enabled_from_saved_list(open_gates, name)
    assert name in enabled
    seen = _model_sees(enabled)
    assert FORK_TOOLSETS[name] <= seen, f"the model is not offered {sorted(FORK_TOOLSETS[name] - seen)}"
    if name.endswith("_read"):
        assert not seen & WRITERS, "a read-only toolset came with a tool that writes"


def test_messaging_toolset_still_names_send_message(open_gates):  # noqa: F811
    from tools.toolsets import resolve_toolset, validate_toolset

    assert validate_toolset("messaging"), "toolset messaging is gone"
    assert resolve_toolset("messaging") == ["send_message"]
    assert "messaging" in _enabled_from_saved_list(open_gates, "messaging")
