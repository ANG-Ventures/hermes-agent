"""Linear cold recovery: offline read projection of one staged card (t_03a1a8ec).

Invented fixtures only: no Linear, no network, no live board. Every stage is written by the real
:func:`stage_batch` into ``tmp_path``; damaged stages are made by editing that file with a separate writable
connection. Expected dicts are literals written here, not the module's own output.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import urllib.parse

import pytest

from hermes_cli.kanban_linear_edges import RelationRecord
from hermes_cli.kanban_linear_identity import MigrationBinding, ScopedIssue
from hermes_cli.kanban_linear_intake import Enrollment, candidate_task_id
from hermes_cli.kanban_linear_stage import stage_batch
from hermes_cli import kanban_linear_stage_read as lsr
from hermes_cli.kanban_linear_stage_read import (StageInvalidError, StageReadError, StageTaskNotFound,
                                                 read_stage_show)

ENR = Enrollment(enrollment_id="enr-test", workspace_id="ws-test", team_id="team-test")
SCOPE = ("enr-test", "ws-test", "team-test")

U1 = "00000000-0000-4000-8000-000000000001"   # native
U2 = "00000000-0000-4000-8000-000000000002"   # migrated
U3 = "00000000-0000-4000-8000-000000000003"   # native
U4 = "00000000-0000-4000-8000-000000000004"   # native, no relations of its own except one child edge
LEGACY_U2 = "t_9e8d7c6b"
T1, T3, T4 = (candidate_task_id(ENR, u) for u in (U1, U3, U4))

DESC_U1 = "Steps:\r\n- one ✓\r\n\r\n1. 漢字 🚀\u00a0nbsp\ttab trailing \r\n"
TEXTS = {
    U1: ("Ünïcödé alpha ✓ 漢字", DESC_U1),
    U2: ("Legacy beta", None),          # NULL description
    U3: ("Gamma\r\nsecond", "x"),
    U4: ("", ""),                       # empty title and empty description, not NULL
}
ISSUES = (ScopedIssue(*SCOPE, U1, "native"), ScopedIssue(*SCOPE, U2, "migrated"),
          ScopedIssue(*SCOPE, U3, "native"), ScopedIssue(*SCOPE, U4, "native"))
BINDINGS = (MigrationBinding(*SCOPE, U2, LEGACY_U2),)


def rec(parent, child, kind, revision, present):
    return RelationRecord("ws-test", "team-test", parent, child, kind, revision, present)


RECORDS = (
    rec(U1, U2, "blocks", 1, True),                                                  # duplicate parent, kind 1
    rec(U1, U2, "derived-from", 1, True), rec(U1, U2, "derived-from", 2, False),
    rec(U1, U2, "derived-from", 3, True),                                            # duplicate parent, kind 2
    rec(U3, U2, "after-merge", 1, True), rec(U3, U2, "after-merge", 2, False),       # tombstone: excluded
    rec(U3, U2, "blocks", 1, True),
    rec(U2, U4, "after-merge", 1, True),
    rec(U4, U1, "blocks", 1, True), rec(U4, U1, "blocks", 2, False),                 # T1's only parent: removed
)

UNAVAILABLE = sorted([
    "approval", "attachments", "comments", "diagnostics", "events", "home", "latest_review", "notifications",
    "placement", "runs", "unsatisfied_parents", "worker_context",
    "task.artifact_pointer", "task.boomerang_wake", "task.completed_at", "task.completion_contract",
    "task.created_at", "task.created_by", "task.current_run_id", "task.last_failure_error", "task.model_override",
    "task.priority", "task.provider_override", "task.reasoning_effort", "task.result", "task.started_at",
    "task.tenant", "task.workspace_kind", "task.workspace_path",
])
STAGE_META = {"enrollment": {"enrollment_id": "enr-test", "workspace_id": "ws-test", "team_id": "team-test"}}


def expected(task_id, issue_id, origin, title, body, parent_links, child_links):
    return {
        "schema": "linear-stage-show/1",
        "task": {"id": task_id, "title": title, "body": body, "status": "blocked", "assignee": None},
        "stage": {"issue_id": issue_id, "origin": origin, **STAGE_META},
        "parents": sorted({p for p, _ in parent_links}),
        "children": sorted({c for c, _ in child_links}),
        "parent_links": [{"id": p, "kind": k} for p, k in sorted(parent_links)],
        "child_links": [{"id": c, "kind": k} for c, k in sorted(child_links)],
        "unavailable": UNAVAILABLE,
    }


def make_stage(path, records=RECORDS):
    conn = sqlite3.connect(path)
    try:
        stage_batch(conn, ENR, ISSUES, BINDINGS, records, dict(TEXTS))
    finally:
        conn.close()
    return path


def digest(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


@pytest.fixture
def stage(tmp_path):
    return make_stage(tmp_path / "stage.db")


# --- exact projection ---------------------------------------------------------------------------------------

def test_migrated_card_with_duplicate_parent_two_kinds_and_tombstone(stage):
    got = read_stage_show(stage, ENR, LEGACY_U2)
    assert got == expected(LEGACY_U2, U2, "migrated", "Legacy beta", None,
                           parent_links=[(T1, "blocks"), (T1, "derived-from"), (T3, "blocks")],
                           child_links=[(T4, "after-merge")])
    assert got["parents"] == sorted([T1, T3])          # T1 once, although it holds two active kinds
    assert {"id": T3, "kind": "after-merge"} not in got["parent_links"]


def test_native_card_unicode_exact_and_removed_parent_excluded(stage):
    got = read_stage_show(stage, ENR, T1)
    assert got == expected(T1, U1, "native", "Ünïcödé alpha ✓ 漢字", DESC_U1, parent_links=[],
                           child_links=[(LEGACY_U2, "blocks"), (LEGACY_U2, "derived-from")])
    assert got["task"]["body"].encode("utf-8") == DESC_U1.encode("utf-8")
    assert got["children"] == [LEGACY_U2]


def test_null_and_empty_stay_distinct(stage):
    null = read_stage_show(stage, ENR, LEGACY_U2)
    empty = read_stage_show(stage, ENR, T4)
    assert null["task"]["body"] is None
    assert empty["task"]["body"] == "" and empty["task"]["title"] == ""
    assert empty == expected(T4, U4, "native", "", "", parent_links=[(LEGACY_U2, "after-merge")], child_links=[])
    assert json.loads(json.dumps(null))["task"]["body"] is None
    assert json.loads(json.dumps(empty))["task"]["body"] == ""


def test_json_compatible_and_operational_fields_absent(stage):
    for tid in (T1, LEGACY_U2, T3, T4):
        got = read_stage_show(stage, ENR, tid)
        assert json.loads(json.dumps(got, ensure_ascii=False)) == got
        assert got["unavailable"] == UNAVAILABLE
        for field in UNAVAILABLE:
            if field.startswith("task."):
                assert field[5:] not in got["task"]
            else:
                assert field not in got


# --- isolation: one file, read-only, no adjacent stores -------------------------------------------------------

MARKER = "ADJACENT-OPERATIONAL-MARKER-7f3a"


def plant_adjacent(tmp_path):
    """Synthetic operational and archive stores next to the stage, all naming the same task ids."""
    board = sqlite3.connect(tmp_path / "kanban.db")
    board.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT, boomerang_wake INT)")
    board.execute("CREATE TABLE task_comments (task_id TEXT, body TEXT)")
    board.execute("CREATE TABLE task_runs (task_id TEXT, summary TEXT)")
    board.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT, kind TEXT)")
    for tid in (T1, LEGACY_U2, T3, T4):
        board.execute("INSERT INTO tasks VALUES (?, ?, ?, 'ready', 1)", (tid, MARKER, MARKER))
        board.execute("INSERT INTO task_comments VALUES (?, ?)", (tid, MARKER))
        board.execute("INSERT INTO task_runs VALUES (?, ?)", (tid, MARKER))
        board.execute("INSERT INTO task_links VALUES (?, ?, 'blocks')", ("t_deadbeef", tid))
    board.commit()
    board.close()
    for name in ("kanban.db", "stage.db"):
        archive = tmp_path / "archive"
        archive.mkdir(exist_ok=True)
        shutil.copy(tmp_path / "kanban.db", archive / name)
    shutil.copy(tmp_path / "kanban.db", tmp_path / "stage.db.archive")
    (tmp_path / "stage.db.comments.json").write_text(json.dumps({LEGACY_U2: MARKER}))


class Tracing(sqlite3.Connection):
    seen = []

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.set_trace_callback(Tracing.seen.append)


@pytest.fixture
def opened(monkeypatch):
    """Record every sqlite3.connect target and every statement the reader runs."""
    calls = []
    real = sqlite3.connect
    Tracing.seen = []

    def spy(database, *a, **k):
        calls.append((database, k.get("uri")))
        k["factory"] = Tracing
        return real(database, *a, **k)

    monkeypatch.setattr(sqlite3, "connect", spy)
    return calls


def test_adjacent_operational_and_archive_markers_never_appear(tmp_path, opened):
    stage = make_stage(tmp_path / "stage.db")
    opened.clear()
    plant_adjacent(tmp_path)
    opened.clear()
    for tid in (T1, LEGACY_U2, T3, T4):
        got = read_stage_show(stage, ENR, tid)
        assert MARKER not in json.dumps(got, ensure_ascii=False)
        assert "t_deadbeef" not in json.dumps(got)
    assert len(opened) == 4                                 # exactly one connect per read, nothing else
    assert all(db == opened[0][0] and uri is True for db, uri in opened)


def test_opens_exactly_the_named_file_read_only_by_escaped_uri(tmp_path, opened):
    odd = tmp_path / "we?ird #dir %20 x"
    odd.mkdir()
    stage = make_stage(odd / "st?age#1.db")
    plant_adjacent(odd)
    opened.clear()
    Tracing.seen = []
    before = sorted(os.listdir(odd)), digest(stage)
    read_stage_show(stage, ENR, LEGACY_U2)
    assert opened == [("file:" + urllib.parse.quote(os.path.realpath(stage)) + "?mode=ro", True)]
    assert (sorted(os.listdir(odd)), digest(stage)) == before     # no journal/wal/shm, bytes unchanged
    words = {s.split()[0].upper() for s in Tracing.seen}
    assert words <= {"BEGIN", "SELECT", "PRAGMA", "COMMIT", "ROLLBACK"}, words
    assert not any("ATTACH" in s.upper() for s in Tracing.seen)
    assert sum(s.split()[0].upper() == "BEGIN" for s in Tracing.seen) == 1   # one read snapshot


def test_no_extra_sqlite_file_opened_audit_hook(stage):
    # independent of the spy: CPython's own audit event for every sqlite3 open in this process
    seen = []
    active = [True]

    def hook(event, args):
        if active[0] and event == "sqlite3.connect":
            seen.append(args[0])

    sys.addaudithook(hook)
    try:
        read_stage_show(stage, ENR, T3)
    finally:
        active[0] = False
    assert len(seen) == 1 and "mode=ro" in str(seen[0])


def test_stage_bytes_and_directory_unchanged_on_success_and_failure(tmp_path):
    stage = make_stage(tmp_path / "stage.db")
    before = sorted(os.listdir(tmp_path)), digest(stage), os.stat(stage).st_mtime_ns
    read_stage_show(stage, ENR, T1)
    with pytest.raises(StageTaskNotFound):
        read_stage_show(stage, ENR, "t_00000000")
    with pytest.raises(StageInvalidError):
        read_stage_show(stage, Enrollment("enr-other", "ws-test", "team-test"), T1)
    assert (sorted(os.listdir(tmp_path)), digest(stage), os.stat(stage).st_mtime_ns) == before


def test_reader_imports_no_operational_reader():
    src = open(lsr.__file__, encoding="utf-8").read()
    for name in ("kanban_db_connect", "kanban_tools", "hermes_cli.kanban import", "kanban_mirror", "archive",
                 "ATTACH"):
        assert name not in src.replace("# ", "#"), name


# --- missing vs invalid ---------------------------------------------------------------------------------------

def test_missing_task_is_distinct_from_invalid_stage(stage):
    with pytest.raises(StageTaskNotFound) as exc:
        read_stage_show(stage, ENR, "t_0000beef")
    assert not isinstance(exc.value, StageReadError)
    with pytest.raises(StageTaskNotFound):
        read_stage_show(stage, ENR, "not-a-task-id")


def test_missing_file_refused_and_not_created(tmp_path):
    path = tmp_path / "absent.db"
    with pytest.raises(FileNotFoundError):
        read_stage_show(path, ENR, T1)
    assert not path.exists()
    with pytest.raises(FileNotFoundError):
        read_stage_show(tmp_path, ENR, T1)                  # a directory is not a named stage file


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name != "posix", reason="POSIX symlink semantics")
def test_dotdot_after_symlink_opens_the_file_the_filesystem_names(tmp_path):
    # link -> actual/sub, so link/../stage.db is actual/stage.db on the filesystem; a lexical collapse would
    # pick tmp_path/stage.db instead.  Both are valid stages for the same enrollment and task id.
    (tmp_path / "actual" / "sub").mkdir(parents=True)
    os.symlink(tmp_path / "actual" / "sub", tmp_path / "link")
    real = make_stage(tmp_path / "actual" / "stage.db")
    make_stage(tmp_path / "stage.db", records=())          # decoy: same ids, no edges
    named = os.path.join(str(tmp_path / "link"), "..", "stage.db")
    assert os.path.samefile(named, real)
    assert read_stage_show(named, ENR, T1) == read_stage_show(real, ENR, T1)
    assert read_stage_show(named, ENR, T1)["child_links"] != []


def test_dangling_symlink_through_missing_dir_is_not_found(tmp_path):
    # link -> sub/../stage.db with no sub: the filesystem cannot open link, but a non-strict realpath collapses
    # the '..' and lands on the valid stage.db next to it.
    make_stage(tmp_path / "stage.db")
    os.symlink(os.path.join("sub", "..", "stage.db"), tmp_path / "link")
    assert not os.path.exists(tmp_path / "link")
    with pytest.raises(FileNotFoundError):
        read_stage_show(tmp_path / "link", ENR, T1)


@pytest.mark.parametrize("bad", [None, 3, b"t_08624ac8"])
def test_task_id_must_be_str(stage, bad):
    with pytest.raises(TypeError):
        read_stage_show(stage, ENR, bad)


def test_enrollment_must_be_enrollment(stage):
    with pytest.raises(TypeError):
        read_stage_show(stage, ("enr-test", "ws-test", "team-test"), T1)


@pytest.mark.parametrize("other", [Enrollment("enr-other", "ws-test", "team-test"),
                                   Enrollment("enr-test", "ws-other", "team-test"),
                                   Enrollment("enr-test", "ws-test", "team-other")])
def test_mismatched_enrollment_refused(stage, other):
    with pytest.raises(StageInvalidError, match="enrollment"):
        read_stage_show(stage, other, T1)


# --- damaged stages -------------------------------------------------------------------------------------------

def damage(path, *sql):
    c = sqlite3.connect(path)
    c.execute("PRAGMA ignore_check_constraints = ON")
    for s in sql:
        c.execute(s)
    c.commit()
    c.close()


DAMAGE = {
    "schema_version": ["UPDATE linear_stage_batch SET schema_version = 2"],
    "card_count": ["UPDATE linear_stage_batch SET card_count = 5"],
    "edge_count": ["UPDATE linear_stage_batch SET edge_count = 1"],
    "no_batch_row": ["DELETE FROM linear_stage_batch"],
    "batch_scope_malformed": ["UPDATE linear_stage_batch SET team_id = ''"],
    "extra_table": ["CREATE TABLE linear_stage_notes (x TEXT)"],
    "operational_table": ["CREATE TABLE tasks (id TEXT)"],
    "extra_view": ["CREATE VIEW v AS SELECT 1"],
    "extra_index": ["CREATE INDEX ix ON linear_stage_cards(title)"],
    "extra_trigger": ["CREATE TRIGGER tr AFTER INSERT ON linear_stage_cards BEGIN SELECT 1; END"],
    "missing_table": ["DROP TABLE linear_stage_edges"],
    "altered_table": ["ALTER TABLE linear_stage_cards ADD COLUMN boomerang_wake INTEGER"],
    "status_ready": ["UPDATE linear_stage_cards SET status = 'ready'"],
    "assigned": ["UPDATE linear_stage_cards SET assignee = 'daedalus'"],
    "assignee_empty": ["UPDATE linear_stage_cards SET assignee = ''"],
    "execution_permitted": ["UPDATE linear_stage_cards SET execution_permitted = 1"],
    "origin_unknown": ["UPDATE linear_stage_cards SET origin = 'imported'"],
    "task_id_malformed": [f"UPDATE linear_stage_cards SET task_id = 'T_UPPER' WHERE task_id = '{T3}'"],
    "issue_id_malformed": [f"UPDATE linear_stage_cards SET issue_id = 'ABCDEF00-0000-4000-8000-000000000004' WHERE task_id = '{T4}'"],
    "title_blob": [f"UPDATE linear_stage_cards SET title = CAST('x' AS BLOB) WHERE task_id = '{T4}'"],
    "task_id_null": [f"UPDATE linear_stage_cards SET task_id = NULL WHERE task_id = '{T4}'"],
    "body_blob": [f"UPDATE linear_stage_cards SET description = X'00' WHERE task_id = '{T3}'"],
    "title_bad_utf8": [f"UPDATE linear_stage_cards SET title = CAST(X'C328' AS TEXT) WHERE task_id = '{T4}'"],
    "body_encoded_surrogate": [f"UPDATE linear_stage_cards SET description = CAST(X'EDA080' AS TEXT) "
                               f"WHERE task_id = '{T3}'"],
    "dangling_edge": [f"UPDATE linear_stage_edges SET child_task_id = 't_0000beef' "
                      f"WHERE parent_task_id = '{LEGACY_U2}'"],
    "self_edge": [f"UPDATE linear_stage_edges SET child_task_id = '{LEGACY_U2}' "
                  f"WHERE parent_task_id = '{LEGACY_U2}'"],
    "unknown_kind": [f"UPDATE linear_stage_edges SET kind = 'Blocks' WHERE parent_task_id = '{LEGACY_U2}'"],
    "present_flag": [f"UPDATE linear_stage_edges SET present = 2 WHERE parent_task_id = '{LEGACY_U2}'"],
    "present_text": [f"UPDATE linear_stage_edges SET present = 'yes' WHERE parent_task_id = '{LEGACY_U2}'"],
    "revision_zero": [f"UPDATE linear_stage_edges SET revision = 0 WHERE parent_task_id = '{LEGACY_U2}'"],
    "revision_real": [f"UPDATE linear_stage_edges SET revision = 1.5 WHERE parent_task_id = '{LEGACY_U2}'"],
}


@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_damaged_stage_refused_for_every_task(tmp_path, case):
    stage = make_stage(tmp_path / "stage.db")
    damage(stage, *DAMAGE[case])
    before = digest(stage)
    for tid in (T1, LEGACY_U2, T3, T4, "t_0000beef"):     # a damaged stage is never "task not found"
        with pytest.raises(StageInvalidError):
            read_stage_show(stage, ENR, tid)
    assert digest(stage) == before


def test_not_a_database_and_empty_file_refused(tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not sqlite" * 300)
    with pytest.raises(StageInvalidError):
        read_stage_show(junk, ENR, T1)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    with pytest.raises(StageInvalidError):
        read_stage_show(empty, ENR, T1)
    assert empty.read_bytes() == b""


def test_truncated_file_refused(tmp_path):
    stage = make_stage(tmp_path / "stage.db")
    data = open(stage, "rb").read()
    with open(stage, "wb") as f:
        f.write(data[: len(data) // 2])
    with pytest.raises(StageInvalidError):
        read_stage_show(stage, ENR, T1)


def test_utf16_stage_refused(tmp_path):
    good = make_stage(tmp_path / "good.db")
    path = tmp_path / "utf16.db"
    c = sqlite3.connect(path)
    c.execute("PRAGMA encoding = 'UTF-16le'")
    src = sqlite3.connect(good)
    for (sql,) in src.execute("SELECT sql FROM sqlite_master WHERE type = 'table'"):
        c.execute(sql)
    for table in ("linear_stage_batch", "linear_stage_cards", "linear_stage_edges"):
        rows = src.execute(f"SELECT * FROM {table}").fetchall()
        c.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(rows[0]))})", rows)
    c.commit()
    c.close()
    src.close()
    with pytest.raises(StageInvalidError, match="UTF-8"):
        read_stage_show(path, ENR, T1)


def test_operational_board_file_is_not_a_stage(tmp_path):
    plant_adjacent(tmp_path)
    with pytest.raises(StageInvalidError):
        read_stage_show(tmp_path / "kanban.db", ENR, LEGACY_U2)
