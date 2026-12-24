"""A gateway turn on a platform where nobody can answer gets its ``clarify`` result at once: no question
reaches the delivery target and the turn does not wait out ``agent.clarify_timeout``.

Each turn goes through the real ``GatewayRunner._run_agent`` and ``TurnRunner``; only the model is fake,
and it runs the agent's real ``clarify`` executor.
"""
import json
import threading
from types import SimpleNamespace

import pytest

from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS
from approval import clarify_gateway
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.webhook import WebhookAdapter
from gateway.session_api_turn import api_execution
from tests.gateway.test_run_progress_topics import ProgressCaptureAdapter, _run_with_agent

QUIET = {"display": {"tool_progress": "off", "interim_assistant_messages": False}, "streaming": {"enabled": False}}
QUESTION = {"question": "Merge it?", "choices": ["Yes", "No"], "irreversible": False}


class _ClarifyAgent:
    wait = True
    results: list = []

    def __init__(self, **_kwargs):
        self.tools = []

    def run_conversation(self, *_args, **_kwargs):
        # Prose written beside the clarify call, as the agent's stream delivery hands it over.
        if self.clarify_context_callback is not None:
            self.clarify_context_callback("Here is why I ask.")
        type(self).results.append(json.loads(INLINE_TOOL_EXECUTORS["clarify"](
            self, {"wait": type(self).wait, "questions": [QUESTION]}, None)))
        return {"final_response": "done", "messages": [], "api_calls": 1}


@pytest.fixture
def run_clarify(monkeypatch, tmp_path):
    waits = []

    def no_answer(clarify_id, timeout):
        waits.append(timeout)  # a real wait would park the test for the full clarify timeout
        clarify_gateway.resolve_gateway_clarify(clarify_id, "Yes")
        return "Yes"
    monkeypatch.setattr(clarify_gateway, "wait_for_response", no_answer)

    async def run(platform, *, wait=True, adapter_cls=ProgressCaptureAdapter, chat_id="chat-1"):
        monkeypatch.setattr(_ClarifyAgent, "wait", wait)
        monkeypatch.setattr(_ClarifyAgent, "results", [])
        adapter, reply = await _run_with_agent(
            monkeypatch, tmp_path, _ClarifyAgent, session_id="s1", config_data=QUIET, platform=platform,
            chat_id=chat_id, chat_type="dm", thread_id=None, adapter_cls=adapter_cls)
        assert reply["final_response"] == "done"
        for key in list(getattr(adapter, "_post_delivery_callbacks", {})):
            callback = adapter.pop_post_delivery_callback(key)
            if callback is not None and (posted := callback()) is not None:
                await posted
        [result] = _ClarifyAgent.results
        return adapter, result, waits
    return run


def _assert_nobody_asked(result, waits):
    assert waits == []
    assert result["outcome"] == "undelivered"
    assert "nobody can be asked" in result["notice"]
    assert [r["status"] for r in result["responses"]] == ["unanswered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("platform", [Platform.WEBHOOK, Platform.MSGRAPH_WEBHOOK])
async def test_webhook_turn_is_told_nobody_can_be_asked(run_clarify, platform, wait):
    adapter, result, waits = await run_clarify(platform, wait=wait)
    assert adapter.sent == []
    _assert_nobody_asked(result, waits)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [True, False])
async def test_webhook_question_is_not_posted_as_a_github_comment(run_clarify, monkeypatch, wait):
    """The real webhook adapter forwards every send to the route's delivery target."""
    comments = []

    async def comment(_self, content, _delivery):
        comments.append(content)
        return SendResult(success=True)
    monkeypatch.setattr(WebhookAdapter, "_deliver_github_comment", comment)

    def adapter_cls(platform):
        adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={"routes": {}, "secret": "s"}))
        adapter._delivery_info["webhook:pr:1"] = {"deliver": "github_comment"}
        return adapter
    _, result, waits = await run_clarify(
        Platform.WEBHOOK, wait=wait, adapter_cls=adapter_cls, chat_id="webhook:pr:1")
    assert comments == []
    _assert_nobody_asked(result, waits)


def _api_turn(observers=(), capabilities=(), durable=False):
    live = SimpleNamespace(
        event_stream=SimpleNamespace(lock=threading.Lock(), observers=set(observers), execution={"admission_id": "a1"}),
        subscribers={"viewer": SimpleNamespace(capabilities=set(capabilities))})
    return {"live": live, "durable_approvals": durable}


class _StreamObserver:
    _api_admission_id = "a1"


class _Runner:
    _ctx = SimpleNamespace(source=SimpleNamespace(platform=Platform.API_SERVER))


@pytest.mark.parametrize(("turn", "nobody"), [
    pytest.param({}, True, id="non-streaming"),
    pytest.param({"capabilities": ["session:approve"]}, True, id="viewer-cannot-respond"),
    pytest.param({"capabilities": ["session:respond"]}, False, id="viewer-can-respond"),
    pytest.param({"durable": True}, False, id="v1-runs"),
    pytest.param({"observers": [_StreamObserver()]}, False, id="streaming"),
])
def test_api_server_turn_asks_only_when_a_client_can_answer(turn, nobody):
    from gateway.run_turn_runner_clarify_delivery import nobody_can_answer
    token = api_execution.set(_api_turn(**turn))
    try:
        assert nobody_can_answer(_Runner()) is nobody
    finally:
        api_execution.reset(token)


@pytest.mark.asyncio
async def test_chat_platform_still_asks_and_waits(run_clarify):
    adapter, result, waits = await run_clarify(Platform.TELEGRAM)
    assert adapter.sent[0]["content"] == "Here is why I ask."
    assert "Merge it?" in adapter.sent[1]["content"]
    assert len(waits) == 1 and result["responses"][0]["user_response"] == "Yes"


@pytest.mark.asyncio
async def test_chat_platform_still_posts_a_non_waiting_question(run_clarify):
    adapter, result, _ = await run_clarify(Platform.TELEGRAM, wait=False)
    assert result["outcome"] == "posted"
    assert "Merge it?" in adapter.sent[-1]["content"]


@pytest.mark.parametrize(("platform", "offered"), [("webhook", False), ("api_server", False), ("telegram", True)])
def test_denial_breaker_offers_approve_only_where_it_exists(monkeypatch, platform, offered):
    from approval import gate
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", platform)
    monkeypatch.setattr(gate, "_denial_tally", {"s": 99})
    text = gate._denial_breaker_addendum("s")
    assert "STOP attempting" in text and ("/approve" in text) is offered


def test_default_webhook_tools_leave_clarify_out():
    from tools.toolsets import resolve_toolset
    assert set(resolve_toolset("hermes-webhook")) == {"web_search", "web_extract", "vision_analyze"}
