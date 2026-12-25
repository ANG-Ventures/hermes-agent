"""Linear cold recovery: atomic staging into an isolated empty SQLite file (t_0e547663).

Invented fixtures only: no Linear, no network, no live board. Every stored-row check reopens the file with a fresh
``sqlite3`` connection and compares raw rows against literals written here, not against the module's own output.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_linear_edges import EdgeInputError, RelationRecord
from hermes_cli.kanban_linear_identity import IdentityPlanError, MigrationBinding, ScopedIssue
from hermes_cli.kanban_linear_intake import Enrollment, candidate_task_id
from hermes_cli.kanban_linear_stage import StageInputError, StageStateError, stage_batch

ENR = Enrollment(enrollment_id="enr-test", workspace_id="ws-test", team_id="team-test")
SCOPE = ("enr-test", "ws-test", "team-test")

U1 = "00000000-0000-4000-8000-000000000001"   # native
U2 = "00000000-0000-4000-8000-000000000002"   # migrated, legacy id below
U3 = "00000000-0000-4000-8000-00000000000c"   # native (hex letter: uppercase differs)
LEGACY_U2 = "t_9e8d7c6b"
T1 = "t_08624ac8"                             # == candidate_task_id(ENR, U1), checked below
T3 = candidate_task_id(ENR, U3)

DESC_U1 = "Steps:\r\n- one\r\n- two ✓\r\n\r\n1. 漢字\r\n2. trailing space \r\n"
DESC_U3 = "  * nested\n    - list\n\ttab\u00a0nbsp 🚀"
TEXTS = {U1: ("Ünïcödé alpha ✓ 漢字", DESC_U1), U2: ("Legacy beta", None), U3: ("Gamma\r\nsecond line", DESC_U3)}


def issue(uid, origin, scope=SCOPE):
    return ScopedIssue(*scope, uid, origin)


ISSUES = (issue(U1, "native"), issue(U2, "migrated"), issue(U3, "native"))
BINDINGS = (MigrationBinding(*SCOPE, U2, LEGACY_U2),)


def rec(parent, child, kind, revision, present):
    return RelationRecord("ws-test", "team-test", parent, child, kind, revision, present)


RECORDS = (
    rec(U1, U2, "blocks", 2, False), rec(U1, U2, "blocks", 1, True),            # added then removed
    rec(U3, U1, "derived-from", 1, True),
    rec(U2, U3, "after-merge", 3, True), rec(U2, U3, "after-merge", 1, True),   # add, remove, re-add
    rec(U2, U3, "after-merge", 2, False),
)

EXPECTED_BATCH = [(1, 1, "enr-test", "ws-test", "team-test", 3, 3)]
EXPECTED_CARDS = sorted([
    (T1, U1, "native", "Ünïcödé alpha ✓ 漢字", DESC_U1, "blocked", None, 0),
    (LEGACY_U2, U2, "migrated", "Legacy beta", None, "blocked", None, 0),
    (T3, U3, "native", "Gamma\r\nsecond line", DESC_U3, "blocked", None, 0),
])
EXPECTED_EDGES = sorted([
    (T1, LEGACY_U2, "blocks", 2, 0),
    (T3, T1, "derived-from", 1, 1),
    (LEGACY_U2, T3, "after-merge", 3, 1),
])


class RecordingConn(sqlite3.Connection):
    """A real connection that records every SQL it is asked to run, and can abort the Nth edge insert."""

    fail_edge_at = None

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.sql = []
        self.edge_inserts = 0

    def execute(self, sql, *params):
        self.sql.append(sql)
        if sql.startswith("INSERT INTO main.linear_stage_edges"):
            self.edge_inserts += 1
            if self.edge_inserts == self.fail_edge_at:
                raise sqlite3.OperationalError("injected: final edge write aborted")
        return super().execute(sql, *params)

    def executescript(self, *a, **k):  # pragma: no cover - the module must never call it
        raise AssertionError("executescript commits implicitly; stage_batch must not use it")


def raw(path: Path):
    """Independent read: new connection, raw rows, sorted."""
    c = sqlite3.connect(path)
    try:
        names = sorted(n for (n,) in c.execute("SELECT name FROM sqlite_master") if not n.startswith("sqlite_"))
        out = {"objects": names}
        if "linear_stage_batch" in names:
            out["batch"] = c.execute("SELECT id, schema_version, enrollment_id, workspace_id, team_id, card_count, "
                                     "edge_count FROM linear_stage_batch").fetchall()
            out["cards"] = sorted(c.execute("SELECT task_id, issue_id, origin, title, description, status, assignee, "
                                            "execution_permitted FROM linear_stage_cards").fetchall())
            out["edges"] = sorted(c.execute("SELECT parent_task_id, child_task_id, kind, revision, present "
                                            "FROM linear_stage_edges").fetchall())
        return out
    finally:
        c.close()


def stage(conn, issues=ISSUES, bindings=BINDINGS, records=RECORDS, texts=None):
    return stage_batch(conn, ENR, issues, bindings, records, dict(TEXTS) if texts is None else texts)


def test_fixture_ids():
    assert T1 == candidate_task_id(ENR, U1)
    assert len({T1, LEGACY_U2, T3}) == 3


# --- happy path: fresh file -> reopen -> raw rows equal literals ------------------------------------------------

def test_fresh_file_roundtrip_raw_rows_exact(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path)
    result = stage(conn)
    conn.close()
    assert (result.cards, result.edges, result.active_edges) == (3, 3, 2)
    got = raw(path)
    assert got["objects"] == ["linear_stage_batch", "linear_stage_cards", "linear_stage_edges"]
    assert got["batch"] == EXPECTED_BATCH
    assert got["cards"] == EXPECTED_CARDS
    assert got["edges"] == EXPECTED_EDGES
    # exact bytes survive: CRLF, trailing space, NBSP, tab, astral emoji
    c = sqlite3.connect(path)
    assert c.execute("SELECT hex(description) FROM linear_stage_cards WHERE task_id=?", (T1,)).fetchone()[0] == \
        DESC_U1.encode("utf-8").hex().upper()
    c.close()


def test_schema_refuses_execution_state(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path)
    stage(conn)
    conn.close()
    c = sqlite3.connect(path)
    for sql in ("UPDATE linear_stage_cards SET status='ready'", "UPDATE linear_stage_cards SET assignee='daedalus'",
                "UPDATE linear_stage_cards SET execution_permitted=1"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    c.rollback()
    c.close()
    assert raw(path)["cards"] == EXPECTED_CARDS


def test_never_uses_executescript_and_one_explicit_transaction(tmp_path):
    conn = sqlite3.connect(tmp_path / "stage.db", factory=RecordingConn)
    stage(conn)
    assert conn.sql[0] == "BEGIN IMMEDIATE"
    assert conn.sql[-1] == "COMMIT"
    assert sum(s.split()[0] in ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE") for s in conn.sql) == 2
    assert not any(s.split()[0] in ("DELETE", "DROP", "UPDATE", "REPLACE") or "OR REPLACE" in s for s in conn.sql)
    assert conn.in_transaction is False


# --- atomicity -----------------------------------------------------------------------------------------------

def test_aborted_final_edge_write_leaves_zero_state(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path, factory=RecordingConn)
    conn.fail_edge_at = len(EXPECTED_EDGES)
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        stage(conn)
    # the fault fired after every card insert and the earlier edge inserts ran
    assert sum(s.startswith("INSERT INTO main.linear_stage_cards") for s in conn.sql) == 3
    assert conn.edge_inserts == 3
    assert conn.in_transaction is False
    conn.close()
    assert raw(path) == {"objects": []}   # schema setup rolled back too
    # no residue: a clean retry on the same file succeeds
    conn = sqlite3.connect(path)
    stage(conn)
    conn.close()
    got = raw(path)
    assert (got["cards"], got["edges"]) == (EXPECTED_CARDS, EXPECTED_EDGES)


def test_write_lock_held_elsewhere_is_refused(tmp_path):
    path = tmp_path / "stage.db"
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    conn = sqlite3.connect(path, timeout=0)
    with pytest.raises(StageStateError, match="could not take the write lock"):
        stage(conn)
    conn.close()
    holder.execute("ROLLBACK")
    holder.close()
    assert raw(path) == {"objects": []}


def test_race_two_connections_one_winner(tmp_path):
    # With no busy timeout the loser's BEGIN can fail the winner's COMMIT (both then write nothing).
    for i, timeout in enumerate((5.0, 5.0)):
        path = tmp_path / f"race{i}.db"
        sqlite3.connect(path).close()
        barrier = threading.Barrier(2)
        outcomes = {}

        def run(name, title):
            conn = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
            texts = dict(TEXTS)
            texts[U2] = (title, None)
            barrier.wait()
            try:
                stage(conn, texts=texts)
                outcomes[name] = "won"
            except StageStateError as exc:
                outcomes[name] = f"refused: {exc}"
            finally:
                conn.close()

        threads = [threading.Thread(target=run, args=(n, f"title {n}")) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [n for n, o in outcomes.items() if o == "won"]
        assert len(outcomes) == 2 and len(winners) == 1, outcomes   # loser refused cleanly, not crashed
        got = raw(path)
        assert len(got["cards"]) == 3 and got["edges"] == EXPECTED_EDGES
        titles = {r[0]: r[3] for r in got["cards"]}
        assert titles[LEGACY_U2] == f"title {winners[0]}"


# --- refusals of state --------------------------------------------------------------------------------------

def test_populated_stage_refused_and_unchanged(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path)
    stage(conn)
    conn.close()
    before = raw(path)
    conn = sqlite3.connect(path)
    texts = dict(TEXTS)
    texts[U1] = ("replacement", "x")
    with pytest.raises(StageStateError, match="not empty"):
        stage(conn, texts=texts)
    assert conn.in_transaction is False
    conn.close()
    assert raw(path) == before


def test_ambient_transaction_refused(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path, factory=RecordingConn)
    conn.execute("BEGIN")
    conn.sql.clear()
    with pytest.raises(StageStateError, match="transaction"):
        stage(conn)
    assert conn.sql == []                 # nothing run, caller's transaction left alone
    assert conn.in_transaction is True
    conn.rollback()
    conn.close()
    assert raw(path) == {"objects": []}


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "autocommit"),
                    reason="sqlite3 autocommit attribute needs Python 3.12+")
def test_autocommit_false_connection_refused(tmp_path):
    conn = sqlite3.connect(tmp_path / "stage.db", autocommit=False)
    with pytest.raises(StageStateError, match="transaction"):
        stage(conn)
    conn.close()


def test_operational_board_db_refused(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    path = home / "board.db"
    kb.connect(db_path=path).close()     # real operational schema, empty board
    before = raw(path)["objects"]
    assert "tasks" in before
    conn = sqlite3.connect(path)
    with pytest.raises(StageStateError, match="operational"):
        stage(conn)
    conn.close()
    assert raw(path)["objects"] == before


def test_foreign_schema_and_attached_db_refused(tmp_path):
    path = tmp_path / "other.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE notes (x)")
    conn.commit()
    with pytest.raises(StageStateError, match="not empty"):
        stage(conn)
    conn.close()
    assert raw(path)["objects"] == ["notes"]

    empty = tmp_path / "empty.db"
    conn = sqlite3.connect(empty)
    conn.execute("ATTACH DATABASE ? AS ops", (str(path),))
    with pytest.raises(StageStateError, match="attached"):
        stage(conn)
    conn.close()
    assert raw(empty) == {"objects": []}


@pytest.mark.parametrize("shadow", ["linear_stage_batch", "linear_stage_cards", "linear_stage_edges", "scratch"])
def test_nonempty_temp_schema_refused_and_file_unchanged(tmp_path, shadow):
    # A temp table named like a staging table shadows unqualified writes: the call would report success while the
    # file on disk stays incomplete. Any temp object is refused; the reopened file must hold nothing.
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path, factory=RecordingConn)
    cols = {"linear_stage_batch": "(id, schema_version, enrollment_id, workspace_id, team_id, card_count, edge_count)",
            "linear_stage_cards": "(task_id, issue_id, origin, title, description, status, assignee, "
                                  "execution_permitted)",
            "linear_stage_edges": "(parent_task_id, child_task_id, kind, revision, present)"}.get(shadow, "(x)")
    conn.execute(f"CREATE TEMP TABLE {shadow} {cols}")
    conn.sql.clear()
    with pytest.raises(StageStateError, match="temp"):
        stage(conn)
    assert not any(s.startswith(("CREATE", "INSERT")) for s in conn.sql)
    assert conn.in_transaction is False
    conn.close()
    assert raw(path) == {"objects": []}


def test_all_staging_writes_are_main_qualified(tmp_path):
    conn = sqlite3.connect(tmp_path / "stage.db", factory=RecordingConn)
    stage(conn)
    conn.close()
    writes = [s for s in conn.sql if s.split()[0] in ("CREATE", "INSERT")]
    assert writes and all(s.startswith(("CREATE TABLE main.linear_stage_", "INSERT INTO main.linear_stage_"))
                          for s in writes), writes


def test_sqlite_prefix_lookalike_schema_refused(tmp_path):
    # `LIKE 'sqlite_%'` treats `_` as a wildcard and would wave `sqliteX` through as internal.
    path = tmp_path / "other.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sqliteX (x)")
    conn.commit()
    with pytest.raises(StageStateError, match="not empty"):
        stage(conn)
    conn.close()
    assert raw(path)["objects"] == ["sqliteX"]


def test_non_connection_refused():
    with pytest.raises(StageStateError):
        stage(object())


# --- refusals of input, before any SQL ----------------------------------------------------------------------

def _texts(**changes):
    t = dict(TEXTS)
    for k, v in changes.items():
        if v is ...:
            t.pop(globals()[k])
        else:
            t[globals()[k]] = v
    return t


BAD_INPUTS = [
    ("missing text key", dict(texts=_texts(U3=...)), StageInputError),
    ("extra text key", dict(texts={**TEXTS, "00000000-0000-4000-8000-0000000000ff": ("x", None)}), StageInputError),
    ("uppercase text key", dict(texts={**_texts(U3=...), U3.upper(): TEXTS[U3]}), StageInputError),
    ("texts not a dict", dict(texts=list(TEXTS.items())), StageInputError),
    ("text value a list", dict(texts=_texts(U1=["t", "d"])), StageInputError),
    ("text value 3-tuple", dict(texts=_texts(U1=("t", "d", "x"))), StageInputError),
    ("title None", dict(texts=_texts(U1=(None, "d"))), StageInputError),
    ("description bytes", dict(texts=_texts(U1=("t", b"d"))), StageInputError),
    ("lone surrogate", dict(texts=_texts(U1=("t\ud800", "d"))), StageInputError),
    ("empty batch", dict(issues=(), bindings=(), records=(), texts={}), StageInputError),
    ("duplicate issue", dict(issues=ISSUES + (issue(U1, "native"),)), IdentityPlanError),
    ("migrated without binding", dict(bindings=()), IdentityPlanError),
    ("shared task id", dict(issues=(issue(U1, "native"), issue(U2, "migrated"), issue(U3, "native")),
                            bindings=(MigrationBinding(*SCOPE, U2, T1),)), IdentityPlanError),
    ("foreign scope", dict(issues=(issue(U1, "native", ("enr-test", "ws-other", "team-test")),) + ISSUES[1:]),
     IdentityPlanError),
    ("dangling edge", dict(records=RECORDS + (rec(U1, "00000000-0000-4000-8000-0000000000ff", "blocks", 1, True),)),
     EdgeInputError),
    ("conflicting revision", dict(records=RECORDS + (rec(U1, U2, "blocks", 2, True),)), EdgeInputError),
    ("revision gap", dict(records=RECORDS + (rec(U3, U2, "blocks", 2, True),)), EdgeInputError),
]


@pytest.mark.parametrize("name,kwargs,err", BAD_INPUTS, ids=[b[0] for b in BAD_INPUTS])
def test_bad_input_refused_before_any_sql(tmp_path, name, kwargs, err):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path, factory=RecordingConn)
    with pytest.raises(err):
        stage(conn, **kwargs)
    assert conn.sql == []
    assert conn.total_changes == 0
    conn.close()
    assert raw(path) == {"objects": []}


def test_inputs_not_mutated(tmp_path):
    texts = dict(TEXTS)
    issues, bindings, records = list(ISSUES), list(BINDINGS), list(RECORDS)
    snap = (dict(texts), list(issues), list(bindings), list(records))
    conn = sqlite3.connect(tmp_path / "stage.db")
    stage_batch(conn, ENR, issues, bindings, records, texts)
    conn.close()
    assert (texts, issues, bindings, records) == snap


def test_generator_inputs_read_once(tmp_path):
    conn = sqlite3.connect(tmp_path / "stage.db")
    stage_batch(conn, ENR, (i for i in ISSUES), (b for b in BINDINGS), (r for r in RECORDS), dict(TEXTS))
    conn.close()
    got = raw(tmp_path / "stage.db")
    assert (got["cards"], got["edges"]) == (EXPECTED_CARDS, EXPECTED_EDGES)


@pytest.mark.parametrize("target", [":memory:", ""])
def test_non_file_database_refused(target):
    # `:memory:` and "" (a private temp file) both report an empty main filename: a success there leaves no
    # recoverable file once the connection closes.
    conn = sqlite3.connect(target, factory=RecordingConn)
    with pytest.raises(StageStateError, match="file"):
        stage(conn)
    assert not any(s.startswith(("CREATE", "INSERT")) for s in conn.sql)
    assert conn.in_transaction is False
    conn.close()


def test_journal_mode_off_refused_and_file_unchanged(tmp_path):
    # With journal_mode=OFF, ROLLBACK cannot undo pages already spilled to the file, so atomicity is not guaranteed.
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path, factory=RecordingConn)
    assert conn.execute("PRAGMA main.journal_mode=OFF").fetchone()[0] == "off"
    conn.sql.clear()
    with pytest.raises(StageStateError, match="journal_mode"):
        stage(conn)
    assert not any(s.startswith(("CREATE", "INSERT")) for s in conn.sql)
    assert conn.in_transaction is False
    conn.close()
    assert raw(path) == {"objects": []}


@pytest.mark.parametrize('encoding', ['UTF-16le', 'UTF-16be'])
def test_utf16_target_refused_before_sqlite_can_replace_text(tmp_path, encoding):
    path = tmp_path / 'stage.db'
    texts = dict(TEXTS)
    texts[U1] = ('a\ufffeb', DESC_U1)
    conn = sqlite3.connect(path)
    try:
        conn.execute(f"PRAGMA encoding='{encoding}'")
        with pytest.raises(StageStateError, match='UTF-8'):
            stage_batch(conn, ENR, ISSUES, BINDINGS, RECORDS, texts)
        assert not conn.in_transaction
    finally:
        conn.close()
    assert raw(path) == {"objects": []}


def test_wal_journal_mode_still_stages(tmp_path):
    path = tmp_path / "stage.db"
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA main.journal_mode=WAL").fetchone()[0] == "wal"
    stage(conn)
    conn.close()
    got = raw(path)
    assert (got["cards"], got["edges"]) == (EXPECTED_CARDS, EXPECTED_EDGES)
