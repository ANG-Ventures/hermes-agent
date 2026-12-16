"""Linear IN prototype (t_f16818da): person edits, status requests and native intake reach the local board.

Offline only: file-backed disposable boards under ``tmp_path``, a fake in-process transport, synthetic text, no
network and no credentials. One test per property Q1..Q6 of the card (several for Q3/Q5).
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake

ROOT = Path(__file__).resolve().parents[2]
WS, TEAM, USER = "ws-synthetic", "team-kan", "user-0001"
ISSUE_M = "0f1e2d3c-4b5a-4968-8776-655443322110"   # mirrors a local card
ISSUE_N = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"   # native Linear issue
ISSUE_T = "2b3c4d5e-6f70-4b8c-9dae-1f2a3b4c5d6e"   # tombstoned
INTAKE = intake.Enrollment("enr-synthetic", WS, TEAM)


class FakeTransport:
    """Pages keyed by the cursor they are read from; records every put-back."""

    def __init__(self, pages: dict):
        self.pages, self.reads, self.put = pages, [], []

    def list_issues(self, cursor):
        self.reads.append(cursor)
        return self.pages.get(cursor, lin.Page((), cursor, False))

    def set_status(self, issue_id, state, change_id):
        self.put.append((issue_id, state, change_id))


def _issue(issue_id=ISSUE_M, *, at="2026-12-16T10:00:00.000Z", **kw) -> lin.RemoteIssue:
    return lin.RemoteIssue(issue_id=issue_id, workspace_id=WS, team_id=TEAM, updated_at=at, actor=USER, **kw)


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    return _new_board(home, "kanban-linear-in-test.db")


def _new_board(home: Path, name: str):
    db = home / name
    kb.init_db(db)
    conn = kb.connect(db)
    e = cap.enroll(conn, "kan-synthetic")
    return conn, lin.InEnrollment(e.namespace, e.enrollment_id, INTAKE)


def _confirm_all(conn, enr):
    """Stand-in for the OUT side confirming every captured revision in Linear."""
    _, items = cap.read_batch(conn, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id,
                              limit=10_000)
    cap.ack(conn, items, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id)


def _card(conn, enr, title="Synthetic card A", body="synthetic body", priority=5):
    tid = kb.create_task(conn, title=title, body=body, priority=priority, created_by="ace")
    _confirm_all(conn, enr)
    return tid


def _row(conn, tid) -> dict:
    cur = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,))
    return dict(zip([d[0] for d in cur.description], tuple(cur.fetchone())))


def _requests(conn):
    return [tuple(r) for r in conn.execute("SELECT change_id, task_id, to_state, outcome, reason, local_status FROM "
                                           "linear_status_requests ORDER BY change_id").fetchall()]


# --- Q1 ----------------------------------------------------------------------------------------------------------

def test_q1_person_edit_goes_through_edit_task_as_linear_author_and_touches_no_execution_column(board):
    conn, enr = board
    tid = _card(conn, enr)
    before = _row(conn, tid)
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, title="Edited in Linear", description="new body",
                                              priority=9, status=lin.StatusChange("chg-q1", "Done", "Ready")),),
                                      "c1")})
    report = lin.poll(conn, enr, t)
    after = _row(conn, tid)
    assert (after["title"], after["body"], after["priority"]) == ("Edited in Linear", "new body", 9)
    assert report.applied == [(tid, ["body", "priority", "title"])]
    changed = {k for k in before if before[k] != after[k]}
    assert changed <= {"title", "body", "priority"}, changed      # status, assignee, claim, run: untouched
    kinds = conn.execute("SELECT kind, actor_profile FROM task_events WHERE task_id = ? AND kind IN "
                         "('edited', 'reprioritized') ORDER BY id", (tid,)).fetchall()
    assert [tuple(k) for k in kinds] == [("reprioritized", f"linear:{USER}"), ("edited", f"linear:{USER}")]
    assert not lin._pending(conn, tid)                           # our own revision is confirmed, not left pending


def test_q1_local_validation_refusal_reports_and_keeps_local_value(board, monkeypatch):
    conn, enr = board
    tid = _card(conn, enr)

    def refuse(conn, fields):
        raise ValueError("synthetic validation refusal")
    import hermes_cli.kanban_ruling_citation as rc
    monkeypatch.setattr(rc, "validate_fields", refuse)
    report = lin.poll(conn, enr, FakeTransport({None: lin.Page((_issue(task_id=tid, title="bad"),), "c1")}))
    assert report.rejected == [(tid, "edit_refused:ValueError")]
    assert _row(conn, tid)["title"] == "Synthetic card A"


# --- Q2 ----------------------------------------------------------------------------------------------------------

def test_q2_pending_card_is_skipped_reported_and_applied_on_a_later_poll(board):
    conn, enr = board
    tid = _card(conn, enr)
    kb.edit_task(conn, tid, title="Local agent edit, not yet in Linear")   # captured revision -> pending
    assert lin._pending(conn, tid)
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, title="Person edit"),), "c1")})
    first = lin.poll(conn, enr, t)
    assert first.skipped_pending == [tid]
    assert _row(conn, tid)["title"] == "Local agent edit, not yet in Linear"
    again = lin.poll(conn, enr, t)                               # still pending: still skipped
    assert again.skipped_pending == [tid] and t.reads[-1] == "c1"
    _confirm_all(conn, enr)                                      # OUT confirms the local edit
    later = lin.poll(conn, enr, t)
    assert later.applied == [(tid, ["title"])] and _row(conn, tid)["title"] == "Person edit"


# --- Q3 ----------------------------------------------------------------------------------------------------------

def test_q3_status_change_is_a_request_run_once_with_one_putback_under_50_replays(board):
    conn, enr = board
    tid = _card(conn, enr)
    status0 = _row(conn, tid)["status"]
    page = lin.Page((_issue(task_id=tid, status=lin.StatusChange("chg-1", "Blocked", "Ready")),), "c1")
    t = FakeTransport({None: page, "c1": page})
    lin.poll(conn, enr, t, cursor=None)
    assert _row(conn, tid)["status"] == status0                  # poll never writes tasks.status
    assert _requests(conn) == [("chg-1", tid, "Blocked", None, None, None)]
    assert lin.apply_requests(conn, enr, t) == [("chg-1", "applied", "verb_ran")]
    assert _row(conn, tid)["status"] == "blocked"
    for _ in range(50):
        lin.poll(conn, enr, t, cursor=None)
        assert lin.apply_requests(conn, enr, t) == []
    assert _requests(conn) == [("chg-1", tid, "Blocked", "applied", "verb_ran", "blocked")]
    assert t.put == [(ISSUE_M, "Blocked", "chg-1")]
    blocks = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'blocked'", (tid,))
    assert blocks.fetchone()[0] == 1


@pytest.mark.parametrize("via", ["local_review", "linear_from_review"])
def test_q3_done_from_review_is_always_refused_and_local_status_put_back(board, monkeypatch, via):
    conn, enr = board
    tid = _card(conn, enr)
    if via == "local_review":
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (tid,))
        conn.commit()
    called = []
    monkeypatch.setattr(kb, "complete_task", lambda *a, **k: called.append(a) or True)
    local = _row(conn, tid)["status"]
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status=lin.StatusChange("chg-d", "Done", "Review")),),
                                      "c1")})
    lin.poll(conn, enr, t)
    assert lin.apply_requests(conn, enr, t) == [("chg-d", "refused", "review_to_done_needs_local_approval")]
    assert called == [] and _row(conn, tid)["status"] == local
    assert t.put == [(ISSUE_M, local.capitalize(), "chg-d")]


def test_q3_request_matching_local_status_needs_no_putback(board):
    conn, enr = board
    tid = _card(conn, enr)
    local = _row(conn, tid)["status"]
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status=lin.StatusChange("chg-echo", local.capitalize())),),
                                      "c1")})
    lin.poll(conn, enr, t)
    assert lin.apply_requests(conn, enr, t) == [("chg-echo", "applied", "already_local_status")]
    assert t.put == []                                           # our own put-back echoed back: no loop


def test_q3_crash_between_verb_and_outcome_never_reruns_the_verb(board):
    conn, enr = board
    tid = _card(conn, enr)
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status=lin.StatusChange("chg-x", "Blocked")),), "c1")})
    lin.poll(conn, enr, t)
    conn.execute("UPDATE linear_status_requests SET attempted_at = 1 WHERE change_id = 'chg-x'")
    conn.commit()
    assert lin.apply_requests(conn, enr, t) == [("chg-x", "refused", "interrupted_before_outcome")]
    assert _row(conn, tid)["status"] != "blocked"
    assert t.put == [(ISSUE_M, _row(conn, tid)["status"].capitalize(), "chg-x")]


# --- Q4 ----------------------------------------------------------------------------------------------------------

def test_q4_native_issue_goes_through_intake_once_and_gets_the_same_id_in_two_fresh_boards(board, tmp_path):
    conn, enr = board
    native = _issue(ISSUE_N, title="Synthetic native issue", description="line 1\nline 2")
    t = FakeTransport({None: lin.Page((native,), "c1", True), "c1": lin.Page((native,), "c2")})
    first = lin.poll(conn, enr, t)
    tid = intake.candidate_task_id(INTAKE, ISSUE_N)
    assert first.intake == [(ISSUE_N, intake.CREATED, tid, None), (ISSUE_N, intake.EXISTING, tid, None)]
    row = _row(conn, tid)
    assert (row["status"], row["assignee"]) == (intake.STAGED_STATUS, None)
    assert intake.decode_card(row["title"], row["body"]) == ("Synthetic native issue", "line 1\nline 2")
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    conn2, enr2 = _new_board(tmp_path / ".hermes", "kanban-linear-in-second.db")
    second = lin.poll(conn2, enr2, FakeTransport({None: lin.Page((native,), "c1")}))
    assert second.intake == [(ISSUE_N, intake.CREATED, tid, None)]


# --- Q5 ----------------------------------------------------------------------------------------------------------

def test_q5_tombstoned_issue_is_never_created_or_updated(board):
    conn, enr = board
    tid = _card(conn, enr)
    kb.edit_task(conn, tid, title="local pending")              # pending: the person edit waits in the inbox
    t = FakeTransport({
        None: lin.Page((_issue(ISSUE_M, task_id=tid, title="queued edit",
                               status=lin.StatusChange("chg-t", "Blocked")),
                        _issue(ISSUE_T, title="tombstoned native", tombstoned=True)), "c1", True),
        "c1": lin.Page((_issue(ISSUE_M, task_id=tid, tombstoned=True, at="2026-12-16T10:01:00.000Z"),), "c2", True),
        "c2": lin.Page((_issue(ISSUE_T, title="tombstoned native again", at="2026-12-16T10:02:00.000Z"),
                        _issue(ISSUE_M, task_id=tid, title="after tombstone", at="2026-12-16T10:03:00.000Z")),
                       "c3"),
    })
    lin.poll(conn, enr, t)
    _confirm_all(conn, enr)
    lin.poll(conn, enr, t)
    assert _row(conn, tid)["title"] == "local pending"
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1          # no intake card for ISSUE_T
    assert lin.apply_requests(conn, enr, t) == []
    assert _requests(conn) == [("chg-t", tid, "Blocked", "refused", "tombstoned", None)]
    assert t.put == [] and _row(conn, tid)["status"] != "blocked"


# --- Q6 ----------------------------------------------------------------------------------------------------------

_CHILD = r"""
import os, sys
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
db, mode, ns, eid, tid = sys.argv[1:6]
enr = lin.InEnrollment(ns, eid, intake.Enrollment("enr-synthetic", "ws-synthetic", "team-kan"))

def issue(iid, at, **kw):
    return lin.RemoteIssue(issue_id=iid, workspace_id="ws-synthetic", team_id="team-kan", updated_at=at,
                           actor="user-0001", **kw)

class Boom:
    issue_id, tombstoned = "3c4d5e6f-7081-4c9d-8ebf-2a3b4c5d6e7f", False
    workspace_id, team_id, updated_at, actor = "ws-synthetic", "team-kan", "2026-12-16T10:07:00.000Z", "user-0001"
    task_id = title = description = priority = None
    @property
    def status(self):
        os._exit(7)          # dies with the page transaction open

class T:
    def list_issues(self, cursor):
        if cursor is None:
            return lin.Page((issue("%s", "2026-12-16T10:00:00.000Z", task_id=tid, title="page one"),), "c1", True)
        if mode == "between":
            os._exit(7)          # dies after page 1 committed, before page 2 is read
        return lin.Page((issue("%s", "2026-12-16T10:05:00.000Z", title="native on page two"),
                         issue("%s", "2026-12-16T10:06:00.000Z", task_id=tid, priority=42,
                               status=lin.StatusChange("chg-6", "Blocked")),
                         Boom()), "c2")
    def set_status(self, *a):
        raise AssertionError("no put-back in poll")

from pathlib import Path
lin.poll(kb.connect(Path(db)), enr, T())
""" % (ISSUE_M, ISSUE_N, ISSUE_M)


def _full_pages(tid):
    return {
        None: lin.Page((_issue(task_id=tid, title="page one"),), "c1", True),
        "c1": lin.Page((_issue(ISSUE_N, at="2026-12-16T10:05:00.000Z", title="native on page two"),
                        _issue(task_id=tid, at="2026-12-16T10:06:00.000Z", priority=42,
                               status=lin.StatusChange("chg-6", "Blocked"))), "c2"),
    }


@pytest.mark.parametrize("mode", ["between", "mid_page"])
def test_q6_page_is_one_transaction_and_a_real_crash_replays_to_the_clean_state(board, tmp_path, mode):
    conn, enr = board
    tid = _card(conn, enr)
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    env = dict(os.environ, PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
               HOME=str(tmp_path), HERMES_HOME=str(tmp_path / ".hermes"))
    p = subprocess.run([sys.executable, "-c", _CHILD, db, mode, enr.capture_namespace, enr.capture_enrollment_id,
                        tid], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 7, p.stderr
    # page 1 committed and applied; nothing of page 2 (the crashed page) is on disk
    assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] == "c1"
    assert _row(conn, tid)["title"] == "page one" and _row(conn, tid)["priority"] == 5
    assert _requests(conn) == [] and conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM linear_in_inbox").fetchone()[0] == 0
    # replay from the stored cursor reaches the same state as a run that never crashed
    t = FakeTransport(_full_pages(tid))
    lin.poll(conn, enr, t)
    assert t.reads == ["c1"]
    lin.apply_requests(conn, enr, t)
    native = intake.candidate_task_id(INTAKE, ISSUE_N)
    got = (_row(conn, tid)["title"], _row(conn, tid)["priority"], _row(conn, tid)["status"],
           _row(conn, native)["status"], _requests(conn), t.put)
    clean_conn, clean_enr = _new_board(tmp_path / ".hermes", f"clean-{mode}.db")
    clean_tid = _card(clean_conn, clean_enr)
    ct = FakeTransport(_full_pages(clean_tid))
    lin.poll(clean_conn, clean_enr, ct)
    lin.apply_requests(clean_conn, clean_enr, ct)
    want = (_row(clean_conn, clean_tid)["title"], _row(clean_conn, clean_tid)["priority"],
            _row(clean_conn, clean_tid)["status"], _row(clean_conn, native)["status"],
            [(c, tid if t_ == clean_tid else t_, *r) for c, t_, *r in _requests(clean_conn)], ct.put)
    assert got == want
    assert got[:3] == ("page one", 42, "blocked")


def test_unenrolled_board_fails_closed(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = home / "plain.db"
    kb.init_db(db)
    conn = kb.connect(db)
    enr = lin.InEnrollment("kan-synthetic", "nope", INTAKE)
    with pytest.raises(lin.LinearInError):
        lin.poll(conn, enr, FakeTransport({}))
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_in_state'").fetchone()
