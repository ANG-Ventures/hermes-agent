"""t_6a52cbd0: a comment over the size cap stays on the board and never makes its card unclaimable.

Before: the send filter refused it at every sync, so the card was refused ``linear_pending`` for ever and ``show`` did not
say why. Offline: Linear is the recorded fake; synthetic text only.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, PROFILE, _configured
from tests.hermes_cli.test_kanban_linear_split_index import SPLIT
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
CAP = lt.REAL_TEXT_MAX_COMMENT
LONG, WIDE = "x" * (CAP + 1), "\u0434" * CAP   # over the characters; within them, but too many bytes for one request
OVER_CAP = "linear_comment_over_cap"


def _create(conn, title="alpha card", **kw):
    return kb.create_task(conn, title=title, body="", assignee="lane-a", **kw)


def _comment(card, text):
    with contextlib.closing(kb.connect()) as conn:
        return kb.add_comment(conn, card, "lane-a", text)


def _held(card):
    return json.loads(cli("show", card, "--json")["stdout"]).get("linear_hold")


def _bodies(fake):
    return [c["body"] for c in fake.comments.values()]


@pytest.mark.parametrize("extra,long", [("", LONG), (DEFERRED + PROFILE, LONG), (DEFERRED + SPLIT, LONG), (DEFERRED + SPLIT, WIDE)],
                         ids=["plain", "large", "split", "split_bytes"])
def test_a_comment_over_the_cap_stays_here_and_its_card_goes_on(tmp_path, monkeypatch, all_assignees_spawnable, extra, long):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra)
    with contextlib.closing(conn):
        card = _create(conn)
        child = _create(conn, "bravo card", parents=[card])
    assert cli("linear-sync")["exit"] == 0
    cid = _comment(card, long)
    named = f"pending {card}: comment {cid}: egress:field_unapproved:comment"
    step = cli("linear-sync")
    assert step["exit"] == 3 and named in step["stdout"], step
    held, shown = _held(card), cli("show", card)["stdout"]

    step = cli("claim", card)
    assert step["exit"] == 0, step
    assert held["code"] == OVER_CAP and f"  held:      {OVER_CAP} (comment {cid} kept on this board only" in shown, shown
    assert f"over the limit of {CAP:,} characters" in held["detail"]

    _comment(card, "a later short one")
    step = cli("linear-sync")
    assert step["exit"] == 3 and named in step["stdout"], step
    assert _bodies(fake) == ["a later short one"]
    assert {i["state"] for i in fake.issues.values()} == {"state-running", "state-todo"}   # the card's other changes went
    with contextlib.closing(kb.connect()) as conn:
        assert [key for _, key, _ in lo.unconfirmed(conn, card)] == [str(cid)]
        assert conn.execute("SELECT body FROM task_comments WHERE id = ?", (cid,)).fetchone()[0] == long

    assert cli("complete", card, "--summary", "alpha")["exit"] == 0   # as a parent it holds no child either
    assert cli("linear-sync")["exit"] == 3 and _held(child) is None
    step = cli("claim", child)
    assert step["exit"] == 0, step


@pytest.mark.parametrize("extra", ["", DEFERRED + SPLIT], ids=["plain", "split"])
@pytest.mark.parametrize("text", ["x" * CAP, "\u0434" * ((lt.MAX_COMMENT_BYTES - 2) // 6)], ids=["characters", "bytes"])
def test_a_comment_at_the_cap_is_sent(tmp_path, monkeypatch, all_assignees_spawnable, extra, text):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra)
    with contextlib.closing(conn):
        card = _create(conn)
    assert cli("linear-sync")["exit"] == 0
    _comment(card, text)
    assert _held(card)["code"] == lo.REFUSE_PENDING
    assert cli("linear-sync")["exit"] == 0
    assert _bodies(fake) == [text] and _held(card) is None


def test_another_unsent_change_still_holds_the_claim_and_show_says_both(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED)
    with contextlib.closing(conn):
        card = _create(conn)
    assert cli("linear-sync")["exit"] == 0
    cid = _comment(card, "x" * (CAP + 1))
    _comment(card, "a short one")
    held = _held(card)
    assert held["code"] == lo.REFUSE_PENDING and f"comment {cid} kept" in held["detail"], held
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_gate(conn).claim_refusal(conn, card) == lo.REFUSE_PENDING
    assert cli("claim", card)["exit"] == 0 and _bodies(fake) == ["a short one"]   # the claim door sent it first
