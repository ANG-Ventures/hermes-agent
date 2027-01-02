"""``pr_branches``: whose PR a head branch says it is, recorded when the branch is read and answered from the record."""
from __future__ import annotations

import argparse
import os
import sqlite3
import time

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_close_dry_run as dry
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_records_prs as krp
from hermes_cli import kanban_records_rebuild as rebuild
from hermes_cli import record_switch
from hermes_cli.kanban_pr_gate import PrRef

REPO = "ang-ventures/hermes-home"
REF, PR = PrRef("ANG-Ventures/hermes-home", 7), f"{REPO}#7"
CARD, OTHER = "t_0000000a", "t_0000000b"
HEADS = {"owner": f"worker/{CARD}-x", "foreign": f"worker/{OTHER}-x", "both": f"worker/{OTHER}-{CARD}", "operator": "apollo/fix",
         "operator_card": f"apollo/{CARD}-x", "no_card": "feature/x", "absent": "", "unknown": None}


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _mode(home, mode):
    rec.switch(home, prs=mode)
    record_switch.mode("prs", fresh=True)


def _gate(head, metadata=None, owner_of=op._parsed_owner):
    lists = {name: [] for name in ("unowned", "owned", "pending")}
    got = op.open_pr_refs(f"see {REF}", metadata=metadata, query_fn=lambda *_: {"state": "OPEN", "head_ref": head},
                          task_id=CARD, owner_of=owner_of, **lists)
    return [str(r) for r in got], {k: [str(r) for r in v] for k, v in lists.items()}


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("declared", [None, {"pr_url": f"{REPO}#8"}])
@pytest.mark.parametrize("name", HEADS)
def test_the_gate_answers_alike_and_leaves_the_row(home, conn, name, declared, mode):
    _mode(home, mode)
    want = _gate(HEADS[name], declared)

    def owner_of(ref, head_ref):
        return krp.head_found(conn, ref, head_ref, source="completion", task_id=CARD)
    assert _gate(HEADS[name], declared, owner_of) == want
    rows = conn.execute("SELECT repo, number, head_ref FROM pr_branches WHERE number = 7").fetchall()
    assert [tuple(r) for r in rows] == ([(REPO, 7, HEADS[name])] if HEADS[name] else [])


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
@pytest.mark.parametrize("earlier", [None, HEADS["foreign"]])
def test_a_dry_run_answers_for_the_branch_it_read(home, conn, earlier, mode):
    """Its write is rolled back: there is no row, or the one of the branch's old name."""
    _mode(home, mode)
    if earlier:
        krp.head_found(conn, REF, earlier, source="completion", task_id=CARD)
    with dry.scope(argparse.Namespace(kanban_action="complete", dry_run=True)):
        assert krp.head_found(conn, REF, HEADS["owner"], source="completion", task_id=CARD).is_card(CARD)
    assert [r[0] for r in conn.execute("SELECT head_ref FROM pr_branches")] == ([earlier] if earlier else [])


def test_a_renamed_branch_replaces_the_row_and_an_unread_one_leaves_it(home, conn):
    _mode(home, "on")
    for head in (HEADS["owner"], HEADS["foreign"]):
        krp.head_found(conn, REF, head, source="completion", task_id=CARD)
    assert krp.head_found(conn, REF, None, source="completion", task_id=CARD) == op.HeadOwner()
    assert [r[0] for r in conn.execute("SELECT head_ref FROM pr_branches")] == [HEADS["foreign"]]


def _timed_out(conn, monkeypatch, handback, lookup=None):
    tid = kb.create_task(conn, title="t", assignee="worker", max_runtime_seconds=60)
    assert kb.claim_task(conn, tid)
    kbd._set_worker_pid(conn, tid, os.getpid())
    old = int(time.time()) - 120
    conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (old, tid))
    conn.execute("UPDATE task_runs SET started_at = ? WHERE task_id = ?", (old, tid))
    monkeypatch.setattr(kbd, "_route_timed_out_handback", lambda *a: False)   # refused: nobody hands the PR back
    kbd.enforce_max_runtime(conn, signal_fn=lambda *a: None, handback_fn=lookup or (lambda *a: handback))
    return tid


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_dead_run_that_pushed_leaves_its_pr(home, conn, monkeypatch, mode):
    _mode(home, mode)
    tid = _timed_out(conn, monkeypatch, {"pr": PR, "sha": "a" * 40, "url": None})
    assert kb.get_task(conn, tid).status == "ready"
    assert [(r.repo, r.number, r.role, r.source) for r in krp.prs_for_card(tid)] == [(REPO, 7, "implements", "branch")]
    other = _timed_out(conn, monkeypatch, None)
    assert krp.prs_for_card(other) == []


def test_the_walk_records_only_the_card_s_branch(home, conn, monkeypatch):
    _mode(home, "on")
    pulls = [{"number": 6, "head": {"ref": HEADS["foreign"], "sha": "b" * 40}},
             {"number": 7, "head": {"ref": HEADS["owner"], "sha": "a" * 40}, "html_url": None}]
    monkeypatch.setattr(kbd, "_card_repo", lambda *a: REPO)
    monkeypatch.setattr(kbd, "_run_start_head", lambda *a: None)
    monkeypatch.setattr(kbd, "_gh_json", lambda path: pulls)
    monkeypatch.setattr(kbd, "_pushed_during_run", lambda *a: True)
    assert kbd.timed_out_handback_pr(conn, CARD, 1)["pr"] == PR
    assert [tuple(r) for r in conn.execute("SELECT number, source, found_for FROM pr_branches")] == [(7, "timeout", CARD)]


def test_a_failing_row_fails_the_killed_run_s_write_whole(home, conn, monkeypatch):
    monkeypatch.setattr(krp, "_link", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("boom")))
    _timed_out(conn, monkeypatch, {"pr": PR, "sha": "a" * 40, "url": None})   # the pass goes on with the next card
    assert [tuple(r) for r in conn.execute("SELECT t.status, r.ended_at FROM tasks t JOIN task_runs r ON r.task_id = t.id")] == [
        ("running", None)]


def test_a_refused_branch_row_does_not_end_the_killed_run_without_its_pr(home, conn, monkeypatch):
    pulls = [{"number": 7, "head": {"ref": HEADS["owner"], "sha": "a" * 40}, "html_url": None}]
    monkeypatch.setattr(kbd, "_card_repo", lambda *a: REPO)
    monkeypatch.setattr(kbd, "_run_start_head", lambda *a: None)
    monkeypatch.setattr(kbd, "_gh_json", lambda path: pulls)
    monkeypatch.setattr(kbd, "_pushed_during_run", lambda *a: True)
    conn.execute("CREATE TEMP TRIGGER no_row BEFORE INSERT ON main.pr_branches BEGIN SELECT RAISE(ABORT, 'boom'); END")
    # Only the branch of CARD names a card, so the walk is asked about that one.
    tid = _timed_out(conn, monkeypatch, None, lookup=lambda c, _, at: kbd.timed_out_handback_pr(c, CARD, at))
    assert conn.execute("SELECT t.status, r.ended_at FROM tasks t JOIN task_runs r ON r.task_id = t.id WHERE t.id = ?",
                        (tid,)).fetchone()[:] == ("running", None)


def test_the_branch_write_leaves_the_home_check_to_the_card_s_own_write(home, conn):
    """A gate reads branches between two GitHub calls. The home-session check belongs to the write that changes the card."""
    pending = {"task_id": CARD, "action": "complete", "actor": None, "done": False, "result": None}
    token = kb._PENDING_HOME_CHECK.set(pending)
    try:
        krp.head_found(conn, REF, HEADS["owner"], source="completion", task_id=CARD)
        assert not pending["done"]
        assert kb._PENDING_HOME_CHECK.get() is pending and conn.execute("SELECT count(*) FROM pr_branches").fetchone()[0] == 1
    finally:
        kb._PENDING_HOME_CHECK.reset(token)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_refused_hand_back_of_a_dead_run_is_retried(home, conn, monkeypatch, mode):
    _mode(home, mode)
    tid = _timed_out(conn, monkeypatch, {"pr": PR, "sha": "a" * 40, "url": None})
    with kb.write_txn(conn):   # what the real route leaves when it is refused
        kb._append_event(conn, tid, "timed_out_handback_refused", {"handback_pr": PR})

    class Open:
        def resolve(self, repo, number):
            return "OPEN"
    assert kb.check_respawn_guard(conn, tid, pr_state_resolver=Open()) is None


def test_a_rebuild_believes_a_branch_find_of_a_killed_run_only(home, conn):
    for outcome, want in (("completed", []), ("timed_out", [(REPO, 7)])):
        tid = kb.create_task(conn, title="t", assignee="worker")
        conn.execute("INSERT INTO task_runs (task_id, profile, status, outcome, metadata, started_at, ended_at) "
                     "VALUES (?, 'worker', ?, ?, ?, 1, 1)", (tid, outcome, outcome, '{"handback_pr": "%s"}' % PR))
        assert [key for card, _, _, key in rebuild._own(conn, "1") if card == tid] == want
