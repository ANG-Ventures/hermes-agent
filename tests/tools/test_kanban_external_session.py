"""The board from a session in another harness: ``hermes_tools_mcp_server --kanban-only <harness>``."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest

from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS, _build_server
from gateway import session_context
from hermes_cli import kanban_coordinator, kanban_identity
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_identity import harness_of
from hermes_cli.kanban_worker_policy import find_ruled_parent
from tools import kanban_external_session as external
from tools.registry import registry


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_PROFILE", kb.ALLOW_UNHOMED_CREATE_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "")  # start() writes both: monkeypatch puts the variable back
    token = session_context._SESSION_ID.set("")
    monkeypatch.setattr(kanban_coordinator, "vouched_sessions", frozenset())
    monkeypatch.setattr(kanban_identity, "external_server", False)
    monkeypatch.setattr(external, "in_worker_session", lambda: False)
    connect(board="default").close()
    yield root
    session_context._SESSION_ID.reset(token)


@pytest.fixture
def writer(home, monkeypatch):
    """A harness started with the environment of a named profile that is not an operator's."""
    profile = home / "profiles" / "writer"
    profile.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("HERMES_PROFILE", "writer")
    return profile


def _names(server):
    return {tool.name for tool in asyncio.run(server.list_tools())}


def _call(server, name, **arguments):
    answer = asyncio.run(server.call_tool(name, arguments))
    blocks = answer[0] if isinstance(answer, tuple) else getattr(answer, "content", answer)
    return json.loads(blocks[0].text)


def test_only_the_board_is_served(home):
    names = _names(_build_server("claude-code"))
    # No heartbeat: this session never owns a run, and the call would refresh another worker's liveness.
    assert names == {name for name in EXPOSED_TOOLS if name.startswith("kanban_")} - {"kanban_heartbeat"}
    assert "kanban_create" in names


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
    assert harness_of(claude_session) == "claude-code" and harness_of(codex_session) == "codex"
    assert actors["completed"] == codex_session


def test_a_session_from_a_named_profile_closes_a_harness_card_but_not_a_chats(writer):
    codex = _build_server("codex")
    tid = _call(codex, "kanban_create", title="mine", assignee="human", board="default")["task_id"]
    chats = _call(codex, "kanban_create", title="a chat's", assignee="human", board="default")["task_id"]
    with connect(board="default") as conn:
        conn.execute("UPDATE tasks SET session_id = 'chat-1' WHERE id = ?", (chats,))
        conn.commit()
    closed = _call(codex, "kanban_complete", task_id=tid, summary="done")
    assert closed.get("ok"), closed
    assert "chat-1" in _call(codex, "kanban_complete", task_id=chats, summary="done")["error"]


def test_a_takeover_leaves_the_card_with_its_chat(home):
    """The session's id is gone when the harness exits, so a card homed to it would have no owner."""
    server = _build_server("claude-code")
    tid = _call(server, "kanban_create", title="x", assignee="human", board="default",
                initial_status="blocked")["task_id"]
    with connect(board="default") as conn:
        conn.execute("UPDATE tasks SET session_id = 'chat-1' WHERE id = ?", (tid,))
        conn.commit()
    freed = _call(server, "kanban_unblock", task_id=tid, foreign_ok="Input supplied")
    assert freed.get("ok"), freed
    with connect(board="default") as conn:
        assert conn.execute("SELECT session_id FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "chat-1"


def test_a_named_profiles_session_does_not_own_the_operators_other_cards(writer):
    """A cron's or script's card has the operator home too; only a harness-made card is any harness's to close."""
    server = _build_server("codex")
    with connect(board="default") as conn:
        cron = kb.create_task(conn, title="a cron's", assignee="human", session_id=kb.OPERATOR_HOME_SESSION)
        conn.execute("UPDATE task_events SET actor_session_id = 'cron_1_2' WHERE task_id = ?", (cron,))
        conn.commit()
    refused = _call(server, "kanban_complete", task_id=cron, summary="done")
    assert kb.OPERATOR_HOME_SESSION in refused.get("error", ""), refused


def test_a_takeover_from_the_default_profile_is_not_an_operators_ruling(home):
    """The dispatcher lets a worker's child card run when an operator commented on its parent."""
    server = _build_server("codex")
    tid = _call(server, "kanban_create", title="x", assignee="human", board="default",
                initial_status="blocked")["task_id"]
    with connect(board="default") as conn:
        conn.execute("UPDATE tasks SET session_id = 'chat-1' WHERE id = ?", (tid,))
        conn.commit()
    assert _call(server, "kanban_unblock", task_id=tid, foreign_ok="Input supplied").get("ok")
    with connect(board="default") as conn:
        authors = {row[0] for row in conn.execute("SELECT author FROM task_comments WHERE task_id = ?", (tid,))}
        ruled = find_ruled_parent(conn, [tid])
    assert authors == {"codex"}
    assert (ruled or {}).get("why") != "ruling_comment"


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


def test_the_board_owners_switch_reaches_a_named_profile(home, writer):
    server = _build_server("codex")
    (home / "config.yaml").write_text("kanban:\n  external_sessions: false\n")
    assert "external_sessions" in _call(server, "kanban_list", board="default")["error"]
    assert _names(_build_server("codex")) == set()


def test_an_id_spelled_like_a_harness_gives_no_rights_outside_the_board_server(writer, monkeypatch):
    """A client of the API server chooses its own session id."""
    server = _build_server("codex")
    tid = _call(server, "kanban_create", title="x", assignee="human", board="default")["task_id"]
    monkeypatch.setattr(kanban_identity, "external_server", False)
    refused = json.loads(registry.get_entry("kanban_complete").handler({"task_id": tid, "summary": "done"}))
    assert kb.OPERATOR_HOME_SESSION in refused.get("error", ""), refused


def test_the_list_does_not_call_a_card_the_session_may_close_not_its_own(writer):
    server = _build_server("codex")
    tid = _call(server, "kanban_create", title="x", assignee="human", board="default")["task_id"]
    listed = _call(server, "kanban_list", board="default")
    assert [t["id"] for t in listed["tasks"]] == [tid]
    assert "other_sessions" not in listed


def test_ordinary_sessions_keep_their_own_name(monkeypatch):
    monkeypatch.setattr(kanban_identity, "external_server", True)
    assert harness_of("20261227_051536_c8065d") is None
    assert harness_of("mcp-apollo-0123456789ab") is None
    assert harness_of(None) is None
