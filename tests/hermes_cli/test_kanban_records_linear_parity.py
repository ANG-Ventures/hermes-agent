"""The typed records on a Linear-backed board: what a rebuild gives back of the board it was enrolled from.

Offline: disposable boards, a fake Linear. Two comparisons: a card that starts in Linear (polled board against rebuilt
board, equal), and a card that starts locally and is sent (local board against rebuilt board: :data:`NOT_REPRODUCED` is
the exact list of differences, so a new one fails and so does one a slice removed without editing the list).
"""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from hermes_cli import kanban_actors, kanban_db_attrs, kanban_db_waits, kanban_records_decisions, kanban_records_reviews
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_records_schema as krs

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
    """Every record row and added column without what differs by nature: row ids, event ids and times."""
    skip = {"id", "opened_event_id", "opened_at", "closed_at", "created_at", "set_at"}
    out = {}
    for table in (*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES):
        names = [c for c in rec.columns(conn, table) if c not in skip]
        out[table] = [tuple(r) for r in conn.execute(f"SELECT {', '.join(names)} FROM {table}")]
    for group in (rec.D2_COLUMNS, rec.D3_COLUMNS):
        for table, names in group.items():
            for c in names.split():
                out[f"{table}.{c}"] = [r[0] for r in conn.execute(f"SELECT {c} FROM {table} WHERE {c} IS NOT NULL")]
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
    monkeypatch.setattr(kanban_records_reviews, "on_event",
                        lambda conn, tid, kind, payload, **kw: calls.append((where(conn), "event", tid, kind)))
    return lambda board: [c[1:] for c in calls if c[0] == board]


def _assert_every_write_reached_its_hook(conn, calls):
    def got(what):
        return [c[1:] for c in calls if c[0] == what]
    events = [tuple(r) for r in conn.execute("SELECT task_id, kind FROM task_events ORDER BY id")]
    comments = [tuple(r) for r in conn.execute("SELECT task_id, author, body FROM task_comments ORDER BY id")]
    assert events and got("event") == events
    assert got(kanban_actors.__name__) == got(kanban_records_decisions.__name__) == comments
    assert dict(got("body")) == dict(tuple(r) for r in conn.execute("SELECT id, body FROM tasks"))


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
    _assert_every_write_reached_its_hook(b, seen("b.db"))
    author = f"linear:{USER}"
    assert [c for c in seen("b.db") if c[0] == kanban_actors.__name__] == [
        (kanban_actors.__name__, tid, author, "first"), (kanban_actors.__name__, tid, author, "RULED: yes")]
    assert [c[1] for c in seen("b.db") if c[0] == "body" and "Repo: x/y" in c[2]] == [tid]


def test_a_person_s_edit_and_comment_on_a_mirrored_card_reach_the_hooks_of_a_local_write(home, seen):
    conn, enr = _board(home, "a.db")
    tid = kb.create_task(conn, title="local", body="old")
    _, items = cap.read_batch(conn, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id, limit=100)
    cap.ack(conn, items, namespace=enr.capture_namespace, enrollment_id=enr.capture_enrollment_id)
    created = len(seen("a.db"))
    lin.poll(conn, enr, FakeTransport(_issue(task_id=tid, description="Repo: a/b", comments=COMMENTS[:1])))
    remote = seen("a.db")
    kb.edit_task(conn, tid, body="Repo: a/b")
    kb.add_comment(conn, tid, f"linear:{USER}", "first")
    local = seen("a.db")[len(remote):]
    assert remote[created:] == local and len(local) == 6


# --- a card that starts locally -----------------------------------------------------------------------------------

# One seeded row per table. Required columns only.
SEED = {
    "card_prs": dict(repo="x/y", number=1, role="implements", source="handback", created_at=1),
    "review_cycles": dict(opened_at=1),
    "pr_verdicts": dict(verdict="approve", kind="operator", by_actor="apollo", proof="operator", record="{}", created_at=1),
    "decisions": dict(kind="ruling", subject="card", value="yes", by_actor="ace", proof="operator", created_at=1),
    "close_conditions": dict(kind="merge", state="open", set_by="ace", proof="operator", set_at=1),
    "pr_holds": dict(blocks="all", cause="operator", reason="r", set_by="apollo", set_proof="operator", set_at=1),
    "pr_changes": dict(repo="x/y", number=1, head_sha="a" * 40, base_ref="main", merge_base="b" * 40, change_id="c",
                       proof="first", computed_at=1),
    "pr_links": dict(repo="x/y", number=1, kind="lands_after", to_repo="x/y", to_number=2, set_by="ace",
                     proof="operator", created_at=1),
    "task_attrs": dict(name="requires", value="docker", source="flag", set_at=1),
    "task_link_releases": dict(parent_id="t_0", released_at=1, released_why="merged"),
    "run_workers": dict(run_id=1, process_host="h", pid=1, fingerprint="f", recorded_by="launcher", state="live",
                        spawned_at=1),
    "workspaces": dict(id="ws_1", host="h", path="/p", kind="scratch", state="live", created_at=1, updated_at=1),
    "owed_wakes": dict(id="ow_1", cause_event_id=1, recipient="cnv_1", trigger="completed", state="owed", created_at=1,
                       updated_at=1),
    "board_identity": dict(singleton=1, board_id="brd_1", slug="a", created_at=1),
}
CARD_KEY = {"task_link_releases": "child_id", "workspaces": "owner_task_id"}
NO_CARD = {"pr_changes", "pr_links", "board_identity"}

# What the local board has and the rebuilt one lacks, and the slice that removes the difference. "never": the row is
# about this machine, this file or this chat, and another board must not claim it.
NOT_REPRODUCED = {
    "card_prs": "A6", "review_cycles": "A6", "pr_verdicts": "A6", "decisions": "A6", "close_conditions": "A6",
    "pr_holds": "A6",
    "pr_changes": "never: about a PR, on the default board; H8 computes it again",
    "pr_links": "never: about a PR, on the default board",
    "task_attrs": "P1", "task_link_releases": "L1",
    "run_workers": "never", "workspaces": "never", "owed_wakes": "never", "board_identity": "never",
    "tasks.close_kind": "L1", "tasks.assignee_actor": "K2", "tasks.creator_actor": "K2", "tasks.card_kind": "D3-22",
    "tasks.home_kind": "never", "tasks.home_conversation_id": "never", "tasks.home_actor_id": "never",
    "tasks.creator_session_id": "never", "tasks.creator_class": "never",
    "task_comments.actor_id": "C2", "task_comments.actor_kind": "C2", "task_comments.actor_proof": "C2",
    "task_comments.via_child": "C2",
    "task_runs.role": "never", "kanban_notify_subs.conversation_id": "never",
}
# (kind, target, source) the rebuilt board lacks, and has in addition. Slice W1 types both; A6 brings the declared one
# back. The added one is right: the sync stages a missing card as blocked whatever its status was.
WAITS = {"ready": ([], [("unknown", None, "trigger")]),
         "blocked": ([("pr_merged", "x/y#1", "declared")], [])}


def _seed(conn, tid):
    def insert(table, row):
        conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    for table, row in SEED.items():
        insert(table, row if table in NO_CARD else {**row, CARD_KEY.get(table, "task_id"): tid})
    if not conn.execute("SELECT 1 FROM task_runs").fetchone():   # blocking a card already wrote one
        insert("task_runs", dict(task_id=tid, status="done", started_at=1))
    insert("kanban_notify_subs", dict(task_id=tid, platform="x", chat_id="1", created_at=1))
    for group in (rec.D2_COLUMNS, rec.D3_COLUMNS):
        for table, names in group.items():
            conn.execute(f"UPDATE {table} SET " + ", ".join(f"{c} = 1" for c in names.split()))


def _linear(home, name, fake):
    conn = kb.connect(home / name)
    transport = wire._transport(conn, fake)
    e = cap.enrollment(conn)
    return conn, transport, lin.InEnrollment(e.namespace, e.enrollment_id, intake.Enrollment(wire.NS, wire.ORG, wire.TEAM))


def _lost_and_added(local, rebuilt, tid, new_id):
    """``{table: (rows only the local board has, rows only the rebuilt one has)}``, the two card ids made equal."""
    def plain(rows, card):
        return [repr(r).replace(card, "CARD") for r in rows]
    out = {}
    for table in local:
        a, b = plain(local[table], tid), plain(rebuilt[table], new_id)
        if a != b:
            out[table] = (len([r for r in a if r not in b]), len([r for r in b if r not in a]))
    return out


@pytest.mark.parametrize("status", ["ready", "blocked"])
def test_a_local_card_rebuilt_from_linear_differs_exactly_where_listed(home, seen, monkeypatch, status):
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, transport, _enr = _linear(home, "a.db", fake)
    tid = kb.create_task(a, title="alpha card", body="synthetic fixture note")
    if status == "blocked":
        assert kb.block_task(a, tid, kind="needs_input", reason="r", waits=["pr_merged:x/y#1"])
        declared = [e.payload["waits"] for e in kb.list_events(a, tid) if e.kind == "blocked"]
        for kind, target in declared[0]:   # what slice W1 will write from the event
            kanban_db_waits.open_wait(a, tid, scope="park", kind=kind, target=target)
    kb.add_comment(a, tid, "lane-a", "synthetic comment one")
    _seed(a, tid)
    assert lo.flush(a, tid, transport).status == lo.CONFIRMED
    iid = wire._rid(a, "card", tid)
    b, transport, enr = _linear(home, "b.db", fake)
    lin.rebuild(b, enr, transport)
    assert kb.list_tasks(b) == []   # limit of the sync: a card no person touched in Linear is not delivered
    fake.person_edit(iid)
    lin.rebuild(b, enr, transport)

    (card,) = kb.list_tasks(b)
    assert (kb.get_task(a, tid).status, card.status) == (status, "blocked")
    assert card.id == intake.candidate_task_id(enr.intake, iid) != tid   # the rebuilt card is a new card
    local, rebuilt = _rows(a), _rows(b)
    assert set(local) - {"task_waits"} == set(NOT_REPRODUCED), "a new table or column must be listed"
    waits = [[(w.kind, w.target, w.source) for w in kanban_db_waits.open_waits(c, i)] for c, i in ((a, tid), (b, card.id))]
    assert ([w for w in waits[0] if w not in waits[1]], [w for w in waits[1] if w not in waits[0]]) == WAITS[status]
    assert _lost_and_added(local, rebuilt, tid, card.id) == {
        **dict.fromkeys(NOT_REPRODUCED, (1, 0)), "task_waits": tuple(map(len, WAITS[status]))}
    assert kb.list_comments(b, card.id) == []   # limit of the sync: a comment this app sent is not imported
    _assert_every_write_reached_its_hook(a, seen("a.db"))
    _assert_every_write_reached_its_hook(b, seen("b.db"))


def test_the_comparison_covers_every_record_table_and_column():
    """The list above is only exact when the comparison sees everything the schema block creates."""
    db = sqlite3.connect(":memory:")
    db.executescript(krs.TABLES_SQL)
    made = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")}
    assert made == {*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES} == {*SEED, "task_waits"}
    assert {(t, c) for t, c, _ddl in krs.COLUMNS} == {
        (t, c) for group in (rec.D2_COLUMNS, rec.D3_COLUMNS) for t, names in group.items() for c in names.split()}


def test_a_release_in_favour_of_the_person_s_text_reaches_the_body_hook(home, seen, monkeypatch):
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    conn, transport, _enr = _linear(home, "a.db", fake)
    tid = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    assert lo.flush(conn, tid, transport).status == lo.CONFIRMED
    fake.person_edit(wire._rid(conn, "card", tid), description="synthetic person text")
    kb.edit_task(conn, tid, body="synthetic record green")
    assert lo.flush(conn, tid, transport).status == lo.CONFLICT
    lo.clear_conflict(conn, tid, transport, stands="person")
    assert "synthetic person text" in kb.get_task(conn, tid).body
    _assert_every_write_reached_its_hook(conn, seen("a.db"))


def test_a_dispatcher_warning_reaches_the_comment_hook(home, seen):
    conn, _enr = _board(home, "a.db")
    a, b = (kb.create_task(conn, title=t) for t in "ab")
    kb._record_dispatch_collision_warning(conn, a, [(b, ["hermes_cli/x.py"])])
    assert [len(kb.list_comments(conn, t)) for t in (a, b)] == [1, 1]
    _assert_every_write_reached_its_hook(conn, seen("a.db"))
