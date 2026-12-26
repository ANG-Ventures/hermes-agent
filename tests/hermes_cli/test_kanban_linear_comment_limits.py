"""t_721ce4c3: the two limits Linear puts on one issue's comments (2,000 in all, 200 new ones a minute), and a card edited
while it is sent. Synthetic, offline, the fake provider only, with small limits so a few dozen comments meet them."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import linear_fake as lf
from tests.hermes_cli.test_kanban_linear_comment_index import _seed
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, SPLIT
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
BEFORE, HOT, AFTER = "t_00000000", "t_00000001", "t_00000002"   # a run takes the cards in this order


@pytest.fixture
def clock(monkeypatch):
    return lf.Clock.install(monkeypatch)


def _board(tmp_path, monkeypatch, counts):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT + CHECKPOINT)
    with contextlib.closing(conn):
        _seed(conn, counts, body_first="alpha")
    return fake


def _states():
    with contextlib.closing(kb.connect()) as conn:
        return {card: lo.card_state(conn, card) for card in (BEFORE, HOT, AFTER)}


def _note(card):
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", "late")


def _comments(fake, card):
    with contextlib.closing(kb.connect()) as conn:
        rid = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    return len(fake._comments_of(lt.linear_id(rid[0])))


@pytest.mark.parametrize("cap", ["LARGE_MAX_COMMENTS", "COMPACT_MAX_COMMENTS", "SPLIT_MAX_COMMENTS"])
def test_no_profile_takes_more_comments_than_an_issue_holds(cap):
    assert getattr(lo, cap) <= lo.MAX_ISSUE_COMMENTS == lf.ISSUE_COMMENTS - 100
    assert 2 * lo.NEW_COMMENTS_PER_RUN <= lf.COMMENT_RATE[0]                 # two runs in one minute


@pytest.mark.parametrize("whole_batch", [True, False])
def test_a_comment_linear_refuses_for_good_strands_no_other_card(tmp_path, monkeypatch, all_assignees_spawnable, clock,
                                                                 whole_batch):
    """People filled the issue below our own cap: the rest of the card's comments wait, and say why."""
    fake = _board(tmp_path, monkeypatch, [2, 45, 2])
    fake.issue_comments, fake.limit_fails_batch = 30, whole_batch
    for _ in range(3):
        cli("linear-sync")
        _note(BEFORE), _note(AFTER)
        clock.sleep(60)
    step = cli("linear-sync")
    states = _states()
    assert states[BEFORE] == states[AFTER] == lo.CONFIRMED, step["stdout"]
    assert _comments(fake, HOT) == 30 and step["exit"] == 3
    assert f"pending {HOT}: issue_comments_full: Linear takes no more on this card's issue; 15 comment(s)" in step["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, HOT, title="alpha card, edited")                  # nothing else of the card waits
    cli("linear-sync")
    assert "alpha card, edited" in {i["title"] for i in fake.issues.values()}


@pytest.mark.parametrize("whole_batch", [True, False])
def test_a_rate_limited_issue_holds_no_other_card_and_catches_up(tmp_path, monkeypatch, all_assignees_spawnable, clock,
                                                                 whole_batch):
    """Two busy cards in one batch, both refused: each refusal ends that card's comments, and the request that Linear
    undid is not sent again as it was."""
    monkeypatch.setattr(lo, "NEW_COMMENTS_PER_RUN", 25)
    fake = _board(tmp_path, monkeypatch, [2, 40, 40, 2])
    last = "t_00000003"
    fake.comment_rate, fake.limit_fails_batch = (20, 60.0), whole_batch
    step = cli("linear-sync")
    with contextlib.closing(kb.connect()) as conn:
        assert [lo.card_state(conn, c) for c in (BEFORE, HOT, AFTER, last)] == [
            lo.CONFIRMED, lo.PENDING, lo.PENDING, lo.CONFIRMED], step["stdout"]
    assert step["exit"] == 0 and step["stdout"].count("issue_comments_paced: ") == 2, step
    assert fake.refused_comments["rate"] == (2 if whole_batch else 10) and clock.now < 5
    monkeypatch.setattr(lo, "NEW_COMMENTS_PER_RUN", 10)                      # half the rate, as it really is
    clock.sleep(60)
    step, runs = clock.sync(cli)
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and runs <= 5, step
    assert len(fake.comments) == 84


def test_a_card_gets_so_many_new_comments_a_run_and_its_other_changes(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    fake = _board(tmp_path, monkeypatch, [2, 230, 2])
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, BEFORE, HOT)
    step = cli("linear-sync")
    assert step["exit"] == 0 and f"pending {HOT}: issue_comments_paced: 130 comment(s) go out in later runs" in step["stdout"]
    assert _comments(fake, HOT) == 100 and _states() == {BEFORE: lo.CONFIRMED, HOT: lo.PENDING, AFTER: lo.CONFIRMED}
    with contextlib.closing(kb.connect()) as conn:
        assert conn.execute("SELECT 1 FROM kanban_linear_out_confirmed WHERE kind = 'link'").fetchone()
        reserved = conn.execute("SELECT COUNT(*) FROM kanban_linear_out_sent WHERE kind = 'comment'").fetchone()[0]
    assert reserved <= 104 + lt.SPLIT_BATCH                                  # none for a comment no batch came to
    step, runs = clock.sync(cli)
    assert runs == 2 and step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert fake.refused_comments == {"cap": 0, "rate": 0} and len(fake.comments) == 234
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "comments=0" in dry["stdout"], dry


@pytest.mark.parametrize("profile", ["large", "compact", "split"])
def test_a_card_over_its_cap_enrols_or_grows_and_the_rest_stays_local(tmp_path, monkeypatch, all_assignees_spawnable, clock,
                                                                      profile):
    for cap in ("LARGE_MAX_COMMENTS", "COMPACT_MAX_COMMENTS", "SPLIT_MAX_COMMENTS"):
        monkeypatch.setattr(lo, cap, 20)
    extra = DEFERRED + SPLIT.replace("split", profile) + CHECKPOINT
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra)
    with contextlib.closing(conn):
        _seed(conn, [2, 26, 2], body_first="alpha")
    step = cli("linear-sync")
    if profile == "large":   # the other profiles hold more: refused by name, and it may grow past the cap later
        assert step["exit"] == 2 and "up to 26 comment(s) on one of them (cap 20)" in step["stderr"], step
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("DELETE FROM task_comments WHERE id IN (SELECT id FROM task_comments WHERE task_id = ? LIMIT 6)", (HOT,))
        assert cli("linear-sync")["exit"] == 0
        for _ in range(6):
            _note(HOT)
        step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert f"comments: {HOT} has 6 past the cap of 20 per card" in step["stdout"] and _comments(fake, HOT) == 20
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_gate(conn).claim_refusal(conn, HOT) is None


@pytest.mark.parametrize("whole_batch", [True, False])
def test_ids_reserved_past_what_linear_took_are_given_back(tmp_path, monkeypatch, all_assignees_spawnable, clock,
                                                           whole_batch):
    """The default board as it was rolled back: more comments of one card have an id than its issue has room for. The
    board is enrolled again with our cap: what Linear refuses stays local, and nothing waits for it."""
    fake = _board(tmp_path, monkeypatch, [2, 45, 2])
    fake.issue_comments, fake.limit_fails_batch = 30, whole_batch
    for _ in range(3):
        cli("linear-sync")
        clock.sleep(60)
    with contextlib.closing(kb.connect()) as conn:
        left = [key for kind, key, _ in lo.unconfirmed(conn, HOT) if kind == "comment"]
        assert len(left) == 15 and _comments(fake, HOT) == 30
        for key in left:
            lo._remote_id(conn, lo.cap.enrollment(conn).enrollment_id, "comment", key)
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 28)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert f"{HOT} has 15 past the cap of 28" in step["stdout"] and _states()[HOT] == lo.CONFIRMED
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0 and not [op for op, _ in fake.requests[start:] if op == "CommentCreate"]


def test_a_card_reassigned_while_it_is_sent_is_no_conflict(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    """The assignee never leaves the board; the read-back takes it from the local row, which is newer by then."""
    fake = _board(tmp_path, monkeypatch, [1, 1, 1])
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, HOT, title="alpha card, edited")
    real = fake._write_batch

    def reassign(query, v):
        fake._write_batch = real
        reply = real(query, v)
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET assignee = 'lane-b' WHERE id = ?", (HOT,))
        return reply
    fake._write_batch = reassign
    step = cli("linear-sync")
    assert _states()[HOT] != lo.CONFLICT, step["stdout"]
    assert cli("linear-sync")["exit"] == 0


def test_a_full_issue_is_said_also_on_a_card_past_its_cap(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    """People's comments took the room below our cap, and the card has more than the cap: waiting frees nothing."""
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 20)
    fake = _board(tmp_path, monkeypatch, [2, 19, 2])
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        rid = conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = 'card' AND key = ?", (HOT,)).fetchone()
    fake.issue_comments = 30
    for n in range(11):
        fake.person_comment(lt.linear_id(rid[0]), f"00000000-0000-4000-8000-{n:012x}", "a person's note")
    _note(HOT), _note(HOT)
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 3 and f"pending {HOT}: issue_comments_full: " in step["stdout"], step


def test_an_id_reserved_before_the_cap_creates_nothing_past_it(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    """As :func:`test_ids_reserved_past_what_linear_took_are_given_back`, on an issue with room left in Linear."""
    fake = _board(tmp_path, monkeypatch, [2, 20, 2])
    assert cli("linear-sync")["exit"] == 0
    _note(HOT), _note(HOT)
    with contextlib.closing(kb.connect()) as conn:
        for kind, key, _ in lo.unconfirmed(conn, HOT):
            lo._remote_id(conn, lo.cap.enrollment(conn).enrollment_id, kind, key)
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 21)                        # room for one of the two
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert _comments(fake, HOT) == 21 and f"{HOT} has 1 past the cap of 21" in step["stdout"], step


def test_a_release_keeps_the_pace_of_its_cards_comments(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    monkeypatch.setattr(lo, "NEW_COMMENTS_PER_RUN", 5)
    fake = _board(tmp_path, monkeypatch, [2, 3, 2])
    assert cli("linear-sync")["exit"] == 0
    iid = next(c["issue"] for c in fake.comments.values() if len(fake._comments_of(c["issue"])) == 3)
    fake.person_edit(iid, title="a person's title")
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, HOT, title="the agent's title")
    cli("linear-sync")
    assert _states()[HOT] == lo.CONFLICT
    for _ in range(12):
        _note(HOT)
    step = cli("linear-release", HOT, "--stands", "person")
    assert "issue_comments_paced: 7 comment(s)" in step["stdout"] and _comments(fake, HOT) == 8, step
