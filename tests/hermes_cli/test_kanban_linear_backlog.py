"""t_2a323da2: a card stored with status ``backlog`` on the Linear backend, end to end.

No kernel verb writes ``backlog`` (it is not in ``kanban_db.VALID_STATUSES``), but the column takes any text and a stored
card holds it, so these tests write it as SQL. It goes out as the team state ``Backlog`` (Linear type ``backlog``).
Offline: the real CLI over the recorded fakes, synthetic text only.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_recovery as recovery
from hermes_cli import kanban_linear_transport as lt
from hermes_cli import kanban_mirror_egress as eg
from hermes_cli import kanban_mirror_sender as kms
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_real_board import MUTATING, _counts, _ops
from tests.hermes_cli.test_kanban_linear_transport import _cli_board, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


def _store(tid: str, status: str) -> None:
    with contextlib.closing(kb.connect()) as conn, conn:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))


def _status(tid: str) -> str:
    with contextlib.closing(kb.connect()) as conn:
        return kb.get_task(conn, tid).status


def _sync() -> dict:
    lt._MEMO.clear()   # a sync tick is a new process
    return cli("linear-sync")


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    """(fake, card): a checkpointed linear board, not enrolled yet, whose one card is ``backlog``."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        send: deferred\n")
    with contextlib.closing(conn):
        tid = kb.create_task(conn, title="alpha card", body="synthetic note", assignee="lane-a")
    _store(tid, "backlog")
    return fake, tid


def _issue(fake, tid: str) -> dict:
    with contextlib.closing(kb.connect()) as conn:
        return fake.issues[_rid(conn, "card", tid)]


def test_every_status_the_store_can_hold_is_listed_or_refused_by_name():
    """A status added to the kernel without a Linear answer fails here."""
    assert kb.VALID_STATUSES - eg.STATUSES == set()
    assert eg.STATUSES - kb.VALID_STATUSES == {"backlog"}
    assert set(cap._LINEAR_INACTIVE) - eg.STATUSES == eg.REFUSED_STATUSES == {"cancelled"}
    assert "backlog" not in cap._LINEAR_INACTIVE   # live work: an enrollment includes it
    assert {s.capitalize() for s in eg.STATUSES} == set(kms.STATE_NAMES)


@pytest.mark.parametrize("status, refusal", [("cancelled", "cancelled"), ("private words", "status")])
def test_a_refused_status_is_named_only_when_it_is_a_known_one(status, refusal):
    rev = lo.Revision("card", "t_0000000a", 1, "00000000-0000-4000-8000-000000000001",
                      {"state": {"title": "alpha card", "body": "", "status": status}})
    assert lt.egress_refusal(rev) == f"card t_0000000a: egress:status_unapproved:{refusal}"


def test_dry_run_and_enrolment_send_a_backlog_card(board):
    fake, tid = board
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "status_unapproved" not in dry["stdout"], dry
    assert _counts(dry["stdout"])["cards"] == 1 and not set(_ops(fake)) & set(MUTATING)
    real = _sync()
    assert real["exit"] == 0 and "checkpoint: confirmed" in real["stdout"], real
    assert _issue(fake, tid)["state"] == "state-backlog"
    [record] = [a["metadata"]["card"] for a in _issue(fake, tid)["attachments"].values()]
    assert record["status"] == "backlog"
    n = len(fake.requests)
    assert _sync()["exit"] == 0 and not set(_ops(fake, n)) & set(MUTATING)   # reads back equal: nothing resent


def test_a_card_moved_to_backlog_and_back_keeps_syncing(board):
    fake, tid = board
    _store(tid, "ready")
    for status in ("ready", "backlog", "ready"):
        _store(tid, status)
        step = _sync()
        assert step["exit"] == 0, step
        assert _issue(fake, tid)["state"] == f"state-{status}"


def test_cold_rebuild_matches_the_checkpoint_and_shows_backlog(board, tmp_path, monkeypatch):
    _fake, tid = board
    assert _sync()["exit"] == 0
    cold(tmp_path, monkeypatch)
    matched()
    assert not kb.kanban_db_path().exists()
    shown = cli("show", tid, "--json")
    assert shown["exit"] == 0, shown
    record = json.loads(shown["stdout"])["recovery"]["record"]
    assert (record["availability"], record["status"]) == ("recorded", "backlog")
    assert recovery.location("default")[0].exists()


@pytest.mark.parametrize("state", ["state-ready", "state-running", "state-todo"])
def test_a_person_moving_the_issue_out_of_backlog_makes_nothing_claimable(board, state):
    fake, tid = board
    assert _sync()["exit"] == 0
    fake.person_edit(_issue(fake, tid)["id"], state=state)
    assert _sync()["exit"] == 3
    with contextlib.closing(kb.connect()) as conn:
        [(reason,)] = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (tid,)).fetchall()
    assert reason == f"status_request local=backlog linear={state.removeprefix('state-').capitalize()}"
    assert cli("claim", tid)["exit"] != 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.dispatch_once(conn, board="default", reconcile_orphans=False,
                                spawn_fn=lambda task, ws, board=None: None).spawned == []
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0
    assert _status(tid) == "backlog"


def test_a_ready_card_whose_issue_a_person_moved_to_backlog_is_not_claimed(board):
    """Before the next poll records it: the claim door itself reads the native state."""
    fake, tid = board
    _store(tid, "ready")
    assert _sync()["exit"] == 0
    fake.person_edit(_issue(fake, tid)["id"], state="state-backlog")
    step = cli("claim", tid)
    assert step["exit"] != 0 and "linear_status_request" in step["stderr"], step
    assert _status(tid) == "ready"
