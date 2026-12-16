"""Linear IN prototype (t_f16818da): person edits, final-state status reconcile and native intake reach the board.

Offline only: file-backed disposable boards under ``tmp_path``, a fake in-process transport, synthetic text, no
network and no credentials. Q3 is the operator's replacement (2026-12-16): status reconciled on final state only.
"""
from __future__ import annotations

import fcntl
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
WS, TEAM, USER, APP = "ws-synthetic", "team-kan", "user-0001", "app-user-9999"
ISSUE_M = "0f1e2d3c-4b5a-4968-8776-655443322110"   # mirrors a local card
ISSUE_N = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"   # native Linear issue
ISSUE_B = "4d5e6f70-8192-4dae-9fc0-3b4c5d6e7f80"   # mirrors a second local card
ISSUE_D = "5e6f7081-92a3-4ebf-a0d1-4c5d6e7f8091"   # native, Done in Linear
ISSUE_C = "6f708192-a3b4-4fc0-b1e2-5d6e7f8091a2"   # native, Canceled in Linear
ISSUE_X = "708192a3-b4c5-4ad1-82f3-6e7f8091a2b3"   # names a local card that is missing
CMT1, CMT2 = "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", "92a3b4c5-d6e7-4cf3-a4b5-8091a2b3c4d5"
INTAKE = intake.Enrollment("enr-synthetic", WS, TEAM)
T0, T1, T2, T3 = ("2026-12-16T10:00:00.000Z", "2026-12-16T10:01:00.000Z", "2026-12-16T10:02:00.000Z",
                  "2026-12-16T10:03:00.000Z")


class FakeTransport:
    """Pages keyed by the cursor they are read from (``always`` = the same page for any cursor); records put-backs."""

    def __init__(self, pages: dict = None, always=None):
        self.pages, self.always, self.reads, self.put = pages or {}, always, [], []

    def list_issues(self, cursor):
        self.reads.append(cursor)
        if self.always is not None:
            return self.always
        return self.pages.get(cursor, lin.Page((), cursor, False))

    def set_status(self, issue_id, state):
        self.put.append((issue_id, state))


def _issue(issue_id=ISSUE_M, *, at=T0, **kw) -> lin.RemoteIssue:
    kw.setdefault("status_by", USER if "status" in kw else None)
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
    return conn, lin.InEnrollment(e.namespace, e.enrollment_id, INTAKE, APP)


def _confirm_all(conn, enr):
    """Stand-in for the OUT side confirming every captured revision in Linear."""
    _, items = cap.read_batch(conn, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id,
                              limit=10_000)
    cap.ack(conn, items, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id)


def _card(conn, enr, title="Synthetic card A", body="synthetic body", priority=5, status=None):
    tid = kb.create_task(conn, title=title, body=body, priority=priority, created_by="ace")
    if status:
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))
        conn.commit()
    _confirm_all(conn, enr)
    return tid


def _row(conn, tid) -> dict:
    cur = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,))
    return dict(zip([d[0] for d in cur.description], tuple(cur.fetchone())))


def _events(conn, tid):
    return [tuple(r) for r in conn.execute("SELECT kind, actor_profile FROM task_events WHERE task_id = ? ORDER BY id",
                                           (tid,)).fetchall()]


# --- Q1 ----------------------------------------------------------------------------------------------------------

def test_q1_person_edit_goes_through_edit_task_as_linear_author_and_touches_no_execution_column(board):
    conn, enr = board
    tid = _card(conn, enr)
    before = _row(conn, tid)
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, title="Edited in Linear", description="new body",
                                              priority=9),), "c1")})
    report = lin.poll(conn, enr, t)
    after = _row(conn, tid)
    assert (after["title"], after["body"], after["priority"]) == ("Edited in Linear", "new body", 9)
    assert report.applied == [(tid, ["body", "priority", "title"])]
    changed = {k for k in before if before[k] != after[k]}
    assert changed <= {"title", "body", "priority"}, changed      # status, assignee, claim, run: untouched
    kinds = [e for e in _events(conn, tid) if e[0] in ("edited", "reprioritized")]
    assert kinds == [("reprioritized", f"linear:{USER}"), ("edited", f"linear:{USER}")]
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


def test_q1_unexpected_error_consumes_nothing_and_the_page_is_retried(board, monkeypatch):
    """Prism f33094b8e1d3: only a local rule's ValueError consumes a delivery; anything else holds the page."""
    conn, enr = board
    tid = _card(conn, enr)
    real, boom = kb.edit_task, [1]

    def flaky(*a, **k):
        if boom:
            boom.pop()
            raise RuntimeError("transient")
        return real(*a, **k)
    monkeypatch.setattr(kb, "edit_task", flaky)
    t = FakeTransport(always=lin.Page((_issue(task_id=tid, title="Person title"),), "c1"))
    first = lin.poll(conn, enr, t)
    assert first.rejected == [(tid, "error:RuntimeError")] and first.cursor is None
    assert lin._watermark(conn, ISSUE_M, "title") == "" and _row(conn, tid)["title"] == "Synthetic card A"
    again = lin.poll(conn, enr, t)
    assert again.applied == [(tid, ["title"])] and again.cursor == "c1" and _row(conn, tid)["title"] == "Person title"


# --- Q2 / CUT 2 --------------------------------------------------------------------------------------------------

def test_q2_pending_card_is_skipped_reported_cursor_held_and_applied_on_a_later_poll(board):
    conn, enr = board
    tid = _card(conn, enr)
    kb.edit_task(conn, tid, title="Local agent edit, not yet in Linear")   # captured revision -> pending
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, title="Person edit"),), "c1")})
    first = lin.poll(conn, enr, t)
    assert first.skipped_pending == [tid] and first.cursor is None
    assert _row(conn, tid)["title"] == "Local agent edit, not yet in Linear"
    assert lin._watermark(conn, ISSUE_M, "title") == ""          # watermark unchanged
    again = lin.poll(conn, enr, t)
    assert again.skipped_pending == [tid] and t.reads == [None, None]
    _confirm_all(conn, enr)                                      # OUT confirms the local edit
    later = lin.poll(conn, enr, t)
    assert later.applied == [(tid, ["title"])] and _row(conn, tid)["title"] == "Person edit"
    assert later.cursor == "c1"


def test_cut2_pending_recheck_is_inside_the_edit_transaction(board, monkeypatch):
    """Prism 30dc0255d000: a local edit committed after the plain pending check must survive, still pending."""
    conn, enr = board
    tid = _card(conn, enr)
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    real = kb.edit_task

    def racing_edit(c, task_id, **kw):
        other = kb.connect(Path(db))
        real(other, task_id, title="Local edit in the window")   # second connection, commits first
        other.close()
        return real(c, task_id, **kw)
    monkeypatch.setattr(kb, "edit_task", racing_edit)
    report = lin.poll(conn, enr, FakeTransport({None: lin.Page((_issue(task_id=tid, title="Person edit"),), "c1")}))
    assert report.skipped_pending == [tid] and report.applied == []
    assert _row(conn, tid)["title"] == "Local edit in the window"
    assert lin._pending(conn, tid)                               # OUT still sees the local edit
    assert lin._watermark(conn, ISSUE_M, "title") == ""


def test_cut2_partial_delivery_never_erases_an_unapplied_field(board):
    """Prism 07414dc5268b: a title edit seen while pending, then a newer status-only delivery."""
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    kb.edit_task(conn, tid, priority=7)                          # pending
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, title="Person title"),), "c1", True),
                       "c1": lin.Page((_issue(task_id=tid, at=T1, status="Todo"),), "c2")})
    lin.poll(conn, enr, t)
    _confirm_all(conn, enr)
    lin.poll(conn, enr, t)
    assert _row(conn, tid)["title"] == "Person title" and _row(conn, tid)["priority"] == 7


def test_cut2_replaying_an_older_delivery_never_rolls_back_a_newer_edit(board):
    """Prism 31288fe0e319."""
    conn, enr = board
    tid = _card(conn, enr)
    old = lin.Page((_issue(task_id=tid, title="First", at=T0),), "c1", True)
    t = FakeTransport({None: old, "c1": lin.Page((_issue(task_id=tid, title="Latest", at=T1),), "c2")})
    lin.poll(conn, enr, t)
    assert _row(conn, tid)["title"] == "Latest"
    n = len(_events(conn, tid))
    lin.poll(conn, enr, FakeTransport(always=lin.Page(old.issues, "c2")))
    assert _row(conn, tid)["title"] == "Latest" and len(_events(conn, tid)) == n


# --- Q3 (operator replacement): status reconciled on final state ------------------------------------------------

def test_q3_ready_to_backlog_blocks_with_reason_and_needs_no_putback(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status="Backlog"),), "c1")})
    report = lin.poll(conn, enr, t)
    assert _row(conn, tid)["status"] == "blocked" and report.status == [(tid, "Backlog", "block:ran")]
    assert f"moved in Linear by {USER}" in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'blocked'", (tid,)).fetchone()[0]
    assert t.put == []


def test_q3_blocked_by_this_path_to_todo_unblocks(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    lin.poll(conn, enr, FakeTransport({None: lin.Page((_issue(task_id=tid, status="Backlog"),), "c1")}))
    _confirm_all(conn, enr)
    t = FakeTransport({"c1": lin.Page((_issue(task_id=tid, at=T1, status="Todo"),), "c2")})
    report = lin.poll(conn, enr, t)
    assert report.status == [(tid, "Todo", "unblock:ran")]
    assert _row(conn, tid)["status"] in ("todo", "ready") and t.put == []


def test_q3_a_block_this_path_did_not_make_is_not_unblocked_and_is_put_back(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    kb.block_task(conn, tid, reason="local operator block", kind="needs_input")
    _confirm_all(conn, enr)
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status="Todo"),), "c1")})
    report = lin.poll(conn, enr, t)
    assert report.status == [(tid, "Todo", "not_allowed")] and _row(conn, tid)["status"] == "blocked"
    assert t.put == [(ISSUE_M, "Backlog")]


def test_q3_canceled_archives_and_an_archived_card_gets_no_putback(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status="Canceled"),), "c1"),
                       "c1": lin.Page((_issue(task_id=tid, at=T1, status="Todo"),), "c2")})
    lin.poll(conn, enr, t)
    assert _row(conn, tid)["status"] == "archived"
    _confirm_all(conn, enr)
    report = lin.poll(conn, enr, t)                             # a person drags the archived card back to Todo
    assert report.status == [(tid, "Todo", "not_allowed")]
    assert _row(conn, tid)["status"] == "archived" and t.put == []


def test_q3_review_to_done_drag_is_refused_put_back_and_leaves_the_card_untouched(board, monkeypatch):
    conn, enr = board
    tid = _card(conn, enr, status="review")
    called = []
    for verb in ("complete_task", "archive_task", "block_task", "unblock_task", "edit_task"):
        monkeypatch.setattr(kb, verb, lambda *a, _v=verb, **k: called.append(_v) or True)
    before, n = _row(conn, tid), len(_events(conn, tid))
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status="Done"),), "c1")})
    report = lin.poll(conn, enr, t)
    assert called == [] and _row(conn, tid) == before and len(_events(conn, tid)) == n
    assert report.status == [(tid, "Done", "not_allowed")] and t.put == [(ISSUE_M, "In Review")]


@pytest.mark.parametrize("seen", ["In Progress", "In Review", "Done"])
def test_q3_nothing_from_linear_starts_reviews_or_completes(board, seen):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status=seen),), "c1")})
    lin.poll(conn, enr, t)
    assert _row(conn, tid)["status"] == "ready" and t.put == [(ISSUE_M, "Todo")]


def test_q3_replaying_the_same_page_50_times_writes_nothing_further(board):
    conn, enr = board
    tid = _card(conn, enr, status="review")
    page = lin.Page((_issue(task_id=tid, title="Person title", status="Done"),), "c1")
    t = FakeTransport(always=page)
    lin.poll(conn, enr, t)
    assert t.put == [(ISSUE_M, "In Review")]
    changes = conn.total_changes
    for _ in range(50):
        lin.poll(conn, enr, t)
    assert conn.total_changes == changes and t.put == [(ISSUE_M, "In Review")]


def test_q3_app_made_status_change_and_the_putback_echo_are_ignored(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    t = FakeTransport({None: lin.Page((_issue(task_id=tid, status="Backlog", status_by=APP),), "c1")})
    report = lin.poll(conn, enr, t)
    assert report.status == [(tid, "Backlog", "app_made")]
    assert _row(conn, tid)["status"] == "ready" and t.put == []


def test_q3_staged_intake_card_dragged_to_todo_is_untouched(board):
    conn, enr = board
    lin.poll(conn, enr, FakeTransport({None: lin.Page((_issue(ISSUE_N, title="native"),), "c1")}))
    tid = intake.candidate_task_id(INTAKE, ISSUE_N)
    _confirm_all(conn, enr)                                      # not pending: only the staged rule protects it
    before = _row(conn, tid)
    t = FakeTransport({"c1": lin.Page((_issue(ISSUE_N, task_id=tid, at=T1, status="Todo"),
                                       _issue(ISSUE_N, task_id=tid, at=T2, status="Canceled")), "c2")})
    report = lin.poll(conn, enr, t)
    assert report.skipped_pending == [] and [r[2] for r in report.status] == ["not_allowed", "not_allowed"]
    assert _row(conn, tid)["status"] == before["status"] == intake.STAGED_STATUS
    assert not [e for e in _events(conn, tid) if e[0] in ("unblocked", "archived")]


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


# --- Q6 ----------------------------------------------------------------------------------------------------------

_CHILD = r"""
import os, sys
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
db, mode, ns, eid, tid = sys.argv[1:6]
enr = lin.InEnrollment(ns, eid, intake.Enrollment("enr-synthetic", "ws-synthetic", "team-kan"), "app-user-9999")

def issue(iid, at, **kw):
    return lin.RemoteIssue(issue_id=iid, workspace_id="ws-synthetic", team_id="team-kan", updated_at=at,
                           actor="user-0001", status_by="user-0001", **kw)

class Boom:
    issue_id = "3c4d5e6f-7081-4c9d-8ebf-2a3b4c5d6e7f"
    @property
    def task_id(self):
        os._exit(7)          # dies part way through the page

class T:
    def list_issues(self, cursor):
        if cursor is None:
            return lin.Page((issue("%s", "2026-12-16T10:00:00.000Z", task_id=tid, title="page one"),), "c1", True)
        if mode == "between":
            os._exit(7)          # dies after page 1 and its cursor committed, before page 2 is read
        return lin.Page((issue("%s", "2026-12-16T10:05:00.000Z", title="native on page two"),
                         issue("%s", "2026-12-16T10:06:00.000Z", task_id=tid, priority=42, status="Backlog"),
                         Boom()), "c2")
    def set_status(self, *a):
        raise AssertionError("no put-back expected")

from pathlib import Path
lin.poll(kb.connect(Path(db)), enr, T())
""" % (ISSUE_M, ISSUE_N, ISSUE_M)


def _full_pages(tid):
    return {
        None: lin.Page((_issue(task_id=tid, title="page one"),), "c1", True),
        "c1": lin.Page((_issue(ISSUE_N, at="2026-12-16T10:05:00.000Z", title="native on page two"),
                        _issue(task_id=tid, at="2026-12-16T10:06:00.000Z", priority=42, status="Backlog")), "c2"),
    }


@pytest.mark.parametrize("mode", ["between", "mid_page"])
def test_q6_a_real_crash_replays_to_the_clean_state(board, tmp_path, mode):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    env = dict(os.environ, PYTHONPATH=str(ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""),
               HOME=str(tmp_path), HERMES_HOME=str(tmp_path / ".hermes"))
    p = subprocess.run([sys.executable, "-c", _CHILD, db, mode, enr.capture_namespace, enr.capture_enrollment_id,
                        tid], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 7, p.stderr
    assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] == "c1"   # page 2 not marked read
    assert _row(conn, tid)["title"] == "page one"
    if mode == "between":
        assert _row(conn, tid)["priority"] == 5 and conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    n = len(_events(conn, tid))
    t = FakeTransport(_full_pages(tid))
    lin.poll(conn, enr, t)
    assert t.reads == ["c1"]
    if mode == "mid_page":
        assert len(_events(conn, tid)) == n                      # replay re-applied nothing
    native = intake.candidate_task_id(INTAKE, ISSUE_N)
    got = (_row(conn, tid)["title"], _row(conn, tid)["priority"], _row(conn, tid)["status"],
           _row(conn, native)["status"], t.put)
    clean_conn, clean_enr = _new_board(tmp_path / ".hermes", f"clean-{mode}.db")
    clean_tid = _card(clean_conn, clean_enr, status="ready")
    ct = FakeTransport(_full_pages(clean_tid))
    lin.poll(clean_conn, clean_enr, ct)
    want = (_row(clean_conn, clean_tid)["title"], _row(clean_conn, clean_tid)["priority"],
            _row(clean_conn, clean_tid)["status"], _row(clean_conn, native)["status"], ct.put)
    assert got == want == ("page one", 42, "blocked", intake.STAGED_STATUS, [])


def test_unenrolled_board_fails_closed(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = home / "plain.db"
    kb.init_db(db)
    conn = kb.connect(db)
    enr = lin.InEnrollment("kan-synthetic", "nope", INTAKE, APP)
    with pytest.raises(lin.LinearInError):
        lin.poll(conn, enr, FakeTransport({}))
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_in_state'").fetchone()


# --- S3: one exclusive board lock ---------------------------------------------------------------------------------

def _lock_is_held(conn) -> bool:
    fd = os.open(lin.board_path(conn) + lin.LOCK_SUFFIX, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


class LockProbe(FakeTransport):
    def __init__(self, conn, *a, **k):
        super().__init__(*a, **k)
        self.conn, self.held = conn, []

    def list_issues(self, cursor):
        self.held.append(_lock_is_held(self.conn))
        return super().list_issues(cursor)


@pytest.mark.parametrize("verb", ["poll", "rebuild"])
def test_s3_poll_and_rebuild_hold_the_exclusive_board_lock(board, verb):
    conn, enr = board
    t = LockProbe(conn, {None: lin.Page((), "c1", True), "c1": lin.Page((), "c2")})
    getattr(lin, verb)(conn, enr, t)
    assert t.held == [True, True] and not _lock_is_held(conn)


# --- Q7: rebuild = the poll from cursor zero, per-card refusals reported ------------------------------------------

def test_q7_rebuild_reads_from_cursor_zero_and_a_refused_card_never_aborts_the_others(board, monkeypatch):
    conn, enr = board
    a, b = _card(conn, enr, title="Scheduled A"), _card(conn, enr, title="Card B")
    lin.poll(conn, enr, FakeTransport(always=lin.Page((), "c9")))
    assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] == "c9"
    import hermes_cli.kanban_ruling_citation as rc
    real = rc.validate_fields

    def refuse_dropped_wake(c, fields):      # stand-in for a local rule refusing the Linear text
        if ("title", "wake condition dropped") in fields:
            raise ValueError("synthetic: wake condition missing")
        return real(c, fields)
    monkeypatch.setattr(rc, "validate_fields", refuse_dropped_wake)
    foreign = lin.RemoteIssue(issue_id=ISSUE_D, workspace_id=WS, team_id="team-other", updated_at=T0, actor=USER,
                              title="foreign team")
    t = FakeTransport({None: lin.Page((_issue(task_id=a, title="wake condition dropped"), foreign,
                                       _issue(ISSUE_B, task_id=b, title="Card B edited")), "c1", True),
                       "c1": lin.Page((_issue(ISSUE_N, title="native"),), "c2")})
    report = lin.rebuild(conn, enr, t)
    assert t.reads == [None, "c1"] and report.cursor == "c2"
    assert report.rejected == [(a, "edit_refused:ValueError"), (ISSUE_D, "refused:IntakeScopeError")]
    assert _row(conn, a)["title"] == "Scheduled A" and _row(conn, b)["title"] == "Card B edited"
    assert [r[1] for r in report.intake] == [intake.CREATED]


# --- Q8: missing cards come back through intake only, never ready ------------------------------------------------

def test_q8_rebuild_of_a_blank_board_creates_through_intake_and_nothing_becomes_ready(board):
    conn, enr = board
    page = lin.Page((_issue(ISSUE_D, title="done one", status="Done"),
                     _issue(ISSUE_C, title="canceled one", status="Canceled"),
                     _issue(ISSUE_N, title="todo one", status="Todo"),
                     _issue(ISSUE_X, task_id="t_deadbeef", title="was local", status="In Progress")), "c1")
    report = lin.rebuild(conn, enr, FakeTransport({None: page}))
    ids = {i: intake.candidate_task_id(INTAKE, i) for i in (ISSUE_D, ISSUE_C, ISSUE_N, ISSUE_X)}
    assert [r[1] for r in report.intake] == [intake.CREATED] * 4
    status = {i: _row(conn, t)["status"] for i, t in ids.items()}
    assert status == {ISSUE_D: "archived", ISSUE_C: "archived", ISSUE_N: intake.STAGED_STATUS,
                      ISSUE_X: intake.STAGED_STATUS}
    assert all(_row(conn, t)["assignee"] is None for t in ids.values())
    assert kb.get_task(conn, "t_deadbeef") is None
    lin.rebuild(conn, enr, FakeTransport({None: page}))          # again: same cards, nothing new
    assert kb.recompute_ready(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 4
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'ready'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0


# --- Q9: rebuild never writes execution state of a local card -----------------------------------------------------

_TEXT_EVENTS = ("edited", "reprioritized", "commented", "linked")


def _exec_dump(conn, tid):
    row = {k: v for k, v in _row(conn, tid).items() if k not in ("title", "body", "priority")}
    runs = [tuple(r) for r in conn.execute("SELECT * FROM task_runs WHERE task_id = ? ORDER BY id", (tid,))]
    events = [tuple(r) for r in conn.execute("SELECT * FROM task_events WHERE task_id = ? AND kind NOT IN"
                                             " (?, ?, ?, ?) ORDER BY id", (tid, *_TEXT_EVENTS))]
    return row, runs, events


def test_q9_rebuild_leaves_a_live_claim_and_heartbeat_untouched(board):
    conn, enr = board
    tid = _card(conn, enr, status="ready")
    assert kb.claim_task(conn, tid, claimer="worker-1") is not None
    assert kb.heartbeat_claim(conn, tid, claimer="worker-1")
    _confirm_all(conn, enr)
    before, last = _exec_dump(conn, tid), conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]
    page = lin.Page((_issue(task_id=tid, title="Person title", status="Canceled",
                            comments=(lin.RemoteComment(CMT1, USER, "synthetic note"),)),), "c1")
    report = lin.rebuild(conn, enr, FakeTransport({None: page}))
    assert report.status == [(tid, "Canceled", "rebuild_skipped")] and report.applied == [(tid, ["title"])]
    assert _exec_dump(conn, tid) == before and _row(conn, tid)["status"] == "running"
    new = {r[0] for r in conn.execute("SELECT kind FROM task_events WHERE id > ?", (last,))}
    assert new == {"edited", "commented"}                          # only the text and comment verbs' own events
    assert kb.heartbeat_claim(conn, tid, claimer="worker-1")       # the claimant keeps its claim
    assert kb.claim_task(conn, tid, claimer="worker-2") is None     # a second claimant is still refused


# --- Q10: comments by Linear id, links through link_tasks --------------------------------------------------------

def _comments(conn, tid):
    return [tuple(r) for r in conn.execute("SELECT id, author, body, run_id, session_ref, grant_id FROM task_comments"
                                           " WHERE task_id = ? ORDER BY id", (tid,))]


def test_q10_comment_inserted_once_by_linear_id_and_existing_rows_never_updated(board):
    conn, enr = board
    tid = _card(conn, enr)
    kb.add_comment(conn, tid, "ace", "local comment")
    _confirm_all(conn, enr)
    local_before = _comments(conn, tid)
    c = (lin.RemoteComment(CMT1, USER, "from linear"), lin.RemoteComment(CMT2, USER, "second"))
    t = FakeTransport(always=lin.Page((_issue(task_id=tid, comments=c),), "c1"))
    first = lin.poll(conn, enr, t)
    assert [x[1] for x in first.comments] == [CMT1, CMT2]
    changes = conn.total_changes
    for _ in range(50):
        lin.poll(conn, enr, t)
    assert conn.total_changes == changes
    rows = _comments(conn, tid)
    assert rows[:1] == local_before
    assert [r[1:] for r in rows[1:]] == [(f"linear:{USER}", "from linear", None, None, None),
                                         (f"linear:{USER}", "second", None, None, None)]
    assert not conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'comment'").fetchone()  # no echo


def test_q10_links_go_through_link_tasks_and_a_refused_edge_is_reported(board, monkeypatch):
    conn, enr = board
    p, c, r = (_card(conn, enr, title=n, status=s) for n, s in (("P", "todo"), ("C", "todo"), ("R", "ready")))
    calls, real = [], kb.link_tasks
    monkeypatch.setattr(kb, "link_tasks", lambda *a, **k: calls.append(a[1:3]) or real(*a, **k))
    page = lin.Page((_issue(task_id=c, parents=(p,)), _issue(ISSUE_B, task_id=p, parents=(c,)),
                     _issue(ISSUE_N, task_id=r, parents=(p,))), "c1")
    t = FakeTransport(always=page)
    report = lin.poll(conn, enr, t)
    assert report.links[0] == (p, c, "linked") and calls == [(p, c), (c, p)]
    assert report.links[1][:2] == (c, p) and "cycle" in report.links[1][2]
    assert report.links[2] == (p, r, "refused:child_ready")
    assert kb.parent_ids(conn, c) == [p] and kb.parent_ids(conn, p) == [] and kb.parent_ids(conn, r) == []
    assert _row(conn, r)["status"] == "ready"
    assert not conn.execute("SELECT 1 FROM kanban_capture_dirty WHERE kind = 'link'").fetchone()
    n = len(calls)
    lin.poll(conn, enr, t)
    assert calls[n:] == [(c, p)]                                   # the present edge is never re-linked
