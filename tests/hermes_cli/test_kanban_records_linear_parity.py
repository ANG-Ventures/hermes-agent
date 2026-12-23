"""The typed records on a Linear-backed board: the same rows and the same hooks as on the board it was enrolled from.

Offline: disposable boards, a fake transport. A person's issue and comments reach board ``a`` by the inbound poll;
board ``b`` is blank and is rebuilt from cursor zero from the same records.
"""
from __future__ import annotations

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_actors, kanban_db_attrs, kanban_records_decisions, kanban_records_reviews
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake

WS, TEAM, USER = "ws-synthetic", "team-kan", "user-0001"
ISSUE = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
INTAKE = intake.Enrollment("enr-synthetic", WS, TEAM)
COMMENTS = (lin.RemoteComment("8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", USER, "first"),
            lin.RemoteComment("92a3b4c5-d6e7-4cf3-a4b5-8091a2b3c4d5", USER, "RULED: yes"))


class FakeTransport:
    def __init__(self, *issues):
        self.issues = issues

    def list_issues(self, cursor):
        return lin.Page(self.issues if cursor is None else (), "c1")


def _issue(**kw):
    return lin.RemoteIssue(issue_id=ISSUE, workspace_id=WS, team_id=TEAM, actor=USER,
                           updated_at=kw.pop("at", "2026-12-16T10:00:00.000Z"), **kw)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, waits="shadow", attrs="shadow", actors="shadow", reviews="shadow", decisions="shadow")
    return home


def _board(home, name):
    kb.init_db(home / name)
    conn = kb.connect(home / name)
    e = cap.enroll(conn, "kan-synthetic")
    return conn, lin.InEnrollment(e.namespace, e.enrollment_id, INTAKE)


def _rows(conn):
    """Every record row without what differs by nature: row ids, event ids and times."""
    skip = {"id", "opened_event_id", "opened_at", "closed_at", "created_at", "set_at"}
    out = {}
    for table in (*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES):
        names = [c for c in rec.columns(conn, table) if c not in skip]
        out[table] = [tuple(r) for r in conn.execute(f"SELECT {', '.join(names)} FROM {table}")]
    return out


@pytest.fixture
def seen(monkeypatch):
    """What each hook was handed, by board file."""
    calls: list = []

    def where(conn):
        return conn.execute("PRAGMA database_list").fetchone()[2].rsplit("/", 1)[-1]

    def comment(module):
        def on_comment(conn, task_id, comment_id):
            row = conn.execute("SELECT author, body FROM task_comments WHERE id = ?", (comment_id,)).fetchone()
            calls.append((where(conn), module, task_id, *row))
        return on_comment
    for module in (kanban_actors, kanban_records_reviews, kanban_records_decisions):
        monkeypatch.setattr(module, "on_comment", comment(module.__name__))
    monkeypatch.setattr(kanban_db_attrs, "sync_body",
                        lambda conn, tid, body: calls.append((where(conn), "body", tid, body)))
    return lambda board: [c[1:] for c in calls if c[0] == board]


def test_a_board_rebuilt_from_linear_has_the_rows_and_hook_calls_of_the_original(home, seen):
    issue = _issue(title="from a person", description="Repo: x/y", comments=COMMENTS)
    a, enr_a = _board(home, "a.db")
    lin.poll(a, enr_a, FakeTransport(issue))
    b, enr_b = _board(home, "b.db")
    lin.rebuild(b, enr_b, FakeTransport(issue))
    tid = intake.candidate_task_id(INTAKE, ISSUE)
    rows = _rows(a)
    assert rows == _rows(b)
    assert [w[:3] for w in rows["task_waits"]] == [(tid, "park", "unknown")]   # the one kind a skeleton writer covers
    assert seen("a.db") == seen("b.db")
    author = f"linear:{USER}"
    assert [c for c in seen("b.db") if c[0] == kanban_actors.__name__] == [
        (kanban_actors.__name__, tid, author, "first"), (kanban_actors.__name__, tid, author, "RULED: yes")]
    assert [c[1] for c in seen("b.db") if c[0] == "body" and "Repo: x/y" in c[2]] == [tid]


def test_a_person_s_edit_and_comment_on_a_mirrored_card_reach_the_hooks_of_a_local_write(home, seen):
    conn, enr = _board(home, "a.db")
    tid = kb.create_task(conn, title="local", body="old")
    _, items = cap.read_batch(conn, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id, limit=100)
    cap.ack(conn, items, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id)
    lin.poll(conn, enr, FakeTransport(_issue(task_id=tid, description="Repo: a/b", comments=COMMENTS[:1])))
    remote = seen("a.db")
    kb.edit_task(conn, tid, body="Repo: a/b")
    kb.add_comment(conn, tid, f"linear:{USER}", "first")
    local = seen("a.db")[len(remote):]
    assert remote[1:] == local and len(local) == 4
