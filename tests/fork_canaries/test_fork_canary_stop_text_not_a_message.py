"""Fork canary: text a stop writes is never the person's next message, and the turn it cut resumes (t_fcf117f4).

A stop interrupts a running turn with a sentence of its own ("Profile runtime is stopping"). The result carries that
sentence in the same ``interrupt_message`` slot as a person's new message, and the gateway recognised control text by
comparing it with a list. Upstream's session runtime brought sentences the list did not have. At a restart the text was
spooled as the person's follow-up; the next boot stored it as a user row, answered it, and dropped the interrupted
turn's own resume as superseded. Now the interrupt's category travels with the text (``interrupt_reason``).

The first test runs the shipped gateway process twice on one home: a turn sits in a tool that ignores the interrupt
past the grace period, SIGTERM, boot again. Only the model provider and the chat platform are stand-ins.

RED-proven 2026-12-23 at 37e6fe2afcc (before the fix), and with ``is_control_interrupt`` returning False plus the
shutdown stop relabelling an earlier one (agent/interrupt_control.py).
"""
import ast
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import hermes_yaml as yaml

from agent.codex_runtime import _consume_user_interrupt, _turn_result
from agent.interrupt_compat import request_hard_interrupt
from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
from gateway.session_bot_outcome import owner_stopped
from run_agent import AIAgent
from tests.e2e.core.chaos._gateway_harness import GatewayProc
from tests.e2e.core.chaos._helpers import kill_tagged, new_tag
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.gateway.test_steer_order_behind_queue import SK, _source, rig  # noqa: F401  (rig is a fixture)

REPO = Path(__file__).resolve().parents[2]
TASK, ANSWER = "please do the long job", "the long job is finished"

# The chaos platform counts as a chat platform here, so ``resume_interrupted_turns: always`` (the fleet's setting) applies.
PLATFORM_PLUGIN = """
def register(ctx):
    import gateway.run as run
    from tests.e2e.core.chaos._gateway_fake_platform import PLATFORM_NAME, register as platform
    run._AUTO_RESUME_MESSAGING_PLATFORM_VALUES |= {PLATFORM_NAME}
    platform(ctx)
"""
DEAF_TOOL_PLUGIN = """
import time
def register(ctx):
    ctx.register_tool(name="deaf_step", toolset="deaf", handler=lambda args, **kw: time.sleep(30) or "{}",
                      schema={"name": "deaf_step", "description": "slow", "parameters": {"type": "object", "properties": {}}})
"""


def _boot(root, base_url):
    gw = GatewayProc(root, base_url, new_tag(), extra_env={"HERMES_ALLOW_SHADOW_CWD": "1"})
    config = gw.hermes_home / "config.yaml"
    cfg = yaml.safe_load(config.read_text())
    cfg.setdefault("agent", {}).update(restart_drain_timeout=1, resume_interrupted_turns="always")
    cfg["plugins"]["enabled"].append("deaf-tool")
    cfg["platform_toolsets"]["chaosfake"].append("deaf")
    config.write_text(yaml.safe_dump(cfg))
    (gw.hermes_home / "plugins" / "chaos-fake" / "__init__.py").write_text(PLATFORM_PLUGIN)
    tool = gw.hermes_home / "plugins" / "deaf-tool"
    tool.mkdir(exist_ok=True)
    (tool / "plugin.yaml").write_text("name: deaf-tool\nversion: 0.0.1\ndescription: a tool that ignores interrupts\n")
    (tool / "__init__.py").write_text(DEAF_TOOL_PLUGIN)
    try:
        gw.start()
    except BaseException:
        kill_tagged(gw.tag)
        raise
    return gw


def _stop(gw):
    try:
        gw.stop()
    finally:
        kill_tagged(gw.tag)


@pytest.mark.skipif(sys.platform != "linux", reason="the chaos harness finds its processes through /proc")
def test_a_turn_cut_by_a_stop_resumes_after_the_restart_and_the_stop_text_is_no_message(tmp_path):
    with FakeLLMServer([ToolCall("deaf_step")], default_text=ANSWER) as llm:
        first = _boot(tmp_path, llm.base_url)
        try:
            first.send_user(TASK)
            assert first.wait_for(lambda e: e.ev == "send" and "deaf_step" in str(e.data.get("text")), 30, "tool running"), \
                first.log_tail()
        finally:
            _stop(first)
        before = len(llm.main_requests())
        assert before == 1 and ANSWER not in " ".join(first.sends_since(0)), "the turn was not in flight at the stop"

        second = _boot(tmp_path, llm.base_url)
        try:
            assert second.wait_for(lambda e: e.ev == "send" and ANSWER in str(e.data.get("text")), 45, "resumed turn"), \
                "the interrupted turn was neither resumed nor reported\n" + second.log_tail()
            time.sleep(2)  # health: allow HX013 -- proves no second turn follows; absence has no event
        finally:
            _stop(second)
        calls = llm.main_requests()[before:]
    with sqlite3.connect(f"file:{second.state_db}?mode=ro", uri=True) as db:
        people = [text for (text,) in db.execute("SELECT content FROM messages WHERE role='user' ORDER BY id") if text]
    assert people == [TASK], "text nobody typed was stored as a user message"
    assert len(calls) == 1 and sum(ANSWER in text for text in second.sends_since(0)) == 1, "not resumed exactly once"
    prompt = str(calls[0]["messages"][-1]["content"])
    assert "resume where you left off" in prompt and "NEW message" not in prompt, prompt


@pytest.fixture
def agent():
    return AIAgent(model="test-model", provider="custom", base_url="http://127.0.0.1:9/v1", api_key="test-key",
                   enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True)


def _result(agent):
    return _turn_result(_consume_user_interrupt(agent), [], api_calls=1, completed=False, error=None, final_response="")


@pytest.mark.asyncio
@pytest.mark.parametrize("draining", [False, True], ids=["running", "draining"])
@pytest.mark.parametrize("tool_reason", ["gateway shutdown", "turn liveness watchdog", "session turn lease lost", None])
async def test_no_wording_of_a_stop_becomes_the_next_message(rig, agent, tool_reason, draining):  # noqa: F811
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    runner._draining, runner._preserve_followup_across_restart = draining, AsyncMock()
    request_hard_interrupt(agent, "a sentence no list knows", tool_reason=tool_reason)
    assert await runner._run_agent_drain_pending(_result(agent), adapter, _source(), SK) == (None, None)
    runner._preserve_followup_across_restart.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_persons_message_that_interrupts_still_runs_next(rig, agent):  # noqa: F811
    runner, adapter, *_ = rig
    adapter.get_pending_message = lambda key: adapter._pending_messages.pop(key, None)
    agent.interrupt("use the other file")
    request_hard_interrupt(agent, "Profile runtime is stopping", tool_reason="gateway shutdown")
    assert await runner._run_agent_drain_pending(_result(agent), adapter, _source(), SK) == (None, "use the other file")


def test_the_stop_joins_repeats_do_not_hide_that_the_gateway_restarted(agent):
    """Readers match the first cause: a teammate's dead request, the restart notice, a wake child's re-run."""
    request_hard_interrupt(agent, _INTERRUPT_REASON_GATEWAY_RESTART, tool_reason="gateway shutdown")
    for _ in range(2):
        request_hard_interrupt(agent, "Profile runtime is stopping", tool_reason="gateway shutdown")
    assert owner_stopped(_result(agent))


# ``agent.interrupt(text)`` without a ``tool_reason`` is the one form that means "a person wrote this".
PERSON_TEXT = {
    ("gateway/run_turn.py", "pending_text"),
    ("gateway/run_inbound.py", "self._busy_interrupt_text(event)"),
    ("gateway/run_busy.py", "self._busy_interrupt_text(event)"),
    # An SSE client's own API run: its result goes back to that request, never to a chat's next turn.
    ("gateway/platforms/api_server.py", "interrupt_message"),
}


def test_only_a_persons_text_is_sent_without_a_category():
    found = set()
    for path in [*(REPO / "gateway").rglob("*.py"), *(REPO / "tui_gateway").rglob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "interrupt"
                    and "agent" in ast.unparse(node.func.value)
                    and (node.args or any(k.arg == "message" for k in node.keywords))
                    and not any(k.arg == "tool_reason" for k in node.keywords)):
                text = node.args[0] if node.args else next(k.value for k in node.keywords if k.arg == "message")
                found.add((path.relative_to(REPO).as_posix(), ast.unparse(text)))
    assert found == PERSON_TEXT, "a control sender must pass tool_reason (or use request_hard_interrupt)"
