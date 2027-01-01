"""t_49153e95: a closed card whose title or body the send filter refuses is no pending work of ``linear-sync``.

Real ``linear-sync`` against the recorded GraphQL fake; made-up texts and secrets only."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_checkpoint_withheld_texts import (  # noqa: F401  (unswitched: the fixture)
    KEYED, _link, _switch, _witness, unswitched)
from tests.hermes_cli.test_kanban_linear_masked_texts import NOTE, _config
from tests.hermes_cli.test_kanban_linear_secret_release import (  # noqa: F401  (board: the fixture)
    BODY, OPAQUE, _card, _comment, _edit, _refused, _release, _state, _vault, board)
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
GONE = "it has no issue in Linear and is out of scope now; a reopen takes it back in"


def _sync(code):
    step = cli("linear-sync")
    assert step["exit"] == code, step
    return step["stdout"]


def _set_status(card, status):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


def _line(card, what, field="body"):
    return f"closed: {card} is not sent (egress:secret_pattern:{field}): {what}\n"


@pytest.mark.parametrize("withheld", [None, "true"])
@pytest.mark.parametrize("field", ["title", "body"])
@pytest.mark.usefixtures("unswitched")
def test_an_archived_card_that_was_never_sent_leaves_the_scope(request, withheld, field):
    _switch(withheld)
    good, card = _card("good", "plain"), _card(**{"title": "refused", "body": "plain", field: KEYED})
    _comment(card, "waits for its card")
    _link(good, card)   # its record would live on the issue that was never made
    assert _refused(card, field) in _sync(3)
    assert cli("archive", card)["exit"] == 0

    first = _sync(0)
    assert _line(card, GONE, field) in first and f"pending {card}" not in first
    assert "checkpoint: confirmed" in first and "withheld_texts" not in _witness()
    second = _sync(0)
    assert card not in second and "secret texts" not in second and "excluded=1 (archived=1)" in second

    fake = request.getfixturevalue("unswitched")
    assert len(fake.issues) == 1 and KEYED not in fake.sent_text()   # no issue was made for it
    _set_status(card, "todo")   # reopened: pending work again, by name
    assert _refused(card, field) in _sync(3)
    _edit(card, title="refused", body="plain")
    assert "checkpoint: confirmed" in _sync(0) and _state(card) == lo.CONFIRMED and len(fake.issues) == 2


@pytest.mark.usefixtures("unswitched")
def test_the_issue_of_a_sent_card_stays_as_last_sent():
    _switch("true")
    card = _card("sent", "plain")
    _sync(0)
    _edit(card, body=BODY)
    assert _refused(card) in _sync(3)
    assert cli("archive", card)["exit"] == 0
    for _ in range(2):   # its issue is Linear's: the checkpoint goes on naming the text
        out = _sync(0)
        assert _line(card, "its issue in Linear stays as last sent") in out and f"pending {card}" not in out
        assert "checkpoint: confirmed" in out and "withheld_texts=1" in out


@pytest.mark.usefixtures("board")
def test_a_closed_card_that_an_open_card_waits_for_is_still_pending():
    parent, child = _card("parent", BODY), _card("child", "plain")
    _link(parent, child)
    _sync(3)
    _set_status(parent, "done")
    assert _refused(parent) in _sync(3)
    with contextlib.closing(kb.connect()) as conn:
        assert lo.linear_gate(conn).claim_refusal(conn, child) == lo.REFUSE_PARENT_PENDING
    assert cli("archive", child)["exit"] == 0   # nobody waits any more; the child's issue names the parent, so it stays in
    out = _sync(0)
    assert _line(parent, "it has no issue in Linear") in out and f"pending {parent}" not in out


@pytest.mark.usefixtures("board")
def test_a_card_whose_link_waits_for_one_that_left_the_scope_is_not_named():
    waits, closed = _card("waits", "plain"), _card("closed", BODY)
    _link(waits, closed)
    assert f"pending {waits}: link {waits}>{closed}: " in _sync(3)
    assert cli("archive", closed)["exit"] == 0
    first = _sync(0)
    assert _line(closed, GONE) in first and waits not in first
    assert waits not in _sync(0) and _state(waits) == lo.CONFIRMED   # the link went with it: nothing is left to send


@pytest.mark.usefixtures("board")
def test_a_card_whose_link_waits_for_one_still_in_scope_is_named():
    waits, closed, child = _card("waits", "plain"), _card("closed", BODY), _card("child", "plain")
    _link(waits, closed)
    _link(closed, child)
    _sync(3)
    for card in (child, closed):   # the child's issue names the closed card, so that one stays in scope
        assert cli("archive", card)["exit"] == 0
    for _ in range(2):
        out = _sync(3)
        assert _line(closed, "it has no issue in Linear") in out and f"pending {closed}" not in out
        assert f"pending {waits}: link {waits}>{closed}: " in out and _state(waits) == lo.PENDING


@pytest.mark.parametrize("known", [False, True])
@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.usefixtures("board")
def test_a_released_card_is_kept_while_the_secret_stores_cannot_be_read(request, sent, known):
    """The flush repeats the remembered refusal then: only a verdict on the text as it is now lets the card go."""
    body = f"{BODY} and {OPAQUE}"
    card = _card("released", "plain" if sent else body)
    if sent:
        _sync(0)
        _edit(card, body=body)
    assert _refused(card) in _sync(3)
    assert cli("archive", card)["exit"] == 0 and _release(card)["exit"] == 0   # an archive after it would send the card
    bad = kb.kanban_home() / "secrets" / "op-cache" / ("f" * 64 + ".json")
    bad.write_text("not json", encoding="utf-8")
    out = _sync(3)
    assert _refused(card) in out and "closed: " not in out
    with contextlib.closing(kb.connect()) as conn:
        assert lo.included(conn, card)

    bad.unlink()
    fake = request.getfixturevalue("board")
    if known:   # the release does not cover a value a store knows by now
        _vault(OPAQUE)
        assert _line(card, "its issue in Linear stays as last sent" if sent else GONE) in _sync(0)
        assert OPAQUE not in fake.sent_text()
    else:
        assert card not in _sync(0) and _state(card) == lo.CONFIRMED
        assert [i["description"] for i in fake.issues.values()] == [body]


@pytest.mark.usefixtures("board")
def test_a_dry_run_says_the_same_and_changes_nothing():
    card = _card("refused", BODY)
    _sync(3)
    assert cli("archive", card)["exit"] == 0
    step = cli("linear-sync", "--dry-run")
    assert step["exit"] == 0 and _line(card, GONE) in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.included(conn, card)


@pytest.mark.usefixtures("board")
def test_a_comment_that_linear_rejected_keeps_the_card_pending(request):
    """t_6ad89d5c: its issue is there, so the comment is work of its own; only the refused text is let go."""
    fake, card = request.getfixturevalue("board"), _card("sent", "plain")
    _sync(0)
    _comment(card, "a comment to send")
    _edit(card, body=BODY)
    _set_status(card, "archived")
    for tries in (1, 2):
        fake.fail_alias["CommentCreate"] = "synthetic"
        out = _sync(3)
        assert _refused(card) in out and "closed: " not in out
        assert fake.ops().count("CommentCreate") == tries and not fake.comments
    assert _line(card, "its issue in Linear stays as last sent") in _sync(0)   # sent: the refused text alone is left
    assert [c["body"] for c in fake.comments.values()] == ["a comment to send"]


@pytest.mark.parametrize("newer", [False, True])   # newer than the refused body: the flush stops before it is ever tried
@pytest.mark.usefixtures("board")
def test_a_comment_the_send_filter_withholds_does_not_keep_the_card_pending(newer):
    card = _card("sent", "plain")
    _sync(0)
    if not newer:
        _comment(card, BODY)
    _edit(card, body=BODY)
    _set_status(card, "archived")
    if newer:
        _comment(card, BODY)
    for _ in range(2):
        out = _sync(0)
        assert _line(card, "its issue in Linear stays as last sent") in out and f"pending {card}" not in out


@pytest.mark.usefixtures("unswitched")
def test_a_comment_that_would_be_sent_masked_keeps_the_card_pending():
    """The remembered refusal of the body stops the flush before a mask is made for the newer comment."""
    _config("withheld_texts: true", "masked_texts: true")
    card = _card("sent", "plain")
    _sync(0)
    _vault(OPAQUE)
    _edit(card, body=f"the box password is {OPAQUE}")
    assert _refused(card) in _sync(3)
    _set_status(card, "archived")
    _comment(card, NOTE)
    for _ in range(2):
        out = _sync(3)
        assert _refused(card) in out and "closed: " not in out


@pytest.mark.parametrize("masked", [False, True])
@pytest.mark.parametrize("chars", [62_600, 64_000, 200_000])   # within the cap without room for a mark; over it
@pytest.mark.usefixtures("unswitched")
def test_a_dry_run_says_the_same_of_a_card_with_a_long_comment(chars, masked):
    """t_a92327a8: a comment near the cap made the dry run's scratch copy read as a board that needs repair."""
    if masked:
        _config("withheld_texts: true", "masked_texts: true")
    card = _card("sent", "plain")
    _sync(0)
    _edit(card, body=BODY)
    _set_status(card, "archived")
    _comment(card, "w " * (chars // 2))
    dry, real = cli("linear-sync", "--dry-run"), cli("linear-sync")
    assert (dry["exit"], dry["stderr"]) == (real["exit"], real["stderr"]), dry
    lets_go = _line(card, "its issue in Linear stays as last sent")
    assert (lets_go in dry["stdout"]) == (lets_go in real["stdout"]) == (chars > 62_616), dry
