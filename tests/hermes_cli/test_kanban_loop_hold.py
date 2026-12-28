"""Every tool call of a worker loop on a pool host waits while its stub is silent, whatever serves it (t_eba6037a).

The wait sat around ``registry.dispatch`` alone, so a connector call and every agent-level tool (``memory``,
``delegate_task``, ``manage_connections``, a memory provider's, a context engine's) started beside the card's next run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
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


@pytest.mark.parametrize("side_by_side", [False, True])
def test_a_call_that_timed_out_while_it_waited_never_starts(agent, started, tmp_path, monkeypatch, side_by_side):  # health: allow F811 -- pytest fixtures
    """The model was told that the call timed out. When the stub came back later the call started all the same, and a
    memory entry was written that nobody knew of."""
    from agent import tool_executor
    for name in ("req", "ans", "heard", "live"):
        (tmp_path / name).touch()
    for name in ("asked", "answered"):
        os.mkfifo(tmp_path / name)
    os.utime(tmp_path / "heard", (0, 0))                        # its stub has proven nothing
    link, ends, ended = loop_remote.Spool(str(tmp_path)), [], threading.Event()
    hold = link.hold

    def noted():
        try:
            hold()
            ends.append("let go")
        except loop_remote.Held:
            ends.append("refused")
            raise
        finally:
            ended.set()
    monkeypatch.setattr(link, "hold", noted)
    loop_remote.hold_tool_calls(link)
    for kind in ("sequential", "concurrent"):
        monkeypatch.setattr(tool_executor, f"_resolve_{kind}_tool_timeout", lambda: 1.0)
    run, said = agent._execute_tool_calls_concurrent if side_by_side else agent._execute_tool_calls_sequential, []
    run(_mock_assistant_msg(content="", tool_calls=[_mock_tool_call(name="memory", arguments="{}", call_id="c1")]), said, "task")
    assert "timed out" in said[0]["content"]
    os.utime(tmp_path / "heard")                                # and now the stub is back
    assert ended.wait(30) and ends == ["refused"] and started == []


def test_a_call_made_for_a_running_tool_and_a_plugins_own_wait(started):
    from tools import calls
    from tools.registry import registry
    loop_remote.hold_tool_calls(_Link(silent=True))
    for name in ("terminal", SERVED[1]):
        assert f"{name}: held" in str(calls.handle_function_call(name, {"command": "true"}, "task"))
    assert json.loads(registry.dispatch("terminal", {"command": "true"})) == {"error": "terminal: held"}
    assert started == []


@pytest.mark.parametrize("args", [["--selftest"], []])
def test_every_place_that_starts_a_tool_call_has_a_decision(args):
    r = subprocess.run([sys.executable, str(REPO / "scripts" / "check_loop_hold_sites.py"), *args],
                       capture_output=True, text=True, timeout=300, check=False)
    assert (r.returncode, r.stdout) == (0, ""), r.stdout + r.stderr
