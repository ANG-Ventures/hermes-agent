"""t_b4f6da79 premise probe: native intake end to end with the mint moratorium flag ON."""
from __future__ import annotations

import contextlib

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_intake as kli
from tests.hermes_cli.test_kanban_linear_native_intake import (_board, _candidate, _cards, _native)
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, PERSON
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli


@pytest.mark.parametrize("denied", [None, [kli.MINTER]])
def test_native_person_issue_under_moratorium(tmp_path, monkeypatch, all_assignees_spawnable, denied):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    if denied is not None:
        cfg = kb.kanban_home() / "config.yaml"
        text = cfg.read_text(encoding="utf-8")
        assert "\nkanban:\n" in "\n" + text
        cfg.write_text(text.replace("kanban:\n", "kanban:\n  mint_moratorium:\n    denied_creators: %s\n"
                                    % denied, 1), encoding="utf-8")
        assert kb.mint_moratorium_denied_creators() == (kli.MINTER,)
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("on\n")
    _native(fake)
    step = cli("linear-sync")
    print(step)
    with contextlib.closing(kb.connect()) as conn:
        cards = _cards(conn)
        print("cards", cards, [kb.get_task(conn, c).status for c in cards])
        assert cards == [card := _candidate(conn)]
        task = kb.get_task(conn, card)
        assert task.status == "triage" and task.assignee is None
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id=?", (card,)).fetchone()[0] == 0
        assert kb.claim_task(conn, card) is None
        assert conn.execute("SELECT COUNT(*) FROM linear_intake_receipts WHERE task_id=?", (card,)).fetchone()[0] == 1
    again = cli("linear-sync")
    assert again["exit"] == 0 and "intake: created" not in again["stdout"], again
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card]


def test_stranger_issue_under_moratorium_default_list(tmp_path, monkeypatch, all_assignees_spawnable):
    """What main does today for a creator NOT on intake_creators with the flag on (report only)."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("on\n")
    _native(fake, creator="user-stranger")
    cli("linear-sync")
    with contextlib.closing(kb.connect()) as conn:
        print("STRANGER", [(c, kb.get_task(conn, c).status, kb.get_task(conn, c).assignee) for c in _cards(conn)])
