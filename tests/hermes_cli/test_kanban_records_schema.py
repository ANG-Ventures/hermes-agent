"""D1 records (slice A0): pinned tables and what follows a card or a board copy."""
from __future__ import annotations

import sqlite3
import tarfile

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def _insert(conn, table, **row):
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _card_pr(conn, tid):
    _insert(conn, "card_prs", task_id=tid, repo="x/y", number=1, role="implements", source="verb", created_at=1)


def _holds(conn, tid):
    common = dict(blocks="all", cause="operator", reason="r", set_by="apollo", set_proof="operator", set_at=1)
    _insert(conn, "pr_holds", task_id=tid, **common)
    _insert(conn, "pr_holds", repo="x/y", number=1, **common)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_upgrade_adds_the_later_columns_to_existing_holds(home):
    db = kb.init_db()
    with kb.connect_closing() as c:
        _holds(c, kb.create_task(c, title="old"))
        later = ["held_head", "operator_heads", "session", "until", "set_head"]
        for name in set(later) & set(rec.columns(c, "pr_holds")):
            c.execute(f"ALTER TABLE pr_holds DROP COLUMN {name}")
        c.execute("DROP TABLE IF EXISTS kanban_initialization")
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kb.connect_closing() as c:
        assert [tuple(r) for r in c.execute(f"SELECT {', '.join(later)} FROM pr_holds")] == [(None,) * 5] * 2


def test_new_and_upgraded_board_have_the_pinned_tables(home):
    db = kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D1_TABLES, {}) == {}
        tid = kb.create_task(conn, title="older than the records")
    rec.make_legacy(db)
    kb._INITIALIZED_PATHS.discard(str(db.resolve()))
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D1_TABLES, {}) == {}
        assert kb.get_task(conn, tid).title == "older than the records"


# --- what goes with a card, and with a copy of a board --------------------------------------------

def test_deleting_a_card_deletes_its_records_and_leaves_the_pr_s(home):
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        _card_pr(conn, tid)
        _holds(conn, tid)
        assert kb.archive_task(conn, tid) and kb.delete_archived_task(conn, tid)
        assert _count(conn, "card_prs") == 0
        assert [tuple(r) for r in conn.execute("SELECT task_id, repo FROM pr_holds")] == [(None, "x/y")]


def test_an_imported_board_is_a_new_board_that_keeps_its_cards_holds_and_claims_no_proof(home, tmp_path):
    from hermes_cli.kanban_transfer import export_board, import_board

    kb.create_board("src")
    with kb.connect_closing(board="src") as conn:
        tid = kb.create_task(conn, title="t", board="src")
        _insert(conn, "decisions", task_id=tid, kind="ruling", subject="card", value="answered", by_actor="ace",
                proof="operator", created_at=1)
        _insert(conn, "workspaces", id="ws_1", owner_task_id=tid, host="h", path="/p", kind="scratch", state="live",
                created_at=1, updated_at=1)
        _holds(conn, tid)
        source = conn.execute("SELECT board_id FROM board_identity").fetchone()[0]
    got = import_board(export_board("src", str(tmp_path / "x.tar.gz"))["archive"])
    with kb.connect_closing(board=got["board"]) as conn:
        assert conn.execute("SELECT proof FROM decisions").fetchone()[0] == "imported"
        assert _count(conn, "workspaces") == 0
        assert [tuple(r) for r in conn.execute("SELECT task_id, set_proof FROM pr_holds")] == [(tid, "imported")]
        new = conn.execute("SELECT board_id, slug, source_board_id FROM board_identity").fetchone()
        assert new[0] != source and tuple(new)[1:] == (got["board"], source)


def test_an_archive_from_before_the_records_imports(home, tmp_path):
    """``import_board`` runs ``init_db`` on the copy before ``mark_imported`` updates the record tables; the id that
    ``init_db`` gives the copy is not a source board."""
    from hermes_cli.kanban_transfer import export_board, import_board

    kb.create_board("src")
    with kb.connect_closing(board="src") as conn:
        tid = kb.create_task(conn, title="older than the records", board="src")
    rec.make_legacy(kb.kanban_db_path(board="src"))
    archive = export_board("src", str(tmp_path / "x.tar.gz"))["archive"]
    with tarfile.open(archive) as tar:
        (tmp_path / "old.db").write_bytes(tar.extractfile("src/kanban.db").read())
    old = sqlite3.connect(tmp_path / "old.db")
    assert not [t for t in (*rec.D1_TABLES, *rec.D2_TABLES, *rec.D3_TABLES) if rec.columns(old, t)]
    assert "actor_proof" not in rec.columns(old, "task_comments")
    old.close()

    got = import_board(archive)
    with kb.connect_closing(board=got["board"]) as conn:
        for tables, added in ((rec.D1_TABLES, {}), (rec.D2_TABLES, rec.D2_COLUMNS), (rec.D3_TABLES, rec.D3_COLUMNS)):
            assert rec.missing(conn, tables, added) == {}
        assert kb.get_task(conn, tid).title == "older than the records"
        assert [tuple(r) for r in conn.execute("SELECT slug, source_board_id FROM board_identity")] == [(got["board"], None)]
