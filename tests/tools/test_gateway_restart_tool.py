"""``gateway_restart``: a yes files one request that restarts the gateway at turn end; anything else files none.

Every test dispatches through the registry against a real runner, the real approval queue and the real dropbox.
Only the supervised-process probe, the session store's location and the final restart signal are stood in for.
"""

import asyncio
import contextlib
import json

import pytest

import gateway.run as gateway_run
from approval import gate
from gateway.config import GatewayConfig, Platform
from gateway.deferred_restart import DeferredRestartCoordinator, DeferredRestartRequest
from gateway.session import SessionSource, SessionStore
from gateway.session_context import clear_session_vars, set_session_vars
from tests.gateway.restart_test_helpers import make_restart_runner
from tools.registry import discover_builtin_tools, registry
from tools.terminal_tool_guards import gateway_lifecycle_block

discover_builtin_tools()


class _Chat:
    """One Telegram chat mid-turn, whose user gives *answer* to every approval prompt."""

    def __init__(self, home, monkeypatch, answer="once"):
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: True)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        self.runner, self.adapter = make_restart_runner()
        self.runner.session_store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", user_id="77")
        self.key = self.runner.session_store.get_or_create_session(source).session_key
        self.runner._running_agents[self.key] = object()
        monkeypatch.setattr(gateway_run, "_gateway_runner_ref", lambda: self.runner)
        self.answer, self.prompts = answer, []

    def _ask(self, data):
        self.prompts.append(data)
        gate.resolve_gateway_approval(self.key, self.answer)

    def call(self, reason="load the new config", cron_session="", **session):
        tokens = set_session_vars(platform="telegram", chat_id="123", chat_type="dm", user_id="77", user_name="Ace",
                                  actor_id="77", actor_name="Ace", session_key=self.key,
                                  cron_session=cron_session, **session)
        gate.register_gateway_notify(self.key, self._ask)
        try:
            return json.loads(registry.dispatch("gateway_restart", {"reason": reason}))
        finally:
            gate.unregister_gateway_notify(self.key)
            clear_session_vars(tokens)

    def requests(self):
        return self.runner._get_deferred_restart_coordinator().scan()


def test_an_approved_call_files_one_request_with_its_requester_and_reason(tmp_path, monkeypatch):
    chat = _Chat(tmp_path, monkeypatch)
    out = chat.call()
    again = chat.call("load it once more")

    assert out["success"] and out["status"] == "filed"
    assert again["status"] == "already filed" and again["request_id"] == out["request_id"]
    [request] = chat.requests()
    assert (request.session_key, request.state) == (chat.key, "submitted")
    assert request.requester == "Ace (telegram:77)" and request.reason == "load the new config"
    [prompt] = chat.prompts  # the second call asked nobody
    assert "load the new config" in prompt["command"]


def test_a_turn_hermes_started_is_not_recorded_as_the_chats_user_asking(tmp_path, monkeypatch):
    monkeypatch.setattr("approval.context.bound_turn_origin", lambda: "kanban_wake")
    chat = _Chat(tmp_path, monkeypatch)
    assert chat.call()["requester"] == "telegram: agent, in a turn started by a Kanban notification"


@pytest.mark.parametrize("mode", ["manual", "off"])
def test_a_refused_call_files_nothing_and_approvals_off_still_asks(tmp_path, monkeypatch, mode):
    monkeypatch.setattr("approval.context._get_approval_mode", lambda: mode)
    chat = _Chat(tmp_path, monkeypatch, answer="deny")
    assert "not filed" in chat.call()["error"]
    assert len(chat.prompts) == 1 and chat.requests() == []


def _cron(monkeypatch):
    return contextlib.nullcontext(), {"cron_session": "1"}


def _worker(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    return contextlib.nullcontext(), {}


def _subagent(monkeypatch):
    from agent.delegation_context import delegated_child_context
    return delegated_child_context("child-1"), {}


@pytest.mark.parametrize("caller,named", [(_cron, "cron job"), (_worker, "kanban worker"), (_subagent, "subagent")])
def test_a_caller_with_nobody_to_ask_is_refused_unasked(tmp_path, monkeypatch, caller, named):
    chat = _Chat(tmp_path, monkeypatch)
    context, session = caller(monkeypatch)
    with context:
        out = chat.call(**session)
    assert named in out["error"] and "Nothing was filed" in out["error"]
    assert chat.prompts == [] and chat.requests() == []


@pytest.mark.asyncio
async def test_the_filed_request_restarts_the_gateway_when_the_turn_ends(tmp_path, monkeypatch):
    """The approval itself proves who asked: no breadcrumb file exists, and the arm must not need one."""
    chat = _Chat(tmp_path, monkeypatch)
    signals = []
    chat.runner.request_restart = lambda **kw: signals.append(kw) or True
    await asyncio.to_thread(chat.call)
    assert signals == []

    assert chat.runner._release_running_agent_state(chat.key) is True
    chat.adapter.acknowledge_response_delivery(chat.key)
    await asyncio.gather(*chat.runner._background_tasks)

    assert signals == [{"via_service": True}]
    [request] = chat.requests()
    assert (request.state, request.requester, request.reason) == ("claimed", "Ace (telegram:77)", "load the new config")
    assert "load the new config" in chat.runner.session_store._entries[chat.key].resume_handoff


def test_a_request_from_an_older_runtime_still_loads(tmp_path):
    path = tmp_path / "gateway" / "resume_requests" / "old.submitted.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"kind": "deferred_restart", "request_id": "old", "session_key": "k", "handoff": "h",
                                "boot_id": "1:2", "intent_ts": 1.0, "state": "submitted"}), encoding="utf-8")
    request = DeferredRestartRequest.load(path)
    assert (request.handoff, request.requester, request.reason) == ("h", "", "")
    # It was not approved in this process, so it still needs its breadcrumb.
    assert DeferredRestartCoordinator(tmp_path, boot_id="1:2").arm_for_session(
        "k", consume_breadcrumb=lambda _key: False) == "rejected"


def test_the_guards_refusal_names_the_call_and_both_need_a_supervised_gateway(tmp_path, monkeypatch):
    def refusal():
        return gateway_lifecycle_block(command="hermes gateway restart", env=None, env_type="local",
                                       cwd=str(tmp_path), workdir=None, session_key="k")

    entry = registry.get_entry("gateway_restart")
    monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: True)
    error = json.loads(refusal())["error"]
    assert "gateway_restart(reason=" in error and "separate shell" not in error
    assert entry.check_fn() is True

    monkeypatch.setattr("gateway.systemd_scope._is_supervised_gateway_process", lambda: False)
    assert refusal() is None and entry.check_fn() is False
