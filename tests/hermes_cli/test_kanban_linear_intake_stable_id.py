"""Linear native intake: stable short card id for a NEW issue, with collision holds (t_1f57cedb).

Offline only: disposable boards under ``tmp_path``, synthetic scope and UUIDs, no network, no spawn.

The colliding pair below was precomputed offline for the ``linear-native-v1`` scheme and scope
(sandbox-ui-proof, synthetic, KAN): both UUIDs hash to ``t_35a1a75a``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_intake as li

ROOT = Path(__file__).parents[2]

ISSUE_A = "0f1e2d3c-4b5a-4968-8776-655443322110"
ISSUE_B = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
ENR = li.Enrollment(enrollment_id="enr-1", workspace_id="ws-1", team_id="team-1")

SYN = li.Enrollment(enrollment_id="sandbox-ui-proof", workspace_id="synthetic", team_id="KAN")
COLLIDE_1 = "00000000-0000-4000-8000-00000000e34a"
COLLIDE_2 = "00000000-0000-4000-8000-00000001fda6"
COLLIDE_ID = "t_35a1a75a"

_SCRUB_ENV = ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT",
              "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in _SCRUB_ENV:
        monkeypatch.delenv(var, raising=False)
    return h


def _board(home: Path, name: str) -> Path:
    db = home / f"kanban-stable-id-{name}.db"
    kb.init_db(db)
    return db


@pytest.fixture
def board(home):
    return _board(home, "main")


def _count(db: Path, sql: str, args=()) -> int:
    c = sqlite3.connect(str(db))
    try:
        return int(c.execute(sql, args).fetchone()[0])
    finally:
        c.close()


def _tasks(db: Path) -> int:
    return _count(db, "SELECT COUNT(*) FROM tasks")


def _receipts(db: Path) -> int:
    return _count(db, f"SELECT COUNT(*) FROM {li.RECEIPT_TABLE}")


def _ev(issue=ISSUE_A, title="Fix the thing", delivery="d-1", desc="", enr=ENR):
    return li.IssueCreated(workspace_id=enr.workspace_id, team_id=enr.team_id, issue_id=issue, title=title,
                           description=desc, delivery_id=delivery)


def _spec(enr: li.Enrollment, issue: str) -> str:
    """The card's algorithm, written out independently of the module."""
    raw = json.dumps(["linear-native-v1", enr.enrollment_id, enr.workspace_id, enr.team_id, issue],
                     ensure_ascii=True, separators=(",", ":"))
    return "t_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


# ---------------------------------------------------------------------------
# Stable id
# ---------------------------------------------------------------------------

def test_precomputed_pair_really_collides_under_the_spec():
    assert _spec(SYN, COLLIDE_1) == _spec(SYN, COLLIDE_2) == COLLIDE_ID
    assert li.candidate_task_id(SYN, COLLIDE_1) == li.candidate_task_id(SYN, COLLIDE_2) == COLLIDE_ID
    assert li.candidate_task_id(ENR, ISSUE_A) == _spec(ENR, ISSUE_A)


def test_two_empty_boards_mint_the_same_id_across_replay_order_and_unrelated_fields(home):
    one, two = kb.connect(_board(home, "one")), kb.connect(_board(home, "two"))
    a1 = li.intake_issue(one, ENR, _ev(ISSUE_A, title="A", delivery="d-1", desc="x"))
    b1 = li.intake_issue(one, ENR, _ev(ISSUE_B, title="B", delivery="d-2"))
    # reversed delivery order, different delivery ids, titles, text and UUID case
    b2 = li.intake_issue(two, ENR, _ev(ISSUE_B, title="B, edited", delivery="z-9", desc="other\ntext"))
    a2 = li.intake_issue(two, ENR, _ev(ISSUE_A.upper(), title="A retitled", delivery="z-8"))
    assert {a1.outcome, b1.outcome, a2.outcome, b2.outcome} == {li.CREATED}
    assert a1.task_id == a2.task_id == _spec(ENR, ISSUE_A)
    assert b1.task_id == b2.task_id == _spec(ENR, ISSUE_B)
    assert a1.task_id != b1.task_id
    assert re.fullmatch(r"t_[0-9a-f]{8}", a1.task_id)
    for conn in (one, two):  # replay: unchanged
        assert li.intake_issue(conn, ENR, _ev(ISSUE_A, delivery="r-1", title="again")) == \
            li.IntakeResult(li.EXISTING, a1.task_id)


def test_identity_ignores_display_key_and_text_but_not_scope(board):
    conn = kb.connect(board)
    a = li.intake_issue(conn, ENR, _ev(ISSUE_A, title="ENG-123"))
    other = li.Enrollment("enr-2", "ws-1", "team-1")
    b = li.intake_issue(conn, other, _ev(ISSUE_A, title="ENG-123", enr=other))
    assert a.task_id == _spec(ENR, ISSUE_A) and b.task_id == _spec(other, ISSUE_A) and a.task_id != b.task_id


@pytest.mark.parametrize("first,second", [(COLLIDE_1, COLLIDE_2), (COLLIDE_2, COLLIDE_1)])
def test_colliding_pair_second_is_held_never_aliased_in_either_order(board, first, second):
    conn = kb.connect(board)
    r1 = li.intake_issue(conn, SYN, _ev(first, enr=SYN, title="first"))
    assert r1 == li.IntakeResult(li.CREATED, COLLIDE_ID)
    r2 = li.intake_issue(conn, SYN, _ev(second, enr=SYN, title="second"))
    assert r2 == li.IntakeResult(li.HELD, "", "candidate_held_by_receipt", COLLIDE_ID)
    assert _tasks(board) == 1 and _receipts(board) == 1
    assert li.intake_issue(conn, SYN, _ev(second, enr=SYN, delivery="d-2")).outcome == li.HELD  # replay still held
    assert li.intake_issue(conn, SYN, _ev(first, enr=SYN, delivery="d-3")) == li.IntakeResult(li.EXISTING, COLLIDE_ID)
    assert li.original_text(conn, SYN, second) is None and li.original_text(conn, SYN, first) == ("first", "")


def _occupy(conn, task_id: str, title: str = "unrelated card") -> str:
    """An ORDINARY card that happens to hold the id, minted by the ordinary random path."""
    real = kb._new_task_id
    kb._new_task_id = lambda: task_id
    try:
        got = kb.create_task(conn, title=title, created_by="ace")
    finally:
        kb._new_task_id = real
    assert got == task_id
    return got


@pytest.mark.parametrize("archived", [False, True])
def test_candidate_held_by_an_unrelated_task_or_archived_record(board, monkeypatch, archived):
    conn = kb.connect(board)
    cand = _spec(ENR, ISSUE_A)
    _occupy(conn, cand)
    if archived:
        assert kb.archive_task(conn, cand)
    before = conn.execute("SELECT title, status, body FROM tasks WHERE id=?", (cand,)).fetchone()
    r = li.intake_issue(conn, ENR, _ev(ISSUE_A))
    status = "archived" if archived else "ready"
    assert r == li.IntakeResult(li.HELD, "", f"candidate_occupied:tasks:{status}", cand)
    assert tuple(conn.execute("SELECT title, status, body FROM tasks WHERE id=?", (cand,)).fetchone()) == tuple(before)
    assert _tasks(board) == 1 and _receipts(board) == 0  # no random retry, no alias


@pytest.mark.parametrize("archived", [False, True])
def test_occupied_candidate_is_held_not_moratorium_refused(board, archived, monkeypatch):
    """Prism f11cf3bfc1b2: with the mint moratorium on, an occupied candidate is still HELD with the contested id
    (occupancy is read before any mint), while a free candidate stays refused and writes nothing. The minter is
    put on the deny list (t_74e34bfc: the moratorium refuses listed creators only)."""
    monkeypatch.setattr(kb, "mint_moratorium_denied_creators", lambda: (li.MINTER,))
    conn = kb.connect(board)
    cand = _spec(ENR, ISSUE_A)
    _occupy(conn, cand)
    if archived:
        assert kb.archive_task(conn, cand)
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()
    status = "archived" if archived else "ready"
    r = li.intake_issue(conn, ENR, _ev(ISSUE_A))
    assert r == li.IntakeResult(li.HELD, "", f"candidate_occupied:tasks:{status}", cand)
    assert _tasks(board) == 1 and _receipts(board) == 0
    with pytest.raises(kb.MintMoratoriumError):  # a free candidate: the policy still applies
        li.intake_issue(conn, ENR, _ev(ISSUE_B))
    assert _tasks(board) == 1 and _receipts(board) == 0
    assert conn.execute("SELECT COUNT(*) FROM tasks WHERE id = ?", (_spec(ENR, ISSUE_B),)).fetchone()[0] == 0


def test_candidate_held_by_a_purged_receipt_tombstone(board):
    conn = kb.connect(board)
    r1 = li.intake_issue(conn, SYN, _ev(COLLIDE_1, enr=SYN, title="secret"))
    assert kb.delete_task(conn, r1.task_id)
    assert conn.execute("SELECT purged_at FROM linear_intake_receipts").fetchone()[0]
    assert li.intake_issue(conn, SYN, _ev(COLLIDE_1, enr=SYN, delivery="d-2")) == \
        li.IntakeResult(li.HELD, COLLIDE_ID, "receipt_tombstoned")
    assert li.intake_issue(conn, SYN, _ev(COLLIDE_2, enr=SYN)) == \
        li.IntakeResult(li.HELD, "", "candidate_held_by_receipt", COLLIDE_ID)
    assert _tasks(board) == 0 and _receipts(board) == 1


def test_tombstone_is_held_even_when_a_card_with_its_id_reappears(board, monkeypatch):
    conn = kb.connect(board)
    r1 = li.intake_issue(conn, ENR, _ev(ISSUE_A))
    assert kb.delete_task(conn, r1.task_id)
    _occupy(conn, r1.task_id, title="reappeared")  # an unrelated card later lands on the same id
    assert li.intake_issue(conn, ENR, _ev(ISSUE_A, delivery="d-9")) == \
        li.IntakeResult(li.HELD, r1.task_id, "receipt_tombstoned")


@pytest.mark.parametrize("table,sql", [
    ("task_events", "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'created', '{}', 1)"),
    ("task_comments", "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'x', 'y', 1)"),
])
def test_candidate_with_leftover_history_and_no_row_is_held(board, table, sql):
    """A hard-deleted card with no receipt can leave history rows: the id was used, so it is held."""
    conn = kb.connect(board)
    cand = _spec(ENR, ISSUE_A)
    with conn:
        conn.execute(sql, (cand,))
    r = li.intake_issue(conn, ENR, _ev(ISSUE_A))
    assert r == li.IntakeResult(li.HELD, "", f"candidate_occupied:history:{table}", cand)
    assert _tasks(board) == 0 and _receipts(board) == 0


def test_candidate_whose_only_trace_is_a_signing_grant_is_held(board):
    """Prism fe3de27675a6: a hard delete leaves ``sign_grants`` rows, and grant checks key on task_id alone, so a
    card minted at that id would inherit the deleted card's grant. The grant row counts as occupancy."""
    conn = kb.connect(board)
    _occupy(conn, COLLIDE_ID, title="ordinary card that had a signing grant")
    with conn:
        conn.execute(
            "INSERT INTO sign_grants (grant_id, task_id, verbs, by_author, child_session_ref, parent_model,"
            " child_model, created_at, expires_at) VALUES ('g-1', ?, '[\"comment\"]', 'x', 'c', 'm', 'm', 1, ?)",
            (COLLIDE_ID, 2**40))
    assert kb.delete_task(conn, COLLIDE_ID, force=True)
    with conn:  # leave only the grant: the finding's case (status audit etc. may also survive a delete)
        for table, _sql in kb._FIXED_ID_HISTORY_SQL:
            if table == "task_links":
                conn.execute("DELETE FROM task_links WHERE parent_id = ? OR child_id = ?", (COLLIDE_ID, COLLIDE_ID))
            elif table != "sign_grants":
                conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (COLLIDE_ID,))
    assert conn.execute("SELECT count(*) FROM sign_grants WHERE task_id = ?", (COLLIDE_ID,)).fetchone()[0] == 1
    r = li.intake_issue(conn, SYN, _ev(COLLIDE_1, enr=SYN))
    assert r == li.IntakeResult(li.HELD, "", "candidate_occupied:history:sign_grants", COLLIDE_ID)
    assert _tasks(board) == 0 and _receipts(board) == 0


def test_old_random_receipt_is_kept_never_remapped_or_shortened(board):
    conn = kb.connect(board)
    old = kb.create_task(conn, title="migrated card", created_by="ace")  # ordinary random id
    assert old != _spec(ENR, ISSUE_A)
    with conn:  # the receipt an earlier (random-id) version of the intake left behind
        conn.execute(li._DDL)
        conn.execute(li._SCRUB_TRIGGER)
        li._insert_receipt(conn, ENR, ISSUE_A, old, _ev(ISSUE_A))
    r = li.intake_issue(conn, ENR, _ev(ISSUE_A, delivery="d-2"))
    assert r == li.IntakeResult(li.EXISTING, old)
    assert _tasks(board) == 1 and conn.execute("SELECT task_id FROM linear_intake_receipts").fetchone()[0] == old


def test_two_receipts_naming_one_card_fail_visibly(board):
    conn = kb.connect(board)
    r = li.intake_issue(conn, ENR, _ev(ISSUE_A))
    with conn:
        li._insert_receipt(conn, ENR, ISSUE_B, r.task_id, _ev(ISSUE_B))
    with pytest.raises(li.IntakeIdentityError):
        li.intake_issue(conn, ENR, _ev(ISSUE_A, delivery="d-2"))


@pytest.mark.parametrize("enr,issue", [
    (li.Enrollment("enr-1", "ws-1", "team-1"), "ENG-123"),
    (li.Enrollment("enr-1\n", "ws-1", "team-1"), ISSUE_A),
    (li.Enrollment("", "ws-1", "team-1"), ISSUE_A),
])
def test_malformed_scope_writes_nothing(board, enr, issue):
    conn = kb.connect(board)
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(conn, enr, _ev(issue, enr=enr))
    assert _tasks(board) == 0


def test_foreign_scope_writes_nothing(board):
    conn = kb.connect(board)
    foreign = li.IssueCreated(workspace_id="ws-2", team_id="team-1", issue_id=ISSUE_A, title="t")
    with pytest.raises(li.IntakeScopeError):
        li.intake_issue(conn, ENR, foreign)
    assert _tasks(board) == 0


@pytest.mark.parametrize("issue", [ISSUE_A.upper(), "ENG-123", None, ISSUE_A + "\n"])
def test_candidate_needs_the_canonical_uuid(issue):
    with pytest.raises(li.IntakeScopeError):
        li.candidate_task_id(ENR, issue)


def test_rollback_after_mint_keeps_nothing_and_retry_mints_the_same_id(board, monkeypatch):
    conn = kb.connect(board)
    real = li._insert_receipt

    def boom(*a, **k):
        raise RuntimeError("crash before receipt")

    monkeypatch.setattr(li, "_insert_receipt", boom)
    with pytest.raises(RuntimeError):
        li.intake_issue(conn, ENR, _ev(ISSUE_A))
    assert _tasks(board) == 0
    assert _count(board, "SELECT COUNT(*) FROM task_events WHERE task_id=?", (_spec(ENR, ISSUE_A),)) == 0
    monkeypatch.setattr(li, "_insert_receipt", real)
    assert li.intake_issue(conn, ENR, _ev(ISSUE_A, delivery="d-retry")) == \
        li.IntakeResult(li.CREATED, _spec(ENR, ISSUE_A))


def _race(board, monkeypatch, events):
    real = kb.check_mint_moratorium
    barrier = threading.Barrier(len(events))

    def slow(created_by, creator_task_id=None):
        time.sleep(0.2)
        return real(created_by, creator_task_id)

    monkeypatch.setattr(kb, "check_mint_moratorium", slow)
    results, errors = [], []

    def go(enr, ev):
        c = kb.connect(board)
        try:
            barrier.wait()
            results.append(li.intake_issue(c, enr, ev))
        except Exception as exc:  # pragma: no cover - surfaced by the assert
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=go, args=pair) for pair in events]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results, errors


def test_concurrent_deliveries_of_one_issue_mint_one_card_with_the_stable_id(board, monkeypatch):
    results, errors = _race(board, monkeypatch, [(ENR, _ev(ISSUE_A, delivery=f"d-{i}")) for i in range(3)])
    assert not errors, errors
    assert sorted(r.outcome for r in results) == [li.CREATED, li.EXISTING, li.EXISTING]
    assert {r.task_id for r in results} == {_spec(ENR, ISSUE_A)}
    assert _tasks(board) == 1 and _receipts(board) == 1


def test_concurrent_colliding_issues_one_created_one_held(board, monkeypatch):
    results, errors = _race(board, monkeypatch, [(SYN, _ev(COLLIDE_1, enr=SYN)), (SYN, _ev(COLLIDE_2, enr=SYN))])
    assert not errors, errors
    assert sorted(r.outcome for r in results) == [li.CREATED, li.HELD]
    held = next(r for r in results if r.outcome == li.HELD)
    assert held == li.IntakeResult(li.HELD, "", "candidate_held_by_receipt", COLLIDE_ID)
    assert _tasks(board) == 1 and _receipts(board) == 1


# ---------------------------------------------------------------------------
# The private create_task path
# ---------------------------------------------------------------------------

def test_fixed_id_is_a_private_capability_not_a_caller_string(board):
    conn = kb.connect(board)
    with pytest.raises(TypeError):
        kb.create_task(conn, title="t", created_by="ace", _fixed_id="t_12345678")
    with pytest.raises(ValueError):
        kb._FixedTaskId("t_ABCDEF12")
    with pytest.raises(ValueError):
        kb._FixedTaskId("t_1234")
    with pytest.raises(ValueError):
        kb.create_task(conn, title="t", created_by="ace", idempotency_key="k", _fixed_id=kb._FixedTaskId("t_12345678"))
    assert _tasks(board) == 0


def test_fixed_id_never_retries_random_on_a_unique_violation(board, monkeypatch):
    conn = kb.connect(board)
    monkeypatch.setattr(kb, "_fixed_id_occupant", lambda c, t: None)  # let the insert itself hit the PK
    calls = []
    real_new = kb._new_task_id
    monkeypatch.setattr(kb, "_new_task_id", lambda: calls.append(1) or real_new())
    kb.create_task(conn, title="first", created_by="ace", _fixed_id=kb._FixedTaskId("t_0000abcd"))
    with pytest.raises(sqlite3.IntegrityError):
        kb.create_task(conn, title="second", created_by="ace", _fixed_id=kb._FixedTaskId("t_0000abcd"))
    assert calls == [] and _tasks(board) == 1


def test_ordinary_create_still_draws_a_random_id(board, monkeypatch):
    conn = kb.connect(board)
    drawn = []
    real_new = kb._new_task_id

    def spy():
        drawn.append(real_new())
        return drawn[-1]

    monkeypatch.setattr(kb, "_new_task_id", spy)
    a = kb.create_task(conn, title="plain one", created_by="ace")
    b = kb.create_task(conn, title="plain two", created_by="ace")
    assert drawn == [a, b] and a != b


# ---------------------------------------------------------------------------
# Readers: CLI show and the worker kanban_show tool, no spawn
# ---------------------------------------------------------------------------

def _cli(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV}
    env.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home),
               HERMES_KANBAN_WORKSPACES_ROOT=str(home / "workspaces"),
               PYTHONPATH=str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""))
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default", *args],
                          cwd=ROOT, env=env, capture_output=True, text=True, check=False, timeout=120)


def test_cli_show_and_worker_kanban_show_read_the_stable_card_without_a_spawn(home, monkeypatch):
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as conn:
        r = li.intake_issue(conn, SYN, _ev(COLLIDE_1, enr=SYN, title="Stable id probe"))
        held = li.intake_issue(conn, SYN, _ev(COLLIDE_2, enr=SYN, title="Collider"))
    assert r == li.IntakeResult(li.CREATED, COLLIDE_ID) and held.outcome == li.HELD

    shown = _cli(home, "show", COLLIDE_ID, "--json")
    assert shown.returncode == 0, shown.stderr
    data = json.loads(shown.stdout)
    assert data["task"]["id"] == COLLIDE_ID and data["task"]["status"] == li.STAGED_STATUS
    assert data["task"]["assignee"] is None and data["task"]["created_by"] == li.MINTER
    assert li.decode_card(data["task"]["title"], data["task"]["body"])[0] == "Stable id probe"
    assert not data.get("runs")

    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    out = json.loads(kt._handle_show({"task_id": COLLIDE_ID}))
    assert out["task"]["id"] == COLLIDE_ID and out["task"]["status"] == li.STAGED_STATUS
    assert out["runs"] == [] and out["task"]["current_run_id"] is None

    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1  # the collider minted nothing
        kinds = {row[0] for row in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (COLLIDE_ID,))}
    assert kinds <= {"created", "blocked"}, kinds
