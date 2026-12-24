"""A foreground terminal call longer than the tool executor's deadline is promoted, not killed.

Follow-up to hermes-agent#939: the terminal tool accepts foreground timeouts up to 600 s, but the
executor abandons any call at its per-call deadline (420 s by default). A foreground command that ran
past it came back as "Error executing tool 'terminal': timed out after 420.0s", with its output lost and
the worker interrupted. The foreground cap is now clamped to just under that deadline, so the over-cap
call takes the existing promotion to a tracked background process.
"""
import json
import threading
from unittest.mock import patch

import pytest

import agent.tool_executor as tool_executor
from agent.tool_executor import _ManagedToolResult, _ToolTimeoutResult, _run_sequential_tool_execution_middleware


class _FakeAgent:
    def __init__(self):
        self._tool_worker_threads = set()
        self._tool_worker_threads_lock = threading.Lock()
        self._interrupt_requested = False

    def _touch_activity(self, msg):
        pass

    def interrupt(self, reason=None):
        self._interrupt_requested = True


@pytest.fixture(autouse=True)
def _no_post_hooks(monkeypatch):
    monkeypatch.setattr(tool_executor, "_emit_terminal_post_tool_call", lambda agent, **kw: None)


def _env_config(cwd, timeout=180):
    return {"env_type": "local", "timeout": timeout, "cwd": cwd, "host_cwd": None, "modal_mode": "auto",
            "docker_image": "", "singularity_image": "", "modal_image": "", "daytona_image": ""}


def test_foreground_timeout_above_executor_deadline_is_promoted_not_killed(monkeypatch, tmp_path):
    from terminal_backends.process_registry import process_registry
    from tools.terminal_tool import terminal_tool

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "8")
    marker = tmp_path / "ran"

    def _terminal_through_middleware(agent_arg, **kwargs):
        result = terminal_tool(command=f"sleep 12; echo done > {marker}", timeout=30)
        return _ManagedToolResult(result=result, args={}, middleware_trace=[], blocked=False, dispatched=True)

    monkeypatch.setattr(tool_executor, "_run_agent_tool_execution_middleware", _terminal_through_middleware)
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path))), \
         patch("tools.terminal_tool._start_cleanup_thread"), \
         patch("tools.terminal_tool._check_all_guards", return_value={"approved": True}):
        managed = _run_sequential_tool_execution_middleware(
            _FakeAgent(), function_name="terminal", function_args={"command": "sleep 12"},
            effective_task_id="t", tool_call_id="call_fg", execute=lambda a: "unused",
        )
    assert not isinstance(managed.result, _ToolTimeoutResult), managed.result
    result = json.loads(managed.result)
    try:
        assert result.get("error") is None, result
        assert result["session_id"].startswith("proc_")
        assert "30s exceeds the 3s cap" in result["promoted_from_foreground"]
    finally:
        process_registry.kill_process(result["session_id"])


def test_default_timeout_above_executor_deadline_is_clamped(monkeypatch, tmp_path):
    """No ``timeout`` argument and a configured terminal.timeout above the deadline: clamp, like the
    messaging-gateway cap, so the command's own timeout fires before the executor abandons it."""
    from tools.terminal_tool import _plan_execution

    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "8")
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path), timeout=900)):
        plan = _plan_execution("make build", task_id=None, timeout=None, background=False, _host_local=False)
    assert plan.effective_timeout == 3
    assert plan.promoted_from_foreground_timeout is None


def test_clamp_uses_the_sequential_deadline_not_the_shorter_concurrent_one(monkeypatch, tmp_path):
    """Prism a39e8770ae80: terminal always runs on the sequential executor, so a short
    ``tools.concurrent_batch`` must not clamp it when ``tools.sequential_call`` allows the wait."""
    from tools.terminal_tool import _plan_execution

    monkeypatch.setattr("agent.deadline._timeouts_section",
                        lambda: {"tools": {"concurrent_batch": 10, "sequential_call": 60}})
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path), timeout=30)):
        plan = _plan_execution("sleep 8; echo done", task_id=None, timeout=None, background=False, _host_local=False)
    assert plan.effective_timeout == 30


def test_default_is_clamped_even_when_the_general_cap_is_already_below_the_deadline(monkeypatch, tmp_path):
    """Prism b9838c3b2195: terminal.max_foreground_timeout under the executor-safe limit must not
    skip the clamp of a configured terminal.timeout that outlives the executor deadline."""
    from tools.terminal_tool import _plan_execution

    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "8")
    monkeypatch.setenv("TERMINAL_MAX_FOREGROUND_TIMEOUT", "2")
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path), timeout=900)):
        plan = _plan_execution("make build", task_id=None, timeout=None, background=False, _host_local=False)
    assert plan.effective_timeout == 3


def test_foreground_wait_is_what_is_left_of_the_deadline_after_setup(monkeypatch, tmp_path):
    """Prism bea8fe830239: the executor's clock starts before env setup, so slow setup plus the full
    clamped wait outlived the deadline and the command's output was abandoned. The backend wait must be
    what is left of the executor-safe budget once setup is done."""
    import time as _time

    import tools.terminal_tool as terminal_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "12")  # executor-safe wait: 7 s
    real_acquire = terminal_mod._acquire_env

    def _slow_setup(plan, task_id):
        _time.sleep(3)
        return real_acquire(plan, task_id)

    waits = []

    def _capture(command, env, plan, **kwargs):
        waits.append(plan.effective_timeout)
        return json.dumps({"output": "", "exit_code": 0, "error": None})

    monkeypatch.setattr(terminal_mod, "_acquire_env", _slow_setup)
    monkeypatch.setattr(terminal_mod, "_run_foreground", _capture)
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path), timeout=900)), \
         patch("tools.terminal_tool._start_cleanup_thread"), \
         patch("tools.terminal_tool._check_all_guards", return_value={"approved": True}):
        terminal_mod.terminal_tool(command="echo started; sleep 30")
    assert len(waits) == 1
    assert 1 <= waits[0] <= 4, waits  # 7 s budget minus >= 3 s of setup, never the full 7


@pytest.mark.parametrize(("human_s", "automated_s", "expected_wait"), [
    (8.0, 0.0, 6),  # human approval answered after 8 s: excluded, the command gets its full timeout=6
    (0.0, 8.0, 1),  # an equal 8 s automated check: charged, only the 1 s floor is left of the 7 s budget
    (3.5, 3.5, 3),  # mixed: only the 3.5 s human part is excluded, 7 - 3.5 leaves 3 s
], ids=["human", "automated", "mixed"])
def test_only_the_human_approval_wait_is_left_out_of_the_budget(monkeypatch, tmp_path, human_s, automated_s,
                                                                 expected_wait):
    """Prism 04b20f17df3b: the executor extends its deadline by the session's human-wait counter delta
    (authorization_gate.excluded_seconds), not by the elapsed guard time. The remaining-budget clamp must
    exclude exactly that delta and keep automated check time charged. Executor deadline 12 s (safe wait 7 s),
    timeout 6. The clock and the human-wait counter are fakes, so the result does not depend on host load."""
    import time as _real_time
    import types

    import tools.terminal_tool as terminal_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    monkeypatch.setenv("HERMES_CONCURRENT_TOOL_TIMEOUT_S", "12")
    clock = {"offset": 0.0}
    human = {"seconds": 100.0}  # non-zero baseline: the clamp must use the delta, not the total
    fake_time = types.SimpleNamespace(**{k: getattr(_real_time, k) for k in dir(_real_time) if not k.startswith("__")})
    fake_time.monotonic = lambda: _real_time.monotonic() + clock["offset"]

    def _guards(command, env_type, config, *, force):
        clock["offset"] += human_s + automated_s
        human["seconds"] += human_s
        return terminal_mod._ApprovalVerdict(approved_run=True)

    waits = []

    def _capture(command, env, plan, **kwargs):
        waits.append(plan.effective_timeout)
        return json.dumps({"output": "done", "exit_code": 0, "error": None})

    monkeypatch.setattr(terminal_mod, "time", fake_time)
    monkeypatch.setattr(terminal_mod, "_human_wait_seconds", lambda: human["seconds"])
    monkeypatch.setattr(terminal_mod, "_run_approval_guards", _guards)
    monkeypatch.setattr(terminal_mod, "_run_foreground", _capture)
    with patch("tools.terminal_tool._get_env_config", return_value=_env_config(str(tmp_path))), \
         patch("tools.terminal_tool._start_cleanup_thread"):
        out = terminal_mod.terminal_tool(command="sleep 2; echo done", timeout=6)
    assert json.loads(out)["output"] == "done"
    assert waits == [expected_wait], waits
