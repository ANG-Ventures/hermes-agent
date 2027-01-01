"""t_01dae1d5: the dispatcher's own comment on a card never makes the dispatcher refuse that card ``linear_pending``.

Before: a dispatch pass wrote its collision warning on a card and claimed the card seconds later. The warning was an unsent
change, the claim's flush ran out of its budget behind a busy ``linear-sync``, and the card waited for the next pass, which
wrote the next warning. Offline: Linear is the recorded fake; synthetic text only.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_out as lo
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SHARED = "src/shared.py"


@pytest.fixture
def ready(tmp_path, monkeypatch, all_assignees_spawnable):
    """``(card, fake)``: a ready card, all of it in Linear, whose body names a file a running card reported as changed."""
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED)
    with contextlib.closing(conn):
        source = kb.create_task(conn, title="alpha card", body="", assignee="lane-a")
    assert cli("linear-sync")["exit"] == 0 and cli("claim", source)["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, source, "lane-a", "```json\n" + json.dumps({"changed_files": [SHARED]}) + "\n```")
        card = kb.create_task(conn, title="bravo card", body=f"Change `{SHARED}`.", assignee="lane-a")
    assert cli("linear-sync")["exit"] == 0
    return card, fake


def _tick_while_a_sync_holds_the_lock(monkeypatch):
    """One dispatch pass whose claim flush cannot finish in its budget."""
    monkeypatch.setattr(lo, "FLUSH_BUDGET_SECONDS", 0.3)
    spawned: list = []
    with contextlib.closing(kb.connect()) as conn, lo.board_sync_lock(conn):
        result = kb.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id), board="default")
    return result, spawned


def test_a_card_is_claimed_in_the_pass_that_wrote_a_collision_warning_on_it(ready, monkeypatch):
    card, fake = ready
    result, spawned = _tick_while_a_sync_holds_the_lock(monkeypatch)
    assert [new for new, _, _ in result.collision_warnings] == [card]
    assert result.claim_refusals == {} and spawned == [card]

    assert cli("linear-sync")["exit"] == 0   # not dropped: the next sync sends it
    assert any(f"{card} overlaps" in c["body"] for c in fake.comments.values())


def test_a_comment_of_anybody_else_still_holds_the_claim(ready, monkeypatch):
    card, _ = ready
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", "read this first")
    result, spawned = _tick_while_a_sync_holds_the_lock(monkeypatch)
    assert lo.REFUSE_PENDING in result.claim_refusals[card] and spawned == []
