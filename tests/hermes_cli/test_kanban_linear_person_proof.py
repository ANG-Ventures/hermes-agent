"""t_003374ba: a board with ``person_edits`` proves from Linear, once for each enrollment, that it never had masked texts. Until
then nothing is synced or claimed. Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_mask as km, kanban_linear_out as lo, kanban_linear_person as person
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import FakeLinear
from tests.hermes_cli.test_kanban_linear_b2 import _id
from tests.hermes_cli.test_kanban_linear_masked_texts import BODY as SECRET_BODY, LINE
from tests.hermes_cli.test_kanban_linear_person_edits import HUMAN, KEY, OLD, Board, _masks
from tests.hermes_cli.test_kanban_linear_transport import _cli_board
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.platforms("posix")   # the fcntl board sync lock
READ = "RecoveryIssues"


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    """A confirmed card on a board that does not have the switch yet."""
    return Board(tmp_path, monkeypatch, real=True, on=False)


def _asked(b, *argv):
    """The step, and what it asked Linear for."""
    n = len(b.fake.http)
    step = b.run(*argv)
    return step, b.fake.http[n:]


def _proofs(b):
    known = b.rows("SELECT 1 FROM sqlite_master WHERE name = ?", person.PROOF)
    return b.rows(f"SELECT issues FROM {person.PROOF}") if known else []


def _refused(b, *named):
    """Sync, dry run and claim, each time again; and neither side has changed."""
    was = b.local, b.issue, b.held
    for argv in (("linear-sync",), ("linear-sync", "--dry-run"), ("linear-sync",)):
        step, asked = _asked(b, *argv)
        assert step["exit"] == 2 and step["stdout"] == "" and f"refused: {person.UNPROVEN}: " in step["stderr"], step
        assert all(name in step["stderr"] for name in named) and set(asked) <= {"Viewer", READ}, (step, asked)
    step, asked = _asked(b, "claim", b.card)
    assert step["exit"] == 1 and person.CLAIM_UNPROVEN in step["stderr"] and asked == [], step
    assert (b.local, b.issue, b.held) == was and _proofs(b) == []


# --- what the read of the team says --------------------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["title", "description"])
def test_a_mark_in_a_text_refuses_the_board(b, field):
    b.fake.person_edit(b.iid, **{field: f"bravo {km.MARK}"})
    b.switch(True)
    _refused(b, "1 issue(s)", f"{b.iid} ({field})")


def test_a_mark_the_person_deleted_is_still_in_our_record(b):
    """The board that would lose the hidden line: it had masks, and this file of it does not know."""
    _masks(b)
    b.edit("--body", SECRET_BODY)
    assert b.sync()["exit"] == 0 and km.MARK in b.issue[1]
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("        masked_texts: true\n", ""))
    b.fake.person_edit(b.iid, description=b.issue[1].replace(km.MARK, "bravo step"))
    b.switch(True)
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 2 and km.TABLE in step["stderr"] and asked == [], step    # its own table says so, unasked
    _refused(b, km.TABLE)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for table in km.TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
    _refused(b, f"{b.iid} (our record)")
    assert LINE in b.local[1] and km.MARK not in b.issue[1]


def test_an_archived_issue_on_a_later_page_counts(b):
    """Also one that is no card's: a mark in the team is enough."""
    b.monkeypatch.setattr(lt, "PAGE", 1)
    b.fake.issues["other"] = {**b.fake.issues[b.iid], "id": "other", "attachments": {}, "updatedAt": "9",
                              "description": km.MARK, "archivedAt": "2026-12-20T10:00:00.000Z"}
    b.switch(True)
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 2 and "other (description)" in step["stderr"] and asked == ["Viewer", READ, READ], step


def test_a_clean_board_is_read_once(b):
    b.switch(True)
    step, asked = _asked(b, "linear-sync", "--dry-run")
    assert step["exit"] == 0 and asked.count(READ) == 1 and _proofs(b) == [], step      # a dry run keeps nothing
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 0 and asked[:2] == ["Viewer", READ] and _proofs(b) == [(1,)], step
    b.fake.person_edit(b.iid, title=HUMAN)
    for argv in (("linear-sync",), ("linear-sync", "--dry-run"), ("claim", b.card), ("linear-sync",)):
        step, asked = _asked(b, *argv)
        assert step["exit"] == 0 and READ not in asked, step
    assert b.local[0] == b.issue[0] == HUMAN


def test_another_enrollment_is_read_again(b):
    b.switch(True)
    assert b.sync()["exit"] == 0 and b.run("linear-unenrol")["exit"] == 0
    b.fake.person_edit(b.iid, description=km.MARK)
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 2 and READ in asked and f"{b.iid} (description)" in step["stderr"], step
    b.fake.person_edit(b.iid, description="alpha note")
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 0 and asked.count(READ) == 1 and _proofs(b) == [(1,)], step


def test_the_proof_of_another_enrollment_is_none(b):
    b.switch(True)
    assert b.sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute(f"UPDATE {person.PROOF} SET enrollment_id = 'other'")
    assert person.CLAIM_UNPROVEN in b.run("claim", b.card)["stderr"]
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 0 and READ in asked and b.run("claim", b.card)["exit"] == 0, step


def test_masks_made_after_the_proof_end_it(b):
    b.switch(True)
    assert b.sync()["exit"] == 0
    b.switch(False)
    _masks(b)
    b.edit("--body", SECRET_BODY)
    assert b.sync()["exit"] == 0 and km.MARK in b.issue[1]
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("        masked_texts: true\n", ""))
    b.switch(True)
    for argv in (("linear-sync",), ("claim", b.card)):
        step, asked = _asked(b, *argv)
        assert step["exit"] != 0 and person.UNPROVEN in step["stderr"] and asked == [], step
    b.switch(False)
    assert b.sync()["exit"] == 0                                    # the way out the refusal names


def test_a_read_that_fails_proves_nothing(b):
    b.switch(True)
    read = b.fake._RecoveryIssues
    b.monkeypatch.setattr(b.fake, "_RecoveryIssues", lambda v: (read(v)[0], "Internal server error"))
    step, asked = _asked(b, "linear-sync")
    assert step["exit"] == 3 and person.UNPROVEN in step["stdout"] and asked == ["Viewer", READ] and _proofs(b) == [], step
    assert person.CLAIM_UNPROVEN in b.run("claim", b.card)["stderr"]
    b.monkeypatch.setattr(b.fake, "_RecoveryIssues", read)
    assert b.sync()["exit"] == 0 and _proofs(b) == [(1,)]


# --- until then ----------------------------------------------------------------------------------------------------------

def test_nothing_but_a_sync_goes_on_before_the_proof(b):
    b.edit("--title", "alpha card two")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.switch(True)
    was = b.local, b.issue, b.held
    for argv in (("claim", b.card), ("linear-release", b.card, "--stands", "person"), ("linear-unenrol", "--name", b.card)):
        step, asked = _asked(b, *argv)
        assert step["exit"] in (1, 2) and person.UNPROVEN in step["stderr"] and asked == [], step
    assert (b.local, b.issue, b.held) == was
    assert person.CLAIM_UNPROVEN in b.run("show", b.card)["stdout"]   # why it cannot be claimed
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0 and b.local[0] == HUMAN
    assert person.CLAIM_UNPROVEN not in b.run("show", b.card)["stdout"] and b.run("claim", b.card)["exit"] == 0


def test_an_inline_verb_sends_nothing_before_the_proof(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, on=False, send="inline")
    b.switch(True)
    step, asked = _asked(b, "edit", b.card, "--title", HUMAN)
    assert step["exit"] == 0 and person.CLAIM_UNPROVEN in step["stdout"] + step["stderr"] and asked == [], step
    assert b.issue[0] == OLD and b.sync()["exit"] == 0 and b.issue[0] == HUMAN


def test_a_first_enrollment_with_a_mark_in_the_team_enrolls_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    was = cfg.read_text() + "        send: deferred\n"
    cfg.write_text(was)
    card = _id(cli("create", OLD, "--assignee", "lane-a", "--json"))
    fake._IssueCreate({"input": {"id": "other", "title": OLD, "description": km.MARK, "priority": 0, "stateId": "state-todo",
                                 "teamId": lt.settings.linear_enrollment("default")["team_id"]}})
    cfg.write_text(was + KEY)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "other (description)" in step["stderr"], step
    with contextlib.closing(kb.connect()) as conn:
        assert lo._owner_row(conn) is None
    assert cli("claim", card)["exit"] == 0 and "IssueCreate" not in json.dumps(fake.http)   # still a board of its own
