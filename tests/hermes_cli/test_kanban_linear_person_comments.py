"""t_f5ea1a40: following what people do to comments has its own key, ``person_comments``. What it does is tested with
``person_edits`` in test_kanban_linear_person_edits; here is what it may stand beside, and what a board without it does.
Real ``linear-sync`` against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import PERSON, FakeLinear
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, CID, EDITS, HUMAN, KEY, Board, _our_comment
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.platforms("posix")   # the fcntl board sync lock
COMMENTS = KEY.removeprefix(EDITS)


def _config(more):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + more)


@pytest.mark.parametrize("argv", [("linear-sync",), ("linear-sync", "--dry-run")], ids=["sync", "dry_run"])
@pytest.mark.parametrize("more,why", [
    (COMMENTS, "person_comments requires person_edits: true"),
    (EDITS.replace("true", "false") + COMMENTS, "person_comments requires person_edits: true"),
    (EDITS + COMMENTS.replace("true", "yes please"), "person_comments must be a boolean")], ids=["alone", "edits_off", "no_boolean"])
def test_person_comments_is_refused(tmp_path, monkeypatch, all_assignees_spawnable, more, why, argv):
    b = Board(tmp_path, monkeypatch, on=False)
    _config(more)
    asked = len(b.fake.http)
    step = b.run(*argv)
    assert step["exit"] == 2 and step["stdout"] == "" and why in step["stderr"], step
    assert b.run("claim", b.card)["exit"] != 0 and len(b.fake.http) == asked     # nothing is read, nothing is sent


@pytest.mark.parametrize("more,rc", [(EDITS, 0), (KEY, 0), (COMMENTS, 2)], ids=["edits", "both", "comments_alone"])
def test_a_first_enrollment_knows_both_keys(tmp_path, monkeypatch, all_assignees_spawnable, more, rc):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    _config("        send: deferred\n" + more)
    step = cli("linear-sync")
    assert step["exit"] == rc and bool(fake.http) == (rc == 0), step


def test_person_edits_alone_follows_no_comment(tmp_path, monkeypatch, all_assignees_spawnable):
    """Comments are as on a board without either key, and the title and the description are still merged by field, with the
    person named on what is taken in."""
    b = Board(tmp_path, monkeypatch, on=False)
    _config(EDITS)
    cid = _our_comment(b)
    b.fake.person_comment(b.iid, CID, "use plan A")
    assert b.sync()["exit"] == 0 and [t for _, t in b.notes()] == ["use plan A"]
    b.fake.person_comment_edit(CID, "use plan B")
    b.fake.person_comment_edit(cid, "their plan")
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(3):
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")
    assert b.events("edited")[-1] == ({"fields": ["title"]}, f"linear:{PERSON}")
    assert [t for _, t in b.notes()] == ["use plan A"] and b.sent("CommentUpdate") == []
    assert b.fake.comments[cid]["body"] == "their plan"
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title="bravo card two")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 1   # a hold is still said


@pytest.mark.parametrize("more,calls", [(EDITS, 0), (KEY, 1)], ids=["edits", "both"])
def test_the_changes_of_comments_are_looked_for_only_where_they_are_followed(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                            more, calls):
    """Prism d5768798bac8. Who edited the issue is known either way."""
    b = Board(tmp_path, monkeypatch, on=False)
    _config(more)
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    look, seen = lt.LinearTransport._comment_changes, []

    def counted(*args):
        seen.append(args)
        return look(*args)
    monkeypatch.setattr(lt.LinearTransport, "_comment_changes", counted)
    assert b.sync()["exit"] == 0 and len(seen) == calls
    assert b.events("edited")[-1] == ({"fields": ["title"]}, f"linear:{PERSON}")
