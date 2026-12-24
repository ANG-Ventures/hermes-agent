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
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_clarify_delivery import clarify_context_sink, deliver_clarify
from gateway.session_api_turn import admit_api_turn, api_execution
from gateway.session_contract import SessionActor
from gateway.session_ingress import execute_admission
from gateway.session_results import execution_result
from tests.gateway.session_claims import claim
from tests.gateway.test_run_progress_topics import ProgressCaptureAdapter, _run_with_agent

QUIET = {"display": {"tool_progress": "off", "interim_assistant_messages": False}, "streaming": {"enabled": False}}
QUESTION = {"question": "Merge it?", "choices": ["Yes", "No"], "irreversible": False}


class _ClarifyAgent:
    wait = True
    results: list = []
    before_prose = staticmethod(lambda: None)
    before_clarify = staticmethod(lambda: None)

    def __init__(self, **_kwargs):
        self.tools = []

    def run_conversation(self, *_args, **_kwargs):
        type(self).before_prose()
        # Prose written beside the clarify call, as the agent's stream delivery hands it over.
        if self.clarify_context_callback is not None:
            self.clarify_context_callback("Here is why I ask.")
        type(self).before_clarify()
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
    adapter = SimpleNamespace(
        _model_routes={}, _select_agent_runtime=lambda _runtime, model, **_kwargs: (model, None, None, None))
    return {"live": live, "durable_approvals": durable, "settings": {}, "history": None, "adapter": adapter}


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
@pytest.mark.parametrize("wait", [True, False])
@pytest.mark.parametrize("answerable_at_call", [True, False])
async def test_who_can_answer_is_read_at_the_call_not_at_turn_start(run_clarify, monkeypatch, wait, answerable_at_call):
    """An API viewer that attaches or detaches after the turn's callbacks were wired."""
    turn = _api_turn(capabilities=[] if answerable_at_call else ["session:respond"])
    capabilities = turn["live"].subscribers["viewer"].capabilities
    change = capabilities.add if answerable_at_call else capabilities.discard
    monkeypatch.setattr(_ClarifyAgent, "before_clarify", staticmethod(lambda: change("session:respond")))
    token = api_execution.set(turn)
    try:
        adapter, result, waits = await run_clarify(Platform.API_SERVER, wait=wait)
    finally:
        api_execution.reset(token)
    if not answerable_at_call:
        assert not any("Merge it?" in sent["content"] for sent in adapter.sent)
        _assert_nobody_asked(result, waits)
    elif wait:
        assert len(waits) == 1 and result["responses"][0]["user_response"] == "Yes"
    else:  # the client could answer a prompt, but the API has no chat to post a later question to
        assert waits == [] and "no chat to post the question to" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change_at", ["before_prose", "before_clarify"])
@pytest.mark.parametrize("answerable", [True, False])
async def test_explanation_goes_out_only_with_its_question(run_clarify, monkeypatch, answerable, change_at):
    """An API viewer attaches or detaches after turn start, before the prose or between it and the call."""
    turn = _api_turn(capabilities=[] if answerable else ["session:respond"])
    capabilities = turn["live"].subscribers["viewer"].capabilities
    change = capabilities.add if answerable else capabilities.discard
    monkeypatch.setattr(_ClarifyAgent, change_at, staticmethod(lambda: change("session:respond")))
    published = []
    monkeypatch.setattr(TurnRunner, "_publish_execution", lambda _self, *frame: published.append(frame))
    token = api_execution.set(turn)
    try:
        adapter, _, waits = await run_clarify(Platform.API_SERVER)
    finally:
        api_execution.reset(token)
    explanation = ("message.interim", {"text": "Here is why I ask.", "already_streamed": False})
    assert (published.count(explanation), len(waits)) == ((1, 1) if answerable else (0, 0))
    assert not any(sent["content"] == "Here is why I ask." for sent in adapter.sent)  # the real API send() is a no-op


@pytest.mark.asyncio
@pytest.mark.parametrize(("wait", "question"), [
    pytest.param(False, QUESTION, id="no-chat-to-post-to"),
    pytest.param(False, {"question": "Merge it?", "choices": ["Yes", "No"]}, id="malformed"),
    pytest.param(True, {"question": " "}, id="malformed-waiting"),
])
async def test_a_question_that_never_posts_publishes_no_explanation(run_clarify, monkeypatch, wait, question):
    monkeypatch.setitem(globals(), "QUESTION", question)
    published = []
    monkeypatch.setattr(TurnRunner, "_publish_execution", lambda _self, *frame: published.append(frame))
    token = api_execution.set(_api_turn(capabilities=["session:respond"]))
    try:
        _, result, waits = await run_clarify(Platform.API_SERVER, wait=wait)
    finally:
        api_execution.reset(token)
    assert result["error"] and waits == []
    assert not any(kind == "message.interim" for kind, _payload in published)


@pytest.mark.asyncio
async def test_late_api_viewer_reads_the_explanation_before_the_question(api, owner, monkeypatch):
    """Real API adapter, session authority and event stream: a viewer attaches once the turn is running."""
    admitted = admit_api_turn(api, session_id="late", user_message="hello", conversation_history=[])
    _, ref, row = admitted
    frames = []

    async def handle(_event):
        live = owner.sessions[ref.session_id]
        turn = object.__new__(TurnRunner)
        turn._ctx = SimpleNamespace(
            source=SimpleNamespace(platform=Platform.API_SERVER), _status_adapter=api, _run_still_current=lambda: True,
            _status_chat_id=ref.session_id, _status_thread_metadata=None)
        turn._schedule = lambda coro, _message: coro.close()
        turn._approval_owner = (
            owner, ref.session_id, owner.persistence.sessions.get(ref.session_id).runtime_generation)
        sink = clarify_context_sink(turn)
        publish = live.event_stream.publish

        def record(session_id, payload, *, event_type="message.complete", **kwargs):
            frames.append((event_type, payload.get("text") or payload.get("question")))
            return publish(session_id, payload, event_type=event_type, **kwargs)
        monkeypatch.setattr(live.event_stream, "publish", record)
        sink("Nobody reads this.")
        live.subscribers["viewer"] = SessionActor(
            "uid", "default", frozenset({"session:read", "session:respond"}), "t")
        sink("Here is why I ask.")
        entry = clarify_gateway.register("clarify-late", "api", "Merge it?", ["Yes", "No"])
        await deliver_clarify(turn, entry, api.send_clarify(
            ref.session_id, "Merge it?", ["Yes", "No"], "clarify-late", "api"))
        entry.event.set()
        del live.subscribers["viewer"]
        execution_result.get()["result"] = {"final_response": "ok"}
        return "ok"
    owner.runner._handle_message = handle
    row = claim(owner, ref, row)
    owner.executing[ref.session_id] = row["generation"]  # as the owner's drain does before it executes the claim
    await execute_admission(owner, ref, row)
    assert [f for f in frames if f[0] in ("message.interim", "clarify.request")] == [
        ("message.interim", "Here is why I ask."), ("clarify.request", "Merge it?")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "wait", "fired"), [
    (Platform.WEBHOOK, True, []), (Platform.WEBHOOK, False, []), (Platform.TELEGRAM, False, []),
    (Platform.TELEGRAM, True, ["on_human_input_request", "on_human_input_resolved"])])
async def test_human_input_hooks_fire_only_when_someone_is_asked(run_clarify, monkeypatch, platform, wait, fired):
    """A notification plugin on these hooks must not forward a question nobody can answer."""
    from hermes_cli import plugins
    seen, invoke = [], plugins.invoke_hook

    def record(name, **kwargs):
        if name.startswith("on_human_input"):
            seen.append(name)
        return invoke(name, **kwargs)
    monkeypatch.setattr(plugins, "invoke_hook", record)
    adapter, _, _ = await run_clarify(platform, wait=wait)
    assert seen == fired
    assert platform is not Platform.WEBHOOK or adapter.sent == []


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
