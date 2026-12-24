"""A gateway turn on a platform with no ``/approve`` surface refuses a flagged action at once: it sends
no approval prompt and does not wait out ``approvals.timeout`` (#37284, #87509).

Each turn goes through the real ``GatewayRunner._run_agent`` and ``TurnRunner.run_sync``; only the model
is fake, and it runs the real approval guard instead of the command.
"""
import json
import sys
import types

import pytest

import gateway.run as gateway_run
from approval import context as approval_context
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.webhook import WebhookAdapter
from gateway.session import SessionSource
from tests.gateway.test_run_progress_topics import _make_runner

COMMAND = "rm -rf /srv/unattended-turn-probe"


class _Adapter(BasePlatformAdapter):
    """Text-only adapter that records what reaches the chat."""

    def __init__(self, platform):
        super().__init__(PlatformConfig(enabled=True, typing_indicator=False), platform)
        self.sent = []

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        pass

    async def get_chat_info(self, chat_id):
        return {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return SendResult(success=True, message_id="m1")


@pytest.fixture
def run_turn(monkeypatch, tmp_path):
    """``await run_turn(adapter, action)`` -> what ``action()`` returned inside the agent's turn."""
    for name in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_CRON_SESSION",
                 "HERMES_SINGLE_QUERY_SESSION", "HERMES_YOLO_MODE", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")  # start_gateway() sets it
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval_context, "_get_approval_timeout", lambda: 1)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "stub"})

    async def run(adapter, action, chat_id="chat-1"):
        results = []

        class Agent:
            def __init__(self, **_kw):
                self.tools = []

            def run_conversation(self, *_a, **_kw):
                results.append(action())
                return {"final_response": "done", "messages": [], "api_calls": 1}

        module = types.ModuleType("run_agent")
        module.AIAgent = Agent
        monkeypatch.setitem(sys.modules, "run_agent", module)
        source = SessionSource(platform=adapter.platform, chat_id=chat_id, chat_type="dm")
        reply = await _make_runner(adapter)._run_agent(
            message="go", context_prompt="", history=[], source=source, session_id="s1",
            session_key=f"agent:main:{adapter.platform.value}:dm:{chat_id}")
        assert reply["final_response"] == "done" and len(results) == 1
        return results[0]
    return run


def _terminal_guard():
    """The guard step of terminal_tool, so a regression can never execute COMMAND."""
    from tools.terminal_tool import _Rejected, _run_approval_guards
    try:
        _run_approval_guards(COMMAND, "local", {}, force=False)
    except _Rejected as exc:
        return json.loads(exc.result_json)
    return {"status": "allowed"}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.WEBHOOK, Platform.MSGRAPH_WEBHOOK])
async def test_flagged_command_is_refused_without_a_prompt(run_turn, platform):
    adapter = _Adapter(platform)
    result = await run_turn(adapter, _terminal_guard)
    assert adapter.sent == []
    assert result["status"] == "blocked"
    assert "no user present to approve it" in result["error"]


@pytest.mark.asyncio
async def test_webhook_prompt_is_not_posted_to_the_delivery_target(run_turn, monkeypatch):
    """The real webhook adapter forwards every send to the route's target, here a GitHub comment."""
    comments = []

    async def comment(_self, content, _delivery):
        comments.append(content)
        return SendResult(success=True)
    monkeypatch.setattr(WebhookAdapter, "_deliver_github_comment", comment)
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={"routes": {}, "secret": "s"}))
    adapter._delivery_info["webhook:pr:1"] = {"deliver": "github_comment"}
    result = await run_turn(adapter, _terminal_guard, chat_id="webhook:pr:1")
    assert comments == []
    assert result["status"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.WEBHOOK, Platform.MSGRAPH_WEBHOOK])
async def test_protected_file_write_is_refused_without_a_prompt(run_turn, platform):
    from tools.builtin.files.guards import _request_protected_instruction_approval
    adapter = _Adapter(platform)
    result = await run_turn(adapter, lambda: _request_protected_instruction_approval(["AGENTS.md"]))
    assert adapter.sent == []
    assert result.startswith("BLOCKED") and "no interactive user or gateway is present" in result


@pytest.mark.asyncio
async def test_chat_platform_still_prompts(run_turn):
    adapter = _Adapter(Platform.TELEGRAM)
    result = await run_turn(adapter, _terminal_guard)
    assert any(COMMAND in text and "/approve" in text for text in adapter.sent)
    assert "timed out without user response" in result["error"]
