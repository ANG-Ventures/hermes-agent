"""What waits behind a card whose own title or body is refused costs an idle ``linear-sync`` no request (t_96dcb9ca).

Such a comment or link used to go into a batch: one read, then the read-back over all its delays, in every sync. Real
``linear-sync``, ``--rebuild`` and ``show`` against the recorded GraphQL fake; made-up texts and secrets only.
"""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_checkpoint import matched
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _iid
from tests.hermes_cli.test_kanban_linear_checkpoint_withheld_texts import (   # fake, unswitched, board: fixtures
    BIG_TITLE, SIZE, _cold, _link, _show, _sync, _witness, board, fake, unswitched)
from tests.hermes_cli.test_kanban_linear_secret_release import OPAQUE, _card, _comment, _edit, _vault
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


@pytest.fixture
def linear(request):
    """The fake provider of a board with ``withheld_texts`` and ``recovery_checkpoint``."""
    return request.getfixturevalue("fake")


@pytest.fixture
def slept(monkeypatch):
    """The seconds the transport waited, over the real delays (the board fixture makes them none)."""
    waits: list = []
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0, 0.5, 1.0, 2.0))
    real = lt.LinearTransport.__init__
    monkeypatch.setattr(lt.LinearTransport, "__init__",
                        lambda self, *a, **kw: real(self, *a, **{**kw, "sleep": waits.append}))
    return waits


def _touch(card):
    """A change of the card itself: its key is then newer than its comments and links."""
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET assignee = 'lane-b' WHERE id = ?", (card,))


def _idle(linear, slept):
    """``(requests, seconds waited, pending lines)`` of a sync with nothing new on the board."""
    before = len(linear.http)
    slept.clear()
    step = _sync()
    return linear.http[before:], sum(slept), [x for x in step["stdout"].splitlines() if x.startswith("pending ")]


@pytest.mark.parametrize("case", ["title only", "link", "card changed after its comments", "both"])
def test_an_idle_sync_asks_linear_nothing_about_what_waits_behind_a_refused_card(
        linear, slept, tmp_path, monkeypatch, case):
    good, titled = _card("good", "plain"), _card(BIG_TITLE, "fine")
    notes = [_comment(titled, f"note {n}") for n in range(60)]   # more than two batches
    linked = case in ("link", "both")
    if linked:
        _link(good, titled, kind="derived-from")
    first = _sync()
    if case in ("card changed after its comments", "both"):   # an enrollment gives all it finds one generation
        _touch(titled)
    assert first["exit"] == 3
    requests, waited, lines = _idle(linear, slept)
    assert (requests, waited) == (["Issues"], 0)   # the poll

    # Each card says once why it is pending, and what waits has its name wherever it had one.
    code = f"egress:{lt.eg.FIELD_UNAPPROVED}:title"
    want = [f"pending {titled}: card {titled}: {code}"]
    want += [f"pending {good}: link {good}>{titled}: {code}"] if linked else []
    assert sorted(lines) == sorted(want)
    assert [x for x in first["stdout"].splitlines() if x.startswith("pending ")] == lines
    held = _witness()["withheld_texts"]
    assert held["texts"] == [[titled, "title", SIZE, lo.text_hash(BIG_TITLE)]]
    assert held["waiting"] == {titled: {"comments": notes, "links": [good] if linked else []}}
    with _cold(tmp_path, monkeypatch):
        assert f"withheld behind {titled}: comments=60 links={int(linked)}" in matched()["stdout"].splitlines()
        view = _show(titled)["recovery"]
        assert (view["waiting_comments"], view["waiting_parents"]) == (notes, [good] if linked else [])

    _edit(titled, title="short")   # and all of it goes once the card's text may leave
    assert cli("linear-sync")["exit"] == 0
    assert len(linear._comments_of(_iid(linear, titled))) == 60


def test_the_other_changes_of_a_card_with_a_waiting_link_go_out(linear, slept):
    good, titled = _card("good", "plain"), _card(BIG_TITLE, "fine")
    _sync()
    _link(good, titled, kind="derived-from")
    notes = [_comment(good, f"note {n}") for n in range(60)]
    _sync()
    assert len(linear._comments_of(_iid(linear, good))) == len(notes)


def test_an_older_link_from_the_refused_card_still_goes_to_the_other_cards_issue(linear, slept):
    """Prism bddc131483a3: both ends are refused, and only the refused parent's queue has the link before its own stop."""
    child = _card("child", "plain")
    assert _sync()["exit"] == 0
    _edit(child, title=BIG_TITLE)
    parent = _card("parent", "plain")
    note = _comment(parent, "waits")
    _link(parent, child, kind="derived-from")
    _edit(parent, title=BIG_TITLE)
    _sync()
    assert _witness()["withheld_texts"]["waiting"] == {parent: {"comments": [note], "links": []}}   # the link was sent
    assert _idle(linear, slept)[:2] == (["Issues"], 0)


def test_a_waiting_link_that_is_removed_leaves_nothing_behind(linear, slept):
    good, titled = _card("good", "plain"), _card(BIG_TITLE, "fine")
    _link(good, titled, kind="derived-from")
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        kb.unlink_tasks(conn, good, titled)
    _sync()
    assert _idle(linear, slept)[:2] == (["Issues"], 0)


def test_a_card_that_may_be_in_linear_is_read_and_its_comment_still_goes(linear, slept, monkeypatch):
    """The create of the issue landed for its comment, and neither the reply nor a read-back came."""
    _card("other", "plain")
    assert _sync()["exit"] == 0
    card = _card("good", "plain")
    _comment(card, "one")
    _touch(card)
    linear.lose.add("WriteBatch")
    with monkeypatch.context() as ctx:
        ctx.setattr(lt.LinearTransport, "batch_size", lambda self: 1)   # the comment alone: its card is not in the batch
        ctx.setattr(lt.LinearTransport, "read_attempts", lambda self: 0)
        _sync(clean=False)
    iid = _iid(linear, card)
    _comment(card, "two")
    _edit(card, title=BIG_TITLE)
    _sync()
    assert {c["body"] for c in linear._comments_of(iid)} == {"one", "two"}


def test_what_a_known_secret_in_its_sent_card_turns_away_is_read_once(linear, slept):
    """The card is in Linear, so whether its comment goes is seen only in a read; nothing sent is not read back."""
    good, card = _card("good", "plain"), _card("card", f"it is {OPAQUE}")
    assert _sync()["exit"] == 0
    _vault(OPAQUE)
    note = _comment(card, "waits")
    _link(good, card, kind="derived-from")
    _sync()
    requests, waited, lines = _idle(linear, slept)
    assert (requests, waited) == (["Issues", "ReadBatch"], 0)
    assert f"pending {card}: comment {note}: egress:{lt.SECRET_PATTERN}:body" in lines
    assert sorted(x.split(":")[0] for x in lines) == sorted([f"pending {card}", f"pending {good}"])
    assert _witness()["withheld_texts"]["waiting"] == {card: {"comments": [note], "links": [good]}}
