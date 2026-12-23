"""Archiving a card never silently releases the cards that wait on it (t_6b639ece).

2026-12-22 15:06 PT: archiving t_2365108b (a dropped step, itself waiting on t_ccc1b51c) promoted its two
children to ``ready`` while t_ccc1b51c was still open. Chain here: grandparent -> parent -> child.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db import WaitingChildrenError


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
    assert "would stop waiting" in err  # hermes-home machine_card.py and prism-findings-route.py match these words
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


def test_refused_reparent_leaves_the_graph_unchanged(conn):
    """One child is the target itself: its edge is refused, and the other child keeps its old prerequisite."""
    parent = kb.create_task(conn, title="parent", assignee="worker")
    kids = [kb.create_task(conn, title=f"kid {i}", assignee="worker", parents=[parent]) for i in range(2)]
    with pytest.raises(WaitingChildrenError):
        kb.archive_task(conn, parent, reparent=max(kids))
    assert _status(conn, parent) != "archived"
    assert [kb.parent_ids(conn, k) for k in kids] == [[parent], [parent]]


def test_reparented_after_merge_child_no_longer_waits_on_the_archived_card(conn):
    parent = kb.create_task(conn, title="parent", assignee="worker")
    target = kb.create_task(conn, title="target", assignee="worker")
    child = kb.create_task(conn, title="child", assignee="worker", parents=[parent], parents_kind="after-merge")
    assert kb.archive_task(conn, parent, reparent=target)
    assert kb.parent_links(conn, child) == [(target, "after-merge")]


def test_child_in_review_is_named_too(conn, chain):
    _, parent, child = chain
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (child,))
    with pytest.raises(WaitingChildrenError, match=child):
        kb.archive_task(conn, parent)


def test_hint_never_names_a_provenance_parent(conn, chain):
    grandparent, parent, _ = chain
    for i in range(8):  # ids are random: some sort before the real prerequisite
        source = kb.create_task(conn, title=f"source {i}", assignee="worker")
        kb.link_tasks(conn, source, parent, kind="derived-from")
    with pytest.raises(WaitingChildrenError, match=f"--reparent {grandparent} "):
        kb.archive_task(conn, parent)


def test_reparent_keeps_a_stronger_edge_the_child_already_has(conn, chain):
    """The child already waits for the target's PR to MERGE; moving a ``blocks`` edge onto it must not weaken that."""
    grandparent, parent, child = chain
    kb.link_tasks(conn, grandparent, child, kind="after-merge")
    assert kb.archive_task(conn, parent, reparent=grandparent)
    assert kb.parent_links(conn, child) == [(grandparent, "after-merge")]


def test_reparent_keeps_a_blocks_edge_the_child_already_has(conn):
    """An after-merge edge ends when the target's PR merges; it must not replace the child's wait for the target itself."""
    parent, target = (kb.create_task(conn, title=t, assignee="worker") for t in ("parent", "target"))
    child = kb.create_task(conn, title="child", assignee="worker", parents=[parent], parents_kind="after-merge")
    kb.link_tasks(conn, target, child)
    assert kb.archive_task(conn, parent, reparent=target)
    assert kb.parent_links(conn, child) == [(target, "blocks")]


def test_reparent_gates_a_child_the_target_only_had_provenance_for(conn, chain):
    grandparent, parent, child = chain
    kb.link_tasks(conn, grandparent, child, kind="derived-from")
    assert kb.archive_task(conn, parent, reparent=grandparent)
    assert kb.parent_links(conn, child) == [(grandparent, "blocks")]


@pytest.fixture
def foreign_child(conn, chain, monkeypatch):
    """The parent is homed in the caller's session, its child in somebody else's."""
    for var in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    _, parent, child = chain
    kb.set_task_session(conn, parent, "sess-a")
    kb.set_task_session(conn, child, "sess-b")
    return chain


def test_reparent_refuses_a_foreign_child_like_link_does(conn, foreign_child):
    grandparent, parent, child = foreign_child
    with kb.mutation_actor(session_ids=("sess-a",), profile="someone", surface="cli"):
        with pytest.raises(kb.ForeignSessionMutationError, match=child):
            kb.link_tasks(conn, grandparent, child)
        with pytest.raises(kb.ForeignSessionMutationError, match=f"refused link on {child}"):
            kb.archive_task(conn, parent, reparent=grandparent)
    assert _status(conn, parent) == "todo" and kb.parent_ids(conn, child) == [parent]


def test_reparent_with_takeover_moves_a_foreign_child_and_records_it_there(conn, foreign_child):
    grandparent, parent, child = foreign_child
    with kb.mutation_actor(session_ids=("sess-a",), profile="someone", surface="cli", foreign_ok="step dropped"):
        assert kb.archive_task(conn, parent, reparent=grandparent)
    assert kb.parent_links(conn, child) == [(grandparent, "blocks")] and _status(conn, child) == "todo"
    taken = [e for e in kb.list_events(conn, child) if e.kind == "takeover"]
    assert len(taken) == 1 and taken[0].payload["action"] == "link"
