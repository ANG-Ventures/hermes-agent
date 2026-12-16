"""Linear comment append coordinator (t_33130aa2).

Offline only: the store and a fake provider each live in their own SQLite file under ``tmp_path``. The fake is
scoped (it answers a read only inside the asked workspace/team/issue unless told to misbehave) and records every
create and read it receives, so tests assert the calls that happened, not only the results. Identifiers are
invented; no network, no board, no credentials.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from hermes_cli import kanban_linear_append as la
from hermes_cli import kanban_linear_comment_ops as ops
from hermes_cli.kanban_linear_intake import Enrollment

REPO = Path(__file__).resolve().parents[2]
ENR = Enrollment(enrollment_id="enr-example", workspace_id="ws-example", team_id="team-example")
OTHER_ENR = Enrollment(enrollment_id="enr-other", workspace_id="ws-example", team_id="team-example")
ISSUE = "0f1e2d3c-4b5a-4968-8776-655443322110"
APP = "app-example"           # provider actor: who the provider shows as the author
WORKER = "worker-example"     # who asked; never the author
BODY = "Build finished: 3 checks green.\r\nSee the run for details. caf\u00e9 \u2713 \U0001f680\n"


class FakeProvider:
    """Cross-process fake Linear: comments + a call log in one SQLite file. Knobs model provider behaviour."""

    def __init__(self, path, *, create_mode="ok", read_mode="ok", lag=0, author=APP, misroute_ws=None,
                 issue_at=(ENR.workspace_id, ENR.team_id), locate_mode="ok", move_on_create=None):
        self.path = str(path)
        self.create_mode = create_mode   # ok | drop (stored, then raises) | fail (raises, nothing stored)
        #                                  | normalize (stores body.strip()) | die_before | die_after
        self.read_mode = read_mode       # ok | outage | unscoped (ignores scope: a buggy provider)
        self.lag = lag                   # first N reads of a comment return None even if it exists
        self.author = author
        self.misroute_ws = misroute_ws   # NON-compliant transport: ignores scope and stores under another workspace
        self.issue_at = issue_at         # (workspace, team) the issue lives in; None = no such issue
        self.locate_mode = locate_mode   # ok | outage | garbage
        self.move_on_create = move_on_create  # (workspace, team): issue moves after locate, before the write
        c = self._c()
        try:
            c.execute("CREATE TABLE IF NOT EXISTS comments (id TEXT PRIMARY KEY, ws TEXT, team TEXT, issue TEXT,"
                      " actor TEXT, body TEXT)")
            c.execute("CREATE TABLE IF NOT EXISTS calls (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,"
                      " comment_id TEXT, scope TEXT)")
            c.commit()
        finally:
            c.close()

    def _c(self):
        return sqlite3.connect(self.path, timeout=30.0)

    def _log(self, kind, cid, scope=""):
        c = self._c()
        try:
            c.execute("INSERT INTO calls (kind, comment_id, scope) VALUES (?, ?, ?)", (kind, cid, scope))
            c.commit()
        finally:
            c.close()

    def seed(self, cid, *, ws=ENR.workspace_id, team=ENR.team_id, issue=ISSUE, actor=APP, body=BODY):
        c = self._c()
        try:
            c.execute("INSERT INTO comments VALUES (?, ?, ?, ?, ?, ?)", (cid, ws, team, issue, actor, body))
            c.commit()
        finally:
            c.close()

    def locate(self, issue_id):
        self._log("locate", "", issue_id)
        if self.locate_mode == "outage":
            raise ConnectionError("locate outage " + issue_id)
        if self.locate_mode == "garbage":
            return {"workspace": self.issue_at}
        if self.issue_at is None or issue_id != ISSUE:
            return None
        return la.ReadScope(self.issue_at[0], self.issue_at[1], issue_id)

    def create(self, scope, comment_id, body):
        import os
        self._log("create", comment_id, f"{scope.workspace_id}/{scope.team_id}/{scope.issue_id}")
        if self.create_mode == "die_before":
            os._exit(9)
        if self.create_mode == "fail":
            raise RuntimeError("provider said no: " + body)
        if self.misroute_ws is None:
            # Compliant transport: the write is conditional on scope at the provider, in the same request.
            now_at = self.move_on_create or self.issue_at
            if now_at != (scope.workspace_id, scope.team_id) or scope.issue_id != ISSUE:
                raise PermissionError("issue not in scope " + body)
        stored = body.strip() if self.create_mode == "normalize" else body
        self.seed(comment_id, ws=self.misroute_ws or scope.workspace_id, team=scope.team_id,
                  issue=scope.issue_id, actor=self.author, body=stored)
        if self.create_mode == "die_after":
            os._exit(9)
        if self.create_mode == "drop":
            raise TimeoutError("response lost for " + body)
        return {"success": False}  # the mutation result is never the receipt

    def read(self, scope, comment_id):
        self._log("read", comment_id, f"{scope.workspace_id}/{scope.team_id}/{scope.issue_id}")
        if self.read_mode == "outage":
            raise ConnectionError("read outage " + comment_id)
        reads = sum(1 for k, cid, _ in self.calls() if k == "read" and cid == comment_id)
        if reads <= self.lag:
            return None
        c = self._c()
        try:
            if self.read_mode == "unscoped":
                row = c.execute("SELECT * FROM comments WHERE id = ?", (comment_id,)).fetchone()
            else:
                row = c.execute("SELECT * FROM comments WHERE id = ? AND ws = ? AND team = ? AND issue = ?",
                                (comment_id, scope.workspace_id, scope.team_id, scope.issue_id)).fetchone()
        finally:
            c.close()
        if row is None:
            return None
        return ops.CommentReadback(comment_id=row[0], workspace_id=row[1], team_id=row[2], issue_id=row[3],
                                   actor=row[4], body=row[5])

    def calls(self):
        c = self._c()
        try:
            return c.execute("SELECT kind, comment_id, scope FROM calls ORDER BY seq").fetchall()
        finally:
            c.close()

    def kinds(self):
        return [k for k, _, _ in self.calls()]

    def comment_count(self):
        c = self._c()
        try:
            return c.execute("SELECT count(*) FROM comments").fetchone()[0]
        finally:
            c.close()

    def transport(self):
        return la.AppendTransport(locate=self.locate, create=self.create, read=self.read)


@pytest.fixture
def store(tmp_path) -> Path:
    return tmp_path / ops.DB_FILENAME


@pytest.fixture
def remote_path(tmp_path) -> Path:
    return tmp_path / "fake-provider.db"


def _coord(store, fake, enr=ENR, actor=APP):
    return la.AppendCoordinator(store, enr, actor, fake.transport())


def _raw_rows(store):
    c = sqlite3.connect(str(store))
    try:
        return c.execute("SELECT * FROM linear_comment_ops ORDER BY seq").fetchall()
    finally:
        c.close()


# -- happy path and the receipt rule ---------------------------------------------------------------------------

def test_first_send_commits_only_after_matching_readback(store, remote_path):
    fake = FakeProvider(remote_path)
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason, out.sent) == (la.COMMITTED, la.R_CONFIRMED, True)
    assert uuid.UUID(out.handle).version == 4 and out.handle != out.comment_id
    assert fake.calls() == [("locate", "", ISSUE),
                            ("create", out.comment_id, f"ws-example/team-example/{ISSUE}"),
                            ("read", out.comment_id, f"ws-example/team-example/{ISSUE}")]
    assert ops.lookup(store, out.handle).status == ops.CONFIRMED
    # create returned {"success": False}: ignored, the readback decided.


def test_reservation_is_durable_before_create(store, remote_path):
    fake = FakeProvider(remote_path)
    seen = []

    def create(scope, cid, body):
        rows = _raw_rows(store)  # independent connection
        seen.append([(r[2], r[9]) for r in rows])
        return fake.create(scope, cid, body)

    coord = la.AppendCoordinator(store, ENR, APP,
                                 la.AppendTransport(locate=fake.locate, create=create, read=fake.read))
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert seen == [[(out.comment_id, ops.PENDING)]]


def test_storage_failure_never_calls_create(tmp_path, remote_path):
    fake = FakeProvider(remote_path)
    bad_store = tmp_path / "is-a-dir"
    bad_store.mkdir()
    with pytest.raises(ops.CommentOpStorageError):
        _coord(bad_store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert fake.kinds() == ["locate"]


def test_handle_is_fresh_not_derived_from_text(store, remote_path):
    fake = FakeProvider(remote_path)
    coord = _coord(store, fake)
    a = coord.begin(ISSUE, BODY, worker_id=WORKER)
    b = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert a.handle != b.handle and a.comment_id != b.comment_id
    assert BODY not in a.handle and ISSUE != a.handle


# -- uncertainty: never resend --------------------------------------------------------------------------------

def test_dropped_response_with_comment_visible_commits_without_resend(store, remote_path):
    fake = FakeProvider(remote_path, create_mode="drop")
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.COMMITTED, la.R_CONFIRMED)
    assert fake.kinds() == ["locate", "create", "read"]


def test_dropped_response_and_lagged_readback_stays_pending_then_resumes(store, remote_path):
    fake = FakeProvider(remote_path, create_mode="drop", lag=2)
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason, out.sent) == (la.PENDING, la.R_SEND_UNCERTAIN, True)
    r1 = coord.resume(out.handle)
    assert (r1.status, r1.reason, r1.sent) == (la.PENDING, la.R_READBACK_ABSENT, False)
    r2 = coord.resume(out.handle)
    assert (r2.status, r2.reason, r2.comment_id) == (la.COMMITTED, la.R_CONFIRMED, out.comment_id)
    assert fake.kinds() == ["locate", "create", "read", "read", "read"]
    assert fake.comment_count() == 1


def test_absent_after_failed_create_is_never_resent(store, remote_path):
    fake = FakeProvider(remote_path, create_mode="fail")
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.PENDING, la.R_SEND_UNCERTAIN)
    for _ in range(3):
        assert coord.resume(out.handle).status == la.PENDING
    assert fake.kinds() == ["locate", "create", "read", "read", "read", "read"]
    assert fake.comment_count() == 0
    assert coord.pending_handles() == [out.handle]


def test_read_outage_is_pending_and_sends_nothing_more(store, remote_path):
    fake = FakeProvider(remote_path, read_mode="outage")
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.PENDING, la.R_READ_OUTAGE)
    assert coord.resume(out.handle).reason == la.R_READ_OUTAGE
    assert fake.kinds() == ["locate", "create", "read", "read"]
    healed = FakeProvider(remote_path)  # outage over
    assert _coord(store, healed).resume(out.handle).status == la.COMMITTED
    assert healed.kinds().count("create") == 1


def test_confirm_failure_after_remote_success_resumes_to_committed(store, remote_path, monkeypatch):
    fake = FakeProvider(remote_path)
    coord = _coord(store, fake)
    real = ops.confirm

    def broken(*a, **k):
        raise ops.CommentOpStorageError("linear comment op: storage failure (OperationalError: disk I/O error)")

    monkeypatch.setattr(ops, "confirm", broken)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.PENDING, la.R_CONFIRM_FAILED)
    assert ops.lookup(store, out.handle).status == ops.PENDING  # never acknowledged before local commit
    monkeypatch.setattr(ops, "confirm", real)
    assert coord.resume(out.handle).status == la.COMMITTED
    assert fake.kinds() == ["locate", "create", "read", "read"]


# -- mismatch: conflict, no automatic send ---------------------------------------------------------------------

@pytest.mark.parametrize("knobs", [
    {"author": WORKER},                         # wrong actor: the worker shown as author
    {"author": "app-impostor"},
    {"create_mode": "normalize"},               # provider trimmed the trailing newline
    {"misroute_ws": "ws-other", "read_mode": "unscoped"},  # wrong scope leaked through a buggy read
])
def test_mismatched_readback_is_conflict_and_not_resent(store, remote_path, knobs):
    fake = FakeProvider(remote_path, **knobs)
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.CONFLICT, la.R_READBACK_MISMATCH)
    assert coord.resume(out.handle).status == la.CONFLICT
    assert fake.kinds() == ["locate", "create", "read", "read"]
    assert ops.lookup(store, out.handle).status == ops.PENDING


def test_noncompliant_misrouting_transport_is_never_confirmed(store, remote_path):
    # A transport that ignores the scope it was handed breaks the contract; the scoped read still refuses it.
    fake = FakeProvider(remote_path, misroute_ws="ws-other")
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason) == (la.PENDING, la.R_READBACK_ABSENT)
    assert fake.calls()[1] == ("create", out.comment_id, f"ws-example/team-example/{ISSUE}")
    assert fake.calls()[2][2] == f"ws-example/team-example/{ISSUE}"


# -- target verified before reserve and send (Prism 4b454fe2525b) ----------------------------------------------

@pytest.mark.parametrize("knobs,reason", [
    ({"issue_at": None}, la.R_TARGET_UNKNOWN),                              # no such issue
    ({"issue_at": ("ws-other", ENR.team_id)}, la.R_TARGET_MISMATCH),        # issue in another workspace
    ({"issue_at": (ENR.workspace_id, "team-other")}, la.R_TARGET_MISMATCH), # issue in another team
    ({"locate_mode": "outage"}, la.R_TARGET_UNVERIFIED),
    ({"locate_mode": "garbage"}, la.R_TARGET_UNVERIFIED),
])
def test_unknown_or_foreign_target_makes_zero_creates_and_no_reservation(store, remote_path, knobs, reason):
    fake = FakeProvider(remote_path, **knobs)
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert out == la.AppendOutcome(la.CONFLICT, reason, None, None, False)
    assert fake.calls() == [("locate", "", ISSUE)]      # zero creates, zero reads
    assert fake.comment_count() == 0
    assert not store.exists() or _raw_rows(store) == []  # nothing reserved


def test_unknown_issue_id_makes_zero_creates(store, remote_path):
    fake = FakeProvider(remote_path)
    other_issue = "11111111-2222-4333-8444-555555555555"
    out = _coord(store, fake).begin(other_issue, BODY, worker_id=WORKER)
    assert (out.status, out.reason, out.handle, out.sent) == (la.CONFLICT, la.R_TARGET_UNKNOWN, None, False)
    assert fake.kinds() == ["locate"]


def test_create_receives_enrolled_scope_not_bare_issue(store, remote_path):
    fake = FakeProvider(remote_path)
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    (create,) = [c for c in fake.calls() if c[0] == "create"]
    assert create == ("create", out.comment_id, f"ws-example/team-example/{ISSUE}")


def test_issue_moved_between_locate_and_write_is_refused_by_transport_and_never_resent(store, remote_path):
    # The race the coordinator cannot close: the transport's scope-conditional write refuses it.
    fake = FakeProvider(remote_path, move_on_create=("ws-other", ENR.team_id))
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert (out.status, out.reason, out.sent) == (la.PENDING, la.R_SEND_UNCERTAIN, True)
    assert fake.comment_count() == 0
    assert coord.resume(out.handle).status == la.PENDING
    assert fake.kinds() == ["locate", "create", "read", "read"]


def test_conflicting_existing_body_under_same_id_is_conflict(store, remote_path):
    # Remote already holds a different body under our comment id (e.g. a pre-existing comment): no resend.
    fake = FakeProvider(remote_path, create_mode="fail")
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    fake.seed(out.comment_id, body="something else")
    r = coord.resume(out.handle)
    assert (r.status, r.reason) == (la.CONFLICT, la.R_READBACK_MISMATCH)
    assert fake.kinds() == ["locate", "create", "read", "read"]


# -- duplicate-safe confirmation, intentional duplicates, competing reconcilers --------------------------------

def test_duplicate_confirmation_is_safe_and_quiet(store, remote_path):
    fake = FakeProvider(remote_path)
    coord = _coord(store, fake)
    out = coord.begin(ISSUE, BODY, worker_id=WORKER)
    before = ops.lookup(store, out.handle)
    for _ in range(3):
        r = coord.resume(out.handle)
        assert (r.status, r.sent) == (la.COMMITTED, False)
    assert fake.kinds() == ["locate", "create", "read"]  # committed: no further reads or sends
    rb = fake.read(la.ReadScope(ENR.workspace_id, ENR.team_id, ISSUE), out.comment_id)
    assert ops.confirm(store, out.handle, rb) == before  # store-level duplicate confirm is idempotent


def test_two_intentional_identical_writes_make_two_comments(store, remote_path):
    fake = FakeProvider(remote_path)
    coord = _coord(store, fake)
    a = coord.begin(ISSUE, BODY, worker_id=WORKER)
    b = coord.begin(ISSUE, BODY, worker_id=WORKER)
    assert a.status == b.status == la.COMMITTED
    assert fake.kinds() == ["locate", "create", "read", "locate", "create", "read"]
    assert fake.comment_count() == 2 and len({a.comment_id, b.comment_id}) == 2


def test_competing_reconcilers_commit_once_without_sending(store, remote_path):
    first = FakeProvider(remote_path, lag=1)
    out = _coord(store, first).begin(ISSUE, BODY, worker_id=WORKER)
    assert out.status == la.PENDING
    n = 8
    barrier = threading.Barrier(n)
    results = []

    def run():
        coord = _coord(store, FakeProvider(remote_path))  # own coordinator, own connections
        barrier.wait()
        results.append(coord.resume(out.handle))

    ts = [threading.Thread(target=run) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    assert len(results) == n and {(r.status, r.comment_id, r.sent) for r in results} == {
        (la.COMMITTED, out.comment_id, False)}
    kinds = FakeProvider(remote_path).kinds()
    assert kinds.count("create") == 1 and 1 < kinds.count("read") <= n + 1
    assert len([r for r in _raw_rows(store) if r[9] == ops.CONFIRMED]) == 1


# -- process loss: independently opened DB in fresh processes ---------------------------------------------------

_CHILD = (
    "import json, sys\n"
    "from tests.hermes_cli import test_kanban_linear_append as t\n"
    "from hermes_cli import kanban_linear_append as la\n"
    "store, remote, verb, arg, knobs = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], json.loads(sys.argv[5])\n"
    "fake = t.FakeProvider(remote, **knobs)\n"
    "c = la.AppendCoordinator(store, t.ENR, t.APP, fake.transport())\n"
    "if verb == 'begin':\n"
    "    o = c.begin(t.ISSUE, t.BODY, worker_id=t.WORKER)\n"
    "elif verb == 'pending':\n"
    "    print(json.dumps(c.pending_handles())); sys.exit(0)\n"
    "else:\n"
    "    o = c.resume(arg)\n"
    "print(json.dumps([o.status, o.reason, o.handle, o.comment_id, o.sent]))\n"
)


def _child(store, remote, verb, arg="-", **knobs):
    p = subprocess.run([sys.executable, "-c", _CHILD, str(store), str(remote), verb, arg, json.dumps(knobs)],
                       cwd=REPO, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout.strip(), p.stderr


def test_process_lost_after_send_resumes_in_new_process_without_resend(store, remote_path):
    rc, _, err = _child(store, remote_path, "begin", create_mode="die_after")
    assert rc == 9, err
    rc, out, err = _child(store, remote_path, "pending")
    assert rc == 0, err
    (handle,) = json.loads(out)
    rc, out, err = _child(store, remote_path, "resume", handle)
    assert rc == 0, err
    status, reason, h, cid, sent = json.loads(out)
    assert (status, reason, h, sent) == (la.COMMITTED, la.R_CONFIRMED, handle, False)
    assert FakeProvider(remote_path).calls() == [("locate", "", ISSUE),
                                                 ("create", cid, f"ws-example/team-example/{ISSUE}"),
                                                 ("read", cid, f"ws-example/team-example/{ISSUE}")]


def test_process_lost_before_send_stays_pending_forever_and_never_sends(store, remote_path):
    rc, _, err = _child(store, remote_path, "begin", create_mode="die_before")
    assert rc == 9, err
    (handle,) = json.loads(_child(store, remote_path, "pending")[1])
    for _ in range(2):
        rc, out, err = _child(store, remote_path, "resume", handle)
        assert rc == 0, err
        assert json.loads(out)[:2] == [la.PENDING, la.R_READBACK_ABSENT]
    fake = FakeProvider(remote_path)
    assert fake.kinds() == ["locate", "create", "read", "read"]  # the logged create died before reaching the provider
    assert fake.comment_count() == 0


def test_process_lost_with_lagged_readback_then_commits(store, remote_path):
    assert _child(store, remote_path, "begin", create_mode="die_after")[0] == 9
    (handle,) = json.loads(_child(store, remote_path, "pending")[1])
    assert json.loads(_child(store, remote_path, "resume", handle, lag=1)[1])[0] == la.PENDING
    assert json.loads(_child(store, remote_path, "resume", handle)[1])[0] == la.COMMITTED
    assert FakeProvider(remote_path).kinds().count("create") == 1


# -- identity and scope boundaries ------------------------------------------------------------------------------

@pytest.mark.parametrize("worker", [APP, APP.upper(), "", None])
def test_worker_identity_is_never_the_provider_actor(store, remote_path, worker):
    fake = FakeProvider(remote_path)
    with pytest.raises(la.AppendCoordinatorError):
        _coord(store, fake).begin(ISSUE, BODY, worker_id=worker)
    assert fake.calls() == []
    assert not store.exists()  # refused before the store is even opened


def test_worker_id_is_not_stored_as_actor(store, remote_path):
    out = _coord(store, FakeProvider(remote_path)).begin(ISSUE, BODY, worker_id=WORKER)
    (row,) = _raw_rows(store)
    assert APP in row and WORKER not in row
    assert out.status == la.COMMITTED


def test_resume_refuses_foreign_scope_without_calls(store, remote_path):
    fake = FakeProvider(remote_path, lag=5)
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    other = FakeProvider(remote_path)
    n = len(other.calls())
    foreign = (_coord(store, other, enr=OTHER_ENR), _coord(store, other, actor="app-other"),
               _coord(store, other, enr=Enrollment(enrollment_id=ENR.enrollment_id, workspace_id="ws-other",
                                                   team_id=ENR.team_id)))
    for coord in foreign:
        r = coord.resume(out.handle)
        # Prism 135cb743e81d: a foreign resume reveals neither the handle nor the comment id.
        assert r == la.AppendOutcome(la.CONFLICT, la.R_FOREIGN_SCOPE, None, None, False)
        assert out.comment_id not in repr(r)
        assert coord.pending_handles() == []
    assert len(other.calls()) == n  # no locate, create or read for a foreign handle


def test_unknown_handle_is_conflict_without_calls(store, remote_path):
    fake = FakeProvider(remote_path)
    r = _coord(store, fake).resume(str(uuid.uuid4()))
    assert (r.status, r.reason) == (la.CONFLICT, la.R_UNKNOWN_HANDLE)
    assert fake.calls() == []


def test_outcomes_and_errors_carry_no_text(store, remote_path):
    fake = FakeProvider(remote_path, create_mode="fail", read_mode="outage")
    out = _coord(store, fake).begin(ISSUE, BODY, worker_id=WORKER)
    assert out.reason == la.R_READ_OUTAGE and "provider said no" not in repr(out)
    assert BODY.strip() not in repr(out)
    with pytest.raises(la.AppendCoordinatorError) as ei:
        _coord(store, fake).begin(ISSUE, BODY, worker_id=APP)
    assert BODY.strip() not in str(ei.value) and APP not in str(ei.value)
    assert all(BODY.strip() not in str(x) for r in _raw_rows(store) for x in r)


def test_transport_requires_both_callbacks(store):
    with pytest.raises(la.AppendCoordinatorError):
        la.AppendCoordinator(store, ENR, APP, la.AppendTransport(locate=lambda *a: None,
                                                                    create=lambda *a: None, read=None))
    with pytest.raises(la.AppendCoordinatorError):
        la.AppendCoordinator(store, ENR, APP, la.AppendTransport(locate=None, create=lambda *a: None,
                                                                  read=lambda *a: None))


def test_module_is_offline_and_adds_no_storage():
    src = Path(la.__file__).read_text(encoding="utf-8")
    for mod in ("urllib", "http.client", "requests", "httpx", "socket", "linear_client", "sqlite3"):
        assert f"import {mod}" not in src and f"from {mod}" not in src
