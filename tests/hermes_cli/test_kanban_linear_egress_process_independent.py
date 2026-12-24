"""t_6bc68fc2 (E1): a secret_pattern refusal does not depend on which process flushes.

Process A knows a value is a credential (it registered it), process B does not. A refuses the card or comment text
and writes a row on the board file; B then refuses that same text with the same code and sends nothing, whatever its
own redactor says. An edit that drops the value lets B send it. A pattern-list secret is refused in both with no row.
Offline: Linear is W1's recorded fake. Every value here is made up.
"""
from __future__ import annotations

import contextlib
import re
import sys

import pytest

import agent.redact as redact
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, FAKE_SECRET, _board
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

KNOWN = "TestOnlyOpaqueValue"   # made up: a credential only process A has registered, no pattern matches it
REAL = f'{{approved_ref: "{APPROVED}"}}'


def _process(monkeypatch, *, knows: bool) -> None:
    """A fresh process: Viewer/Team memo empty; ``knows``: the credential is registered in it."""
    monkeypatch.setattr(lt, "_MEMO", {})
    monkeypatch.setattr("agent.redact_vault_values._CREDENTIAL_REDACTION_VALUES", {})
    if knows:
        redact.register_credential_redaction_value("mcp:demo.token", KNOWN)
    assert (redact.redact_for_egress(f"x {KNOWN} y") != f"x {KNOWN} y") is knows


def _rows() -> list:
    with contextlib.closing(kb.connect()) as conn:
        return [tuple(r) for r in conn.execute("SELECT kind, field FROM kanban_linear_out_secret ORDER BY kind, field")]


def test_a_refusal_by_the_process_that_knows_the_value_holds_in_one_that_does_not(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    card = kb.create_task(conn, title="Tile labels", body=f"Label for the left tile: {KNOWN}.")
    other = kb.create_task(conn, title="Clean card", body="Nothing to hide here.")
    kb.add_comment(conn, other, "lane-a", f"the token is {KNOWN}")
    conn.close()

    _process(monkeypatch, knows=True)                                    # A: refuses, writes the rows
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    want_card = f"pending {card}: card {card}: egress:{lt.SECRET_PATTERN}:body"
    want_comment = rf"pending {other}: comment \d+: egress:{lt.SECRET_PATTERN}:comment"
    assert want_card in step["stdout"] and re.search(want_comment, step["stdout"]), step
    assert _rows() == [("card", "body"), ("comment", "comment")]
    assert KNOWN not in fake.sent_text()

    _process(monkeypatch, knows=False)                                   # B: its redactor passes the text
    n = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert want_card in step["stdout"] and re.search(want_comment, step["stdout"]), step   # same code
    assert KNOWN not in fake.sent_text()
    assert not any(op in ("IssueCreate", "IssueUpdate", "CommentCreate") for op, _ in fake.requests[n:])
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING

    with contextlib.closing(kb.connect()) as conn:                       # the text is edited to drop the value
        kb.edit_task(conn, card, body="Label for the left tile: Margot.")
    step = cli("linear-sync")                                            # still B
    assert want_card not in step["stdout"], step
    assert any(i["description"] == "Label for the left tile: Margot." for i in fake.issues.values())
    assert _rows() == [("comment", "comment")]                       # the card's row went with its text
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED


def test_a_link_does_not_create_the_issue_of_a_child_the_board_refused(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 97e560635543: sending a link creates its child's missing issue; that implicit send honours the row."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    child = kb.create_task(conn, title="Tile labels", body=f"Label for the left tile: {KNOWN}.")
    parent = kb.create_task(conn, title="Clean parent", body="Nothing to hide here.")
    kb.link_tasks(conn, parent, child)
    conn.close()

    _process(monkeypatch, knows=True)                                    # A: refuses the child, writes the row
    assert cli("linear-sync")["exit"] == 3
    assert ("card", "body") in _rows()
    _process(monkeypatch, knows=False)                                   # B: its redactor passes the text
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert KNOWN not in fake.sent_text()
    assert not any(i.get("description") == f"Label for the left tile: {KNOWN}." for i in fake.issues.values())
    assert re.search(rf"pending {parent}: link {parent}>{child}: egress:{lt.SECRET_PATTERN}:body", step["stdout"]), step


def test_a_pattern_list_secret_is_refused_in_both_with_no_row_needed(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    card = kb.create_task(conn, title="Build box deploy", body=f"Deploy with token {FAKE_SECRET}.")
    conn.close()
    want = f"pending {card}: card {card}: egress:{lt.SECRET_PATTERN}:body"
    for knows in (False, True):
        _process(monkeypatch, knows=knows)
        with contextlib.closing(kb.connect()) as conn:                   # no remembered refusal: decided afresh
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'kanban_linear_out_secret'").fetchone():
                conn.execute("DELETE FROM kanban_linear_out_secret")
                conn.commit()
        step = cli("linear-sync")
        assert step["exit"] == 3 and want in step["stdout"], (knows, step)
    assert FAKE_SECRET not in fake.sent_text() and "ghp_" not in fake.sent_text()


def test_a_confirmed_pair_does_not_bypass_the_remembered_refusal(tmp_path, monkeypatch, all_assignees_spawnable):
    """Prism 97e560635543 (round 3): a card whose title and body hash as the confirmed pair still carries that text
    in any mutation (the metadata record, an implicit create), so a row matching it refuses there too."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    card = kb.create_task(conn, title="Tile labels", body=f"Label for the left tile: {KNOWN}.")
    conn.close()

    _process(monkeypatch, knows=True)                                    # A: refuses, writes the row
    assert cli("linear-sync")["exit"] == 3
    assert _rows() == [("card", "body")]
    with contextlib.closing(kb.connect()) as conn:                       # the same pair now reads as confirmed
        texts = lo._text_values(lo._texts(lo._payload("card", card, lo.cap._state(conn, "card", card))))
        conn.executemany("INSERT OR REPLACE INTO kanban_linear_out_text (card, field, hash) VALUES (?, ?, ?)",
                         [(card, f, lo.text_hash(texts[f])) for f in lo.TEXT_FIELDS])
        conn.commit()

    _process(monkeypatch, knows=False)                                   # B: its redactor passes the text
    n = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert f"pending {card}: card {card}: egress:{lt.SECRET_PATTERN}:body" in step["stdout"], step
    assert KNOWN not in fake.sent_text()
    assert not any(op in ("IssueCreate", "IssueUpdate", "AttachmentCreate") for op, _ in fake.requests[n:])
