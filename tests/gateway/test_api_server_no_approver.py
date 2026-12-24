"""API routes with no approval channel refuse a flagged command instead of calling it pending."""
import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

from approval import gate as approval
from tests.fixtures.storage_seed import seed_session
from tests.gateway.test_api_server import _create_app, _make_adapter

COMMAND = "rm -rf /srv/no-approver-probe"


@pytest.fixture(autouse=True)
def _gateway_process(monkeypatch):
    """What start_gateway() leaves behind: ask mode on, no interactive or bypass marker."""
    for name in ("HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", "HERMES_CRON_SESSION",
                 "HERMES_SINGLE_QUERY_SESSION", "HERMES_YOLO_MODE", "HERMES_SESSION_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_EXEC_ASK", "1")
    monkeypatch.setattr("approval.context._get_approval_mode", lambda: "manual")


def _guard():
    """The guard step of terminal_tool, so a regression can never execute COMMAND."""
    from tools.terminal_tool import _Rejected, _run_approval_guards
    try:
        _run_approval_guards(COMMAND, "local", {}, force=False)
    except _Rejected as exc:
        return json.loads(exc.result_json)
    return {"status": "allowed"}


def _agent(tool_results):
    agent = MagicMock()
    agent.session_prompt_tokens = agent.session_completion_tokens = agent.session_total_tokens = 0

    def run_conversation(**_kw):
        tool_results.append(_guard())
        return {"final_response": "ok", "messages": []}
    agent.run_conversation.side_effect = run_conversation
    return agent


ROUTES = pytest.mark.parametrize(("path", "body"), [
    pytest.param("/v1/chat/completions", {"messages": [{"role": "user", "content": "hi"}]}, id="chat-completions"),
    pytest.param("/v1/responses", {"input": "hi"}, id="responses"),
    pytest.param("/v1/responses", {"input": "hi", "stream": True}, id="responses-stream"),
    pytest.param("/api/sessions/s1/chat", {"message": "hi"}, id="session-chat"),
])


async def _post(adapter, path, body):
    async with TestClient(TestServer(_create_app(adapter))) as cli:
        resp = await cli.post(path, json=body)
        text = await resp.text()
        assert resp.status == 200, text


def _assert_refused(results):
    assert [r["status"] for r in results] == ["blocked"]
    assert "approval_pending" not in results[0]
    assert "no user present to approve it" in results[0]["error"]
    assert "Asking the user" not in results[0]["error"]


@pytest.mark.asyncio
@ROUTES
async def test_route_without_approval_channel_refuses(path, body):
    adapter, results = _make_adapter(), []
    with patch.object(adapter, "_create_agent", side_effect=lambda **_k: _agent(results)), \
            patch.object(adapter, "_get_existing_session_or_404", AsyncMock(return_value=({"id": "s1"}, None))), \
            patch.object(adapter, "_conversation_history_for_session", AsyncMock(return_value=[])):
        await _post(adapter, path, body)
    _assert_refused(results)


@pytest.mark.asyncio
@ROUTES
async def test_session_authority_route_refuses_without_a_card(api, owner, monkeypatch, path, body):
    """Under the session authority the TurnRunner registers a notifier for every turn, so a
    registered notifier alone must not count as someone who can answer."""
    monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
    seed_session(owner.persistence, "s1", "api_server")
    results, cards = [], []

    async def handle(event):
        from gateway.session_results import execution_result
        key = owner.sessions[event.source.chat_id].route
        monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")
        monkeypatch.setenv("HERMES_SESSION_KEY", key)
        approval.register_gateway_notify(key, cards.append)
        try:
            results.append(await asyncio.to_thread(_guard))
        finally:
            approval.unregister_gateway_notify(key)
        execution_result.get()["result"] = {"final_response": "ok", "messages": []}
        return "ok"
    owner.runner._handle_message = handle
    await _post(api, path, body)
    _assert_refused(results)
    assert cards == []


def test_smart_mode_refuses_without_asking_the_guardian(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")
    monkeypatch.setattr("approval.context._get_approval_mode", lambda: "smart")
    monkeypatch.setattr(approval, "_smart_verdict", lambda *_a, **_k: pytest.fail("guardian asked"))
    result = approval.check_all_command_guards(COMMAND, "local")
    assert result["approved"] is False and "status" not in result
    assert "no user present to approve it" in result["message"]


def test_plugin_rule_refuses_and_a_chat_platform_still_queues(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "api_server")
    refused = approval.request_tool_approval("send_mail", "sends mail")
    assert refused["approved"] is False and "status" not in refused
    assert "no user present to approve it" in refused["message"]
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    assert approval.request_tool_approval("send_mail", "sends mail")["status"] == "approval_required"
    assert approval.check_all_command_guards(COMMAND, "local")["status"] == "pending_approval"
