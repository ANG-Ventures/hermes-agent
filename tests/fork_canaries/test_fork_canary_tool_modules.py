"""Fork canary: the fork's own tool modules are still in the fixed list that registers built-in tools.

Upstream replaced the directory scan by a hand-written list, ``tools.registry._TOOL_MODULES``. A merge that takes
upstream's list drops the fork's five modules with no error: the toolsets still name the tools, every import works,
and the tool is simply never registered (parity slice 3, lane 45).

The names are read in a new process that does only what start-up does, because in this one any other test may have
imported the module already.

RED: take any one of ``FORK_MODULES`` out of ``_TOOL_MODULES``.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

FORK_MODULES = {
    "tools.browser_tool": {"browser_navigate", "browser_snapshot", "browser_click", "browser_type",
                           "browser_scroll", "browser_back", "browser_press", "browser_get_images",
                           "browser_vision", "browser_console"},
    "tools.mem0_remember_tool": {"memory_remember"},
    "tools.mixture_of_agents_tool": {"mixture_of_agents"},
    "tools.session_model_tool": {"session_model"},
    "tools.skill_search": {"skill_search"},
}
TOOLSET_NAMES = ("messaging", "moa", "session_model", "file_read", "skills_read", "skill_search")
# Named by the messaging toolset, but deliberately not a model tool (slice 1 ruling 13).
NOT_A_MODEL_TOOL = {"send_message"}

_PROBE = """
import json
from tools.registry import discover_builtin_tools, registry
from tools.toolsets import _HERMES_CORE_TOOLS, TOOLSETS, resolve_toolset
discover_builtin_tools()
wanted = {"core": list(_HERMES_CORE_TOOLS)}
for name in %r:
    wanted[name] = resolve_toolset(name, include_registry=False) if name in TOOLSETS else [name]
owner = {}
for tool in sorted({t for tools in wanted.values() for t in tools}):
    entry = registry.get_entry(tool)
    owner[tool] = getattr(entry.handler, "__module__", "?") if entry else None
print("PROBE" + json.dumps({"wanted": wanted, "owner": owner}))
""" % (TOOLSET_NAMES,)


@pytest.fixture(scope="module")
def start_up(tmp_path_factory):
    home = tmp_path_factory.mktemp("hermes-home")
    env = {**os.environ, "PYTHONPATH": str(_REPO_ROOT), "HERMES_HOME": str(home)}
    done = subprocess.run([sys.executable, "-c", _PROBE], cwd=_REPO_ROOT, env=env, capture_output=True, text=True,
                          check=False, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.split("PROBE", 1)[1])


@pytest.mark.parametrize("group", ("core", *TOOLSET_NAMES))
def test_every_named_tool_is_registered_at_start_up(group, start_up):
    names = start_up["wanted"][group]
    assert names, f"{group} names no tool"
    missing = sorted(t for t in names if start_up["owner"][t] is None and t not in NOT_A_MODEL_TOOL)
    assert not missing, f"{group} names tools that no module in tools.registry._TOOL_MODULES registers: {missing}"


@pytest.mark.parametrize("module", sorted(FORK_MODULES))
def test_the_fork_module_registers_its_tools(module, start_up):
    missing = sorted(t for t in FORK_MODULES[module] if start_up["owner"].get(t) is None)
    assert not missing, f"{module} left tools.registry._TOOL_MODULES: {missing} are not registered"
