"""Fork canary: a slow agent build and a slow turn tail name the stage that held the time (A41).

Surfaces: ``agent/agent_init.py::init_agent`` and ``model_tools.py::_compute_tool_definitions``
(``agent/build_stage_clock.py``); ``agent/turn_final_response.py::finish_text_response`` and
``gateway/run_turn_runner.py::TurnRunner.run_sync`` (``agent/turn_step_timing.py``).

The clock modules have their own tests; those stay green when a call site is dropped, and the 5-25 s gaps go back
to being unattributable. The thresholds are lowered to zero here so a real build and a real turn log their line.
"""

from __future__ import annotations

import logging
import os
import re
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import build_stage_clock, turn_step_timing
from tests.agent.test_413_compression import _mock_response, _new_test_agent

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")


def _lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def test_agent_build_line_names_each_stage_and_the_tool_sub_stages(monkeypatch, caplog):
    """RED-PROVABLE: in agent/agent_init.py drop ``_clk.finish(...)`` or stub ``BuildStageClock`` (no line), or drop
    any ``_clk.lap(...)`` (its time is booked on the next stage and its name leaves the line); in
    tools/schemas.py turn ``with substage("tools.checks")`` or ``with substage("tools.tool_search")`` into
    ``if True`` (that name leaves the line)."""
    from tools import schemas
    from run_agent import AIAgent

    monkeypatch.setattr(build_stage_clock, "SLOW_BUILD_S", 0.0)
    monkeypatch.setattr(build_stage_clock, "SUB_FLOOR_MS", 0.0)
    schemas._clear_tool_defs_cache()  # a cached tool list skips the stages under test
    caplog.set_level(logging.INFO, logger=build_stage_clock.__name__)
    with patch("agent.process_bootstrap.OpenAI"):
        AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                enabled_toolsets=["file"], quiet_mode=True, skip_context_files=True, skip_memory=True,
                session_id="canary-build", platform="telegram")

    lines = _lines(caplog, "PHASE=agent_build_stages ")
    assert len(lines) == 1, f"slow agent build logged {len(lines)} stage lines"
    line = lines[0]
    assert "session=canary-build platform=telegram total_ms=" in line
    stages = {part.split(":wall=")[0] for part in line.split(" stages=", 1)[1].split(";")}
    assert {"slot", "client", "tools", "session", "memory", "context_length", "context_engine",
            "finalize"} <= stages, line
    assert "tools.checks" in stages, line
    assert "tools.tool_search" in stages, line


def test_turn_tail_line_includes_the_final_reply_flush(monkeypatch, caplog):
    """RED-PROVABLE: in ``finish_text_response`` drop ``_tail.step("final_text_flush")``, or replace
    ``turn_step_timing.start(agent, ...)`` with a recorder the finalizer never sees."""
    monkeypatch.setattr(turn_step_timing, "SLOW_TAIL_S", 0.0)
    agent = _new_test_agent()
    agent.client.chat.completions.create.return_value = _mock_response(content="done")
    caplog.set_level(logging.INFO)
    with patch.object(agent, "_save_trajectory"), patch.object(agent, "_cleanup_task_resources"):
        assert agent.run_conversation("hi")["final_response"] == "done"

    lines = _lines(caplog, "turn tail timing: phase=pre_turn_ended")
    assert len(lines) == 1, lines
    assert re.search(r" final_text_flush=\d+\.\d\ds", lines[0]), lines[0]


def test_gateway_post_run_line_names_both_steps(monkeypatch, caplog):
    """RED-PROVABLE: in ``TurnRunner.run_sync`` drop ``_post_run.log_if_slow(...)`` (no line) or either
    ``with _post_run.step(...)`` (that name leaves the line)."""
    from gateway.run_turn import RouteOrigin
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import Platform, SessionSource
    from gateway.turn_context import TurnContext
    from tests.gateway.test_pre_agent_rung_tier import _gateway_runner

    class _Agent:
        def __init__(self, **kwargs):
            self.model, self.session_id, self.tools = kwargs["model"], kwargs["session_id"], []
            self.context_compressor = SimpleNamespace(last_prompt_tokens=0, context_length=200_000)
            self.session_prompt_tokens = self.session_completion_tokens = 0

        def run_conversation(self, _message, **_kw):
            return {"final_response": "ok", "messages": []}

    monkeypatch.setattr(turn_step_timing, "SLOW_TAIL_S", 0.0)
    # bound at import to the launch home, whose .env the real-home guard refuses to read
    monkeypatch.setattr("gateway.run._hermes_home", Path(os.environ["HERMES_HOME"]))
    runner = _gateway_runner(None)
    runner._resolve_session_agent_runtime = lambda *a, **k: ("test-model", {}, RouteOrigin())
    runner._resolve_turn_agent_config = lambda *a, **k: {"model": "test-model", "runtime": {}}
    ctx = TurnContext(
        source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"), message="hi", history=[],
        session_id="sid", session_key="canary-key", user_config={}, AIAgent=_Agent,
        resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=types.SimpleNamespace(loaded_hooks=False),
    )
    caplog.set_level(logging.INFO)
    assert TurnRunner(runner, ctx).run_sync()["final_response"] == "ok"

    lines = _lines(caplog, "turn tail timing: phase=gateway_post_run")
    assert len(lines) == 1, f"slow post-run tail logged {len(lines)} lines"
    line = lines[0]
    assert "session=canary-key" in line
    assert "persist_served_route=" in line and "sync_session_after_run=" in line, line
