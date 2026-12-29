"""D3-18: the card and run are not by themselves a worker grant."""
from dataclasses import replace
import json
import os

import pytest

from agent import delegation_context as dc, execution
from hermes_cli import kanban, kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing
from tools import kanban_tools as tools


@pytest.fixture
def card(monkeypatch):
    for key in (*dc.KANBAN_ENV_KEYS, dc.DELEGATED_CHILD_ENV_MARKER):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(dc.KANBAN_OWNER_PID_ENV, "")
    monkeypatch.delenv(dc.KANBAN_OWNER_PID_ENV)
    kb.init_db()
    with connect_closing() as conn:
        task = kb.claim_task(conn, kb.create_task(conn, title="test", assignee="default"))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task.id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    execution.enter_process_from_env()
    return task


def complete(card, surface):
    if surface == "cli":
        return kanban.run_slash(f"complete {card.id} --summary checked --metadata '{json.dumps({'tests_run': 1})}'")
    return tools._handle_complete({"task_id": card.id, "summary": "checked", "metadata": {"tests_run": 1}})


@pytest.mark.parametrize("surface", ["tool", "cli"])
def test_unstamped(card, surface):
    result = complete(card, surface)
    with connect_closing() as conn:
        assert kb.get_task(conn, card.id).status == "running", result
    assert "--kanban-worker" in result
    assert execution.current().kind == "nested"
    assert not dc.owns_kanban_worker_authority()


def start_chat(monkeypatch):
    from hermes_cli import main
    args = main._light_chat_parser().parse_args(["chat", "--kanban-worker"])
    # Stop at the transport boundary, before starting an agent.
    class Started(Exception):
        pass

    def stop(args):
        raise Started

    monkeypatch.setattr(main, "_rewrite_retired_cli_model", stop)
    with pytest.raises(Started):
        main.cmd_chat(args)


@pytest.mark.parametrize("surface", ["tool", "cli"])
def test_manual_worker(card, monkeypatch, surface):
    start_chat(monkeypatch)
    assert os.environ[dc.KANBAN_OWNER_PID_ENV] == str(os.getpid())
    assert execution.current().owns_card
    result = complete(card, surface)
    with connect_closing() as conn:
        assert kb.get_task(conn, card.id).status == "done", result


@pytest.mark.parametrize("stamp", ["placed:42", "invalid", "99999999"])
def test_manual_flag_does_not_replace_an_inherited_stamp(card, monkeypatch, stamp):
    monkeypatch.setenv(dc.KANBAN_OWNER_PID_ENV, stamp)
    with pytest.raises(SystemExit, match="unstamped"):
        start_chat(monkeypatch)
    assert os.environ[dc.KANBAN_OWNER_PID_ENV] == stamp


def test_manual_flag_cannot_promote_a_delegate(card, monkeypatch):
    with dc.delegated_child_context():
        with pytest.raises(SystemExit, match="unstamped"):
            start_chat(monkeypatch)
    assert not execution.current().owns_card


def test_worker_card_run_and_board_come_from_execution(card, monkeypatch):
    start_chat(monkeypatch)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "other")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "-1")
    assert tools._default_task_id(None) == card.id
    assert tools._worker_run_id(card.id) == card.current_run_id
    with execution.enter(replace(execution.current(), board_id="different")):
        assert "does not match" in complete(card, "tool")
    with connect_closing() as conn:
        assert kb.get_task(conn, card.id).status == "running"


def test_managed_worker(kanban_pins, card, monkeypatch, tmp_path):
    from gateway import session_kanban
    monkeypatch.setattr(session_kanban, "_watch_submitter", lambda *_: None)
    monkeypatch.chdir(tmp_path)
    context = dict(task_id=card.id, run_id=card.current_run_id, claim_lock=card.claim_lock,
                   db=str(kb.kanban_db_path()), workspace=str(tmp_path), workspaces_root=str(tmp_path),
                   profile="default", branch=None, tenant=None, goal_mode=False, max_runtime_seconds=None)
    with monkeypatch.context() as mp:
        mp.setattr(os, "environ", dict(os.environ))
        session_kanban.bind_worker_context({"policy": {"source": "kanban", "kanban_json": json.dumps(context)}})
        execution.enter_process_from_env()
        assert os.environ.get(dc.KANBAN_OWNER_PID_ENV) == str(os.getpid())
        result = json.loads(complete(card, "tool"))
        assert result.get("ok"), result


def test_codex_worker_grants_only_the_tools_endpoint(card, monkeypatch):
    import subprocess
    import sys
    from unittest.mock import patch
    from agent.transports import codex_app_server as codex

    start_chat(monkeypatch)
    with patch.object(codex, "require_model_endpoint"), patch.object(
        codex.subprocess, "Popen", side_effect=StopIteration
    ) as spawn, pytest.raises(StopIteration):
        codex.CodexAppServerClient()
    assert spawn.call_args.kwargs["env"].get(dc.KANBAN_OWNER_PID_ENV) != dc.KANBAN_OWNER_PID_PENDING
    prefix = f"mcp_servers.{codex.HERMES_TOOLS_MCP_SERVER_NAME}.env."
    env = dict(os.environ)
    env.pop(dc.KANBAN_OWNER_PID_ENV)
    for arg in spawn.call_args.args[0]:
        if arg.startswith(prefix):
            key, value = arg.removeprefix(prefix).split("=", 1)
            env[key] = json.loads(value)
    # Boot the endpoint in a different PID, stopping before the stdio loop.
    child = """
import os
from unittest.mock import patch
from agent import execution, delegation_context as dc
from agent.transports import hermes_tools_mcp_server as endpoint
with patch.object(endpoint, '_build_server'):
    assert endpoint.main(['-v']) == 0
print(execution.current().task_id, execution.current().owns_card,
      os.environ.get(dc.KANBAN_OWNER_PID_ENV) == str(os.getpid()))
"""
    result = subprocess.run([sys.executable, "-c", child], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, check=True, timeout=30)
    assert result.stdout.strip() == f"{card.id} True True"
