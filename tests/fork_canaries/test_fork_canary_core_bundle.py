"""Fork canary: the five fork-only names in the shared core tool bundle (audit item CORE).

``toolsets._HERMES_CORE_TOOLS`` is one upstream list that every ``hermes-*`` platform bundle copies. The
fork adds five names to it: ``skill_search``, ``kanban_attachment_read``, ``memory_remember``,
``session_model`` and ``browser_lease_release``. A merge that takes upstream's list drops them with no
error: the tool modules still import and register, ``resolve_toolset`` still answers, the model just
never sees the tool.

The tests build the tool list a session really gets (``model_tools.get_tool_definitions``) with each
tool's own gate opened through config, env or the gateway runner reference, never by patching the gate.
"""

import pytest

from tools.toolsets import TOOLSETS, resolve_toolset

FORK_CORE_TOOLS = ("skill_search", "kanban_attachment_read", "memory_remember", "session_model",
                   "browser_lease_release")

# Every bundle that carries the whole core list. hermes-acp, hermes-api-server and hermes-webhook
# exclude part of it on purpose.
FULL_BUNDLES = sorted(
    name for name in TOOLSETS
    if name.startswith("hermes-") and name not in {"hermes-acp", "hermes-api-server", "hermes-webhook"}
)


class _Runner:
    """Stands in for the live GatewayRunner; session_model's gate only asks whether one exists."""


@pytest.fixture
def open_gates(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "toolsets: [kanban]\n"
        "skills:\n  search:\n    enabled: true\n"
        "memory:\n  provider: mem0\n  background_review_mem0_write: true\n",
        encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("MEM0_HOST", "http://127.0.0.1:9")  # configured, never contacted
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "canary-admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "canary")
    import gateway.run as gateway_run
    runner = _Runner()
    monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: runner)
    from tools.registry import invalidate_check_fn_cache
    invalidate_check_fn_cache()
    yield home
    invalidate_check_fn_cache()


def _model_sees(toolsets):
    from model_tools import get_tool_definitions
    return {t["function"]["name"] for t in get_tool_definitions(enabled_toolsets=toolsets, quiet_mode=True)}


@pytest.mark.parametrize("tool", FORK_CORE_TOOLS)
def test_a_session_on_a_platform_bundle_is_offered_the_fork_tool(tool, open_gates, monkeypatch):
    # RED if the merged _HERMES_CORE_TOOLS lacks the name: nothing else puts it in a bundle.
    if tool == "browser_lease_release":  # offered to a dispatched kanban worker only
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_canary01")
        monkeypatch.delenv("HERMES_KANBAN_OWNER_PID", raising=False)
    for bundle in ("hermes-cli", "hermes-discord", "hermes-telegram"):
        assert tool in _model_sees([bundle]), f"{bundle}: the model is no longer offered {tool}"


def test_every_full_platform_bundle_resolves_every_fork_name():
    assert {"hermes-cli", "hermes-cron", "hermes-discord", "hermes-telegram"} <= set(FULL_BUNDLES)
    missing = {b: sorted(set(FORK_CORE_TOOLS) - set(resolve_toolset(b))) for b in FULL_BUNDLES}
    assert not any(missing.values()), f"fork core tools missing: { {b: m for b, m in missing.items() if m} }"


def test_a_platform_with_no_saved_toolset_list_keeps_its_skills_tools(open_gates):
    """A toolset is on by default only when the platform bundle holds ALL its tools, and the fork's
    ``skills`` toolset names skill_search. Losing that one name from core turns the whole skills
    toolset off for every platform that has no saved list."""
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools

    enabled = sorted(_get_platform_tools(load_config(), "discord"))
    assert {"skills_list", "skill_view", "skill_search"} <= _model_sees(enabled)
