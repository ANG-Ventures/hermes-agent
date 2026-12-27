"""t_510f33a5: how a hold of ``person_edits: true`` ends, and what a release leaves, in the states the four rounds before the
one test (``kanban_linear_person.judge``) missed. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys
from unittest import mock

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import PERSON, linear_markdown
from tests.hermes_cli.test_kanban_linear_large_enrollment import LARGE_SOURCE
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE, VALUE
from tests.hermes_cli.test_kanban_linear_person_edits import ABOVE, AGENT, HUMAN, LONG, OLD, Board, _masked, _took

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@pytest.fixture(params=[False, True], ids=["plain", "split"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch, split=request.param)


def test_a_description_in_full_forgets_the_mark_an_earlier_release_left_for_it(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 9179103fa71f: no mark stands for anything in it, so the person's next edits are read, each of them."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--body", "agent draft")
    b.fake.person_edit(b.iid, description=LINE)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0   # not flushed: LINE stands for the old mark
    b.edit("--title", AGENT, "--body", LINE)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    step = b.run("linear-release", b.card, "--stands", "person")
    assert b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, LINE), step
    for text in ("bravo step", "bravo step two"):
        b.fake.person_edit(b.iid, description=text)
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.local[1] == b.issue[1] == text, step


def test_a_copied_mark_is_no_description_in_full(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 900b996b2668: an agent pastes what Linear shows, with the mark. What that hides is not lost by the release."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    shown = b.issue[1].replace("Fix the", "Check the")
    b.fake.person_edit(b.iid, description=shown)
    b.edit("--body", shown)
    step = b.run("linear-release", b.card, "--stands", "person")
    assert b.local[:2] == (HUMAN, ABOVE) and b.issue[:2] == (HUMAN, shown) and VALUE not in b.fake.sent_text(), step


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


def test_a_priority_both_changed_beside_a_title_linear_has_is_settled_at_once(tmp_path, monkeypatch, all_assignees_spawnable):
    """Nothing is held, and nothing may be sent either. The person's value is in the card after one sync, not two."""
    b = Board(tmp_path, monkeypatch, split=True)
    _took(b, LINE, "import")
    for mine, theirs, local in (("60", None, 60), ("80", 3, 40)):
        b.edit("--priority", mine)
        if theirs:
            b.fake.person_edit(b.iid, priority=theirs)
        for _ in range(3):
            assert b.sync()["exit"] == 3 and b.held == [] and b.local[2] == local


def _open_receipt(b, body=LARGE_SOURCE):
    """A split board whose issue took the agent's description, while our record of that failed."""
    fake, attach = b.fake, b.fake._AttachmentCreate
    b.monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    b.monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.edit("--body", body)
    assert b.sync()["exit"] == 3 and b.rows("SELECT COUNT(*) FROM kanban_linear_out_issue_ack") == [(1,)]
    b.monkeypatch.setattr(fake, "_AttachmentCreate", attach)


@pytest.mark.parametrize("title,held", [(OLD, "person_edit status"), (LONG, "person_edit title status")])
def test_a_status_put_back_over_a_split_receipt_is_held_until_the_release(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                          title, held):
    """It asks for no move, but it is not what we sent, so nothing of the issue is taken and nothing is sent over it."""
    b = Board(tmp_path, monkeypatch, split=True)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")
    _open_receipt(b)
    b.fake.person_edit(b.iid, title=title, state="state-ready")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == [held] and b.local[0] == OLD and len(b.said()) == 1
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and b.issue[:2] == (OLD, LARGE_SOURCE)


def test_a_move_beside_a_corrected_title_over_a_split_receipt_is_a_status_request(tmp_path, monkeypatch,
                                                                                    all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, split=True)
    _open_receipt(b)
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, state="state-done")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["status_request local=ready linear=Done"] and len(b.said()) == 1


def test_a_move_beside_a_text_both_changed_by_now_is_settled_before_the_collision(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 41d380eca8cc: over a collision no move is recorded, and beside a move no collision can be released."""
    b = Board(tmp_path, monkeypatch, split=True)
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
    b = Board(tmp_path, monkeypatch, split=True)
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


@pytest.mark.parametrize("title", [OLD, HUMAN])
@pytest.mark.parametrize("move,held", [({}, "person_edit title body status priority local=75 linear=2"),
                                       ({"state": "state-done"}, "status_request local=ready linear=Done")])
def test_a_description_linear_gives_as_null_over_a_split_receipt_stops_no_sync(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                               title, move, held):
    """Prism 878f5404342c: not all of what the receipt is for was read, so nothing is taken and nothing of it is settled."""
    b = Board(tmp_path, monkeypatch, split=True)
    _open_receipt(b)
    if move:
        b.edit("--body", "alpha step")
        b.fake.person_edit(b.iid, title=LONG)
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    receipt, local = b.rows("SELECT * FROM kanban_linear_out_issue_ack"), b.local
    b.fake.issues[b.iid]["description"] = None
    b.fake.person_edit(b.iid, title=title, **move)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == [held] and len(b.said()) == 1
        assert b.rows("SELECT * FROM kanban_linear_out_issue_ack") == receipt and b.local == local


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


def test_a_title_taken_over_a_split_receipt_is_sent_on_at_once_though_linear_rewrote_our_text(tmp_path, monkeypatch,
                                                                                              all_assignees_spawnable):
    """The second read shows our own Markdown where the first showed Linear's form of it: nobody edited in between."""
    b = Board(tmp_path, monkeypatch, split=True)
    update, body = b.fake._IssueUpdate, "* alpha item\n  * alpha step\nalpha list:\nalpha end\n" + LARGE_SOURCE
    monkeypatch.setattr(b.fake, "_IssueUpdate", lambda v: update({**v, "input": {
        k: linear_markdown(x) if k == "description" else x for k, x in v["input"].items()}}))
    _open_receipt(b, body)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED
    assert b.local[:2] == (HUMAN, body) and b.issue[:2] == (HUMAN, linear_markdown(body)) and b.issue[1] != body


def test_an_untaken_hold_ends_when_the_boards_own_text_is_refused_too(b):
    """Then it is not the person who can help: the card is pending for the board's text, as if it had never been held."""
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 3 and b.held == [] and ":body" in step["stdout"] and len(b.said()) == 1, step
