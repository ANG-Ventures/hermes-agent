"""t_dfa84ec9: ``linear-release --stands person`` while an agent edits the card. The real verb against the recorded GraphQL
fake, with a second connection to the board; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo, kanban_linear_person as person
from tests.hermes_cli.test_kanban_linear_masked_texts import VALUE
from tests.hermes_cli.test_kanban_linear_person_edits import ABOVE, AGENT, HUMAN, Board, _masked, _masks

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
LATER = "alpha step"


@pytest.mark.parametrize("marked,reason", [
    (False, "person_edit title"), (True, "person_edit title"), (False, "readback_mismatch")],
    ids=["never_masked", "masked_before", "readback"])
def test_an_agents_description_written_after_the_full_text_check_stands(tmp_path, monkeypatch, all_assignees_spawnable, marked,
                                                                        reason):
    """Linear has the card's description in full when the release looks, and no longer when it writes."""
    b = _masked(tmp_path, monkeypatch) if marked else Board(tmp_path, monkeypatch, split=True)
    if not marked:
        _masks(b)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", ABOVE)
    b.fake.person_edit(b.iid, description=ABOVE)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # the last one decides every field, not the title
        conn.execute("UPDATE kanban_linear_out_conflict SET reason = ?", (reason,))
    look, seen = person.before_release, []

    def raced(*args):
        seen.append(look(*args))
        with contextlib.closing(kb.connect()) as other:
            head = lo.split_body(kb.get_task(other, b.card).body)[0]
            assert kb.edit_task(other, b.card, body=head + LATER)
        return seen[-1]
    monkeypatch.setattr(person, "before_release", raced)
    before = b.rows("SELECT * FROM kanban_linear_out_text ORDER BY 1, 2, 3")
    step = b.run("linear-release", b.card, "--stands", "person")
    assert [whole for _, whole in seen] == [True]
    assert b.local[:2] == (AGENT, LATER) and b.held == [reason], step
    assert step["exit"] == 2 and "release again" in step["stderr"], step
    assert b.rows("SELECT * FROM kanban_linear_out_text ORDER BY 1, 2, 3") == before
    assert b.issue[:2] == (HUMAN, ABOVE) and VALUE not in b.fake.sent_text()
