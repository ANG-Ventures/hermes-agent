"""t_510f33a5: how a hold of ``person_edits: true`` ends, and what a release leaves, in the states the four rounds before the
one test (``kanban_linear_person.judge``) missed. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys
from unittest import mock

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import PERSON
from tests.hermes_cli.test_kanban_linear_large_enrollment import LARGE_SOURCE
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, LONG, OLD, Board

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@pytest.fixture(params=[False, True], ids=["plain", "real_text"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch, real=request.param)


def test_the_poll_that_ends_an_untaken_hold_records_the_move_beside_it(b):
    """Prism cdfb1abc96fd: at once, not at a later flush, which a held parent or the quota may keep from this card."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, description="alpha step", state="state-done")
    with b.monkeypatch.context() as m:
        m.setattr(lo, "flush_cards", mock.Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            b.sync()
    assert b.held == ["status_request local=ready linear=Done"]


def _open_receipt(b, body=LARGE_SOURCE):
    """A split board whose issue took the agent's description, while our record of that failed."""
    fake, attach = b.fake, b.fake._AttachmentCreate
    b.monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    b.monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.edit("--body", body)
    assert b.sync()["exit"] == 3 and b.rows("SELECT COUNT(*) FROM kanban_linear_out_issue_ack") == [(1,)]
    b.monkeypatch.setattr(fake, "_AttachmentCreate", attach)


def test_a_move_beside_a_text_both_changed_by_now_is_settled_before_the_collision(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 41d380eca8cc: over a collision no move is recorded, and beside a move no collision can be released."""
    b = Board(tmp_path, monkeypatch, real=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, state="state-done")
    for _ in range(3):
        assert b.sync()["exit"] == 3
    assert b.rows("SELECT status FROM tasks") == [("done",)] and b.held == ["person_edit title"] and len(b.said()) == 2
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and b.issue[:2] == (AGENT, "alpha step")


def test_a_collision_beside_a_move_that_was_answered_takes_the_place_of_the_untaken_hold(tmp_path, monkeypatch,
                                                                                         all_assignees_spawnable):
    """The state in Linear is still the one asked for, but that is settled: the next send writes over it."""
    b = Board(tmp_path, monkeypatch, real=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f"        person_moves: [{PERSON}]\n")
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG, state="state-done", who="user-other")   # not listed: the move is refused
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    with b.monkeypatch.context() as m:
        m.setattr(lo, "flush_cards", mock.Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            b.sync()
    assert b.held == ["person_edit title"]


def test_an_edit_between_the_two_reads_of_a_merge_is_never_written_over(b):
    """Prism 9781b8a9b8be: a flush of one card reads the issue again once it took the person's edit. By then they wrote more."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    issue = b.fake._Issue

    def read(v):
        if b.local[0] == HUMAN and b.issue[0] == HUMAN:   # it is in the card: this is the second read
            b.fake.person_edit(b.iid, title=f"{HUMAN} two")
        return issue(v)
    with b.monkeypatch.context() as m, contextlib.closing(kb.connect()) as conn:
        m.setattr(b.fake, "_Issue", read)
        lt._MEMO.clear()
        out = lo.flush(conn, b.card, lo.linear_gate(conn).transport.bind(conn))
    assert (out.status, out.reason, out.sent) == (lo.PENDING, person.MOVED, 0) and b.issue[:2] == (f"{HUMAN} two", "alpha note")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (f"{HUMAN} two", "alpha step")


