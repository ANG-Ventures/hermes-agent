"""The ``"*"`` row of ``platform_toolsets``: the toolset list of every platform with no row of its own."""

import json

import pytest

from tools.toolsets import _get_platform_tools
from hermes_cli.tools_config import _platform_toolsets_explicitly_saved, _save_platform_tools
from hermes_cli.tools_config_mcp import _apply_toolset_change
from hermes_cli.toolset_validation import saved_toolset_resolver, validate_platform_toolsets

_LOCKED = ["web", "vision"]


def _tools(rows, platform, **config):
    return _get_platform_tools({"platform_toolsets": rows, **config}, platform)


@pytest.mark.parametrize("platform", ["cli", "telegram", "cron", "api_server", "a_platform_added_later"])
def test_platform_without_a_row_gets_exactly_the_default_row(platform):
    rows = {"slack": ["terminal"], "*": _LOCKED}
    assert _tools(rows, platform) == set(_LOCKED)
    assert _platform_toolsets_explicitly_saved({"platform_toolsets": rows}, platform)


def test_own_row_wins_and_is_not_merged():
    rows = {"telegram": ["terminal"], "discord": [], "*": _LOCKED}
    assert _tools(rows, "telegram") == {"terminal"}
    assert _tools(rows, "discord") == _tools({"discord": []}, "discord")
    assert _tools(rows, "slack") == set(_LOCKED)


@pytest.mark.parametrize("unusable", [None, "web"])
def test_a_row_that_is_not_a_list_falls_back_to_the_default_row(unusable):
    """Falling back to the built-in default instead would hand a locked-down agent every core tool."""
    assert _tools({"telegram": unusable, "*": _LOCKED}, "telegram") == set(_LOCKED)


def test_empty_default_row_means_no_tools_and_no_mcp_servers():
    servers = {"github": {"command": "npx"}}
    assert _tools({"*": []}, "a_platform_added_later", mcp_servers=servers) == set()


@pytest.mark.parametrize("rows", [{}, None, {"cli": ["web"]}])
def test_without_a_default_row_the_builtin_default_applies(rows):
    config = {"platform_toolsets": rows}
    assert _get_platform_tools(config, "telegram") == _get_platform_tools({}, "telegram") > {"terminal", "skills"}
    assert not _platform_toolsets_explicitly_saved(config, "telegram")


def test_saving_a_platform_keeps_the_default_row_and_its_mcp_choice():
    from hermes_cli.config import load_config, read_raw_config, save_config

    servers = {"unifi": {"command": "a"}, "github": {"command": "b"}}
    star = ["web", "vision", "unifi"]
    save_config({"platform_toolsets": {"cli": ["terminal"], "*": star}, "mcp_servers": servers})
    config = load_config()
    _save_platform_tools(config, "telegram", {"web"})

    saved = read_raw_config()
    assert saved["platform_toolsets"] == {"cli": ["terminal"], "telegram": ["unifi", "web"], "*": star}
    # The other enabled server must not arrive with the platform's first save.
    assert _get_platform_tools(saved, "telegram") == {"web", "unifi"}
    assert _get_platform_tools(saved, "slack") == set(star)


@pytest.mark.parametrize("star", [[], ["vision", "no_mcp"]])
def test_saving_a_platform_keeps_the_default_rows_mcp_lock(star):
    """Enabling one toolset must not bring every MCP server along, on the first save or a later one."""
    config = {"platform_toolsets": {"slack": ["terminal"], "*": star}, "mcp_servers": {"github": {"command": "npx"}}}
    _save_platform_tools(config, "telegram", {"web"})
    assert _get_platform_tools(config, "telegram") == {"web"}
    _save_platform_tools(config, "telegram", {"web", "vision"})
    assert _get_platform_tools(config, "telegram") == {"web", "vision"}
    _save_platform_tools(config, "telegram", set())
    _save_platform_tools(config, "telegram", {"web"})
    assert _get_platform_tools(config, "telegram") == {"web"}
    # A platform whose own row already has the servers keeps them.
    _save_platform_tools(config, "slack", {"web"})
    assert _get_platform_tools(config, "slack") == {"web", "github"}


@pytest.mark.parametrize("preset", ["debugging", "hermes"])
def test_disabling_a_toolset_holds_when_the_default_row_names_a_preset(preset):
    """The preset expands to several toolsets; copied into the new row it would turn the disabled one back on."""
    config = {"platform_toolsets": {"*": [preset, "no_mcp"]}, "agent": {"disabled_toolsets": ["file"]}}
    before = _get_platform_tools(config, "telegram")
    _apply_toolset_change(config, "telegram", ["terminal"], "disable")
    after = _get_platform_tools(config, "telegram")
    assert "terminal" in before and "web" in after
    assert after == before - {"terminal", preset}
    assert config["platform_toolsets"]["*"] == [preset, "no_mcp"]
    assert config["agent"]["disabled_toolsets"] == ["file"]


def test_enabling_a_plugin_keeps_the_default_rows_mcp_lock(monkeypatch):
    from hermes_cli import plugins_cmd
    from hermes_cli.config import read_raw_config, save_config

    monkeypatch.setattr(plugins_cmd, "_get_plugin_toolset_key", lambda name: "my-plugin")
    save_config({"platform_toolsets": {"slack": [], "cli": ["web"], "*": []},
                 "mcp_servers": {"github": {"command": "npx"}}})
    plugins_cmd._toggle_plugin_toolset("my-plugin", enable=True)

    saved = read_raw_config()
    assert _get_platform_tools(saved, "telegram") == _get_platform_tools(saved, "slack") == {"my-plugin"}
    assert _get_platform_tools(saved, "cli") == {"web", "my-plugin", "github"}


def test_validator_checks_default_row_names_like_a_row():
    def warnings(rows):
        return validate_platform_toolsets(rows, saved_toolset_resolver({}))

    assert warnings({"*": ["web", "discord"]}) == []
    unknown = warnings({"*": ["web", "no_such_toolset"]})
    assert len(unknown) == 1 and "no_such_toolset" in unknown[0]
    assert any("no valid toolsets" in w for w in warnings({"*": ["no_such_toolset"]}))


def test_validator_names_the_fallback_the_runtime_uses():
    def warnings(rows):
        return validate_platform_toolsets(rows, saved_toolset_resolver({}))

    null_row, = warnings({"telegram": None, "*": _LOCKED})
    assert "falling back to the '*' row" in null_row
    bad_default, = warnings({"*": "web"})
    assert "built-in default" in bad_default


def test_kanban_in_the_default_row_is_a_profile_opt_in():
    from tools.kanban_tools import _profile_has_kanban_toolset
    from hermes_constants import get_hermes_home

    def opted_in(rows):
        (get_hermes_home() / "config.yaml").write_text(json.dumps({"platform_toolsets": rows}), encoding="utf-8")
        return _profile_has_kanban_toolset()

    assert opted_in({"cli": ["web"], "*": ["kanban"]})
    assert not opted_in({"cli": ["web"], "*": _LOCKED})


def test_shared_metrics_do_not_report_the_default_row_as_a_platform(monkeypatch):
    import tools.toolsets as toolsets
    from hermes_cli.observability.shared_metrics_disabled import config_transitions

    asked = []
    real = toolsets._get_platform_tools
    monkeypatch.setattr(toolsets, "_get_platform_tools", lambda c, p, **kw: asked.append(p) or real(c, p, **kw))
    assert ("toolset", "memory", "disabled") in config_transitions({}, {"platform_toolsets": {"*": _LOCKED}})
    assert set(asked) == {"cli"}


def test_worker_loop_config_keeps_the_default_row():
    from hermes_cli.kanban_loop_stub import derive_config

    derived = derive_config({"platform_toolsets": {"discord": ["terminal"], "*": _LOCKED}})
    assert _get_platform_tools(derived, "cli") == set(_LOCKED)
