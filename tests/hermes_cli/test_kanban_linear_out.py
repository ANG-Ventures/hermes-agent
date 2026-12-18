"""Linear backend OUT prototype (t_dfee554a): pending from captured revisions, confirmed flush, claim gate.

Synthetic boards and text only; the transport is an in-memory fake with injected faults. No network.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_append as la
from hermes_cli import kanban_linear_comment_ops as ops
from hermes_cli import kanban_linear_out as lo
from hermes_cli.kanban_linear_intake import Enrollment as IntakeEnrollment

REPO = Path(__file__).resolve().parents[2]
NS = "synthetic-linear-out"


class FakeLinear:
    """Remote store keyed by remote id. ``faults`` is a list consumed one per send:
    ok | lost_reply (written, then raise) | timeout (not written, raise) | mangle (written altered) |
    rewrite (the provider stores another description) | normalize (the provider normalizes the texts).
    ``read_faults`` likewise per read: ok | fail (raise) | absent (None).
    H1: like the real transport, a card's description is stored without the local ``origin:`` header
    (:func:`lo.split_body`) and a read hands it back under the card's CURRENT local header (read from ``conn``'s
    database file, when given). A fake that echoed the sent payload, header included, was a wrong contract: Linear never holds the header."""

    def __init__(self, conn=None) -> None:
        self.store: dict[str, dict] = {}
        self.sends: list[lo.Revision] = []
        self.faults: list[str] = []
        self.read_faults: list[str] = []
        self.db = conn.execute("PRAGMA database_list").fetchone()[2] if conn is not None else None
        self.cards: dict[str, str] = {}

    def send(self, rev: lo.Revision):
        self.sends.append(rev)
        fault = self.faults.pop(0) if self.faults else "ok"
        if fault == "timeout":
            raise TimeoutError("synthetic timeout")
        stored = json.loads(json.dumps(rev.payload))
        if rev.kind == "card" and "body" in (stored.get("state") or {}):
            stored["state"]["body"] = lo.split_body(stored["state"]["body"])[1]
            self.cards[rev.remote_id] = rev.key
        if fault == "mangle":
            stored["mangled"] = True
        elif fault in ("rewrite", "normalize"):
            st = stored["state"]
            st["body"] = "rewritten by the provider" if fault == "rewrite" else lo.normalize(st["body"])
            st["title"] = lo.normalize(st["title"])
        self.store[rev.remote_id] = stored
        if fault == "lost_reply":
            raise ConnectionError("synthetic lost reply")
        return {"success": True}

    def read(self, kind: str, remote_id: str):
        fault = self.read_faults.pop(0) if self.read_faults else "ok"
        if fault == "fail":
            raise OSError("synthetic read outage")
        if fault == "absent":
            return None
        stored = self.store.get(remote_id)
        if self.db is None or remote_id not in self.cards or stored is None:
            return stored
        with contextlib.closing(sqlite3.connect(self.db)) as db:   # any thread: a flush may read from its own
            row = db.execute("SELECT body FROM tasks WHERE id = ?", (self.cards[remote_id],)).fetchone()
        stored = json.loads(json.dumps(stored))
        stored["state"]["body"] = lo.split_body(row[0] if row else "")[0] + (stored["state"]["body"] or "")
        return stored


@pytest.fixture
def board(tmp_path, all_assignees_spawnable):
    path = tmp_path / "enrolled.db"
    conn = kb.connect(path)
    yield path, conn
    conn.close()


def _enrolled(conn):
    lo.enroll(conn, NS)
    return lo.Gate(FakeLinear(conn))


def _confirm_all(conn, transport):
    for (tid,) in conn.execute("SELECT id FROM tasks").fetchall():
        assert lo.flush(conn, tid, transport).status == lo.CONFIRMED


def _reasons(conn, tid):
    return [r[0] for r in conn.execute(
        "SELECT json_extract(payload, '$.reason') FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' "
        "ORDER BY id", (tid,)).fetchall()]


# --- P1: pending is derived ---------------------------------------------------------------------

def test_p1_pending_is_exactly_unconfirmed_captured_revisions(board):
    _, conn = board
    a = kb.create_task(conn, title="alpha", body="synthetic", assignee="lane-a")
    gate = _enrolled(conn)
    assert lo.card_state(conn, a) == lo.PENDING  # enrollment snapshot: never confirmed
    _confirm_all(conn, gate.transport)
    assert lo.card_state(conn, a) == lo.CONFIRMED
    kb.edit_task(conn, a, priority=3)  # a captured field: pending again, no flag set by anyone
    assert lo.unconfirmed(conn, a) and lo.card_state(conn, a) == lo.PENDING
    assert lo.flush(conn, a, gate.transport).status == lo.CONFIRMED
    kb.add_comment(conn, a, "tester", "synthetic comment")  # a comment is the card's revision too
    assert lo.card_state(conn, a) == lo.PENDING


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
def test_p1_process_killed_between_commit_and_send_leaves_card_pending(board):
    path, conn = board
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    gate = _enrolled(conn)
    _confirm_all(conn, gate.transport)
    code = textwrap.dedent(f"""
        import os, signal, sys
        from pathlib import Path
        sys.path.insert(0, {str(REPO)!r})
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_linear_out as lo
        class Dies:
            def read(self, kind, rid):
                return None
            def send(self, rev):
                os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
        conn = kb.connect(Path({str(path)!r}))
        kb.edit_task(conn, {a!r}, priority=7)   # the verb commits
        lo.flush(conn, {a!r}, Dies())           # killed at the send
    """)
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), capture_output=True, text=True,
                          env=dict(os.environ, PYTHONPATH=str(REPO)), timeout=120)
    assert proc.returncode == -getattr(signal, "SIGKILL", signal.SIGTERM), proc.stderr[-2000:]
    assert conn.execute("SELECT priority FROM tasks WHERE id = ?", (a,)).fetchone()[0] == 7
    assert lo.card_state(conn, a) == lo.PENDING
    assert kb.claim_task(conn, a, linear_out=gate) is None and _reasons(conn, a)[-1] == lo.REFUSE_PENDING
    out = lo.flush(conn, a, gate.transport)
    assert out.status == lo.CONFIRMED and lo.card_state(conn, a) == lo.CONFIRMED


# --- P2: flush confirms only on an exact readback ----------------------------------------------

def test_p2_flush_sends_in_generation_order_and_confirms_on_exact_match(board):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    kb.add_comment(conn, a, "tester", "first")
    kb.edit_task(conn, a, priority=2)
    out = lo.flush(conn, a, gate.transport)
    assert out.status == lo.CONFIRMED and out.sent == 2 and out.confirmed == 2
    gens = [r.generation for r in gate.transport.sends]
    assert gens == sorted(gens) and [r.kind for r in gate.transport.sends] == ["comment", "card"]
    assert gate.transport.store[gate.transport.sends[-1].remote_id]["state"]["priority"] == 2


@pytest.mark.parametrize("fault,read_fault,status,reason", [
    ("lost_reply", "absent", lo.PENDING, "send_uncertain"),
    ("timeout", "ok", lo.PENDING, "send_uncertain"),
    ("ok", "fail", lo.PENDING, "read_failed"),
    ("mangle", "ok", lo.CONFLICT, "readback_mismatch"),
])
def test_p2_faults_leave_card_pending_with_typed_outcome(board, fault, read_fault, status, reason):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    t = gate.transport
    t.faults = [fault]
    # first read (before send) sees nothing; the second (readback) gets the injected fault
    t.read_faults = ["ok", read_fault]
    out = lo.flush(conn, a, t)
    assert (out.status, out.reason) == (status, reason)
    assert lo.card_state(conn, a) == status != lo.CONFIRMED


def test_p2_uncertain_create_is_never_resent_under_a_new_id(board):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    t = gate.transport
    t.faults, t.read_faults = ["lost_reply"], ["ok", "absent"]  # landed remotely, reply and readback lost
    assert lo.flush(conn, a, t).status == lo.PENDING
    out = lo.flush(conn, a, t)  # reads first: the landed create is confirmed, nothing resent
    assert out.status == lo.CONFIRMED and out.sent == 0 and len(t.sends) == 1
    t.faults = ["timeout"]
    kb.edit_task(conn, a, priority=4)
    assert lo.flush(conn, a, t).status == lo.PENDING
    assert lo.flush(conn, a, t).status == lo.CONFIRMED
    assert len({r.remote_id for r in t.sends if r.kind == "card"}) == 1  # one id for the card, every send


def test_p2_conflict_is_sticky_and_not_resent(board):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    gate.transport.faults = ["mangle"]
    assert lo.flush(conn, a, gate.transport).status == lo.CONFLICT
    n = len(gate.transport.sends)
    assert lo.flush(conn, a, gate.transport) == lo.Outcome(lo.CONFLICT, "conflict_recorded")
    assert len(gate.transport.sends) == n


# --- P3: the claim is the one gate ---------------------------------------------------------------

def test_p3_claim_refuses_pending_conflict_and_parent_states_with_distinct_reasons(board):
    _, conn = board
    gate = _enrolled(conn)
    t = gate.transport
    a = kb.create_task(conn, title="pending card", assignee="lane-a")
    assert kb.claim_task(conn, a, linear_out=gate) is None
    b = kb.create_task(conn, title="conflict card", assignee="lane-a")
    t.faults = ["mangle"]
    lo.flush(conn, b, t)
    assert kb.claim_task(conn, b, linear_out=gate) is None
    # a parent that is done locally but whose completion is not confirmed in Linear gates the child
    p = kb.create_task(conn, title="parent", assignee="lane-a")
    c = kb.create_task(conn, title="child", assignee="lane-a", parents=[p])
    for tid in (p, c):
        assert lo.flush(conn, tid, t).status == lo.CONFIRMED
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (p,))
    kb.recompute_ready(conn)
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (c,)).fetchone()[0] == "ready"
    assert lo.flush(conn, c, t).status == lo.CONFIRMED  # the child's own release is confirmed; the parent is not
    assert kb.claim_task(conn, c, linear_out=gate) is None
    q = kb.create_task(conn, title="conflict parent", assignee="lane-a")
    d = kb.create_task(conn, title="child 2", assignee="lane-a", parents=[q])
    lo.flush(conn, d, t)
    t.faults = ["mangle"]
    lo.flush(conn, q, t)
    conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (q,))
    kb.recompute_ready(conn)
    lo.flush(conn, d, t)
    assert kb.claim_task(conn, d, linear_out=gate) is None
    assert [_reasons(conn, x)[-1] for x in (a, b, c, d)] == [
        lo.REFUSE_PENDING, lo.REFUSE_CONFLICT, lo.REFUSE_PARENT_PENDING, lo.REFUSE_PARENT_CONFLICT]
    assert lo.flush(conn, p, t).status == lo.CONFIRMED  # parent's completion confirmed: child claimable
    assert kb.claim_task(conn, c, linear_out=gate) is not None


def _dump(conn):
    rows = {}
    for table in ("tasks", "task_runs", "task_events"):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        skip = {"id", "created_at", "started_at", "claim_expires", "claim_lock", "payload", "task_id",
                "current_run_id", "boottime"}
        keep = [c for c in cols if c not in skip]
        rows[table] = sorted(map(tuple, conn.execute(f"SELECT {', '.join(keep)} FROM {table}").fetchall()),
                             key=repr)
    return rows


def test_p3_unenrolled_claim_is_identical_with_and_without_the_argument(tmp_path, all_assignees_spawnable):
    dumps = []
    for name, kwargs in (("default.db", {}), ("explicit-none.db", {"linear_out": None})):
        conn = kb.connect(tmp_path / name)
        p = kb.create_task(conn, title="parent", assignee="lane-a")
        c = kb.create_task(conn, title="child", assignee="lane-a", parents=[p])
        results = [kb.claim_task(conn, c, **kwargs) is None, kb.claim_task(conn, p, **kwargs) is not None,
                   kb.claim_task(conn, p, **kwargs) is None]
        dumps.append((results, _dump(conn)))
        conn.close()
    assert dumps[0] == dumps[1] and dumps[0][0] == [True, True, True]


def test_p3_eight_concurrent_claimants_on_a_confirmed_card_yield_one_winner(board):
    path, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    assert lo.flush(conn, a, gate.transport).status == lo.CONFIRMED
    barrier, wins, errors = threading.Barrier(8), [], []

    def claimant(i):
        try:
            c = kb.connect(path)
            barrier.wait()
            if kb.claim_task(c, a, claimer=f"claimant-{i}", linear_out=gate) is not None:
                wins.append(i)
            c.close()
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(repr(exc))

    threads = [threading.Thread(target=claimant, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(60)
    assert not errors and len(wins) == 1


# --- P4: agent text edits written directly, detect-and-hold (Q3 option B) ----------------------

ENR = IntakeEnrollment(enrollment_id="enr-synthetic", workspace_id="ws-synthetic", team_id="team-synthetic")
APP = "app-synthetic"


class FakeComments:
    """The append coordinator's three callbacks over an in-memory comment store."""

    def __init__(self) -> None:
        self.rows: dict[str, tuple] = {}

    def locate(self, issue_id):
        return la.ReadScope(ENR.workspace_id, ENR.team_id, issue_id)

    def create(self, scope, comment_id, body):
        self.rows[comment_id] = (scope, body)

    def read(self, scope, comment_id):
        row = self.rows.get(comment_id)
        if row is None:
            return None
        return ops.CommentReadback(comment_id=comment_id, workspace_id=row[0].workspace_id, team_id=row[0].team_id,
                                   issue_id=row[0].issue_id, actor=APP, body=row[1])


@pytest.fixture
def held(board, tmp_path):
    _, conn = board
    gate = _enrolled(conn)
    fake = FakeComments()
    coord = la.AppendCoordinator(tmp_path / ops.DB_FILENAME, ENR, APP,
                                 la.AppendTransport(locate=fake.locate, create=fake.create, read=fake.read))
    a = kb.create_task(conn, title="alpha", body="synthetic body at creation", assignee="lane-a")
    assert lo.flush(conn, a, gate.transport, comments=coord).status == lo.CONFIRMED
    rid = gate.transport.sends[-1].remote_id
    return conn, gate.transport, coord, fake, a, rid


@pytest.mark.parametrize("raw,expected", [
    ("plain", "plain"),
    ("a\r\nb\rc", "a\nb\nc"),
    ("trailing  \t\nx ", "trailing\nx"),
    ("* one\n+ two\n  * nested\n- three", "- one\n- two\n  - nested\n- three"),
    ("*bold* stays", "*bold* stays"),
    ("\n\nouter blank lines\n\n", "outer blank lines"),
    (None, ""),
])
def test_p4_normalize_table(raw, expected):
    assert lo.normalize(raw) == expected


def test_p4_clean_write_is_sent_and_confirmed(held):
    conn, t, coord, fake, a, rid = held
    assert kb.edit_task(conn, a, title="alpha renamed", body="new body\r\n* item  ")
    # H1 property 4: the exact text is compared, so this fake no longer normalizes here (a provider that rewrites our
    # text is recognised only by the W7 stored row, test_kanban_linear_w7); the exact source bytes go out
    out = lo.flush(conn, a, t, comments=coord)
    assert out.status == lo.CONFIRMED and out.sent == 1
    assert t.sends[-1].payload["state"]["body"] == "new body\r\n* item  "
    assert t.store[rid]["state"]["body"] == "new body\r\n* item  " and not fake.rows
    stored = dict(conn.execute("SELECT field, hash FROM kanban_linear_out_text WHERE card = ?", (a,)).fetchall())
    assert stored == {"title": lo.text_hash("alpha renamed"), "body": lo.text_hash("new body\r\n* item  "),
                      "priority": str(lo.priority_bucket(kb.get_task(conn, a).priority))}   # B3: the accepted bucket


def test_p4_person_edit_before_send_holds_without_sending_and_comments_once(held):
    conn, t, coord, fake, a, rid = held
    t.store[rid]["state"]["title"] = "title a person typed"
    kb.edit_task(conn, a, body="agent body")
    n = len(t.sends)
    out = lo.flush(conn, a, t, comments=coord)
    assert (out.status, out.reason, len(t.sends)) == (lo.CONFLICT, "person_edit", n)
    assert t.store[rid]["state"]["title"] == "title a person typed"
    assert t.store[rid]["state"]["body"].endswith("synthetic body at creation")  # Linear left as found
    [(_, body)] = fake.rows.values()
    assert "agent body" in body and "title a person typed" in body and "synthetic body at creation" in body
    assert kb.claim_task(conn, a, linear_out=lo.Gate(t)) is None and _reasons(conn, a)[-1] == lo.REFUSE_CONFLICT
    assert lo.flush(conn, a, t, comments=coord).reason == "conflict_recorded"  # replay: no send, no 2nd comment
    assert len(t.sends) == n and len(fake.rows) == 1


def test_p4_mismatch_after_send_holds_once_and_never_retries(held):
    conn, t, coord, fake, a, rid = held
    kb.edit_task(conn, a, body="agent body")
    n = len(t.sends)
    t.faults = ["rewrite"]
    out = lo.flush(conn, a, t, comments=coord)
    assert (out.status, out.reason, len(t.sends)) == (lo.CONFLICT, "readback_mismatch", n + 1)
    [(_, body)] = fake.rows.values()
    assert "agent body" in body and "rewritten by the provider" in body
    for _ in range(2):
        assert lo.flush(conn, a, t, comments=coord).status == lo.CONFLICT
    assert len(t.sends) == n + 1 and len(fake.rows) == 1
    handle = conn.execute("SELECT comment_handle FROM kanban_linear_out_conflict WHERE key = ?", (a,)).fetchone()[0]
    assert handle and coord.resume(handle).status == la.COMMITTED


def test_p4_conflict_clears_only_explicitly_after_a_stable_read(held):
    conn, t, coord, fake, a, rid = held
    t.store[rid]["state"]["title"] = "person title"
    kb.edit_task(conn, a, body="agent body")
    assert lo.flush(conn, a, t, comments=coord).status == lo.CONFLICT
    t.read_faults = ["ok", "absent"]
    with pytest.raises(lo.LinearOutRefused):
        lo.clear_conflict(conn, a, t, stands="agent")
    assert lo.card_state(conn, a) == lo.CONFLICT
    found = lo.clear_conflict(conn, a, t, stands="agent")
    assert found["title"] == "person title" and lo.card_state(conn, a) == lo.PENDING
    out = lo.flush(conn, a, t, comments=coord)  # the agent's text stands: written over what was found
    assert out.status == lo.CONFIRMED and t.store[rid]["state"]["title"] == "alpha"
    t.store[rid]["state"]["body"] = "person body"
    kb.edit_task(conn, a, priority=9)
    assert lo.flush(conn, a, t, comments=coord).reason == "person_edit"
    n = len(t.sends)
    assert lo.clear_conflict(conn, a, t, stands="person")["body"] == "person body"
    # the person's text is applied locally in the clearing transaction; the gate stays closed until Linear confirms
    assert conn.execute("SELECT body FROM tasks WHERE id = ?", (a,)).fetchone()[0] == "person body"
    assert lo.card_state(conn, a) == lo.PENDING and kb.claim_task(conn, a, linear_out=lo.Gate(t)) is None
    out = lo.flush(conn, a, t, comments=coord)
    assert out.status == lo.CONFIRMED and t.store[rid]["state"]["body"] == "person body"
    assert len(t.sends) == n + 1 and t.sends[-1].payload["state"]["priority"] == 9  # the agent's priority rides


def test_p4_our_own_unconfirmed_send_is_not_a_person_edit(held):
    """sent_hash: a send that landed but whose readback failed is recognised on the next pre-read."""
    conn, t, coord, fake, a, rid = held
    kb.edit_task(conn, a, body="agent body one")
    t.read_faults = ["ok", "fail"]  # the send lands; its readback fails
    assert lo.flush(conn, a, t, comments=coord).status == lo.PENDING
    kb.edit_task(conn, a, body="agent body two")
    out = lo.flush(conn, a, t, comments=coord)
    assert out.status == lo.CONFIRMED and t.store[rid]["state"]["body"] == "agent body two" and not fake.rows


def test_p4_recognised_remote_pair_survives_a_later_send_that_never_writes(held):
    """62d776836aa1: an earlier send landed unconfirmed; a newer send times out without writing. The pair still
    in Linear is our own earlier write, so the next flush sends again instead of holding as a person edit."""
    conn, t, coord, fake, a, rid = held
    kb.edit_task(conn, a, body="agent body one")
    t.read_faults = ["ok", "fail"]  # send one lands; its readback fails
    assert lo.flush(conn, a, t, comments=coord).status == lo.PENDING
    kb.edit_task(conn, a, body="agent body two")
    t.faults = ["timeout"]          # send two never writes
    assert lo.flush(conn, a, t, comments=coord).status == lo.PENDING
    assert t.store[rid]["state"]["body"] == "agent body one"
    out = lo.flush(conn, a, t, comments=coord)
    assert out.status == lo.CONFIRMED and t.store[rid]["state"]["body"] == "agent body two" and not fake.rows
    t.store[rid]["state"]["body"] = "a person's text"   # and a real person edit is still held afterwards
    kb.edit_task(conn, a, body="agent body three")
    assert lo.flush(conn, a, t, comments=coord).status == lo.CONFLICT and len(fake.rows) == 1


def test_p4_clear_conflict_without_a_recorded_conflict_is_refused_and_changes_nothing(held):
    """76d72a91a458: with no conflict row, stands='person' must not copy Linear's text over an unsynced local edit."""
    conn, t, coord, fake, a, rid = held
    kb.edit_task(conn, a, body="unsynced agent edit")
    with pytest.raises(lo.LinearOutRefused):
        lo.clear_conflict(conn, a, t, stands="person")
    assert kb.get_task(conn, a).body == "unsynced agent edit"
    out = lo.flush(conn, a, t, comments=coord)
    assert out.status == lo.CONFIRMED and t.store[rid]["state"]["body"] == "unsynced agent edit"


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl")
def test_s3_overlapping_flushes_are_serialized_and_send_only_the_newest_snapshot(board):
    """A flush paused before its send cannot be overtaken: the second flush waits on the board sync lock."""
    path, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    t = gate.transport
    assert lo.flush(conn, a, t).status == lo.CONFIRMED
    entered, release = threading.Event(), threading.Event()
    real_send = t.send

    def paused_send(rev):
        if rev.payload.get("state", {}).get("title") == "A":
            entered.set()
            release.wait(30)
        return real_send(rev)

    t.send = paused_send
    kb.edit_task(conn, a, title="A")
    results = {}
    first = threading.Thread(target=lambda: results.setdefault("first", lo.flush(kb.connect(path), a, t)))
    first.start()
    assert entered.wait(30)
    kb.edit_task(conn, a, title="B")
    second = threading.Thread(target=lambda: results.setdefault("second", lo.flush(kb.connect(path), a, t)))
    second.start()
    second.join(1.0)
    assert second.is_alive()  # blocked on the lock while the first flush is mid-send
    release.set()
    first.join(30)
    second.join(30)
    assert t.store[t.sends[-1].remote_id]["state"]["title"] == "B"
    assert [r.payload["state"]["title"] for r in t.sends[-2:]] == ["A", "B"]
    assert lo.card_state(conn, a) == lo.CONFIRMED


# --- S1: no hard delete on an enrolled board; archive is a status like any other ---------------------

@pytest.mark.parametrize("verb", ["delete", "delete_archived"])
def test_s1_hard_delete_refused_and_row_stays(board, verb):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    if verb == "delete_archived":
        assert kb.archive_task(conn, a)
    with pytest.raises(lo.LinearOutRefused) as exc:
        (kb.delete_task if verb == "delete" else kb.delete_archived_task)(conn, a, linear_out=gate)
    assert exc.value.code == lo.REFUSE_HARD_DELETE and "archive" in str(exc.value)
    assert conn.execute("SELECT count(*) FROM tasks WHERE id = ?", (a,)).fetchone()[0] == 1
    assert gate.transport.sends == []


def test_s1_archive_is_sent_as_a_status(board):
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    _confirm_all(conn, gate.transport)
    assert kb.archive_task(conn, a) and lo.card_state(conn, a) == lo.PENDING
    assert lo.flush(conn, a, gate.transport).status == lo.CONFIRMED
    assert gate.transport.sends[-1].payload["state"]["status"] == "archived"


# --- round 2 (Prism at e998ddc8bf8a, operator call 07:14) --------------------------------------------

def test_comment_and_link_mismatch_stay_pending_and_are_retried_never_conflict(board):
    """76d72a91a458: only title and description can be in conflict; a comment or link mismatch is retried."""
    _, conn = board
    gate = _enrolled(conn)
    t = gate.transport
    p = kb.create_task(conn, title="parent", assignee="lane-a")
    c = kb.create_task(conn, title="child", assignee="lane-a")
    _confirm_all(conn, t)
    kb.add_comment(conn, p, "tester", "synthetic comment")
    t.faults = ["mangle"]
    out = lo.flush(conn, p, t)
    assert (out.status, out.reason) == (lo.PENDING, "readback_mismatch") and lo.card_state(conn, p) == lo.PENDING
    kb.link_tasks(conn, p, c)
    t.faults = ["mangle"]
    out = lo.flush(conn, c, t)
    assert (out.status, out.reason) == (lo.PENDING, "readback_mismatch")
    assert conn.execute("SELECT count(*) FROM kanban_linear_out_conflict").fetchone()[0] == 0
    assert lo.card_state(conn, c) == lo.PENDING and lo.card_state(conn, p) == lo.PENDING
    for tid in (p, c):  # the next flush resends under the same id and confirms
        assert lo.flush(conn, tid, t).status == lo.CONFIRMED
    assert kb.claim_task(conn, p, linear_out=gate) is not None


def test_retained_comment_stays_pending_until_linear_confirms_it(board):
    """2b9a9f240046: a comment a retention move took out of task_comments is still the card's revision."""
    _, conn = board
    gate = _enrolled(conn)
    a = kb.create_task(conn, title="alpha", assignee="lane-a")
    _confirm_all(conn, gate.transport)
    cid = kb.add_comment(conn, a, "tester", "synthetic retained comment")
    with kb.write_txn(conn):
        conn.execute("DELETE FROM task_comments WHERE task_id = ?", (a,))  # the same-source retention path
    assert conn.execute("SELECT count(*) FROM kanban_capture_retained").fetchone()[0] == 1
    assert lo.card_state(conn, a) == lo.PENDING
    assert kb.claim_task(conn, a, linear_out=gate) is None and _reasons(conn, a)[-1] == lo.REFUSE_PENDING
    out = lo.flush(conn, a, gate.transport)
    assert out.status == lo.CONFIRMED and out.sent == 1
    sent = gate.transport.sends[-1]
    assert (sent.kind, sent.key) == ("comment", str(cid))


def test_pre_read_compares_the_whole_text_pair_not_each_field(held):
    """4afea3c170eb: a found mix of the confirmed title and the sent description was written by a person."""
    conn, t, coord, fake, a, rid = held
    kb.edit_task(conn, a, title="new title", body="new body")
    t.read_faults = ["ok", "fail"]  # the send lands; its readback fails
    assert lo.flush(conn, a, t, comments=coord).status == lo.PENDING
    t.store[rid]["state"]["title"] = "alpha"  # a person reverts only the title to the confirmed one
    n = len(t.sends)
    out = lo.flush(conn, a, t, comments=coord)
    assert (out.status, out.reason, len(t.sends)) == (lo.CONFLICT, "person_edit", n)
    assert t.store[rid]["state"]["title"] == "alpha" and len(fake.rows) == 1
