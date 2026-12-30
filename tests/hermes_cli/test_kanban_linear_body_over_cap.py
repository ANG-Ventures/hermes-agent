"""t_2cd06c32: a card body over its size cap says so in ``show``, ``list`` and ``linear-sync``, and a text that only its mask
brings under the cap is not taken for one that stays here.

Before: the card was refused ``linear_pending`` for ever and only the refusal line of ``linear-sync`` named the field.
Offline: Linear is the recorded fake; synthetic text only.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_masked_texts as masked_tests
from tests.hermes_cli.test_kanban_linear_checkpoint_withheld_texts import unswitched   # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, PROFILE, _configured
from tests.hermes_cli.test_kanban_linear_masked_texts import LINE, _cut
from tests.hermes_cli.test_kanban_linear_secret_release import _card, _comment, _edit, board   # noqa: F401  (fixture)
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
fake = masked_tests.fake   # masked_texts and withheld_texts on
CODE = "linear_body_over_cap"


def _held(card):
    return json.loads(cli("show", card, "--json")["stdout"]).get("linear_hold") or {}


def _gate(card):
    with contextlib.closing(kb.connect()) as conn:
        return lo.linear_gate(conn).claim_refusal(conn, card)


@pytest.mark.parametrize("extra,cap", [("", lt.REAL_TEXT_MAX_BODY), (DEFERRED + PROFILE, lt.LARGE_BODY_CHARS)],
                         ids=["plain", "large"])
def test_show_list_and_sync_name_a_body_over_the_cap(tmp_path, monkeypatch, all_assignees_spawnable, extra, cap):
    conn, linear = _configured(tmp_path, monkeypatch, extra=extra)
    conn.close()
    card = _card("alpha card", "x" * cap)
    assert cli("linear-sync")["exit"] == 0 and not _held(card)   # at the cap it is sent

    _edit(card, body="x" * (cap + 7))
    _comment(card, "waits for its card")
    why = f"{CODE} (body of {cap + 7:,} characters, over the limit of {cap:,})"
    shown, listed = cli("show", card)["stdout"], cli("list")["stdout"]
    assert f"  held:      {why}: " in shown, shown[-900:]
    assert f"[HELD {why}: " in listed and "xxxx" not in listed + json.dumps(_held(card))

    step = cli("linear-sync")
    assert step["exit"] == 3 and step["stdout"].count(f"pending {card}: {CODE}\n") == 1, step
    assert step["stdout"].index("egress:field_unapproved:body") < step["stdout"].index(CODE)   # the job keeps a card's last code
    assert _gate(card) == lo.REFUSE_PENDING and cli("claim", card)["exit"] != 0   # still not claimable

    _edit(card, body="short again")
    assert _held(card)["code"] == lo.REFUSE_PENDING
    step = cli("linear-sync")
    assert step["exit"] == 0 and CODE not in step["stdout"] and not _held(card), step
    assert [i["description"] for i in linear.issues.values()] == ["short again"]


def test_sync_names_a_closed_card_only_while_it_holds_a_child(fake):   # noqa: F811
    card = _card("alpha card", "x" * (lt.REAL_TEXT_MAX_BODY + 1))
    with contextlib.closing(kb.connect()) as conn:
        child = kb.create_task(conn, title="bravo card", body="", parents=[card])
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (card,))
    line = f"pending {card}: {CODE}\n"
    assert line in cli("linear-sync")["stdout"] and _gate(child) == lo.REFUSE_PARENT_PENDING
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (child,))
    step = cli("linear-sync")
    assert line not in step["stdout"] and "field_unapproved=1" in step["stdout"], step   # withheld by design
    assert _held(card)["code"] == CODE


@pytest.mark.parametrize("field", ["body", "comment"])
def test_a_text_that_its_mask_brings_under_the_cap_waits_for_the_sync(fake, field):   # noqa: F811
    """Prism aba65a6ab5ba: before its first sync such a comment counted as one that stays here, and the claim went first."""
    cap = lt.text_cap(field, True)
    text = f"one\n{LINE}\n" + "x " * (cap // 2)
    card = _card("alpha card", "plain")
    assert cli("linear-sync")["exit"] == 0
    if field == "body":
        _edit(card, body=text)
    else:
        _comment(card, text)
    held = _held(card)
    assert (held["code"], held["detail"], _gate(card)) == (lo.REFUSE_PENDING, "", lo.REFUSE_PENDING), held
    with contextlib.closing(kb.connect()) as conn:   # asked, nothing written
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_masked'").fetchone() is None
    step = cli("claim", card)   # the claim door sends the masked form first
    assert step["exit"] == 0, step
    there = fake.issues if field == "body" else fake.comments
    assert _cut("one") in [t["description" if field == "body" else "body"] for t in there.values()]


def test_a_comment_that_no_mask_brings_under_the_cap_stays_here(fake):   # noqa: F811
    card = _card("alpha card", "plain")
    assert cli("linear-sync")["exit"] == 0
    _comment(card, "x " * (lt.REAL_TEXT_MAX_COMMENT // 2) + f"\n{LINE}")
    assert _held(card)["code"] == "linear_comment_over_cap" and _gate(card) is None
