"""Fork canary: Home Assistant as an outside plugin (canary round 2, item A9).

Upstream moved Home Assistant out of the tree into a plugin (NousResearch/hermes-official-plugins, homeassistant): same
toolset name, same four tools, ``kind: platform``, ``requires_hermes`` in its manifest. After the merge the house
depends on the plugin loader. The stub plugin here has that plugin's manifest shape and no network code.

The in-tree toolset is taken out first when it is still there, so this reads the same before and after the merge.
Upstream also moves ``toolsets`` to ``tools.toolsets`` and lists plugin tools behind the tool-search bridge; both are
handled (bridge off in the test's config), and the file passes on upstream 8868ca718c as it is.

RED: in ``hermes_cli/plugins_loader.py`` make ``_load_plugin_scoped`` skip ``requires_hermes_error`` (the
too-new plugin loads), or let ``_load_plugin_scoped`` return before ``register_fn(ctx)`` (no tools).
"""

import dataclasses
import tomllib
from pathlib import Path

import pytest

HA_TOOLS = {"ha_list_entities", "ha_get_state", "ha_list_services", "ha_call_service"}
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def plugin_home(tmp_path, monkeypatch):
    """``install(requires)`` -> the loaded plugin record, in a home that lists the toolset for the CLI."""
    import model_tools  # registers the in-tree tools before they are taken out
    try:
        from tools import toolsets  # upstream's home of the module
    except ImportError:
        import toolsets
    from tools.registry import invalidate_check_fn_cache, registry
    from hermes_cli import plugins, version_info

    # A tree without .git or an install stamp (the test gate's copy) has no version, and the loader lets every
    # plugin through then. Give it the version this tree declares.
    known = dataclasses.replace(version_info.get_version_info(), base_version=_tree_version())
    monkeypatch.setattr(version_info, "get_version_info", lambda *a, **k: known)
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HASS_TOKEN", "canary-token")
    monkeypatch.delitem(toolsets.TOOLSETS, "homeassistant", raising=False)
    in_tree = {name: registry._tools.pop(name) for name in HA_TOOLS & set(registry._tools)}
    registry._generation += 1
    model_tools._clear_tool_defs_cache()
    managers = []

    def install(requires):
        folder = home / "plugins" / "homeassistant"
        folder.mkdir(parents=True)
        (folder / "plugin.yaml").write_text(
            "name: homeassistant\nkind: platform\nversion: 2.0.6\ndescription: canary stub\n"
            f'requires_hermes: "{requires}"\nprovides_tools: [{", ".join(sorted(HA_TOOLS))}]\n', encoding="utf-8")
        (folder / "tools.py").write_text(
            "def register_tools(ctx):\n"
            f"    for name in {sorted(HA_TOOLS)!r}:\n"
            "        ctx.register_tool(name=name, toolset='homeassistant', handler=lambda args, **kw: '{}',\n"
            "                          schema={'name': name, 'description': 'stub',\n"
            "                                  'parameters': {'type': 'object', 'properties': {}}})\n",
            encoding="utf-8")
        (folder / "__init__.py").write_text(
            "def register(ctx):\n    from .tools import register_tools\n    register_tools(ctx)\n", encoding="utf-8")
        (home / "config.yaml").write_text(
            "plugins:\n  enabled: [homeassistant]\nplatform_toolsets:\n  cli: [homeassistant]\n"
            "tools:\n  tool_search:\n    enabled: 'off'\n", encoding="utf-8")
        plugins.discover_plugins(force=True)
        manager = plugins.get_plugin_manager()
        managers.append(manager)
        invalidate_check_fn_cache()
        (record,) = [p for p in manager._plugins.values()
                     if p.manifest.path and Path(p.manifest.path) == folder]
        return record

    yield install
    for manager in managers:
        manager.unload()
    registry._tools.update(in_tree)
    registry._generation += 1
    model_tools._clear_tool_defs_cache()
    invalidate_check_fn_cache()


def _model_sees():
    from model_tools import get_tool_definitions
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools

    enabled = sorted(_get_platform_tools(load_config(), "cli", include_default_mcp_servers=False))
    return {t["function"]["name"] for t in get_tool_definitions(enabled_toolsets=enabled, quiet_mode=True)}


def _tree_version():
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def test_the_home_assistant_plugin_gives_the_model_its_toolset(plugin_home):
    record = plugin_home(f">={_tree_version()}")
    assert not record.error, record.error
    assert _model_sees() >= HA_TOOLS, "the plugin is installed and enabled, and the model has no Home Assistant tools"


def test_a_home_assistant_plugin_that_needs_a_newer_agent_is_refused(plugin_home):
    major = int(_tree_version().split(".")[0])
    record = plugin_home(f">={major + 1}.0.0")
    assert "requires hermes" in (record.error or ""), f"a plugin for a newer agent was loaded: {record}"
    assert not _model_sees() & HA_TOOLS
