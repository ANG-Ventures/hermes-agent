"""Linear backend B1 (t_cc0d1c60): a flush of N pending revisions costs O(N / batch) requests, each revision still
decided and confirmed on its own.

Offline: W1's recorded GraphQL fake (``FakeLinear``), which runs a ``WriteBatch`` request alias by alias and answers
``ReadBatch`` by id. Synthetic text, file-backed boards under ``tmp_path``; no network, no credentials.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, TEAM, _rid, _transport, board  # noqa: F401


@pytest.fixture(autouse=True)
def _no_lag(monkeypatch):
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0, 0.0))


def _cards(conn, n: int, comments: int = 0) -> list:
    cards = [kb.create_task(conn, title=f"alpha card {i}", body="synthetic fixture note") for i in range(n)]
    for c in cards:
        for j in range(comments):
            kb.add_comment(conn, c, "lane-a", f"synthetic comment {j}")
    return cards


def test_100_pending_comments_on_10_cards_use_five_requests_per_batch(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    cards = _cards(board, 10)
    assert {o.status for o in lo.flush_cards(board, cards, tr).values()} == {lo.CONFIRMED}
    for c in cards:
        for j in range(10):
            kb.add_comment(board, c, "lane-a", f"synthetic comment {j}")
    start = len(fake.http)
    out = lo.flush_cards(board, cards, tr)
    http = fake.http[start:]
    assert {o.status for o in out.values()} == {lo.CONFIRMED}
    assert len(fake.comments) == 100
    # Each 25 rows: pre-read, create, verify bodies, publish index, verify index.
    assert http == ["ReadBatch", "WriteBatch", "ReadBatch", "WriteBatch", "ReadBatch"] * 4, http
    assert all(lo.card_state(board, c) == lo.CONFIRMED for c in cards)


def test_a_card_and_its_comments_publish_index_after_provider_readback(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    (card,) = _cards(board, 1, comments=3)
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    ops = [op for op, _ in fake.requests if op in ("IssueCreate", "CommentCreate", "AttachmentCreate")]
    assert ops == ["IssueCreate", "CommentCreate", "CommentCreate", "CommentCreate",
                   "AttachmentCreate", "AttachmentCreate"], ops
    records = [v["input"]["metadata"] for op, v in fake.requests if op == "AttachmentCreate"]
    assert records[0]["comments"] == {} and len(records[1]["comments"]) == 3
    meta = next(iter(fake.issues[_rid(board, "card", card)]["attachments"].values()))["metadata"]
    assert len(meta["comments"]) == 3 and meta["card"]["title"] == "alpha card 0"
    assert fake.http == ["Viewer", "ReadBatch", "Team", "WriteBatch", "ReadBatch", "WriteBatch", "ReadBatch"], fake.http


@pytest.mark.parametrize("mode", ["each", "abort", "atomic"])
def test_one_failing_alias_leaves_only_its_revision_pending(board, mode):
    """Each alias's outcome maps back to its own revision: the others confirm. ``abort``: a server that stops the
    request at the failed alias; ``atomic``: one that applies none of it (live Linear answered a batch with one
    failed alias with ``data: {}`` and none of its three comments landed, 2026-12-17). The revisions that failed
    only because of another one's alias are taken once more in the same flush."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    cards = _cards(board, 4)
    assert {o.status for o in lo.flush_cards(board, cards, tr).values()} == {lo.CONFIRMED}
    for c in cards:
        kb.add_comment(board, c, "lane-a", "synthetic comment one")
    fake.abort_after_error, fake.atomic = mode == "abort", mode == "atomic"
    fake.fail_alias["CommentCreate"] = "internal error on this one"   # the first comment of the batch fails
    out = lo.flush_cards(board, cards, tr)
    assert out[cards[0]].status == lo.PENDING and "CommentCreate not applied" in out[cards[0]].reason, out
    assert [out[c].status for c in cards[1:]] == [lo.CONFIRMED] * 3, out
    assert len(fake.comments) == 3
    assert lo.card_state(board, cards[0]) == lo.PENDING
    assert lo.Gate(tr).claim_refusal(board, cards[0]) == lo.REFUSE_PENDING   # not claimable before its read-back
    assert lo.flush_cards(board, cards, tr)[cards[0]].status == lo.CONFIRMED  # the next flush sends only that one
    assert len(fake.comments) == 4
    assert [op for op, _ in fake.requests].count("CommentCreate") == {"each": 5, "abort": 5, "atomic": 8}[mode]


@pytest.mark.parametrize("applied", [True, False])
def test_a_request_that_fails_whole_is_retried_and_creates_each_object_once(board, applied):
    """No reply to the batch's mutation request (``applied``: it ran, the reply was lost; else it never arrived):
    every revision stays pending; the retry sends under the same reserved ids and each object exists once."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    cards = _cards(board, 3, comments=2)
    if applied:
        fake.lose.add("WriteBatch")
    else:
        real = fake._write_batch

        def dropped(query, v):
            fake._write_batch = real
            raise TimeoutError("synthetic: never arrived")
        fake._write_batch = dropped
    first = lo.flush_cards(board, cards, tr)
    if applied:   # the read-back sees what the lost reply did: confirmed now, as a single send's read-back would
        assert {o.status for o in first.values()} == {lo.CONFIRMED}, first
    else:
        assert {o.status for o in first.values()} == {lo.PENDING}, first
        assert all(lo.card_state(board, c) == lo.PENDING for c in cards)
    second = lo.flush_cards(board, cards, tr)
    assert {o.status for o in second.values()} == {lo.CONFIRMED}, second
    assert len(fake.issues) == 3 and len(fake.comments) == 6
    created = [v["input"]["id"] for op, v in fake.requests if op in ("IssueCreate", "CommentCreate")]
    assert len(created) == 9, created          # 3 issues + 6 comments, each sent once: the retry reads, never resends
    assert sorted(set(created)) == sorted(set(fake.issues) | set(fake.comments))


def test_a_person_edit_inside_a_batch_is_held_and_nothing_of_that_card_is_sent(board):
    """W5's collision repro inside one batch: the person-edit check of each revision runs before its mutation is
    queued; the held card's later revisions in the same batch are not sent, the other cards go."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a, b = _cards(board, 2)
    assert {o.status for o in lo.flush_cards(board, [a, b], tr).values()} == {lo.CONFIRMED}
    ia = _rid(board, "card", a)
    fake.person_edit(ia, description="synthetic person text")
    kb.edit_task(board, a, body="synthetic record green")
    kb.add_comment(board, a, "lane-a", "synthetic comment after the edit")
    kb.edit_task(board, b, title="bravo card two")
    n = len(fake.requests)
    out = lo.flush_cards(board, [a, b], tr)
    assert out[a] == lo.Outcome(lo.CONFLICT, "person_edit", 0, 0) and out[b].status == lo.CONFIRMED, out
    sent = [(op, v) for op, v in fake.requests[n:] if op in ("IssueUpdate", "CommentCreate", "AttachmentCreate")]
    assert all(v.get("id") != ia and v.get("input", {}).get("issueId") != ia for _, v in sent), sent
    assert fake.issues[ia]["description"] == "synthetic person text" and not fake.comments
    assert lo.card_state(board, a) == lo.CONFLICT and lo.Gate(tr).claim_refusal(board, a) == lo.REFUSE_CONFLICT


def test_a_link_is_sent_once_and_settles_both_its_cards(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    p, c = _cards(board, 2)
    assert {o.status for o in lo.flush_cards(board, [p, c], tr).values()} == {lo.CONFIRMED}
    kb.link_tasks(board, p, c, kind="derived-from")   # not gating: the link is the one new key of both cards
    n = len(fake.requests)
    out = lo.flush_cards(board, [p, c], tr)
    assert {o.status for o in out.values()} == {lo.CONFIRMED}, out
    assert [op for op, _ in fake.requests[n:]].count("AttachmentCreate") == 1


@pytest.mark.parametrize("child_first", [False, True])
def test_a_held_parent_inside_a_batch_stops_its_gating_child(board, child_first):
    """Prism b3102ccb0113: the child's update queued BEFORE its parent's pre-read finds the person edit is not sent
    either: every queued revision is checked against the holds once more before the batch goes out."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    p, c = _cards(board, 2)
    kb.link_tasks(board, p, c)
    assert {o.status for o in lo.flush_cards(board, [p, c], tr).values()} == {lo.CONFIRMED}
    fake.person_edit(_rid(board, "card", p), description="synthetic person text")
    kb.edit_task(board, p, body="synthetic record green")
    kb.edit_task(board, c, title="bravo card two")
    n = len(fake.requests)
    out = lo.flush_cards(board, [c, p] if child_first else [p, c], tr)
    assert out[p].status == lo.CONFLICT and out[c] == lo.Outcome(lo.CONFLICT, lo.REFUSE_PARENT_CONFLICT, 0, 0), out
    assert not [op for op, _ in fake.requests[n:] if op in ("IssueUpdate", "AttachmentCreate")]


@pytest.mark.parametrize("mode", ["abort", "atomic"])
def test_a_rolled_back_update_of_another_card_is_retried_not_held(board, mode):
    """Prism 2b260f6c82ee / 11467279b0c3 / 8beba5d1bb67: a reply that names only A's failed alias also left B's update
    unapplied (atomic: nothing applied; abort: nothing after the failed alias). B reads back unchanged: that is an
    unapplied write, retried in the same flush, never a readback_mismatch conflict."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a, b = _cards(board, 2)
    assert {o.status for o in lo.flush_cards(board, [a, b], tr).values()} == {lo.CONFIRMED}
    kb.add_comment(board, a, "lane-a", "synthetic comment one")
    kb.edit_task(board, b, title="bravo card two")
    fake.abort_after_error, fake.atomic = mode == "abort", mode == "atomic"
    fake.fail_alias["CommentCreate"] = "internal error on this one"
    out = lo.flush_cards(board, [a, b], tr)
    assert out[b].status == lo.CONFIRMED and lo.conflict_hold(board, b) is None, out
    assert fake.issues[_rid(board, "card", b)]["title"] == "bravo card two"
    assert out[a].status == lo.PENDING and "CommentCreate not applied" in out[a].reason, out
    assert lo.flush_cards(board, [a, b], tr)[a].status == lo.CONFIRMED


class _Always(dict):
    """``fail_alias`` whose entry fails every attempt (a persistent validation error), not only the next one."""

    def pop(self, key, *default):
        return self[key]


def test_a_rejected_comment_is_not_resent_with_the_create_it_rolled_back(board):
    """Prism a1d46460fda0: a new card's comment that Linear rejects every time rolls back the card's create in the
    same atomic batch. The same-flush retry sends the create without that comment: the issue exists, only the
    rejected comment stays pending."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    (card,) = _cards(board, 1, comments=1)
    fake.atomic = True
    fake.fail_alias = _Always(CommentCreate="validation error: synthetic")
    out = lo.flush_cards(board, [card], tr)
    assert _rid(board, "card", card) in fake.issues and not fake.comments, (out, fake.http)
    assert out[card].status == lo.PENDING and "CommentCreate not applied" in out[card].reason, out
    assert [op for op, _ in fake.requests].count("CommentCreate") == 1   # the retry did not carry it again
    assert lo.card_state(board, card) == lo.PENDING


def test_a_request_level_error_leaves_unapplied_updates_pending_not_held(board):
    """Prism 2b260f6c82ee (round 2): Linear rejects the whole WriteBatch document (an error with no alias path, no
    write applied). The unchanged read-back is an unapplied write: pending and retried, never a readback_mismatch."""
    import json
    fake = FakeLinear()
    tr = _transport(board, fake)
    (card,) = _cards(board, 1)
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    kb.edit_task(board, card, title="bravo card two")
    real = fake._write_batch
    fake._write_batch = lambda q, v: (200, {}, json.dumps(
        {"data": None, "errors": [{"message": "Document validation failed"}]}).encode())
    out = lo.flush_cards(board, [card], tr)
    assert out[card].status == lo.PENDING and lo.conflict_hold(board, card) is None, out
    fake._write_batch = real
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    assert fake.issues[_rid(board, "card", card)]["title"] == "bravo card two"


def test_an_older_rejected_comment_does_not_stop_a_later_edit_of_its_card(board):
    """Prism a1d46460fda0 (round 2): a comment Linear rejects every time, then a title edit of the same synced card,
    in one atomic batch. The rejection rolls the edit back; the same-flush retry sends the edit without the comment."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    (card,) = _cards(board, 1)
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    kb.add_comment(board, card, "lane-a", "synthetic comment one")
    kb.edit_task(board, card, title="bravo card two")
    fake.atomic = True
    fake.fail_alias = _Always(CommentCreate="validation error: synthetic")
    out = lo.flush_cards(board, [card], tr)
    assert fake.issues[_rid(board, "card", card)]["title"] == "bravo card two", out
    assert out[card].status == lo.PENDING and "CommentCreate not applied" in out[card].reason, out
    assert lo.conflict_hold(board, card) is None


def test_a_rolled_back_edit_retries_in_its_own_batch_not_behind_untried_work(board):
    """Prism a1d46460fda0 (round 3): A's first comment (of 24) and C's comment are rejected every time. A's rejection
    rolls back B's title edit in batch one; the retry of B must not share a batch with C's untried comment, or C's
    rejection rolls B back a second time and B never reaches Linear."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a, b, c = _cards(board, 3)
    assert {o.status for o in lo.flush_cards(board, [a, b, c], tr).values()} == {lo.CONFIRMED}
    kb.add_comment(board, a, "lane-a", "synthetic note 7777")
    for j in range(23):
        kb.add_comment(board, a, "lane-a", f"synthetic comment {j}")
    kb.edit_task(board, b, title="bravo card two")
    kb.add_comment(board, c, "lane-a", "synthetic note 7778")
    fake.atomic = True
    real = fake._CommentCreate
    fake._CommentCreate = lambda v: (({"commentCreate": None}, "validation error: synthetic")
                                     if "note 777" in v["input"]["body"] else real(v))
    out = lo.flush_cards(board, [a, b, c], tr)
    assert fake.issues[_rid(board, "card", b)]["title"] == "bravo card two", out
    assert out[b].status == lo.CONFIRMED and lo.conflict_hold(board, b) is None, out
    assert out[a].status == lo.PENDING and out[c].status == lo.PENDING, out


def test_viewer_and_team_are_read_once_per_process_and_token(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    cards = _cards(board, 2)
    lo.flush_cards(board, cards, tr)
    for title in ("bravo card", "charlie card", "delta card"):   # three more verbs' transports, same token
        again = lt.LinearTransport(board, TEAM, tr.namespace, lambda: "token-synthetic", tr.workspace,
                                   post=fake.post, sleep=lambda s: None)
        kb.edit_task(board, cards[0], title=title)
        assert lo.flush_cards(board, [cards[0]], again)[cards[0]].status == lo.CONFIRMED
    assert fake.http.count("Viewer") == 1 and fake.http.count("Team") == 1, fake.http


def test_a_null_team_reply_is_not_kept(board):
    """Prism a51cae126877: a reply with ``team: null`` is refused now and read from Linear again next time."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    real = fake._Team
    fake._Team = lambda v: ({"team": None}, "synthetic transient error")
    with pytest.raises(lt.LinearError):
        tr.setup()
    fake._Team = real
    again = lt.LinearTransport(board, TEAM, tr.namespace, lambda: "token-synthetic", tr.workspace,
                               post=fake.post, sleep=lambda s: None)
    again.setup()
    assert fake.http.count("Team") == 2 and again._states, fake.http


def test_dry_run_records_any_mutation_by_its_text_and_sends_none(board, monkeypatch):
    """A mutation added to the table later (or a batch) is recorded, never sent: decided from the operation text."""
    fake = FakeLinear()
    lo.enroll(board, "sandbox-linear-w1")
    tr = lt.DryRunTransport(board, TEAM, "sandbox-linear-w1", lambda: "token-synthetic", "org-synthetic",
                            post=fake.post, sleep=lambda s: None)
    monkeypatch.setitem(lt.DOCS, "FutureCreate", "mutation FutureCreate($input: FutureCreateInput!) "
                                                 "{ futureCreate(input: $input) { success } }")
    data, err = tr._call("FutureCreate", {"input": {"teamId": TEAM}})
    assert err == "" and data == {"futureCreate": {"success": True}} and tr.recorded == ["FutureCreate"]
    with pytest.raises(lt.LinearError):
        tr._request("WriteBatch", "  mutation WriteBatch { m0: futureCreate(input: {}) { success } }", {})
    assert tr.recorded == ["FutureCreate", "WriteBatch"]
    assert fake.http == ["Viewer"] and fake.requests == [("Viewer", {})]   # neither left the process
    assert lt.is_mutation("# leading comment\nmutation X { y }") and not lt.is_mutation("query Q { mutation }")


def test_inbound_write_guard_skips_an_excluded_card_like_the_initial_check(board):
    """Prism ea0c568515e4: the write-time guard asks the exclusion-aware pending predicate, as ``_pending`` does."""
    lo.enroll(board, "sandbox-linear-w1")
    with kb.write_txn(board):
        for sql in li._DDL:
            board.execute(sql)
    card = kb.create_task(board, title="alpha card", body="")
    with kb.write_txn(board):
        board.execute("INSERT OR IGNORE INTO kanban_linear_out_excluded (card) VALUES (?)", (card,))
        board.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (card,))
    assert board.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'card' AND key = ?", (card,)).fetchone()
    assert not lo.included(board, card) and not li._pending(board, card)
    iid = "0f1e2d3c-4b5a-4968-8776-655443322110"
    ok, rev = li._guarded(board, card, iid, ["title"], "2026-12-17T10:00:00.000Z",
                          lambda: kb.edit_task(board, card, title="bravo card"))   # not raised as pending
    assert rev is not None and kb.get_task(board, card).title == "bravo card"
    with kb.write_txn(board):
        board.execute("DELETE FROM kanban_linear_out_excluded WHERE card = ?", (card,))
        board.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (card,))
    assert lo.included(board, card) and li._pending(board, card)
    with pytest.raises(li._Pending):   # an included pending card is still refused
        li._guarded(board, card, iid, ["title"], "2026-12-17T10:00:01.000Z",
                    lambda: kb.edit_task(board, card, title="charlie card"))
