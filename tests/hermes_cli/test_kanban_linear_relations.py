"""t_51c4e13b: a person's 'blocked by' in Linear becomes the kanban link, or is answered and removed (offline fake)."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_quota as lq
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_relations as rel
from hermes_cli import kanban_linear_transport as lt
from hermes_cli.kanban_linear_request import QuotaPaced
from tests.hermes_cli.linear_fake import Clock, RecoveryLinear
from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
from tests.hermes_cli.test_kanban_linear_transport import PERSON, FakeLinear, _rid
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

OTHER = "user-stranger"
GONE = "It is removed again in Linear once this comment is there."


def _board(tmp_path, monkeypatch, *lines: str, fake=None) -> Board:
    fake = fake or FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    for line in ('real_text: {approved_ref: "123456789012345678"}', *lines):
        _configure(line)
    return Board(fake)


def _configure(line: str) -> None:
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"        {line}\n", encoding="utf-8")


def _sync(rc: int = 0) -> str:
    lt._MEMO.clear()            # a sync tick is a new process
    step = cli("linear-sync")
    assert step["exit"] == rc, step
    return step["stdout"]


class Board:
    def __init__(self, fake) -> None:
        self.fake = fake
        self.cards = [_id(cli("create", f"synthetic card {n}", "--assignee", "lane-a", "--json")) for n in "ab"]
        _sync()
        with contextlib.closing(kb.connect()) as conn:
            self.issues = [lt.linear_id(_rid(conn, "card", c)) for c in self.cards]

    def links(self) -> dict:
        with contextlib.closing(kb.connect()) as conn:
            return {c: dict(kb.parent_links(conn, c)) for c in self.cards if kb.parent_links(conn, c)}

    def status(self, n: int) -> str:
        with contextlib.closing(kb.connect()) as conn:
            return kb.get_task(conn, self.cards[n]).status

    def said(self, n: int) -> list:
        """The card's comments as Linear shows them."""
        return [c["body"] for c in self.fake.comments.values() if c["issue"] == self.issues[n]]

    def sql(self, sql: str, *args) -> list:
        with contextlib.closing(kb.connect()) as conn:
            return [tuple(r) for r in conn.execute(sql, args).fetchall()]


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    """Two ready cards ``a`` (0) and ``b`` (1), sent; PERSON is listed."""
    return _board(tmp_path, monkeypatch, f"person_relations: [{PERSON}]")


def test_a_listed_persons_relation_becomes_the_link_and_goes_with_it(board, monkeypatch):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    assert f"relation: {a} blocked by {b}: applied as linear:{PERSON}" in _sync()
    assert board.links() == {a: {b: "blocks"}} and board.status(0) == "todo"
    assert board.sql("SELECT actor_profile FROM task_events WHERE task_id = ? AND kind = 'linked'", a) == [
        (f"linear:{PERSON}",)]
    assert b in cli("show", a)["stdout"]
    record = next(iter(fake.issues[ia]["attachments"].values()))["metadata"]   # the link is sent as every link is
    assert b in json.dumps(record["links"]) and fake.issues[ia]["state"] == "state-todo"
    assert board.said(0) == [] and len(fake.relations) == 1

    _sync()                     # our own write moved the issue: read once more
    since = len(fake.requests)
    _sync()
    assert "CardRelations" not in [op for op, _ in fake.requests[since:]]   # idle: no request more than before

    fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    assert f"relation: {a} no longer blocked by {b}: applied as linear:{PERSON}" in _sync()
    assert board.links() == {} and board.status(0) == "ready" and board.said(0) == []
    assert board.sql("SELECT * FROM linear_in_relations") == []
    assert cli("claim", a)["exit"] == 0


def test_a_provenance_link_is_raised_and_given_back(board, monkeypatch):
    (a, b), (ia, ib) = board.cards, board.issues
    assert cli("link", b, a, "--kind", "derived-from")["exit"] == 0
    board.fake.person_blocks(ia, ib)
    _sync()
    assert board.links() == {a: {b: "blocks"}}
    board.fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {a: {b: "derived-from"}} and board.status(0) == "ready"


@pytest.mark.parametrize("cutover", ["after the removal", "before the removal"])
def test_a_relation_does_not_hide_the_release_under_it_at_the_landing_cutover(board, monkeypatch, cutover):
    """A creation hold whose after-merge edge was released with records.landing off is still released once it is on."""
    parent, blocker = board.cards[1], board.issues[1]
    with contextlib.closing(kb.connect()) as conn:
        child = kb.create_task(conn, title="held", assignee="human", initial_status="blocked", parents=[parent],
                               parents_kind="after-merge")
        assert kb.claim_task(conn, parent) and kb.complete_task(conn, parent, summary="done")
        kb.recompute_ready(conn)
        assert kb.parent_links(conn, child) == [(parent, "derived-from")]
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        issue = lt.linear_id(_rid(conn, "card", child))

    def landing_on():
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + "records: {landing: 'on'}\n", encoding="utf-8")
        assert kb.record_switch.mode("landing", fresh=True) == "on"

    board.fake.person_blocks(issue, blocker)
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.parent_links(conn, child) == [(parent, "blocks")]
    if cutover == "before the removal":
        landing_on()
    board.fake.person_unblocks(issue, blocker)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    if cutover == "after the removal":
        landing_on()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.assign_task(conn, child, "lane-a")
        kb.recompute_ready(conn)
        assert kb.parent_links(conn, child) == [(parent, "after-merge")]
        assert kb.get_task(conn, child).status == "ready"


def _circle(board):
    assert cli("link", board.cards[0], board.cards[1])["exit"] == 0


def _running(board):
    assert cli("claim", board.cards[0])["exit"] == 0


@pytest.mark.parametrize("before, person, why", [
    (_circle, {}, rel.CIRCLE), (_running, {}, rel.RUNNING), (None, {"who": OTHER}, rel.NOT_LISTED),
    (None, {"bot": "bot-1"}, rel.NOT_LISTED)], ids=["circle", "running", "not-listed", "integration"])
def test_a_relation_that_does_not_count_is_answered_once_and_removed(board, before, person, why):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    if before:
        before(board)
        _sync()
    links = board.links()
    fake.person_blocks(ia, ib, **person)
    out = _sync()
    assert f"relation: {a} blocked by {b}: not taken over: {why}" in out
    assert f"relation: {a} blocked by {b}: removed in Linear" in out
    assert fake.relations == {} and board.links() == links
    said = [f"'Blocked by KAN-2 ({b})', set in Linear, was not taken over. {why} {GONE}"]
    assert board.said(0) == said and board.said(1) == []
    _sync()
    assert board.said(0) == said and fake.ops().count("IssueRelationDelete") == 1


def test_a_relation_to_an_issue_that_is_no_card_is_answered(board):
    fake, ia = board.fake, board.issues[0]
    stranger = "11111111-1111-4111-8111-111111111111"
    fake.issues[stranger] = {**fake.issues[ia], "id": stranger, "attachments": {}, "history": [], "creator": PERSON}
    fake.person_blocks(ia, stranger)
    _sync()
    assert fake.relations == {} and board.links() == {}
    assert board.said(0) == [f"'Blocked by KAN-3', set in Linear, was not taken over. {rel.NOT_HERE} "
                             f"{GONE}"]


def test_other_relation_kinds_stay(board):
    board.fake.person_blocks(*board.issues, kind="related")
    _sync()
    assert len(board.fake.relations) == 1 and board.links() == {} and board.said(0) == []


def test_removing_the_relation_of_a_link_made_on_the_board_leaves_the_link(board, monkeypatch):
    (a, b), (ia, ib) = board.cards, board.issues
    assert cli("link", b, a)["exit"] == 0
    board.fake.person_blocks(ia, ib)
    _sync()
    board.fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {a: {b: "blocks"}}
    assert board.said(0) == [f"'Blocked by KAN-2 ({b})' was removed in Linear, but the card still waits on it. "
                             f"{rel.BOARD_LINK}"]
    _sync()
    assert len(board.said(0)) == 1


@pytest.mark.parametrize("edits, kind", [
    ([("link", "--kind", "after-merge")], "after-merge"), ([("unlink",), ("link",)], "blocks"), ([], "blocks")],
    ids=["kind", "again", "event-pruned"])
def test_a_link_written_on_the_board_since_the_import_stays(board, monkeypatch, edits, kind):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    for verb, *more in edits:
        assert (step := cli(verb, b, a, *more))["exit"] == 0, step
    if not edits:   # as ``kanban gc`` does on a closed card: who wrote the link last is not known any more
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM task_events WHERE kind = 'linked'")
    board.fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {a: {b: kind}} and rel.BOARD_LINK in board.said(0)[0]


def test_another_relation_in_the_place_of_an_answered_one_is_a_new_one(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib, who=OTHER)
    fake.lose = {"IssueRelationDelete"}   # it lands, its reply does not: the row stays
    _sync(3)
    fake.person_blocks(ia, ib)
    assert f"relation: {a} blocked by {b}: applied as linear:{PERSON}" in _sync()
    assert board.links() == {a: {b: "blocks"}} and len(fake.relations) == 1 and len(board.said(0)) == 1


def test_another_relation_in_the_place_of_a_taken_over_one_is_a_removal_and_a_new_one(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    fake.person_unblocks(ia, ib)
    fake.person_blocks(ia, ib, who=OTHER)
    out = _sync()
    assert f"relation: {a} no longer blocked by {b}: applied as linear:{PERSON}" in out
    assert f"relation: {a} blocked by {b}: not taken over: {rel.NOT_LISTED}" in out
    assert board.links() == {} and fake.relations == {} and len(board.said(0)) == 1


def test_a_removal_by_somebody_else_leaves_the_link(board, monkeypatch):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    board.fake.person_unblocks(ia, ib, who=OTHER)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {a: {b: "blocks"}} and rel.NOT_LISTED in board.said(0)[0]


def test_a_link_an_agent_removes_takes_the_relation_along(board):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    assert cli("unlink", b, a)["exit"] == 0
    _sync()
    assert board.fake.relations == {} and board.links() == {}
    assert board.said(0) == [f"The card no longer waits on KAN-2 ({b}) on the board, so 'blocked by' is removed in "
                             "Linear too, once this comment is there."]
    assert cli("claim", a)["exit"] == 0


def test_a_relation_turned_round_turns_the_link_round(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    fake.person_unblocks(ia, ib)
    fake.person_blocks(ib, ia)
    _sync()
    assert board.links() == {b: {a: "blocks"}} and len(fake.relations) == 1 and board.said(0) == board.said(1) == []


def test_a_relation_turned_round_waits_for_the_removals_history_entry(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    fake.person_blocks(ib, ia)
    fake.person_unblocks(ia, ib)
    fake.late_relations = 1
    assert f"relation: {b} blocked by {a}: waits until it is known who removed the other relation" in _sync()
    assert board.links() == {a: {b: "blocks"}} and len(fake.relations) == 1
    _sync()
    assert board.links() == {b: {a: "blocks"}} and len(fake.relations) == 1 and board.said(0) == board.said(1) == []


def test_a_new_relation_that_waits_still_has_the_old_link_read(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    _sync()
    fake.person_blocks(ib, ia)
    fake.late_relations = 2     # both reads of the next run
    assert "who did it is not visible yet (run 1 of 5)" in _sync()
    fake.late_relations = 0
    fake.person_unblocks(ia, ib)
    _sync()
    assert board.links() == {b: {a: "blocks"}} and len(fake.relations) == 1 and board.said(0) == board.said(1) == []


def test_the_first_card_of_a_chain_can_be_made_the_last(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    board.cards.append(c := _id(cli("create", "synthetic card c", "--assignee", "lane-a", "--json")))
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        ic = lt.linear_id(_rid(conn, "card", c))
    fake.person_blocks(ib, ia)
    fake.person_blocks(ic, ib)
    _sync()
    assert board.links() == {b: {a: "blocks"}, c: {b: "blocks"}}
    _sync()                     # our own writes moved the issues: from here on only the one a person changes is read
    fake.person_unblocks(ib, ia)
    fake.person_blocks(ia, ic)
    _sync()
    assert board.links() == {c: {b: "blocks"}, a: {c: "blocks"}} and len(fake.relations) == 2


def test_a_chain_turned_round_across_two_batches_is_turned_round(board, monkeypatch):
    """The first batch has only the chain's end: each card read above it has a new blocker of its own."""
    fake = board.fake
    _third_card(board)
    board.cards.sort()          # the order they are read in
    with contextlib.closing(kb.connect()) as conn:
        x, y, z = [lt.linear_id(_rid(conn, "card", c)) for c in board.cards]
    fake.person_blocks(z, y)
    fake.person_blocks(y, x)
    _sync()
    a, b, c = board.cards
    assert board.links() == {c: {b: "blocks"}, b: {a: "blocks"}}
    monkeypatch.setattr(rel, "RELATIONS_BATCH", 1)
    fake.person_unblocks(z, y)
    fake.person_unblocks(y, x)
    fake.person_blocks(x, y)
    fake.person_blocks(y, z)
    assert "circle" not in _sync()
    assert board.links() == {a: {b: "blocks"}, b: {c: "blocks"}} and len(fake.relations) == 2
    assert "IssueRelationDelete" not in fake.ops()


def test_a_history_entry_that_comes_late_is_waited_for(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    fake.late_relations = 2
    assert "who did it is not visible yet (run 1 of 5)" in _sync() and board.links() == {}
    _sync()
    assert "applied" in _sync() and board.links() == {a: {b: "blocks"}} and board.said(0) == []


def test_a_relation_nobody_is_seen_to_have_set_stays_and_stops_the_claim(board, monkeypatch):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    fake.late_relations = 99
    for _ in range(rel.LOOKS - 1):
        _sync()
        assert board.said(0) == []
    for _ in range(2):          # said once
        _sync()
        assert len(board.said(0)) == 1 and rel.UNSEEN in board.said(0)[0]
    assert len(fake.relations) == 1 and board.links() == {}
    assert cli("claim", a)["exit"] == 1 and f"in Linear it is blocked by {b}" in cli("show", a)["stdout"]
    fake.late_relations = 0
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()                     # seen after all
    assert board.links() == {a: {b: "blocks"}} and len(board.said(0)) == 1


def test_an_entry_of_an_earlier_relation_says_nothing_about_this_one(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib, who=OTHER)
    _sync()                     # answered and removed
    rows = len(fake.relation_log)
    fake.person_blocks(ia, ib)
    fake.relation_log[rows - 1:rows - 1] = [fake.relation_log.pop(rows - 1)]   # our own removal's entry is there
    hidden = [fake.relation_log.pop(), fake.relation_log.pop()]   # neither that nor the new relation's is visible yet
    assert "who did it is not visible yet (run 1 of 5)" in _sync()
    assert len(fake.relations) == 1 and board.links() == {} and len(board.said(0)) == 1
    fake.relation_log += reversed(hidden)
    _sync()
    assert len(fake.relations) == 1 and board.links() == {a: {b: "blocks"}} and len(board.said(0)) == 1


def test_a_strangers_relation_is_not_taken_over_by_a_listed_persons_earlier_entry(board, monkeypatch):
    fake, (ia, ib) = board.fake, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {}
    fake.person_blocks(ia, ib, who=OTHER)
    hidden = [fake.relation_log.pop(), fake.relation_log.pop()]   # what is left ends with the listed person's own "added"
    _sync()
    assert board.links() == {} and len(fake.relations) == 1 and board.said(0) == []
    fake.relation_log += reversed(hidden)
    _sync()
    assert board.links() == {} and fake.relations == {} and rel.NOT_LISTED in board.said(0)[0]


def test_a_removal_whose_reply_is_lost_is_repeated_without_a_second_comment(board):
    fake, (ia, ib) = board.fake, board.issues
    fake.person_blocks(ia, ib, who=OTHER)
    fake.lose = {"IssueRelationDelete"}
    assert "relations: failed: LinearError" in _sync(3)
    _sync()
    assert fake.relations == {} and len(board.said(0)) == 1
    assert board.sql("SELECT * FROM linear_in_relations") == []


def test_a_run_killed_right_after_the_link_keeps_what_the_pair_had_before(board, monkeypatch):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    real = rel._save

    def killed(conn, row):
        if row.linked:
            raise KeyboardInterrupt
        real(conn, row)
    monkeypatch.setattr(rel, "_save", killed)
    with pytest.raises(KeyboardInterrupt):
        _sync()
    assert board.links() == {a: {b: "blocks"}}
    monkeypatch.setattr(rel, "_save", real)
    _sync()
    assert board.sql("SELECT was, linked FROM linear_in_relations") == [("", 1)]


def test_a_blocker_done_and_then_archived_does_not_stop_the_claim(board):
    """Archived is a canceled state in Linear, which by itself does not release what it blocks."""
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    for verb in (("complete", b, "--summary", "synthetic"), ("archive", b)):
        assert (step := cli(*verb))["exit"] == 0, step
        _sync()
    assert board.fake.issues[ib]["state"] == "state-archived" and board.links() == {a: {b: "blocks"}}
    assert (step := cli("claim", a))["exit"] == 0, step


def test_a_blocker_archived_with_its_children_let_go_does_not_stop_the_claim(board):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    assert (step := cli("archive", b, "--release-children"))["exit"] == 0, step
    _sync()
    assert board.links() == {a: {b: "blocks"}} and len(board.fake.relations) == 1   # both sides keep it
    cfg = kb.kanban_home() / "config.yaml"
    with_key = cfg.read_text(encoding="utf-8")
    cfg.write_text(with_key.replace(f"person_relations: [{PERSON}]", ""), encoding="utf-8")
    step = cli("claim", a)      # without the key a claim is judged as on a board that never had it
    assert step["exit"] == 1 and "linear_native_blocked" in step["stderr"], step
    cfg.write_text(with_key, encoding="utf-8")
    fake, taken_over = board.fake, dict(board.fake.relations)
    fake.person_unblocks(ia, ib)
    fake.person_blocks(ia, ib, who=OTHER)   # another relation, which no sync has judged yet
    assert cli("claim", a)["exit"] == 1
    fake.relations = taken_over
    assert (step := cli("claim", a))["exit"] == 0, step


def test_a_blocker_archived_here_and_reopened_in_linear_stops_the_claim(board):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    _sync()
    for verb in (("complete", b, "--summary", "synthetic"), ("archive", b)):
        assert (step := cli(*verb))["exit"] == 0, step
    _sync()
    board.fake.person_edit(ib, state="state-ready")
    step = cli("claim", a)      # before the next sync
    assert step["exit"] == 1 and "linear_native_blocked" in step["stderr"], step
    assert f"in Linear it is blocked by {b}" in cli("show", a)["stdout"]


@pytest.mark.parametrize("lost", ["no reply", "quota"])
def test_a_page_read_before_the_poll_fails_still_has_its_relations_read(board, monkeypatch, lost):
    """The cursor step of a page is kept when a later page fails, and the poll never delivers that page again."""
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    _sync()                     # our own writes are read: nothing is due
    fake.person_blocks(ia, ib)
    fake.person_edit(ib, priority=1)   # newer: the block is on the first page, this on the second
    monkeypatch.setattr(lt, "PAGE", 1)
    page, pages = lt.LinearTransport.list_issues, []

    def second_fails(self, cursor):
        pages.append(cursor)
        if len(pages) == 2:
            raise lt.LinearError("Issues: read failed") if lost == "no reply" else QuotaPaced(0.0, self.quota)
        return page(self, cursor)
    monkeypatch.setattr(lt.LinearTransport, "list_issues", second_fails)
    _sync(3 if lost == "no reply" else 0)
    assert board.links() == {} and len(pages) == 2
    _sync()
    assert board.links() == {a: {b: "blocks"}}


@pytest.mark.parametrize("before, again", [
    ((), [("link", "--kind", "blocks")]), ((), [("link", "--kind", "after-merge")]), ((), [("unlink",), ("link",)]),
    (("--kind", "derived-from"), [("link", "--kind", "blocks")]), (("--kind", "derived-from"), [("unlink",)])],
    ids=["same-kind", "other-kind", "again", "restore", "restore-unlinked"])
def test_a_board_write_between_the_judgement_and_the_removal_stays(board, monkeypatch, before, again):
    (a, b), (ia, ib) = board.cards, board.issues
    if before:
        assert cli("link", b, a, *before)["exit"] == 0
    board.fake.person_blocks(ia, ib)
    _sync()
    _sync()
    board.fake.person_unblocks(ia, ib)
    real, wrote = rel._boards_own, []

    def judged(conn, row):
        """Another connection commits right after the check."""
        own = real(conn, row)
        if not wrote:
            for verb, *more in again:
                assert (step := cli(verb, b, a, *more))["exit"] == 0, step
            wrote.append(board.links())
        return own
    monkeypatch.setattr(rel, "_boards_own", judged)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert wrote and board.links() == wrote[0]
    assert len(board.said(0)) == bool(wrote[0]) and all(rel.BOARD_LINK in c for c in board.said(0))


def test_a_board_write_between_the_judgement_and_the_import_is_the_boards_own(board, monkeypatch):
    (a, b), (ia, ib) = board.cards, board.issues
    board.fake.person_blocks(ia, ib)
    real, wrote = kb.link_tasks, []

    def link(conn, parent, child, **kw):
        if not wrote:
            wrote.append(1)
            with contextlib.closing(kb.connect()) as other:
                real(other, parent, child)
        return real(conn, parent, child, **kw)
    monkeypatch.setattr(kb, "link_tasks", link)
    _sync()
    board.fake.person_unblocks(ia, ib)
    monkeypatch.setattr(rel, "RECHECK", 0)
    _sync()
    assert board.links() == {a: {b: "blocks"}} and rel.BOARD_LINK in board.said(0)[0]


def test_a_relation_stays_until_linear_holds_the_comment_on_it(board, monkeypatch):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    assert cli("comment", a, "synthetic")["exit"] == 0
    _sync()
    monkeypatch.setattr(lo, "LARGE_MAX_COMMENTS", 1)   # the card is at its cap: later comments stay on the board
    fake.person_blocks(ia, ib, who=OTHER)
    for _ in range(2):
        assert f"relation: {a} blocked by {b}: stays in Linear, and stops claims" in _sync()
    assert len(fake.relations) == 1 and "IssueRelationDelete" not in fake.ops() and len(board.said(0)) == 1
    assert rel.NOT_LISTED in cli("show", a)["stdout"]
    for verb in (("complete", b, "--summary", "synthetic"), ("archive", b)):
        assert (step := cli(*verb))["exit"] == 0, step
        _sync()
    assert cli("claim", a)["exit"] == 1   # never taken over: an archived blocker does not release it either
    monkeypatch.setattr(lo, "LARGE_MAX_COMMENTS", 1492)
    _sync()
    assert fake.relations == {} and len(board.said(0)) == 2
    assert cli("claim", a)["exit"] == 0


def test_a_comment_linear_refuses_keeps_the_relation(board):
    fake, (ia, ib) = board.fake, board.issues
    fake.person_blocks(ia, ib, who=OTHER)
    fake.issue_comments, limit = 0, fake.issue_comments
    assert "stays in Linear, and stops claims" in _sync(3)
    assert len(fake.relations) == 1 and board.said(0) == []
    fake.issue_comments = limit
    _sync()
    assert fake.relations == {} and len(board.said(0)) == 1


def _before(monkeypatch, step: str, do) -> None:
    """``do`` runs once, right before linear-sync's next ``settle`` or ``remove``."""
    real, todo = getattr(rel, step), [do]

    def wrapped(*args, **kw):
        if todo:
            todo.pop()()
        return real(*args, **kw)
    monkeypatch.setattr(rel, step, wrapped)


def _strangers(board, count: int) -> None:
    """Card 0 is blocked by ``count`` issues that are no cards: each is answered and removed."""
    fake, ia = board.fake, board.issues[0]
    for n in range(count):
        iid = f"11111111-1111-4111-8111-{n:012d}"
        fake.issues[iid] = {**fake.issues[ia], "id": iid, "attachments": {}, "history": [], "creator": PERSON}
        fake.person_blocks(ia, iid)


def _third_card(board) -> tuple:
    board.cards.append(card := _id(cli("create", "synthetic card c", "--assignee", "lane-a", "--json")))
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        return card, lt.linear_id(_rid(conn, "card", card))


def test_removals_leave_the_quota_reserve(board, monkeypatch):
    clock, fake = Clock.install(monkeypatch), board.fake
    fake.quota = []
    _strangers(board, 12)
    _before(monkeypatch, "remove", lambda: fake.drain(512))   # the reserve is 500 of 5000, and 10 for the batch
    out = _sync()
    assert "quota paused until " in out and fake.left() >= 500
    assert 0 < fake.ops().count("IssueRelationDelete") < 12 and len(board.said(0)) == 12
    clock.sleep(600)
    assert "quota paused until " not in _sync()
    assert fake.relations == {} and len(board.said(0)) == 12


def test_reads_leave_the_quota_reserve_and_what_was_read_is_done(board, monkeypatch):
    clock, fake, (a, b), (ia, ib) = Clock.install(monkeypatch), board.fake, board.cards, board.issues
    fake.quota = []
    c, ic = _third_card(board)
    _sync()
    monkeypatch.setattr(rel, "RELATIONS_BATCH", 1)
    fake.person_blocks(ia, ic)
    fake.person_blocks(ib, ic)
    _before(monkeypatch, "settle", lambda: fake.drain(510))
    since = len(fake.requests)
    assert "quota paused until " in _sync()
    assert [op for op, _ in fake.requests[since:]].count("CardRelations") == 1 and len(board.links()) == 1
    clock.sleep(600)
    _sync()
    assert board.links() == {a: {c: "blocks"}, b: {c: "blocks"}}


def test_why_the_flush_stopped_is_still_said_after_a_removal(board, monkeypatch):
    clock, fake, (ia, ib) = Clock.install(monkeypatch), board.fake, board.issues
    fake.quota = []
    fake.person_blocks(ia, ib, who=OTHER)
    with monkeypatch.context() as m:
        m.setattr(rel, "delete_relation", lambda *_: False)
        _sync(3)                # answered, and its removal is still due
    with contextlib.closing(kb.connect()) as conn:   # not through the verb, which would send it
        kb.add_comment(conn, board.cards[1], "lane-a", "synthetic")
    real = lo.flush_cards

    def paused(conn, cards, tr, **kw):
        tr.quota.file.change(remaining=400, read_at=lq.now())
        out = real(conn, cards, tr, **kw)
        clock.sleep(600)        # enough is left again when the removal asks
        return out
    monkeypatch.setattr(lo, "flush_cards", paused)
    assert "quota paused until " in _sync() and fake.relations == {}


def _unreadable(monkeypatch, fake, iid: str, error: bool = False) -> None:
    """A blocker the app may not see: the relation is there, its issue is null. ``error``: as Linear's schema has it, where
    that issue is never null: the error leaves no data at all, and names no issue by its id."""
    real = fake._CardRelations

    def answer(v):
        data, err = real(v)
        if error and iid in v["issues"]:
            return None, {"message": "Entity not found: Issue", "path": [
                "issues", "nodes", v["issues"].index(iid), "inverseRelations", "nodes", 0, "issue"]}
        for node in data["issues"]["nodes"]:
            if node["id"] == iid:
                node["inverseRelations"]["nodes"].append(
                    {"id": "relation-x", "type": "blocks", "createdAt": fake._now(), "issue": None})
        return data, err
    monkeypatch.setattr(fake, "_CardRelations", answer)


@pytest.mark.parametrize("error", [False, True])
def test_an_issue_that_does_not_read_holds_no_other_card(board, monkeypatch, error):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    c, ic = _third_card(board)
    fake.person_blocks(ia, ic)
    fake.person_blocks(ib, ic)
    with monkeypatch.context() as m:
        _unreadable(m, fake, ia, error)
        for _ in range(2):
            out = _sync()       # a failed run would hold the checkpoint of the whole board
            assert out.count("does not read") == 1 and f"relation: {a}: skipped" in out
            assert board.links() == {b: {c: "blocks"}} and len(fake.relations) == 2
    _sync()
    assert board.links() == {a: {c: "blocks"}, b: {c: "blocks"}}


def test_an_answer_that_is_an_error_as_a_whole_fails_the_run(board, monkeypatch):
    fake, (ia, ib) = board.fake, board.issues
    fake.person_blocks(ia, ib)
    with monkeypatch.context() as m:
        m.setattr(fake, "_CardRelations", lambda v: (None, {"message": "Internal server error"}))
        assert "relations: failed: LinearError" in _sync(3) and board.links() == {}
    _sync()
    assert board.links()


def test_an_answered_relation_whose_issue_does_not_read_is_not_answered_again(board, monkeypatch):
    fake, (ia, ib) = board.fake, board.issues
    fake.person_blocks(ia, ib, who=OTHER)
    with monkeypatch.context() as m:
        _before(m, "remove", lambda: _unreadable(m, fake, ia))
        assert "does not read" in _sync() and len(fake.relations) == 1
    _sync()
    assert fake.relations == {} and len(board.said(0)) == 1


def test_a_relation_turned_round_waits_while_the_old_one_does_not_read(board, monkeypatch):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    _sync()
    fake.person_unblocks(ia, ib)
    fake.person_blocks(ib, ia)
    with monkeypatch.context() as m:
        _unreadable(m, fake, ia)
        _sync()
    assert board.links() == {a: {b: "blocks"}} and len(fake.relations) == 1 and board.said(1) == []
    _sync()
    assert board.links() == {b: {a: "blocks"}} and len(fake.relations) == 1 and board.said(1) == []


def _holds(monkeypatch, fake, entered=lambda n: None) -> list:
    """The relation requests of each hold of the board sync lock, in order."""
    real, holds = lo.board_sync_lock, []

    @contextlib.contextmanager
    def lock(conn, **kw):
        entered(len(holds))
        with real(conn, **kw):
            since = len(fake.http)
            try:
                yield
            finally:
                holds.append([op for op in fake.http[since:] if op in ("CardRelations", "IssueRelationDelete")])
    monkeypatch.setattr(lo, "board_sync_lock", lock)
    return holds


def test_the_sync_lock_is_released_between_batches_and_removals(board, monkeypatch):
    fake, (ia, ib) = board.fake, board.issues
    monkeypatch.setattr(rel, "RELATIONS_BATCH", 1)
    fake.person_blocks(ib, ia, who=OTHER)
    _strangers(board, 2)
    holds = _holds(monkeypatch, fake)
    _sync()
    assert fake.relations == {}
    assert sum(h.count("IssueRelationDelete") for h in holds) == 3
    # a second read: the cards the new blocker itself waits on, whose old link goes first
    assert all(h.count("CardRelations") <= 2 and h.count("IssueRelationDelete") <= 1 for h in holds)
    assert sum(bool(h) for h in holds) >= 5   # two batches read, three removals


def test_a_board_unenrolled_between_two_batches_ends_the_run(board, monkeypatch):
    fake, (ia, ib) = board.fake, board.issues
    _, ic = _third_card(board)
    _sync()
    monkeypatch.setattr(rel, "RELATIONS_BATCH", 1)
    fake.person_blocks(ia, ic)
    fake.person_blocks(ib, ic)
    real = cap.enrollment
    holds = _holds(monkeypatch, fake, lambda n: holds and holds[-1] and monkeypatch.setattr(
        cap, "enrollment", lambda conn: dataclasses.replace(real(conn), enrollment_id="0" * 32)))
    settle = rel.settle

    def only_settle(*args, **kw):
        got = settle(*args, **kw)
        monkeypatch.setattr(cap, "enrollment", real)
        return got
    monkeypatch.setattr(rel, "settle", only_settle)
    _sync()
    assert sum(map(len, holds)) == 1 and len(board.links()) == 1


def test_a_dry_run_says_it_and_does_nothing(board):
    fake, (a, b), (ia, ib) = board.fake, board.cards, board.issues
    fake.person_blocks(ia, ib)
    step = cli("linear-sync", "--dry-run")
    assert f"relation: {a} blocked by {b}: would be applied as linear:{PERSON}; not applied" in step["stdout"], step
    assert board.links() == {} and len(fake.relations) == 1
    assert "applied" in _sync()


def test_the_checkpoint_confirms_after_an_import(tmp_path, monkeypatch, all_assignees_spawnable):
    board = _board(tmp_path, monkeypatch, f"person_relations: [{PERSON}]", fake=RecoveryLinear())
    _configure("recovery_checkpoint: true")
    assert (step := cli("linear-sync", "--checkpoint-bootstrap"))["exit"] == 0, step
    board.fake.person_blocks(*board.issues)
    assert "checkpoint: confirmed" in _sync() and board.links()


@pytest.mark.parametrize("value", ["user-person", "[1]", "{}"])
def test_a_malformed_list_is_refused(board, value):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(f"[{PERSON}]", value), encoding="utf-8")
    since = len(board.fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "person_relations must be a list of Linear user ids" in step["stderr"]
    assert len(board.fake.requests) == since


def test_a_board_without_real_text_cannot_have_the_key(board):
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    cfg.write_text(text.replace('real_text: {approved_ref: "123456789012345678"}', ""), encoding="utf-8")
    board.fake.person_blocks(*board.issues, who=OTHER)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "person_relations requires an approved real_text" in step["stderr"], step
    assert len(board.fake.relations) == 1


def test_without_the_key_nothing_is_read_and_a_refused_claim_says_what_it_said_before(
        tmp_path, monkeypatch, all_assignees_spawnable):
    board = _board(tmp_path, monkeypatch)
    fake, a, (ia, ib) = board.fake, board.cards[0], board.issues
    fake.person_blocks(ia, ib)
    _sync()
    assert board.links() == {} and len(fake.relations) == 1 and board.status(0) == "ready"
    assert not {"CardRelations", "IssueRelationDelete"} & set(fake.ops())
    assert board.sql("SELECT 1 FROM sqlite_master WHERE name = 'linear_in_relations'") == []
    step = cli("claim", a)
    assert step["exit"] == 1 and "linear_native_blocked" in step["stderr"], step
    assert board.sql("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected'", a) == [
        ('{"reason": "linear_native_blocked", "status_after": "ready"}',)]
    assert "in Linear it is blocked by" not in cli("show", a)["stdout"]


def test_a_claim_refused_by_a_new_relation_has_it_read_by_the_next_sync(board):
    """The poll delivers a revision once; a run that lost it is not the end of it."""
    (a, b), (ia, ib) = board.cards, board.issues
    _sync()
    board.fake.person_blocks(ia, ib)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # as if an earlier run had read this revision
        conn.execute("UPDATE linear_in_watermarks SET updated_at = '9999' WHERE field = ?", (li.RELATIONS,))
    _sync()
    assert board.links() == {}
    assert cli("claim", a)["exit"] == 1
    _sync()
    assert board.links() == {a: {b: "blocks"}}
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, a) == lo.CONFIRMED
