"""One typed ``/approve`` gives one gateway restart, and only of this gateway.

The real ``/approve`` handler answers the real ``gateway_restart`` prompt. Only the final restart signal is a stub: every
test counts its calls.
"""

import asyncio

import pytest

from approval import gate
from approval.gateway_wait import _ApprovalEntry
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from tests.tools.test_gateway_restart_tool import _Chat


def _typed(text, message_id, user="77"):
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm", user_id=user)
    return MessageEvent(text=text, source=source, message_id=message_id)


class _Gateway:
    """One boot of the gateway: its own runner and coordinator over the same home."""

    def __init__(self, home, monkeypatch, boot, restarts, **chat):
        monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 1)
        self.chat = _Chat(home, monkeypatch, **chat)
        self.runner = self.chat.runner
        self.runner._current_boot_id = lambda: f"{boot}:1.0"
        self.runner.request_restart = lambda **_kw: restarts.append(boot) or True
        self.runner._reconcile_deferred_restarts_at_boot()

    async def turn(self, *answers):
        """The agent asks for a restart, *answers* arrive while it waits, and the turn ends. Returns
        ``(the tool's result, the replies to the answers)``."""
        replies = []

        def deliver(data):
            for answer in answers:
                event = answer(data["request_id"]) if callable(answer) else answer
                replies.append(asyncio.run(self.runner._handle_approve_command(event)))

        self.chat._ask = deliver
        out = await asyncio.to_thread(self.chat.call)
        key, runner = self.chat.key, self.runner
        generation = runner._begin_session_run_generation(key)
        runner._release_running_agent_state(key, run_generation=generation)
        self.chat.adapter.acknowledge_response_delivery(key, generation=generation)
        await asyncio.gather(*runner._background_tasks)
        runner._running_agents[key] = object()  # the next turn
        return out, replies


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["/approve", "/approve always"])
async def test_a_redelivered_approve_restarts_nothing_after_the_restart_it_gave(tmp_path, monkeypatch, word):
    restarts = []
    out, _ = await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(_typed(word, "900"))
    assert out["status"] == "filed" and restarts == [1]

    after = _Gateway(tmp_path, monkeypatch, 2, restarts)
    out, [reply] = await after.turn(_typed(word, "900"))
    assert restarts == [1]
    assert "Nothing was filed" in out["error"] or "not filed" in out["error"]
    assert "already used" in reply

    out, _ = await after.turn(_typed(word, "900"), _typed(word, "901"))  # a new message is a new approval
    assert out["status"] == "filed" and restarts == [1, 2]


@pytest.mark.asyncio
async def test_an_approve_that_answered_a_command_does_not_come_back_as_a_restart(tmp_path, monkeypatch):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    command = _ApprovalEntry({"command": "rm -rf build"})
    gate._gateway_queues[gateway.chat.key] = [command]
    await gateway.runner._handle_approve_command(_typed("/approve", "900"))
    assert command.result == "once"

    _, [reply] = await gateway.turn(_typed("/approve", "900"))
    assert "already used" in reply and restarts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["other-gateway", "session other-gateway", "all other-gateway", "0123abcd"])
async def test_an_approve_that_names_something_else_restarts_nothing(tmp_path, monkeypatch, args):
    restarts = []
    out, [reply] = await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(_typed(f"/approve {args}", "900"))
    assert restarts == [] and "not filed" in out["error"]
    assert "only this gateway" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["", "once", "session", "all", "{request_id}"])
async def test_an_approve_that_names_this_request_or_nothing_restarts_once(tmp_path, monkeypatch, args):
    restarts = []
    await _Gateway(tmp_path, monkeypatch, 1, restarts).turn(
        lambda request_id: _typed("/approve " + args.format(request_id=request_id), "900"))
    assert restarts == [1]


@pytest.mark.asyncio
async def test_an_approve_whose_use_cannot_be_recorded_restarts_nothing(tmp_path, monkeypatch):
    def full(*_args, **_kw):
        raise OSError("no space left on device")

    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    monkeypatch.setattr("gateway.typed_restart_approval.atomic_json_write", full)
    _, [reply] = await gateway.turn(_typed("/approve", "900"))
    assert restarts == [] and "could not be recorded" in reply


@pytest.mark.asyncio
async def test_a_denial_restarts_nothing(tmp_path, monkeypatch):
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts)
    monkeypatch.setattr(gateway.runner, "_handle_approve_command", gateway.runner._handle_deny_command)
    out, _ = await gateway.turn(_typed("/deny other-gateway", "900"))
    assert restarts == [] and "not approved" in out["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,count", [("88", 1), ("77", 0)])
async def test_the_chats_admin_list_decides_even_over_the_configured_owner(tmp_path, monkeypatch, sender, count):
    """Meant: where the chat lists admins, that list is who may restart (the prompt says so). ``owner_reach.owner_ids``
    is the fallback for a chat with no list."""
    monkeypatch.setattr("hermes_cli.config.read_host_root_config",
                        lambda: {"gateway": {"owner_reach": {"owner_ids": {"telegram": "77"}}}})
    restarts = []
    gateway = _Gateway(tmp_path, monkeypatch, 1, restarts, admins=("88",), user="88")
    await gateway.turn(_typed("/approve", "900", user=sender))
    assert len(restarts) == count
