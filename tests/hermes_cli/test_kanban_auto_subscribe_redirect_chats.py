"""kanban.auto_subscribe_redirect_chats: an AUTO sub never lands on a listed chat (t_66fed2ea).

A script minting cards with ``--session <the #alerts session>`` took the boomerang home
fallback, which subscribed #alerts even with ``cli_auto_subscribe`` off; the cron
kanban-notify-route-sweep then moved those rows to Home every 30 min.
"""
from __future__ import annotations

import json

from tests.hermes_cli.test_kanban_boomerang_home_default import (  # noqa: F401  (fixture)
    HOME_SID, _cli_create, _state, script_env,
)


def _cfg(home, body: str) -> None:
    (home / "config.yaml").write_text("kanban:\n  auto_subscribe_redirect_chats:\n" + body)


def test_cli_home_fallback_redirects_listed_chat(script_env):
    _cfg(script_env, "    chat-home: chat-dest\n")
    assert _state(_cli_create(f"--session {HOME_SID}")) == (True, [("chat-dest", "notify+wake", "u1")])


def test_cli_home_fallback_drops_listed_chat_with_empty_target(script_env):
    _cfg(script_env, "    chat-home: ''\n")
    assert _state(_cli_create(f"--session {HOME_SID}")) == (True, [])


def test_tool_create_redirects_listed_chat(script_env):
    from tools import kanban_tools as kt
    _cfg(script_env, "    chat-home: chat-dest\n")
    created = json.loads(kt._handle_create(
        {"board": "default", "title": "tool card", "assignee": "peer", "session_id": HOME_SID}))
    assert created["ok"], created
    assert _state(created["task_id"]) == (True, [("chat-dest", "notify+wake", "u1")])


def test_unlisted_chat_unchanged(script_env):
    _cfg(script_env, "    chat-other: chat-dest\n")
    assert _state(_cli_create(f"--session {HOME_SID}")) == (True, [("chat-home", "notify+wake", "u1")])
