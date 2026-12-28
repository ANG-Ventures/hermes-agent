"""Every tool call of a worker loop on a pool host waits while its stub is silent, whatever serves it (t_eba6037a).

The wait sat around ``registry.dispatch`` alone, so a connector call and every agent-level tool (``memory``,
``delegate_task``, ``manage_connections``, a memory provider's, a context engine's) started beside the card's next run.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from hermes_cli import kanban_loop_remote as loop_remote

from tests.agent.test_tool_dispatch_evidence import _mock_assistant_msg, _mock_tool_call, agent  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
SERVED = ["terminal", "connectors__gmail__send_email", "a_context_engine_tool", "a_memory_provider_tool"]


class _Link:
    """A link whose stub is silent past every wait, or one that is there."""

    def __init__(self, silent):
        self.silent, self.asked = silent, 0

    def hold(self):
        self.asked += 1
        if self.silent:
            raise loop_remote.Held("held")


@pytest.fixture
def started(agent, monkeypatch):  # health: allow F811 -- pytest fixtures
    """``hold_tool_calls`` in this process, with what serves a call replaced by a note of its name."""
    from agent import tool_executor
    from tools import calls, connectors
    from tools.registry import registry
    ran = []

    def serves(name):
        return lambda *a, **kw: ran.append(name) or "{}"
    for name in INLINE_TOOL_EXECUTORS:
        monkeypatch.setitem(INLINE_TOOL_EXECUTORS, name, serves(name))
    monkeypatch.setattr(agent, "_dispatch_delegate_task", serves("delegate_task"))
    monkeypatch.setattr(registry.get_entry("terminal"), "handler", serves("terminal"))
    monkeypatch.setattr(connectors, "dispatch_connector_call", serves(SERVED[1]))
    for module in (tool_executor, __import__("agent.inline_tool_executors", fromlist=["x"])):
        monkeypatch.setattr(module, "is_memory_provider_tool", lambda _agent, name: name == SERVED[3])
    monkeypatch.setattr(tool_executor, "is_context_engine_tool", lambda _agent, name: name == SERVED[2])
    monkeypatch.setattr(agent, "context_compressor", type("C", (), {"handle_tool_call": lambda s, *a, **k: serves(SERVED[2])()})())
    monkeypatch.setattr(agent, "_memory_manager", type("M", (), {"handle_tool_call": lambda s, *a, **k: serves(SERVED[3])()})())
    # each is replaced for good by the product, in a process of its own; here the test takes them back
    for owner, name in ((tool_executor, "_run_agent_tool_execution_middleware"), (calls, "_execute_tool"), (registry, "dispatch")):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    return ran


@pytest.mark.parametrize("name", sorted(INLINE_TOOL_EXECUTORS) + SERVED)
def test_a_call_of_the_agent_waits_whatever_serves_it(agent, started, name):  # health: allow F811 -- pytest fixtures
    link = _Link(silent=True)
    loop_remote.hold_tool_calls(link)
    said = []
    agent._execute_tool_calls_sequential(
        _mock_assistant_msg(content="", tool_calls=[_mock_tool_call(name=name, arguments="{}", call_id="c1")]), said, "task")
    assert started == [] and link.asked == 1 and f"{name}: held" in said[0]["content"]


@pytest.mark.parametrize("name", ["memory", "manage_connections", *SERVED])
def test_a_call_starts_once_the_stub_is_there(agent, started, name):  # health: allow F811 -- pytest fixtures
    loop_remote.hold_tool_calls(_Link(silent=False))
    agent._execute_tool_calls_sequential(
        _mock_assistant_msg(content="", tool_calls=[_mock_tool_call(name=name, arguments='{"command": "true"}', call_id="c1")]),
        [], "task")
    assert started == [name]


def test_calls_made_side_by_side_wait_too(agent, started):  # health: allow F811 -- pytest fixtures
    loop_remote.hold_tool_calls(_Link(silent=True))
    names, said = ["memory", "a_memory_provider_tool", "terminal"], []
    agent._execute_tool_calls_concurrent(_mock_assistant_msg(content="", tool_calls=[
        _mock_tool_call(name=name, arguments="{}", call_id=f"c{n}") for n, name in enumerate(names)]), said, "task")
    assert started == [] and [f"{name}: held" in m["content"] for name, m in zip(names, said)] == [True] * 3


def test_a_call_made_for_a_running_tool_and_a_plugins_own_wait(started):
    from tools import calls
    from tools.registry import registry
    loop_remote.hold_tool_calls(_Link(silent=True))
    for name in ("terminal", SERVED[1]):
        assert f"{name}: held" in str(calls.handle_function_call(name, {"command": "true"}, "task"))
    assert json.loads(registry.dispatch("terminal", {"command": "true"})) == {"error": "terminal: held"}
    assert started == []


# Every place of the code a loop runs that starts a tool, by what makes it wait. A new one fails the test below until
# it is written here: with the seam that holds it, or with why it needs none.
AGENT = "runs inside ``execute`` of _run_agent_tool_execution_middleware"
NESTED = "runs inside _execute_tool"
DISPATCH = "is registry.dispatch, or goes through it"
STUDIO = "runs on the board's host, for a loop elsewhere"
STARTS = {
    ("agent/inline_tool_executors.py", "handle_tool_call"): AGENT,
    ("agent/memory_manager.py", "handle_tool_call"): AGENT,
    ("agent/tool_executor.py", "handle_tool_call"): AGENT,
    ("agent/tool_executor.py", "_dispatch_delegate_task"): AGENT,
    ("agent/inline_tool_executors.py", "_dispatch_delegate_task"): AGENT,
    ("tools/calls.py", "dispatch_connector_call"): NESTED,
    ("tools/calls.py", "dispatch"): NESTED,
    ("tools/connectors/dispatch.py", "run_remote"): NESTED,
    ("tools/registry.py", "handler"): DISPATCH,
    ("hermes_cli/plugins_context.py", "dispatch"): DISPATCH,
    ("terminal_backends/conformance.py", "dispatch"): DISPATCH,
    ("hermes_cli/kanban_loop_stub.py", "handler"): STUDIO,
    ("hermes_cli/kanban_coordinator.py", "handler"): STUDIO,
    ("plugins/context_engine/lcm/__init__.py", "handle_tool_call"): "the engine's own recall, part of a call or of a turn",
    ("plugins/context_engine/lcm/tools.py", "handle_tool_call"): "the engine's own recall, part of a call or of a turn",
    ("plugins/memory/mem0/hindsight_hold.py", "handle_tool_call"): "an operator's command, not a loop",
}
_CALLS = {"handle_tool_call", "dispatch_connector_call", "run_remote", "_dispatch_delegate_task"}


def _starts(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", None))
        owner = getattr(getattr(node.func, "value", None), "id", None)
        if name in _CALLS or (name, owner) in {("handler", "entry"), ("dispatch", "registry")}:
            yield name


def test_every_place_that_starts_a_tool_is_known():
    files = [p for top in ("agent", "tools", "hermes_cli", "gateway", "terminal_backends", "tui_gateway", "plugins")
             for p in (REPO / top).rglob("*.py") if not p.name.startswith("test_") and "tests" not in p.parts]
    found = {(p.relative_to(REPO).as_posix(), name) for p in [*files, *REPO.glob("*.py")] for name in _starts(p)}
    assert found == set(STARTS)
