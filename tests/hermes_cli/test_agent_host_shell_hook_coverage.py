"""Every process that can run an agent turn must register config.yaml shell hooks.

Shell hooks live on the per-home plugin manager. A process that builds
``AIAgent`` without registering them runs every turn with no ``pre_tool_call``
/ ``post_tool_call`` shell hooks, so any hook-backed security gate silently
does nothing. That happened live: ``hermes serve`` (tui_gateway sessions over
/api/ws) never registered them, so clanker's taint gate never ran (t_e5708887).

Two guards here (the tui_gateway host itself is proven end to end in
tests/tui_gateway/test_profile_shell_hooks.py):

1. Behavioural, per CLI entrypoint: ``_prepare_agent_startup`` registers hooks
   for every command that hosts turns in-process, and not for management commands.
2. Ratchet: every non-test module that constructs ``AIAgent(...)`` is mapped to
   the host that registers hooks for it. A new construction site fails here
   until someone states which host covers it.
"""

from __future__ import annotations

import argparse
import ast
import os
from pathlib import Path

import pytest

from agent import shell_hooks

REPO = Path(__file__).resolve().parents[2]

# Hosts whose hook registration is proven by tests (this file + tests/tui_gateway/test_profile_shell_hooks.py).
CLI = "cli main(): _prepare_agent_startup (chat / -z oneshot / acp / rl)"
GATEWAY = "gateway run: gateway/run.py start registers hooks"
TUI_GATEWAY = ("tui_gateway._make_agent registers the session profile's hooks "
               "(serve, dashboard, TUI stdio backend; tests/tui_gateway/test_profile_shell_hooks.py)")
CRON = "cron run/tick (_AGENT_SUBCOMMANDS) or the gateway ticker"
CHILD = "in-process child of an already-registered host (same home, so the same per-home plugin manager)"
EXEMPT = "exempt"

# module path -> host that registers shell hooks for the turns it runs.
AGENT_CONSTRUCTION_HOSTS: dict[str, str] = {
    "agent/background_review.py": CHILD,
    "agent/curator.py": CHILD,
    "batch_runner.py": EXEMPT + ": standalone trajectory-generation runner, not a profile agent host",
    "cron/scheduler.py": CRON,
    "docs/boomerang-v2/evidence/qa-output/inv1_probe.py": EXEMPT + ": archived QA probe (#2156) against a scratch home, never imported",
    "fabric/session/host.py": "fabric session process: main() registers the home's hooks (register_gate) before "
                              "it takes a turn; tests/fabric/test_session_host.py",
    "gateway/kanban_boomerang_wake.py": GATEWAY + "; the boomerang-wake summary parent runs on the gateway's kanban ticker",
    "gateway/platforms/api_server.py": GATEWAY,
    "gateway/run_background.py": GATEWAY,
    "gateway/run_turn_hygiene.py": GATEWAY,
    "gateway/session_cold_review.py": GATEWAY,
    "gateway/session_execution.py": GATEWAY + "; a session of another profile re-registers its own (session_policy)",
    "agent/subagents/spawn.py": CHILD,
    "gateway/run_auto_resume.py": GATEWAY,
    "gateway/session_tui_side.py": GATEWAY,
    "gateway/slash_commands_session.py": GATEWAY,
    "hermes_cli/cli_agent_setup_mixin.py": CLI,
    "hermes_cli/cli_commands_mixin.py": CLI,
    "hermes_cli/prompt_size.py": EXEMPT + ": inspect-only agent, never runs a turn",
    "run_agent.py": EXEMPT + ": `python run_agent.py` dev entrypoint",
    # #2135 moved the gateway's recovery parent here (in-process recovery, or the detached child).
    "tools/delegate_detached.py": GATEWAY + "; the detached child (_child_main) registers the profile's hooks "
                                  "itself before building the parent",
    "tools/delegation_unit_worker.py": GATEWAY + "; the delegation-unit worker (run) registers the profile's hooks "
                                       "before building the parent",
    "tools/dev_probes/boomerang_v2_p2_live.py": EXEMPT + ": operator-run dev probe against a scratch home, never imported",
    "tui_gateway/agent_factory.py": TUI_GATEWAY,
    "tui_gateway/methods_prompt.py": TUI_GATEWAY + "; background agents reuse the session agent's home",
}

_SKIP_PARTS = {"tests", "evals", "scripts", "venv", ".venv", "node_modules", ".git", "website"}


def _modules_constructing_aiagent() -> set[str]:
    found: set[str] = set()
    # os.walk, not Path.rglob: rglob raises FileNotFoundError when a concurrent test (xdist) removes a
    # __pycache__ mid-walk (heavy-ci 37033036338); os.walk skips a dir that vanished. Pruning in place
    # also keeps the walk out of venv/.git/node_modules.
    paths = []
    for root, dirs, files in os.walk(REPO):
        top = Path(root) == REPO
        dirs[:] = [d for d in dirs if d not in _SKIP_PARTS and d != "__pycache__" and not (top and d.startswith("."))]
        paths.extend(Path(root) / f for f in files if f.endswith(".py"))
    for path in paths:
        rel = path.relative_to(REPO)
        if set(rel.parts) & _SKIP_PARTS or rel.parts[0].startswith("."):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
            if name == "AIAgent":
                found.add(rel.as_posix())
                break
    return found


def test_every_aiagent_construction_site_has_a_hook_registering_host():
    found = _modules_constructing_aiagent()
    unmapped = sorted(found - set(AGENT_CONSTRUCTION_HOSTS))
    stale = sorted(set(AGENT_CONSTRUCTION_HOSTS) - found)
    assert not unmapped, (
        "New AIAgent(...) construction site(s) with no declared shell-hook host: "
        f"{unmapped}. Add each to AGENT_CONSTRUCTION_HOSTS naming the process that "
        "calls agent.shell_hooks.register_from_config() before its "
        "turns run; if that process does not register hooks yet, fix it first."
    )
    assert not stale, f"AGENT_CONSTRUCTION_HOSTS lists modules with no AIAgent(...) call: {stale}"


# ── _prepare_agent_startup gate, per entrypoint ────────────────────────────


@pytest.fixture
def startup_spy(monkeypatch):
    """Record hook registration; neutralise plugin + MCP discovery side effects."""
    from hermes_cli import mcp_startup
    import hermes_cli.plugins as plugins_mod
    import tools.mcp.manager as mcp_tool_discovery

    calls: list[dict] = []
    monkeypatch.setattr(
        shell_hooks,
        "register_from_config",
        lambda cfg, **kw: calls.append(kw) or [],
    )
    monkeypatch.setattr(plugins_mod, "start_background_plugin_discovery", lambda: None)
    monkeypatch.setattr(mcp_startup, "start_background_mcp_discovery", lambda **kw: None)
    # discover_mcp_tools lives in tools.mcp.manager since upstream's MCP decomposition
    # (the tools.mcp.connection compat re-export was removed in a5bd246865b); main.py imports it there.
    monkeypatch.setattr(mcp_tool_discovery, "discover_mcp_tools", lambda *a, **kw: None)
    return calls


# Every CLI command that hosts agent turns in its own process. A plain ``hermes`` / ``hermes chat`` is a viewer
# of the gateway, which registers them (upstream v0.23); a kanban worker's chat is not, see below.
AGENT_HOST_INVOCATIONS = [
    {"command": "acp"},
    {"command": "rl"},
    {"command": "gateway", "gateway_command": "run"},
    {"command": "cron", "cron_command": "run"},
    {"command": "cron", "cron_command": "tick"},
]

NON_HOST_INVOCATIONS = [
    {"command": "hooks"},
    {"command": "gateway", "gateway_command": "status"},
    {"command": "cron", "cron_command": "list"},
    {"command": "dashboard"},
]


def _ns(fields: dict) -> argparse.Namespace:
    # tui=False keeps the chat path off the TUI launcher branch.
    return argparse.Namespace(tui=False, **fields)


@pytest.mark.parametrize("fields", AGENT_HOST_INVOCATIONS, ids=lambda f: " ".join(str(v) for v in f.values()))
def test_agent_host_commands_register_shell_hooks(fields, startup_spy, monkeypatch):
    from hermes_cli.main import _prepare_agent_startup

    monkeypatch.delenv("HERMES_TUI", raising=False)
    _prepare_agent_startup(_ns(fields))
    assert len(startup_spy) == 1, f"{fields} hosts agent turns but registered no shell hooks"


@pytest.mark.parametrize("command", [None, "chat"])
def test_a_kanban_workers_chat_registers_its_own_shell_hooks(command, startup_spy, monkeypatch):
    """The dispatcher-spawned worker runs its turn in this process (operator ruling, parity slice 2): without
    the hooks its pre_tool_call policy gates would be silently off."""
    from hermes_cli.main import _prepare_agent_startup

    monkeypatch.delenv("HERMES_TUI", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    _prepare_agent_startup(_ns({"command": command}))
    assert startup_spy == []  # a viewer: the gateway owns the hooks
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_12345678")
    _prepare_agent_startup(_ns({"command": command}))
    assert len(startup_spy) == 1


@pytest.mark.parametrize("fields", NON_HOST_INVOCATIONS, ids=lambda f: " ".join(str(v) for v in f.values()))
def test_management_commands_do_not_register_shell_hooks(fields, startup_spy):
    from hermes_cli.main import _prepare_agent_startup

    _prepare_agent_startup(_ns(fields))
    assert startup_spy == []
