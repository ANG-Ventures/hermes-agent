"""A process wait longer than the tool executor's deadline returns status timeout, not a tool error.

Prism aee0e16b54cc on hermes-agent#930: with TERMINAL_TIMEOUT above the executor deadline (420 s by
default), process_manage(action="wait") outlived the executor, which abandoned it and handed the model
"Error executing tool ... timed out" instead of the wait's own status=timeout + "not an error" note.
"""
import json
import threading

import pytest

import agent.tool_executor as tool_executor
from agent.tool_executor import _ManagedToolResult, _ToolTimeoutResult, _run_sequential_tool_execution_middleware
from terminal_backends.process_registry import ProcessRegistry


class _FakeAgent:
    def __init__(self):
        self._tool_worker_threads = set()
        self._tool_worker_threads_lock = threading.Lock()
        self._interrupt_requested = False

    def _touch_activity(self, msg):
        pass


@pytest.fixture(autouse=True)
def _no_post_hooks(monkeypatch):
    monkeypatch.setattr(tool_executor, "_emit_terminal_post_tool_call", lambda agent, **kw: None)


def test_wait_above_executor_deadline_returns_status_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("TERMINAL_TIMEOUT", "30")
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "8")
    registry = ProcessRegistry()
    session = registry.spawn_local("sleep 60", cwd=str(tmp_path))

    def _wait_through_middleware(agent_arg, **kwargs):
        result = json.dumps(registry.wait(session.id, timeout=30))
        return _ManagedToolResult(result=result, args={}, middleware_trace=[], blocked=False, dispatched=True)

    monkeypatch.setattr(tool_executor, "_run_agent_tool_execution_middleware", _wait_through_middleware)
    try:
        managed = _run_sequential_tool_execution_middleware(
            _FakeAgent(), function_name="process_manage", function_args={"action": "wait"},
            effective_task_id="t", tool_call_id="call_wait", execute=lambda a: "unused",
        )
        assert not isinstance(managed.result, _ToolTimeoutResult), managed.result
        result = json.loads(managed.result)
        assert result["status"] == "timeout", result
        assert result["process_running"] is True
        assert "clamped to 3s, just under the tool executor's 8s deadline" in result["timeout_note"]
        assert "not an error" in result["timeout_note"]
    finally:
        registry.kill_process(session.id)
