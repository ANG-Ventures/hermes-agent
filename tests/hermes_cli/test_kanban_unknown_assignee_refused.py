"""Create and assign refuse an assignee nobody would ever act on (t_3cdba016)."""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "profiles" / "builder").mkdir(parents=True)
    (home / "profiles" / "builder" / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def _cards(conn):
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


@pytest.mark.parametrize("name", ["apollo", "Apollo", "bulider"])
def test_create_refuses_and_names_both_valid_forms(board, name):
    with pytest.raises(kb.UnknownAssigneeRefused) as refused:
        kb.create_task(board, title="x", assignee=name)
    assert repr(name.lower()) in str(refused.value)
    assert "hermes profile list" in str(refused.value) and "human:<name>" in str(refused.value)
    assert _cards(board) == 0


@pytest.mark.parametrize("name", ["builder", "Builder", "default", "human", "human:apollo", "_hold", None])
def test_every_lane_somebody_serves_is_accepted(board, monkeypatch, name):
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: "_hold")
    tid = kb.create_task(board, title="x", assignee=name)
    assert kb.assign_task(board, tid, name)
    assert kb.get_task(board, tid).assignee == (name.lower() if name else None)


def test_a_no_worker_card_keeps_its_label(board):
    """The swarm root is assigned to its creator and never dispatched."""
    tid = kb.create_task(board, title="root", assignee="swarm-orchestrator", no_worker=True)
    assert kb.get_task(board, tid).assignee == "swarm-orchestrator"


def test_an_install_without_named_profiles_is_not_judged(board, monkeypatch):
    monkeypatch.setattr(kb, "spawnable_reviewer_profiles", lambda: [])
    assert kb.create_task(board, title="x", assignee="dev")


@pytest.mark.parametrize("verb", ["_cmd_assign", "_cmd_reassign"])
def test_cli_assign_refuses_and_leaves_the_card_and_its_worker_alone(board, monkeypatch, capsys, verb):
    tid = kb.create_task(board, title="x", assignee="builder")
    monkeypatch.setattr(kb, "reclaim_task", lambda *a, **k: pytest.fail("a refused reassign reclaimed the worker"))

    assert getattr(kanban, verb)(argparse.Namespace(task_id=tid, profile="apollo", reclaim=True)) == 1

    assert "refused assignee 'apollo'" in capsys.readouterr().err
    assert kb.get_task(board, tid).assignee == "builder"


def test_a_card_that_already_has_such_an_assignee_can_be_moved_off_it(board):
    tid = kb.create_task(board, title="x", assignee="builder")
    board.execute("UPDATE tasks SET assignee = 'apollo' WHERE id = ?", (tid,))
    assert kb.assign_task(board, tid, "human:apollo")
    assert kb.get_task(board, tid).assignee == "human:apollo"
