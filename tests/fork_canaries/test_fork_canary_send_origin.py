"""Fork canary G28: a bare ``send_message`` goes to the chat the work came from, never to the home channel.

A bare target is ``discord`` with no chat id. In a chat turn it means "this chat"; in a subagent it means the chat
of the parent. Without the fork code in ``tools/send_message_tool.py`` both fall back to the global home channel,
so a private chat's text lands in another channel. The shipped tests (tests/tools/test_subagent_send_origin.py,
test_send_message_origin.py) skip as a whole when python-telegram-bot is not installed. That is the case in the
default scripts/run_tests.sh environment, so a removal showed no red there.

``send_message_tool`` is the entry point ``hermes send`` and the MCP server use (on fork main it is not registered
as a model tool). The subagent rows run it inside a child built and run by the real delegation code. Only the child's
model loop and the Discord HTTP POST / live adapter are stand-ins.

RED-proven 2026-12-22 (card t_a0af515e): each origin lookup and each resolver call in ``send_message_tool.py``
removed in turn, and the home-fallback warning removed.
"""

import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform
from gateway.session_context import clear_session_vars, set_session_vars
from agent.subagents import spawn as delegate_tool
from gateway.outbound.send import send_message_tool

HOME, CHAT, THREAD = "900000000000000001", "900000000000000002", "900000000000000003"


@pytest.fixture
def discord(monkeypatch, tmp_path):
    """Config with a Discord home channel; the list holds (channel, what) for all that would reach Discord."""
    import aiohttp

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "canary-not-a-token")
    monkeypatch.setenv("DISCORD_HOME_CHANNEL", HOME)
    wire = []

    async def no_network(*_a, **_kw):
        raise AssertionError("this test must not open a connection")

    async def http_post(_session, url, request, _label, _target):
        wire.append((url.split("/channels/")[1].split("/")[0], request()["json"]["content"]))
        return {"id": "1"}, None

    class LiveAdapter:
        async def add_reaction(self, *, chat_id, message_id, emoji):
            wire.append((chat_id, emoji))
            return {"success": True}

    monkeypatch.setattr(aiohttp.ClientSession, "_request", no_network)
    monkeypatch.setattr("plugins.platforms.discord.standalone_rate_limit.post_json_or_error", http_post)
    monkeypatch.setattr("gateway.run._gateway_runner_ref",
                        lambda: SimpleNamespace(adapters={Platform.DISCORD: LiveAdapter()}))
    return wire


def _tool(**args):
    return json.loads(send_message_tool({"target": "discord", **args}))


def _in_chat_turn(fn):
    tokens = set_session_vars(platform="discord", chat_id=CHAT, thread_id=THREAD,
                              session_key=f"agent:main:discord:thread:{CHAT}:{THREAD}")
    try:
        return fn()
    finally:
        clear_session_vars(tokens)


def _in_subagent(fn, *, after_the_turn=False):
    """``fn`` as the body of a child that the real delegation code builds and runs in its own thread.

    ``after_the_turn``: built in the chat turn, run without that turn's context, so only the origin saved on the
    child can name the chat."""
    parent = MagicMock(platform="discord", _delegate_depth=0, _active_children=[], _session_db=None,
                       _active_children_lock=threading.Lock(), enabled_toolsets=["messaging"],
                       disabled_toolsets=[], providers_allowed=None, providers_ignored=None,
                       providers_order=None, provider_sort=None, provider_require_parameters=False,
                       provider_data_collection="", requested_provider="openrouter",
                       api_mode="chat_completions", _fallback_chain=[], request_overrides={},
                       base_url="http://127.0.0.1:9/v1", api_key="fake", provider="openrouter",
                       model="canary", tool_progress_callback=None, _blackbox_depth=0)
    got = []

    def run_conversation(**_kw):
        got.append(fn())
        return {"final_response": "done", "completed": True, "api_calls": 1, "messages": []}

    child = MagicMock(tool_progress_callback=None, _delegate_saved_tool_names=[], session_id="child")
    child.run_conversation.side_effect = run_conversation

    def build():
        with patch("run_agent.AIAgent", return_value=child):
            return delegate_tool._build_child_agent(
                task_index=0, goal="g", context=None, toolsets=None, model=None, max_iterations=2,
                parent_agent=parent, task_count=1)

    def run(built):
        return delegate_tool._run_single_child(0, "g", built, parent)

    entry = run(_in_chat_turn(build)) if after_the_turn else _in_chat_turn(lambda: run(build()))
    assert got, f"the child never ran: {entry}"
    return got[0]


def _in_background_subagent(fn):
    return _in_subagent(fn, after_the_turn=True)


@pytest.mark.parametrize("where", [_in_chat_turn, _in_subagent, _in_background_subagent])
def test_bare_send_reaches_the_originating_chat(discord, where):
    result = where(lambda: _tool(action="send", message="progress"))
    assert discord == [(THREAD, "progress")], f"sent to {discord}; the home channel is {HOME}: {result}"


@pytest.mark.parametrize("where", [_in_chat_turn, _in_subagent, _in_background_subagent])
def test_bare_reaction_reaches_the_originating_chat(discord, where):
    result = where(lambda: _tool(action="react", emoji="ok", message_id="77"))
    assert discord == [(CHAT, "ok")], f"reacted in {discord}; the home channel is {HOME}: {result}"


def test_no_origin_still_goes_home_and_a_lost_origin_is_logged(discord, caplog):
    def leaks():
        return [r for r in caplog.records if "home-fallback despite session_key" in r.getMessage()]

    with caplog.at_level(logging.WARNING, logger="tools.send_message_tool"):
        _tool(action="send", message="from the CLI")
        assert discord == [(HOME, "from the CLI")] and leaks() == []
        tokens = set_session_vars(session_key="agent:main:telegram:dm:1")
        try:
            _tool(action="send", message="origin lost")
        finally:
            clear_session_vars(tokens)
    assert len(leaks()) == 1, "a session send that fell back to the home channel left no trace"
