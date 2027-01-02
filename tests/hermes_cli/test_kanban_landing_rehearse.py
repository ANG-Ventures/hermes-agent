"""``hermes kanban records landing-rehearse``: the landing sweeps on a copy of a board, switch off against on.

The steps run as real child processes on a real copy; only the PR states come from a file.
"""
import argparse
import json
import os
import sys
import venv

import pytest

from hermes_cli import kanban, kanban_after_merge as am, kanban_db as kb, kanban_records_landing as rehearsal
from tests.hermes_cli.kanban_records_board import isolate, switch
from tests.hermes_cli.test_kanban_after_merge import _oracle, _parent_with_pr

URL = "https://github.com/ANG-Ventures/hermes-agent/pull/"
REPO = "ANG-Ventures/hermes-agent#"


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")   # a made-up PR state may only reach a declared sandbox
    switch(isolate(tmp_path, monkeypatch), landing="off")
    with kb.connect() as conn:
        yield conn


@pytest.fixture
def rehearse(board, tmp_path, capsys):
    def run(states, *argv, db=None):
        if db is None:
            db = tmp_path / "copy.db"
            board.execute("VACUUM INTO ?", (str(db),))
        answers = tmp_path / "states.json"
        answers.write_text(json.dumps(states))
        parser = argparse.ArgumentParser()
        kanban.build_parser(parser.add_subparsers())
        capsys.readouterr()
        rc = kanban.kanban_command(parser.parse_args(
            ["kanban", "records", "landing-rehearse", "--db", str(db), "--pr-states", str(answers), *argv]))
        said = capsys.readouterr()
        return rc, said.out + said.err
    return run


def child_of(conn, parent, **how):
    return kb.create_task(conn, title="after it", assignee="daedalus", parents=[parent], parents_kind="after-merge", **how)


def done(conn):
    """A parent that is done and named no PR. Not by ``complete_task``: that runs the promotion sweep too."""
    parent = kb.create_task(conn, title="no pull request")
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    return parent


def legacy_hold(conn):
    """A creation hold whose edge was released while the switch was off; the tick that lifts the hold has not run."""
    parent = kb.create_task(conn, title="no pull request")
    child = child_of(conn, parent, initial_status="blocked")
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert am.release_prless_closed_parents(conn) == [(parent, child)]
    assert kb.parent_links(conn, child) == [(parent, "derived-from")] and kb.get_task(conn, child).status == "blocked"
    return parent, child


def told(said, parent, child):
    """``(the edge's line, off, on)``"""
    lines = said.splitlines()
    at = next(i for i, line in enumerate(lines) if line.startswith(f"{parent} (") and f"-> {child} (" in line)
    return lines[at], lines[at + 1].split("off: ")[1], lines[at + 2].split("on:  ")[1]


def test_both_modes_release_the_same_children_and_the_undo_is_whole(board, rehearse, tmp_path):
    old, held = legacy_hold(board)
    merged, closed, still_open = (_parent_with_pr(board, f"{URL}{n}") for n in (1, 2, 3))
    prless = done(board)
    kids = {p: child_of(board, p) for p in (merged, closed, still_open, prless)}
    before = list(map(tuple, board.execute("SELECT * FROM tasks ORDER BY id")))

    rc, said = rehearse({f"{REPO}1": "MERGED", f"{REPO}2": "CLOSED", f"{REPO}3": "OPEN"}, "--keep")
    assert rc == 0, said
    to_ready = "child todo -> ready (promoted)"
    line, off, on = told(said, merged, kids[merged])
    assert f"{REPO}1 MERGED" in line
    assert off == f"rewritten to derived-from, {to_ready}" and on == f"kept as after-merge, released (merged), {to_ready}"
    line, off, on = told(said, closed, kids[closed])
    assert f"{REPO}2 CLOSED" in line and off == on == "kept as after-merge, child todo -> triage"
    assert told(said, still_open, kids[still_open])[1:] == ("kept as after-merge",) * 2
    line, off, on = told(said, prless, kids[prless])
    assert "no PR" in line and off == f"rewritten to derived-from, {to_ready}"
    assert on == f"kept as after-merge, released (parent_closed_without_pr), {to_ready}"
    assert told(said, old, held)[1:] == ("kept as derived-from, child blocked -> ready (promoted)",
                                         "rewritten to after-merge, released (legacy), child blocked -> ready (promoted)")
    assert "ok: differences=0 named=0 not_undone=0 unread=0" in said
    assert "on: rows written:" in said and "task_link_releases +3" in said
    assert "changed: 3 released edges, 3 release rows" in said

    # The round trip, read from the files and not from what the command says of itself.
    work, = tmp_path.glob("copy.db.landing-rehearsal-*")
    off, undone = (rehearsal.read_board(work / mode / "kanban.db") for mode in ("off", "on"))
    assert (off.edges, off.status) == (undone.edges, undone.status) and not undone.releases
    assert off.edges[merged, kids[merged]] == "derived-from"
    backup, = (work / "on").glob("*.before-landing-undo-*")
    assert len(rehearsal.read_board(backup).releases) == 3

    # Neither the copy nor the board of this home was written.
    assert rehearsal.read_board(tmp_path / "copy.db") == rehearsal.read_board(kb.kanban_db_path())
    assert list(map(tuple, board.execute("SELECT * FROM tasks ORDER BY id"))) == before


def test_named_differences_are_listed_and_pass(board, rehearse, tmp_path):
    """Both are the switch holding a child longer, as its readers say they do."""
    gone, held = legacy_hold(board)
    board.execute("DELETE FROM task_links WHERE parent_id=? AND child_id=?", (gone, held))
    parent = done(board)
    child = child_of(board, parent)
    board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
                  "VALUES (?,'ang-ventures/hermes-agent',4,'implements','verb',1)", (parent,))
    rc, said = rehearse({f"{REPO}4": "OPEN"})
    assert rc == 0, said
    assert f"difference the design names: {child}: {rehearsal.MORE_PRS}" in said
    assert f"difference the design names: {held}: {rehearsal.LOST_EDGE}" in said
    assert "ok: differences=0 named=2 not_undone=0 unread=0" in said
    assert not list(tmp_path.glob("*landing-rehearsal*"))


def test_an_unreadable_record_is_a_difference_nothing_names(board, rehearse, tmp_path):
    """A parent whose PR rows cannot be read keeps its child with ``on`` only: exit 1."""
    parent = done(board)
    child = child_of(board, parent)
    board.execute("ALTER TABLE card_prs RENAME COLUMN end_reason TO end_reason_lost")
    rc, said = rehearse({})
    assert rc == 1, said
    assert f"DIFFERENCE: {child}: off: ready, on: todo; {parent} holds it only with 'on'" in said and "REFUSED" in said


def test_the_steps_run_on_a_python_without_packages(rehearse, tmp_path, monkeypatch):
    """A PM install: the interpreter is bare, and only this process's import path has the dependencies."""
    venv.create(tmp_path / "bare", symlinks=os.name != "nt")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bare" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")))
    rc, said = rehearse({})
    assert rc == 0, said


def test_a_bare_number_gate_is_resolved_from_the_file(board, rehearse, tmp_path, monkeypatch):
    """GitHub is not asked."""
    asked = tmp_path / "gh-asked"
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "gh").write_text(f"#!/bin/sh\necho \"$@\" >> '{asked}'\nexit 1\n")
    (tmp_path / "bin" / "gh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    card = bare_gate(board)
    rc, said = rehearse({f"{REPO}12": "MERGED"})
    assert rc == 0, said
    assert said.count(f"cards the PR gate acted on: {card} unblocked") == 2
    assert not asked.exists()


def test_a_pr_state_it_does_not_have_is_not_an_ok(board, rehearse):
    child_of(board, _parent_with_pr(board, f"{URL}5"))
    rc, said = rehearse({})
    assert rc == 2 and f"NOT READ, so neither mode could act on them: {REPO.lower()}5" in said
    assert "INCOMPLETE: differences=0 named=0 not_undone=0 unread=1" in said


def bare_gate(conn, body="Work in ANG-Ventures/hermes-agent", reason="Wait for #12 to merge"):
    card = kb.create_task(conn, title="waits", body=body, assignee="daedalus")
    assert kb.block_task(conn, card, reason=reason, kind="needs_input")
    return card


@pytest.mark.parametrize("repo", ["ANG-Ventures/hermes-agent", "before/after"])
def test_a_bare_number_the_file_does_not_have_is_not_an_ok(board, rehearse, repo):
    bare_gate(board, body=f"Work in {repo}")
    rc, said = rehearse({})
    assert rc == 2 and f"NOT READ, so neither mode could act on them: {repo.lower()}#12\n" in said


def test_prose_with_a_slash_can_be_said_to_be_no_repository(board, rehearse):
    bare_gate(board, body="Compare before/after.")
    rc, said = rehearse({"before/after": False})
    assert rc == 0, said


def test_a_repository_is_only_missed_where_a_bare_number_needs_it(board, rehearse):
    bare_gate(board, body="Compare before/after.", reason=f"Wait for {REPO}12 to merge")
    rc, said = rehearse({f"{REPO}12": "OPEN"})
    assert rc == 0, said


def test_the_comments_of_a_closed_pr_that_cannot_be_read_are_not_an_ok(board, rehearse):
    """They may name the PR that replaced it, so both modes leave the edge as it is."""
    child_of(board, _parent_with_pr(board, f"{URL}5"))
    rc, said = rehearse({f"{REPO}5": {"state": "CLOSED", "thread": None}})
    assert rc == 2 and f"{REPO.lower()}5 (its comments)" in said
    assert "INCOMPLETE: differences=0 named=0 not_undone=0 unread=1" in said


def test_a_card_both_modes_unblock_may_still_wait_for_the_extra_pr(board, rehearse):
    parent = done(board)
    child = bare_gate(board, reason=f"Wait for {REPO}12 to merge")
    kb.link_tasks(board, parent, child, kind="after-merge")
    board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
                  "VALUES (?,'ang-ventures/hermes-agent',4,'implements','verb',1)", (parent,))
    rc, said = rehearse({f"{REPO}12": "MERGED", f"{REPO}4": "OPEN"})
    assert rc == 0, said
    assert told(said, parent, child)[1:] == ("rewritten to derived-from, child blocked -> ready (promoted)",
                                             "kept as after-merge, child blocked -> todo")
    assert f"difference the design names: {child}: {rehearsal.MORE_PRS}" in said


def board_of(edges, status, releases=(), released_before=(), closed=()):
    return rehearsal.Board(dict(edges), dict.fromkeys(releases, "merged"), status, frozenset(released_before), frozenset(closed))


def test_only_a_longer_wait_is_named():
    """The same extra PR explains a child that ``on`` holds, never one that ``on`` lets go."""
    edge, held, freed = ("p", "c"), {"c": "todo"}, {"c": "ready"}
    before = board_of({edge: "after-merge"}, held)
    more, fewer = {"p": ["o/r#1", "o/r#2"]}, {"p": ["o/r#1"]}
    late = rehearsal.compare(before, board_of({edge: "derived-from"}, freed), before, fewer, more)
    assert set(late.named) == {"c"} and not late.unnamed
    early = rehearsal.compare(before, before, board_of({edge: "after-merge"}, freed, [edge]), fewer, more)
    assert set(early.unnamed) == {"c"} and not early.named
    blocked = board_of({edge: "after-merge"}, {"c": "blocked"})
    only_on = rehearsal.compare(blocked, board_of({edge: "derived-from"}, {"c": "blocked"}), before, fewer, more)
    assert only_on.unnamed and not only_on.named   # ``on`` lifted a block that ``off`` kept
    status_only = rehearsal.compare(before, before, board_of({edge: "after-merge"}, freed), fewer, fewer)
    assert status_only.unnamed == {"c": "off: todo, on: ready"}


def test_triage_is_named_only_when_the_extra_pr_sent_it_there():
    edge = ("p", "c")
    before = board_of({edge: "after-merge"}, {"c": "todo"})
    fewer, more = {"p": ["o/r#1"]}, {"p": ["o/r#1", "O/r#2"]}
    for closed, named in (((), False), ([("c", "p", "o/r#1")], False), ([("c", "p", "o/r#2")], True)):
        on = board_of({edge: "after-merge"}, {"c": "triage"}, closed=closed)
        for off in (before, board_of({edge: "derived-from"}, {"c": "ready"})):
            assert bool(rehearsal.compare(before, off, on, fewer, more).named) is named


def test_a_named_difference_excuses_nothing_else_of_the_card():
    edge, other = ("p", "c"), ("q", "c")
    before = board_of({edge: "after-merge", other: "blocks"}, {"c": "todo"})
    off = board_of({edge: "derived-from", other: "blocks"}, {"c": "ready"})
    diff = rehearsal.compare(before, off, before, {"p": []}, {"p": ["o/r#2"]})
    assert set(diff.named) == {"c"} and rehearsal.not_undone(off, before, before, diff) == []
    lost = board_of({edge: "after-merge"}, {"c": "todo"})
    assert rehearsal.not_undone(off, before, lost, diff) == ["edge q -> c: expected blocks, undone None"]
    moved = board_of(before.edges, {"c": "done"})
    assert rehearsal.not_undone(off, before, moved, diff) == ["card c: expected todo, undone done"]


def _symlink(tmp_path, monkeypatch):
    (tmp_path / "alias.db").symlink_to(kb.kanban_db_path())
    return tmp_path / "alias.db"


def _hardlink(tmp_path, monkeypatch):
    os.link(kb.kanban_db_path(), tmp_path / "alias.db")
    return tmp_path / "alias.db"


def _second_board(tmp_path, monkeypatch):
    kb.create_board("second")
    with kb.connect_closing(board="second"):
        return kb.kanban_db_path(board="second")


def _pinned(tmp_path, monkeypatch):
    with kb.connect_closing() as conn:
        conn.execute("VACUUM INTO ?", (str(tmp_path / "pinned.db"),))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX")  # kanban-sandbox: off — the sandbox ignores the pin under test; all of it is under tmp_path
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "pinned.db"))
    return tmp_path / "pinned.db"


@pytest.mark.parametrize("live", [lambda *_: kb.kanban_db_path(), _symlink, _hardlink, _second_board, _pinned])
def test_refuses_a_live_board(board, rehearse, tmp_path, monkeypatch, live):
    child_of(board, done(board))
    rc, said = rehearse({}, db=live(tmp_path, monkeypatch))
    assert rc == 2 and "is a live board" in said
    assert not list(tmp_path.rglob("*landing-rehearsal*"))


def test_refuses_a_board_from_after_the_switch(board, rehearse):
    switch(kb.kanban_home(), landing="on")
    parent = _parent_with_pr(board)
    child = child_of(board, parent)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(parent, child)]
    rc, said = rehearse({})
    assert rc == 2 and "already has 1 released edges" in said


@pytest.mark.parametrize("states", [["MERGED"], {f"{REPO}1": "merged"}, {f"{REPO}1": {"state": None}},
                                    {"o/r": "MERGED"}, {f"{REPO}1": True}])
def test_refuses_states_it_cannot_read(rehearse, states):
    rc, said = rehearse(states)
    assert rc == 2 and "PR state" in said
