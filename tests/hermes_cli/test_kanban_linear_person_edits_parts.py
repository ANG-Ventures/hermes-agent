"""t_5ec46d74 beside t_aa79af1e: ``person_edits`` on a card whose comments go on in sub-issues (``comment_parts``). Real
``linear-sync`` against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import sys

import pytest

from hermes_cli import kanban_linear_out as lo, kanban_linear_person as person
from tests.hermes_cli.linear_fake import ME, PERSON, Clock
from tests.hermes_cli.test_kanban_linear_parts import PARTS, _ours, _parts, _switch
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, CID, HOLD, HUMAN, Board, _put_back_fails, _trash
from tests.hermes_cli.test_kanban_linear_split_index import _cold

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
THEIRS = f"linear:{PERSON}"


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    """Five comments on the card's issue, two on part 2."""
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 5)
    Clock.install(monkeypatch)
    board = Board(tmp_path, monkeypatch, split=True, comments=7, extra=PARTS)
    board.part = _parts(board.fake)[2]
    assert len(_ours(board.fake, board.part)) == 2
    return board


def _our_comment(b):
    """One more of ours, on part 2."""
    assert b.run("comment", b.card, "alpha comment two")["exit"] == 0 and b.sync()["exit"] == 0
    (cid,) = [c["id"] for c in b.fake.comments.values() if c["body"] == "alpha comment two"]
    assert b.fake.comments[cid]["issue"] == b.part["id"]
    return cid


def _clean(b):
    step = b.sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert b.held == [] and b.state == lo.CONFIRMED
    return step


# --- our comments on a part -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("on", [True, False], ids=["on", "switched-off-later"])
def test_our_comment_on_a_part_is_put_back_there(b, on):
    cid = _our_comment(b)
    _switch(on)
    b.fake.person_comment_edit(cid, "their plan")
    _clean(b)
    assert b.sent("CommentUpdate") == [{"id": cid, "input": {"body": "alpha comment two"}}]
    assert (b.fake.comments[cid]["body"], b.fake.comments[cid]["issue"]) == ("alpha comment two", b.part["id"])
    assert [e["found"] for e, _ in b.events("linear_comment_put_back")] == ["their plan"]
    _clean(b)
    assert len(b.sent("CommentUpdate")) == 1 and b.notes() == [] and b.run("claim", b.card)["exit"] == 0


def test_comments_on_both_issues_are_put_back_in_one_sync(b):
    ids = [c["id"] for issue in _parts(b.fake).values() for c in _ours(b.fake, issue)]
    texts = {cid: b.fake.comments[cid]["body"] for cid in ids}
    for cid in ids:
        b.fake.person_comment_edit(cid, "their plan")
    _clean(b)
    assert {cid: b.fake.comments[cid]["body"] for cid in ids} == texts and len(b.sent("CommentUpdate")) == 7


def test_our_comment_a_person_deleted_on_a_part_does_not_hold_the_card(b):
    cid = _our_comment(b)
    b.fake.person_comment_delete(cid)
    _clean(b)
    assert cid not in b.fake.comments and b.notes() == []           # finding those is the drift check's


def test_a_comment_on_a_part_deleted_before_it_was_put_back_does_not_hold_the_card(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3 and b.fake.comments[cid]["body"] == "their plan"
    b.fake.person_comment_delete(cid)
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED
    assert b.run("claim", b.card)["exit"] == 0


def test_a_put_back_on_a_part_linear_refuses_does_not_hold_the_card(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    b.monkeypatch.setattr(b.fake, "_CommentUpdate", lambda v: (
        {"commentUpdate": None}, {"message": "synthetic refusal", "extensions": {"code": "FORBIDDEN"}}))
    for _ in range(3):
        b.sync()
        assert b.state == lo.CONFIRMED and b.fake.comments[cid]["body"] == "their plan"
    assert len(b.sent("CommentUpdate")) == 1 and [e["found"] for e, _ in b.events(person.REFUSED)] == ["their plan"]


@pytest.mark.parametrize("which", ["part", "card"])
@pytest.mark.parametrize("how", [_trash, lambda b, iid: b.fake.purge(iid)], ids=["trash", "purge"])
def test_a_put_back_on_a_part_that_is_gone_does_not_hold_the_card(b, how, which):
    cid = _our_comment(b)
    _put_back_fails(b, cid)
    how(b, b.part["id"] if which == "part" else b.iid)
    issues = set(b.fake.issues)
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert set(b.fake.issues) == issues                              # and nothing is made there again
    if which == "part":
        assert b.run("claim", b.card)["exit"] == 0


def test_a_dry_run_counts_a_put_back_on_a_part(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 0 and "would send cards=0 comments=1" in step["stdout"], step
    assert "(mutating requests=1)" in step["stdout"] and b.fake.comments[cid]["body"] == "their plan"


# --- a person's own comments ----------------------------------------------------------------------------------------------

def test_a_persons_comment_on_a_part_is_followed(b):
    b.fake.person_comment(b.part["id"], CID, "use plan A")
    _clean(b)
    b.fake.person_comment_edit(CID, "use plan B")
    _clean(b)
    _clean(b)
    told = [(THEIRS, "use plan A"), (THEIRS, "Edited in Linear: use plan B")]
    assert b.notes() == told
    n = b.rows("SELECT MIN(local_id) FROM linear_in_comments")[0][0]
    b.fake.person_comment_delete(CID)
    b.fake.person_edit(b.iid, title=HUMAN)                          # both issues of the card are read in this sync
    _clean(b)
    assert b.notes() == [*told, (THEIRS, f"Withdrawn in Linear: comment {n}")]
    b.fake.person_edit(b.part["id"], title="bravo part")
    _clean(b)
    assert len(b.notes()) == 3


@pytest.mark.parametrize("archived", [False, True])
def test_a_comment_on_another_issue_of_the_card_is_not_withdrawn(b, archived):
    """Each issue lists only its own comments. Linear archives a done part by itself, and may mark its comments."""
    first = CID.replace("0a0a", "0b0b")
    b.fake.person_comment(b.iid, first, "use plan A")
    b.fake.person_comment(b.part["id"], CID, "use plan C")
    _clean(b)
    if archived:
        b.part["archivedAt"] = b.fake.comments[CID]["archivedAt"] = "2026-12-20T10:00:00.000Z"
    for iid in (b.iid, *([] if archived else [b.part["id"]])):
        b.fake.person_edit(iid, title=HUMAN)
        _clean(b)
    assert sorted(b.notes()) == [(THEIRS, "use plan A"), (THEIRS, "use plan C")]
    if not archived:                                                # one that is archived by itself is gone
        b.fake.comments[CID]["archivedAt"] = "2026-12-20T10:00:00.000Z"
        b.fake.person_edit(b.iid, title="bravo card two")
        _clean(b)
        assert len(b.notes()) == 3 and b.notes()[-1][1].startswith("Withdrawn in Linear: ")


@pytest.mark.parametrize("answer", [None, {"comments": None}])
def test_a_failed_question_about_the_other_parts_withdraws_nothing(b, answer):
    b.fake.person_comment(b.part["id"], CID, "use plan A")
    _clean(b)
    b.fake.person_edit(b.iid, title=HUMAN)
    if answer is None:
        b.fake.lose.add("CommentPlaces")
    else:
        b.monkeypatch.setattr(b.fake, "_CommentPlaces", lambda v: (answer, "Internal server error"))
    assert b.sync()["exit"] != 0 and len(b.notes()) == 1
    b.monkeypatch.setattr(b.fake, "_CommentPlaces", type(b.fake)._CommentPlaces.__get__(b.fake))
    _clean(b)
    assert len(b.notes()) == 1 and b.local[0] == HUMAN


# --- a part has no field of the card --------------------------------------------------------------------------------------

def test_a_read_of_a_part_merges_and_holds_nothing(b):
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.part["id"], title=HUMAN, description="bravo step", priority=1, state="state-todo")
    b.fake.person_comment(b.part["id"], CID, "use plan A")
    _clean(b)
    assert b.local == (AGENT, "alpha step", 75) and b.issue == (AGENT, "alpha step", 2)
    assert b.said() == [] and b.events("linear_priority_kept") == [] and b.notes() == [(THEIRS, "use plan A")]
    assert (b.part["title"], b.part["description"], b.part["priority"]) == (HUMAN, "bravo step", 1)


def test_who_edited_the_part_did_not_edit_the_card(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.person_edit(b.part["id"], who="user-other", title="bravo part")
    b.fake.person_comment_edit(_ours(b.fake, b.part)[0]["id"], "their plan")
    _clean(b)
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")
    assert b.events("edited")[-1][1] == THEIRS


@pytest.mark.parametrize("stands,title", [("agent", AGENT), ("person", HUMAN)])
def test_a_hold_is_said_on_the_cards_own_issue(b, stands, title):
    cid = _our_comment(b)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.person_comment_edit(cid, "their plan")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    (said,) = [c for c in b.fake.comments.values() if c["user"] == ME and c["body"].startswith(HOLD)]
    assert said["issue"] == b.iid
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0
    _clean(b)
    assert b.local[0] == b.issue[0] == title and b.fake.comments[cid]["body"] == "alpha comment two"


def test_all_of_it_is_certified_and_rebuilt(tmp_path, monkeypatch, b):
    cid = _our_comment(b)
    b.fake.person_comment(b.part["id"], CID, "use plan A")
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.person_comment_edit(cid, "their plan")
    _clean(b)
    b.fake.person_comment_edit(CID, "use plan B")
    _clean(b)
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, b.card)
    assert rebuilt["exit"] == 0 and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert (view["task"]["title"], len(view["comments"])) == (HUMAN, 8)


def test_only_a_persons_comment_that_is_missing_costs_a_question(b):
    b.fake.person_comment(b.iid, CID, "use plan A")
    _clean(b)
    n = len(b.fake.http)
    b.fake.person_edit(b.iid, title=HUMAN)
    _clean(b)
    assert "CommentPlaces" not in b.fake.http[n:]
    b.fake.person_edit(b.part["id"], title="bravo part")
    _clean(b)
    assert b.fake.http[n:].count("CommentPlaces") == 1
