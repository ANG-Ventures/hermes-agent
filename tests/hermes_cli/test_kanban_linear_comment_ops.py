"""Linear comment append: offline pending-operation store (t_ee4dc330).

Offline only: a dedicated SQLite file under ``tmp_path``, no network, no board, invented identifiers.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from hermes_cli import kanban_linear_comment_ops as ops
from hermes_cli.kanban_linear_intake import Enrollment

REPO = Path(__file__).resolve().parents[2]
ENR = Enrollment(enrollment_id="enr-example", workspace_id="ws-example", team_id="team-example")
OTHER_ENR = Enrollment(enrollment_id="enr-example", workspace_id="ws-other", team_id="team-example")
ISSUE = "0f1e2d3c-4b5a-4968-8776-655443322110"
ISSUE_B = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
ACTOR = "actor-example"
INV = "6b0c1d2e-3f40-4152-8637-48495a6b7c8d"
INV_B = "7c1d2e3f-4051-4263-9748-596a6b7c8d9e"
BODY = "Build finished: 3 checks green.\r\nSee the run for details. caf\u00e9 \u2713 \U0001f680"


@pytest.fixture
def store(tmp_path) -> Path:
    return tmp_path / ops.DB_FILENAME


def _row(path: Path, inv: str):
    c = sqlite3.connect(str(path))
    try:
        return c.execute("SELECT * FROM linear_comment_ops WHERE invocation_id = ?", (inv,)).fetchone()
    finally:
        c.close()


def _readback(res, *, body=BODY, enr=ENR, issue=ISSUE, actor=ACTOR, comment_id=None):
    return ops.CommentReadback(comment_id=comment_id or res.comment_id, workspace_id=enr.workspace_id,
                               team_id=enr.team_id, issue_id=issue, actor=actor, body=body)


def test_reserve_returns_pending_uuid4_and_survives_reopen(store):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert res.status == ops.PENDING
    assert uuid.UUID(res.comment_id).version == 4 and res.comment_id == res.comment_id.lower()
    assert res.comment_id != INV
    # A fresh connection (another process after restart) sees the committed reservation.
    again = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert again.comment_id == res.comment_id and again.status == ops.PENDING
    assert ops.lookup(store, INV) == again


def test_no_plaintext_body_on_disk(store):
    ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    raw = b"".join(p.read_bytes() for p in store.parent.iterdir() if p.name.startswith(store.name))
    for part in ("Build finished", "caf\u00e9", "\U0001f680"):
        assert part.encode("utf-8") not in raw
    row = _row(store, INV)
    assert ops.body_sha256(BODY) in row


def test_lost_response_after_write_stays_pending_and_listed(store):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    # Caller sends with res.comment_id; the response is lost. A retry reserves again: same id, still pending.
    retry = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert retry.comment_id == res.comment_id and retry.status == ops.PENDING
    pend = ops.list_pending(store)
    assert [(p.invocation_id, p.comment_id, p.issue_id, p.actor) for p in pend] == [
        (INV, res.comment_id, ISSUE, ACTOR)]
    assert pend[0].body_sha256 == ops.body_sha256(BODY)
    assert not hasattr(pend[0], "body")


def test_interruption_before_confirmation_is_pending_after_restart(store):
    code = (
        "import os, sys\n"
        "from hermes_cli import kanban_linear_comment_ops as ops\n"
        "from hermes_cli.kanban_linear_intake import Enrollment\n"
        "e = Enrollment('enr-example', 'ws-example', 'team-example')\n"
        "r = ops.reserve(sys.argv[1], sys.argv[2], e, sys.argv[3], 'actor-example', 'interrupted body')\n"
        "print(r.comment_id, flush=True)\n"
        "os._exit(9)\n"  # killed before any send/confirm
    )
    p = subprocess.run([sys.executable, "-c", code, str(store), INV, ISSUE], cwd=REPO,
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 9, p.stderr
    cid = p.stdout.strip()
    got = ops.lookup(store, INV)
    assert got.comment_id == cid and got.status == ops.PENDING
    assert [x.comment_id for x in ops.list_pending(store)] == [cid]


def test_competing_processes_get_one_comment_id(store):
    code = (
        "import sys\n"
        "from hermes_cli import kanban_linear_comment_ops as ops\n"
        "from hermes_cli.kanban_linear_intake import Enrollment\n"
        "e = Enrollment('enr-example', 'ws-example', 'team-example')\n"
        "print(ops.reserve(sys.argv[1], sys.argv[2], e, sys.argv[3], 'actor-example', 'same body').comment_id)\n"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, str(store), INV, ISSUE], cwd=REPO,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(8)]
    outs = [p.communicate(timeout=120) for p in procs]
    assert all(p.returncode == 0 for p in procs), [o[1] for o in outs]
    ids = {o[0].strip() for o in outs}
    assert len(ids) == 1
    assert len(ops.list_pending(store)) == 1


def test_competing_threads_get_one_comment_id(store):
    ids, errs = [], []

    def go():
        try:
            ids.append(ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY).comment_id)
        except Exception as exc:  # pragma: no cover - surfaced by the assert
            errs.append(exc)

    ts = [threading.Thread(target=go) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs and len(set(ids)) == 1 and len(ids) == 12


def test_independent_invocations_with_equal_bodies_get_distinct_ids(store):
    a = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    b = ops.reserve(store, INV_B, ENR, ISSUE, ACTOR, BODY)
    assert a.comment_id != b.comment_id
    assert {p.invocation_id for p in ops.list_pending(store)} == {INV, INV_B}


@pytest.mark.parametrize("change", [
    dict(enrollment=OTHER_ENR),
    dict(enrollment=Enrollment("enr-other", "ws-example", "team-example")),
    dict(enrollment=Enrollment("enr-example", "ws-example", "team-other")),
    dict(issue_id=ISSUE_B),
    dict(actor="actor-other"),
    dict(body=BODY.replace("\r\n", "\n")),                 # CRLF -> LF is a different body
    dict(body=BODY.replace("caf\u00e9", "cafe\u0301")),    # NFC -> NFD is a different body
    dict(body=BODY + " "),
])
def test_changed_inputs_refuse_without_mutating(store, change):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    before = _row(store, INV)
    args = dict(enrollment=ENR, issue_id=ISSUE, actor=ACTOR, body=BODY)
    args.update(change)
    with pytest.raises(ops.CommentOpConflict) as exc:
        ops.reserve(store, INV, args["enrollment"], args["issue_id"], args["actor"], args["body"])
    assert "Build finished" not in str(exc.value) and "caf" not in str(exc.value)
    assert _row(store, INV) == before
    assert ops.lookup(store, INV).comment_id == res.comment_id


def test_confirm_requires_matching_scoped_readback(store):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    wrong = [
        _readback(res, comment_id=str(uuid.uuid4())),
        _readback(res, body=BODY.replace("\r\n", "\n")),
        _readback(res, body=BODY.replace("caf\u00e9", "cafe\u0301")),
        _readback(res, issue=ISSUE_B),
        _readback(res, enr=OTHER_ENR),
        _readback(res, actor="actor-other"),
    ]
    before = _row(store, INV)
    for rb in wrong:
        with pytest.raises(ops.CommentReceiptMismatch) as exc:
            ops.confirm(store, INV, rb)
        assert "Build finished" not in str(exc.value)
        assert _row(store, INV) == before
        assert ops.lookup(store, INV).status == ops.PENDING
    with pytest.raises(ops.CommentOpUnknown):
        ops.confirm(store, INV_B, _readback(res))
    done = ops.confirm(store, INV, _readback(res))
    assert done.status == ops.CONFIRMED and done.comment_id == res.comment_id


def test_confirmed_dedup_holds_on_replay_and_reopen(store):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    ops.confirm(store, INV, _readback(res))
    replay = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert replay.status == ops.CONFIRMED and replay.comment_id == res.comment_id
    assert ops.list_pending(store) == []
    # Confirming again with the same readback is idempotent; a wrong one still refuses.
    assert ops.confirm(store, INV, _readback(res)).status == ops.CONFIRMED
    with pytest.raises(ops.CommentReceiptMismatch):
        ops.confirm(store, INV, _readback(res, body="other"))
    with pytest.raises(ops.CommentOpConflict):
        ops.reserve(store, INV, ENR, ISSUE, ACTOR, "other")
    assert ops.lookup(store, INV).status == ops.CONFIRMED


def test_unconfirmed_never_reports_confirmed(store):
    res = ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    for _ in range(3):
        assert ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY).status == ops.PENDING
    assert ops.lookup(store, INV).status == ops.PENDING
    assert ops.lookup(store, INV_B) is None
    assert res.status != ops.CONFIRMED


@pytest.mark.parametrize("bad", [
    dict(invocation_id="not-a-uuid"),
    dict(invocation_id=ISSUE),                     # invocation must not be the issue
    dict(issue_id="ENG-123"),                      # display key is not identity
    dict(actor=""),
    dict(body="bad \ud800 surrogate"),
    dict(body=b"bytes"),
    dict(enrollment=Enrollment("", "ws-example", "team-example")),
])
def test_malformed_inputs_refused_before_write(store, bad):
    args = dict(invocation_id=INV, enrollment=ENR, issue_id=ISSUE, actor=ACTOR, body=BODY)
    args.update(bad)
    with pytest.raises(ops.CommentOpInputError) as exc:
        ops.reserve(store, args["invocation_id"], args["enrollment"], args["issue_id"], args["actor"],
                    args["body"])
    assert "surrogate" not in str(exc.value) and "Build finished" not in str(exc.value)
    assert not store.exists() or ops.list_pending(store) == []


def test_storage_errors_fail_visibly_without_echoing_content(tmp_path):
    as_dir = tmp_path / "a-directory"
    as_dir.mkdir()
    with pytest.raises(ops.CommentOpStorageError) as exc:
        ops.reserve(as_dir, INV, ENR, ISSUE, ACTOR, BODY)
    assert "Build finished" not in str(exc.value)
    junk = tmp_path / ops.DB_FILENAME
    junk.write_bytes(b"this is not a sqlite database at all" * 200)
    with pytest.raises(ops.CommentOpStorageError) as exc:
        ops.reserve(junk, INV, ENR, ISSUE, ACTOR, BODY)
    assert "Build finished" not in str(exc.value)
    with pytest.raises(ops.CommentOpStorageError):
        ops.list_pending(junk)


@pytest.mark.parametrize("path", ["", ":memory:", "file::memory:?cache=shared", "file:example.db?mode=memory"])
def test_transient_or_uri_store_refused(tmp_path, monkeypatch, path):
    # 33bb896bfa4a: an in-memory/temp database would hand back a comment id that dies with the process.
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.iterdir())
    with pytest.raises(ops.CommentOpStorageError) as exc:
        ops.reserve(path, INV, ENR, ISSUE, ACTOR, BODY)
    assert "Build finished" not in str(exc.value)
    for call in (lambda: ops.lookup(path, INV), lambda: ops.list_pending(path),
                 lambda: ops.confirm(path, INV, ops.CommentReadback(INV, "ws-example", "team-example", ISSUE,
                                                                     ACTOR, BODY))):
        with pytest.raises(ops.CommentOpStorageError):
            call()
    assert sorted(tmp_path.iterdir()) == before    # nothing created under a URI-looking name


@pytest.mark.parametrize("path", ["", " ", ":memory:", "file::memory:?cache=shared", "file:example.db?mode=memory",
                                  "FILE:example.db", "file:example.db"])
def test_transient_or_uri_store_refused_before_sqlite_opens(tmp_path, monkeypatch, path):
    # Whether SQLite parses "file:" as a URI depends on the build; a non-URI build creates a literal file.
    # The refusal must not depend on that, so SQLite must never be asked to open these names.
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.iterdir())

    def no_open(*a, **k):
        raise AssertionError("SQLite opened a transient/URI store name")

    monkeypatch.setattr(ops, "connect_tracked", no_open)
    with pytest.raises(ops.CommentOpStorageError):
        ops.reserve(path, INV, ENR, ISSUE, ACTOR, BODY)
    with pytest.raises(ops.CommentOpStorageError):
        ops.list_pending(path)
    assert sorted(tmp_path.iterdir()) == before


class _SyncSpy:
    """Wraps a real connection; records the applied ``synchronous`` level, or forces a fake readback."""

    def __init__(self, conn, seen, forced=None):
        self._conn, self._seen, self._forced = conn, seen, forced

    def execute(self, sql, *args):
        cur = self._conn.execute(sql, *args)
        if sql.strip().upper() == "PRAGMA SYNCHRONOUS":
            value = cur.fetchone()[0] if self._forced is None else self._forced
            self._seen.append(value)
            return _OneRow(value)
        return cur

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _OneRow:
    def __init__(self, value):
        self._value = value

    def fetchone(self):
        return (self._value,)


def _spy_connect(monkeypatch, seen, forced=None):
    real = ops.connect_tracked
    monkeypatch.setattr(ops, "connect_tracked", lambda *a, **k: _SyncSpy(real(*a, **k), seen, forced))


def test_reservation_commits_with_synchronous_extra_applied(store, monkeypatch):
    # 76ff3853e300: the store asks for synchronous=EXTRA (3) and reads it back before writing.
    seen = []
    _spy_connect(monkeypatch, seen)
    ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert seen and all(v == 3 for v in seen)


def test_synchronous_not_applied_fails_visibly_before_write(store, monkeypatch):
    seen = []
    _spy_connect(monkeypatch, seen, forced=2)      # FULL, not EXTRA: the setting did not take
    with pytest.raises(ops.CommentOpStorageError) as exc:
        ops.reserve(store, INV, ENR, ISSUE, ACTOR, BODY)
    assert "synchronous" in str(exc.value) and "Build finished" not in str(exc.value)
    monkeypatch.undo()
    assert ops.lookup(store, INV) is None


def test_list_pending_is_insertion_order_not_clock_or_id(store, monkeypatch):
    # 2699857fc4be: same-second reservations, a clock that steps backwards, and ids that sort the other way.
    clock = iter([2_000_000_000, 2_000_000_000, 1_000_000_000])
    monkeypatch.setattr(ops.time, "time", lambda: next(clock, 1_500_000_000))
    order = [INV_B, INV, "00000000-0000-4000-8000-000000000001"]
    for inv in order:
        ops.reserve(store, inv, ENR, ISSUE, ACTOR, BODY)
    assert [p.invocation_id for p in ops.list_pending(store)] == order
    c = sqlite3.connect(str(store))
    c.execute("VACUUM")
    c.close()
    assert [p.invocation_id for p in ops.list_pending(store)] == order
    ops.confirm(store, INV_B, _readback(ops.lookup(store, INV_B)))
    assert [p.invocation_id for p in ops.list_pending(store)] == order[1:]


@pytest.mark.parametrize("field", ["enrollment_id", "workspace_id", "team_id"])
@pytest.mark.parametrize("form", [INV.upper(), INV.replace("-", ""), INV.replace("-", "").upper()])
def test_invocation_equal_to_scope_id_refused_canonically(store, field, form):
    # 15aadf321742: an uppercase or unhyphenated spelling of the invocation UUID is still the same id.
    vals = dict(enrollment_id="enr-example", workspace_id="ws-example", team_id="team-example")
    vals[field] = form
    with pytest.raises(ops.CommentOpInputError):
        ops.reserve(store, INV, Enrollment(**vals), ISSUE, ACTOR, BODY)
    assert not store.exists() or ops.list_pending(store) == []


def test_module_is_offline():
    src = Path(ops.__file__).read_text(encoding="utf-8")
    for mod in ("urllib", "http.client", "requests", "httpx", "socket", "linear_client"):
        assert f"import {mod}" not in src and f"from {mod}" not in src
