"""t_38512836: a claim refused ``linear_pending`` says which change was unsent and why the claim's flush gave up.

Before: the ``claim_rejected`` event held the reason code alone, so the operator read the card's events and comments to
explain one refusal. Offline: Linear is the recorded fake; synthetic text only.
"""
from __future__ import annotations

import contextlib
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.platforms("posix")   # fcntl board sync lock
TEXT = "synthetic words of a comment"


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED)
    conn.close()
    return fake


@pytest.fixture
def board(fake):
    """``(parent, child)``, all of both in Linear."""
    with contextlib.closing(kb.connect()) as conn:
        parent = kb.create_task(conn, title="alpha card", body="", assignee="lane-a")
        child = kb.create_task(conn, title="bravo card", body="", assignee="lane-a", parents=[parent])
    assert cli("linear-sync")["exit"] == 0
    return parent, child


def _comments(card: str, n: int) -> list[str]:
    with contextlib.closing(kb.connect()) as conn:
        return [f"comment:{kb.add_comment(conn, card, 'lane-a', f'{TEXT} {i}')}" for i in range(n)]


def _refused(card: str, code: str, monkeypatch) -> tuple[dict, str]:
    """:func:`_claim_refused` of a claim whose flush runs out of its budget behind a sync that holds the lock."""
    monkeypatch.setattr(lo, "FLUSH_BUDGET_SECONDS", 0.3)
    with contextlib.closing(kb.connect()) as conn:
        with lo.board_sync_lock(conn):   # until the line is read: the flush given up on sends once it gets the lock
            return _claim_refused(card, code)


def _claim_refused(card: str, code: str) -> tuple[dict, str]:
    """The event of a refused claim, and the held line."""
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(lo.LinearOutRefused) as refused:
            kb.gated_claim(conn, card, kb.claim_task)
        line = next(row for row in cli("show", card)["stdout"].splitlines() if row.startswith("  held:"))
        assert refused.value.code == code
        rows = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected'",
                            (card,)).fetchall()
    assert len(rows) == 1 and TEXT not in rows[0][0] + line
    payload = json.loads(rows[0][0])
    assert payload["reason"] == code
    return payload, line


def test_a_refusal_over_an_unsent_comment_names_it_and_why_the_flush_gave_up(board, monkeypatch):
    card, _ = board
    unsent = _comments(card, 1)
    event, line = _refused(card, lo.REFUSE_PENDING, monkeypatch)
    assert (event["unsent"], event["unsent_count"], event["flush"]) == (unsent, 1, "timeout")
    assert f"{unsent[0]} unsent, flush gave up: timeout" in line
    assert cli("linear-sync")["exit"] == 0 and "  held:" not in cli("show", card)["stdout"]


def test_a_refusal_over_many_unsent_changes_records_a_capped_list(board, monkeypatch):
    card, _ = board
    unsent = _comments(card, 25)
    event, line = _refused(card, lo.REFUSE_PENDING, monkeypatch)
    assert (event["unsent"], event["unsent_count"]) == (unsent[:10], 25)
    assert f"{unsent[9]} and 15 more unsent" in line


def test_a_refusal_over_a_parent_names_the_parents_change(board, monkeypatch):
    parent, child = board
    unsent = _comments(parent, 1)
    event, line = _refused(child, lo.REFUSE_PARENT_PENDING, monkeypatch)
    assert (event["unsent"], event["flush"]) == (unsent, "timeout")
    assert f"({parent}; " in line and f"{unsent[0]} unsent" in line


def test_a_change_written_after_the_flush_is_named_too(board):
    """No flush gave up over it: the claim itself found it."""
    card, _ = board
    with contextlib.closing(kb.connect()) as conn:
        gate = lo.linear_gate(conn)
    unsent = _comments(card, 1)
    with contextlib.closing(kb.connect()) as conn:
        assert kb.claim_task(conn, card, linear_out=gate) is None
        event = json.loads(conn.execute("SELECT payload FROM task_events WHERE kind = 'claim_rejected'").fetchone()[0])
    assert event["unsent"] == unsent and "flush" not in event


def test_a_write_linear_did_not_apply_is_named(board, fake):
    card, _ = board
    unsent = _comments(card, 1)
    fake.fail_alias["CommentCreate"] = "synthetic answer of Linear"
    event, line = _claim_refused(card, lo.REFUSE_PENDING)
    assert (event["unsent"], event["flush"]) == (unsent, "CommentCreate not applied")
    assert "synthetic answer" not in json.dumps(event) + line


def test_a_refusal_over_a_parent_gives_the_parents_reason_not_the_childs(board, fake):
    parent, child = board
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, child, "lane-a", "x" * 70000)   # withheld by the send filter: holds no claim
    unsent = _comments(parent, 1)
    fake.fail_readback = True
    event, _ = _claim_refused(child, lo.REFUSE_PARENT_PENDING)
    assert (event["unsent"], event["flush"]) == (unsent, "read_failed")


def test_the_oldest_change_of_several_parents_is_named_first(board, monkeypatch):
    first, child = board
    with contextlib.closing(kb.connect()) as conn:
        second = kb.create_task(conn, title="charlie card", body="", assignee="lane-a")
        kb.link_tasks(conn, second, child)
    assert cli("linear-sync")["exit"] == 0
    early, late = sorted((first, second))
    unsent = _comments(late, 1) + _comments(early, 10)
    event, _ = _refused(child, lo.REFUSE_PARENT_PENDING, monkeypatch)
    assert (event["unsent"], event["unsent_count"]) == (unsent[:10], 11)


def test_a_flush_that_sent_everything_did_not_give_up(board, monkeypatch):
    """A change written between the flush and the claim's second look is named, with no reason of the flush."""
    card, _ = board
    _comments(card, 1)
    real, late = lo._flush_bounded, []

    def flush(*args, **kw):
        left = real(*args, **kw)
        assert left == []
        late.extend(_comments(card, 1))
        return left

    monkeypatch.setattr(lo, "_flush_bounded", flush)
    event, line = _claim_refused(card, lo.REFUSE_PENDING)
    assert event["unsent"] == late and "flush" not in event and "gave up" not in line


@pytest.mark.parametrize("left,code", [
    ([(lo.PENDING, "timeout")], "timeout"),
    ([(lo.PENDING, "flush_failed: RuntimeError")], "flush_failed: RuntimeError"),
    ([(lo.PENDING, "t_0000000a: read_failed")], "read_failed"),
    ([(lo.PENDING, "t_0000000b: timeout"), (lo.PENDING, "t_0000000a: read_failed")], "read_failed"),   # the card's own
    ([(lo.PENDING, "t_0000000a: card t_0000000a: egress:secret_pattern:body")], "egress:secret_pattern:body"),
    ([(lo.PENDING, "t_0000000a: link t_0000000b>t_0000000a: link_parent_missing")], "link_parent_missing"),
    ([(lo.PENDING, "t_0000000a: link_held (t_0000000b: linear_conflict)")], "link_held"),
    ([(lo.PENDING, "t_0000000a: send_uncertain: LinearError")], "send_uncertain: LinearError"),
    ([(lo.PENDING, "t_0000000a: comment 7: LinearError: CommentCreate: private words")], "LinearError"),
    ([(lo.PENDING, "t_0000000a: private words of a card")], "uncoded"),
    ([(lo.PENDING, "t_0000000a: private: words of a card")], "uncoded"),
    ([(lo.PENDING, "t_0000000a: comment 7: CommentCreate not applied")], "CommentCreate not applied"),
    ([(lo.PENDING, "t_0000000a: newer_write")], "newer_write"),   # said by the flush itself
    ([(lo.PENDING, "t_0000000b: read_failed"), (lo.PENDING, "timeout")], "timeout"),   # the board's, not another card's
    ([(lo.PENDING, "t_0000000b: read_failed")], ""),
    ([], ""),
])
def test_only_the_code_of_a_flush_reason_is_kept(left, code):
    from hermes_cli import kanban_linear_refusal as rf
    assert rf.flush_code(left, ["t_0000000a"]) == code
