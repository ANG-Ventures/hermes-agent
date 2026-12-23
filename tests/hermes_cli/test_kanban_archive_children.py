"""Archiving a card never silently releases the cards that wait on it (t_6b639ece).

2026-12-22 15:06 PT: archiving t_2365108b (a dropped step, itself waiting on t_ccc1b51c) promoted its two
children to ``ready`` while t_ccc1b51c was still open. Chain here: grandparent -> parent -> child.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_archive_guard import WaitingChildrenError


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "kanban.db"))
    kb.init_db()
    with kb.connect_closing() as c:
        yield c


@pytest.fixture
def chain(conn):
    grandparent = kb.create_task(conn, title="grandparent", assignee="worker")
    parent = kb.create_task(conn, title="parent", assignee="worker", parents=[grandparent])
    child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
    return grandparent, parent, child


def _status(conn, tid):
    return kb.get_task(conn, tid).status


def _cli(*argv):
    import argparse
    from hermes_cli.kanban_parser import build_parser

    root = argparse.ArgumentParser()
    build_parser(root.add_subparsers(dest="command"))
    return kc.kanban_command(root.parse_args(["kanban", *argv]))


def test_archive_refuses_and_names_the_child_and_the_open_grandparent(conn, chain, capsys):
    grandparent, parent, child = chain
    assert _cli("archive", parent) == 1
    err = capsys.readouterr().err
    assert child in err and "--release-children" in err and f"--reparent {grandparent}" in err
    assert (_status(conn, parent), _status(conn, child)) == ("todo", "todo")


def test_reparent_keeps_the_child_waiting_on_the_grandparent(conn, chain):
    grandparent, parent, child = chain
    assert _cli("archive", parent, "--reparent", grandparent) == 0
    assert (_status(conn, parent), _status(conn, child)) == ("archived", "todo")
    kb.claim_task(conn, grandparent)
    assert kb.complete_task(conn, grandparent, result="done")
    assert _status(conn, child) == "ready"


def test_release_children_is_the_explicit_old_behaviour(conn, chain):
    _, parent, child = chain
    assert _cli("archive", parent, "--release-children") == 0
    assert (_status(conn, parent), _status(conn, child)) == ("archived", "ready")


def test_reparent_target_must_be_open(conn, chain):
    grandparent, parent, child = chain
    kb.claim_task(conn, grandparent)
    assert kb.complete_task(conn, grandparent, result="done")
    assert _cli("archive", parent, "--reparent", grandparent) == 1
    assert _cli("archive", parent, "--reparent", "t_missing0") == 1
    assert _status(conn, child) == "todo"


def test_whole_chain_in_one_command_needs_no_flag(conn, chain):
    """Children go first, so nothing is left waiting; order on the command line does not matter."""
    assert _cli("archive", *chain) == 0
    assert {_status(conn, t) for t in chain} == {"archived"}


def test_done_parent_derived_child_and_finished_child_do_not_block_an_archive(conn, chain):
    grandparent, parent, child = chain
    kb.claim_task(conn, grandparent)
    assert kb.complete_task(conn, grandparent, result="done")
    assert kb.archive_task(conn, grandparent)  # done already released its child
    survey = kb.create_task(conn, title="survey", assignee="worker")
    kb.create_task(conn, title="found work", assignee="worker", parents=[survey], parents_kind="derived-from")
    assert kb.archive_task(conn, survey)
    assert kb.archive_task(conn, child)
    assert kb.archive_task(conn, parent)


def test_library_callers_get_the_same_refusal(conn, chain):
    """The dashboard calls archive_task directly and maps ValueError to a 409."""
    _, parent, child = chain
    with pytest.raises(WaitingChildrenError) as exc:
        kb.archive_task(conn, parent)
    assert isinstance(exc.value, ValueError) and child in str(exc.value)
    assert _status(conn, parent) == "todo"
