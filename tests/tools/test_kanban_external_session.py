"""The board from a session in another harness: ``hermes_tools_mcp_server --kanban-only <harness>``."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS, _build_server
from hermes_cli import kanban_coordinator
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from tools import kanban_external_session as external


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_PROFILE", kb.ALLOW_UNHOMED_CREATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "")  # start() writes it: monkeypatch puts it back
    monkeypatch.setattr(kanban_coordinator, "vouched_sessions", frozenset())
    monkeypatch.setattr(external, "in_worker_session", lambda: False)
    connect(board="default").close()
    return root


def _names(server):
    return {tool.name for tool in asyncio.run(server.list_tools())}


def _call(server, name, **arguments):
    answer = asyncio.run(server.call_tool(name, arguments))
    blocks = answer[0] if isinstance(answer, tuple) else getattr(answer, "content", answer)
    return json.loads(blocks[0].text)


def test_only_the_board_is_served(home):
    names = _names(_build_server("claude-code"))
    assert names == set(external.BOARD_TOOLS)
    assert names == {name for name in EXPOSED_TOOLS if name.startswith("kanban_")}


def test_two_harnesses_share_a_card_and_each_write_names_its_harness(home, monkeypatch):
    claude = _build_server("claude-code")
    claude_session = external.os.environ["HERMES_SESSION_ID"]
    made = _call(claude, "kanban_create", title="from claude", assignee="human", board="default")
    assert made.get("ok"), made
    tid = made["task_id"]

    codex = _build_server("codex")
    codex_session = external.os.environ["HERMES_SESSION_ID"]
    assert _call(codex, "kanban_comment", task_id=tid, body="seen from codex").get("ok")
    closed = _call(codex, "kanban_complete", task_id=tid, summary="closed from codex")
    assert closed.get("ok"), closed

    shown = _call(claude, "kanban_show", task_id=tid)
    assert shown["task"]["status"] == "done"
    assert shown["task"]["created_by"] == "claude-code"
    assert [c["author"] for c in shown["comments"]] == ["codex"]
    with connect(board="default") as conn:
        actors = dict(conn.execute(
            "SELECT kind, actor_session_id FROM task_events WHERE task_id = ? AND kind IN ('created', 'completed')",
            (tid,)).fetchall())
    assert external.harness_of(claude_session) == "claude-code" and external.harness_of(codex_session) == "codex"
    assert actors["completed"] == codex_session


def test_a_worker_session_cannot_create(home, monkeypatch):
    monkeypatch.setattr(external, "in_worker_session", lambda: True)
    server = _build_server("codex")
    assert _names(server) == {"kanban_show"}
    with pytest.raises(Exception):
        asyncio.run(server.call_tool("kanban_create", {"title": "x", "assignee": "human", "board": "default"}))


def test_a_worker_is_found_when_the_server_gets_a_clean_environment():
    """Codex starts an MCP server without the caller's variables, so the parent's are what gives a worker away."""
    probe = "from tools.kanban_external_session import in_worker_session as w; print(w())"
    parent = ("import subprocess, sys, os; e = {k: v for k, v in os.environ.items() if k != 'KANBAN_LANE_RUN_UUID'}; "
              f"print(subprocess.run([sys.executable, '-c', {probe!r}], env=e, capture_output=True, text=True).stdout)")
    env = {**external.os.environ, "KANBAN_LANE_RUN_UUID": "run-1"}
    done = subprocess.run([sys.executable, "-c", parent], env=env, capture_output=True, text=True, check=True)
    assert done.stdout.split() == ["True"]


def test_the_switch_stops_an_open_session_and_a_new_one(home):
    server = _build_server("grok")
    (home / "config.yaml").write_text("kanban:\n  external_sessions: false\n")
    refused = _call(server, "kanban_create", title="x", assignee="human", board="default")
    assert "external_sessions" in refused["error"]
    assert _names(_build_server("grok")) == set()


def test_ordinary_sessions_keep_their_own_name():
    assert external.harness_of("20261227_051536_c8065d") is None
    assert external.harness_of("mcp-apollo-0123456789ab") is None
    assert external.harness_of(None) is None
