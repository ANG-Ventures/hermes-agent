"""Worker context and the PR -> card lookup read rows R8 moved to ``kanban-archive.db`` (t_589fb988).

R8 (hermes-home ``kanban-events-retention.py``, t_d1b5fc83) moves a long-done card's comments, runs
and events to ``kanban-archive.db`` beside the board and keeps the tasks row. These readers must still
see that history: live rows first, archived rows deduped by id (a live row always wins), and an
unreadable archive raises instead of rendering less history. Part of t_d6c66796 (R8 arming).
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_archive_read as kar
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_pr_owner as po

PR_URL = "https://github.com/ANG-Ventures/hermes-agent/pull/4242"
TARGET = ("ang-ventures/hermes-agent", 4242)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    c = kbc.connect()
    yield c
    c.close()


def _move_out(conn, tid: str) -> Path:
    """R8's contract for one card: copy every row (all columns + moved_at) to the archive, then delete it."""
    main = next(p for _s, n, p in conn.execute("PRAGMA database_list") if n == "main")
    arch = Path(main).parent / kar.ARCHIVE_NAME
    conn.execute("ATTACH DATABASE ? AS march", (str(arch),))
    for tbl in ("task_comments", "task_runs", "task_events"):
        cols = [r[1] for r in conn.execute("PRAGMA main.table_info(%s)" % tbl)]
        conn.execute("CREATE TABLE IF NOT EXISTS march.%s (id INTEGER PRIMARY KEY, %s, moved_at INTEGER NOT NULL)"
                     % (tbl, ", ".join(c for c in cols if c != "id")))
        cl = ", ".join(cols)
        conn.execute("INSERT INTO march.%s (%s, moved_at) SELECT %s, 1 FROM main.%s WHERE task_id=?"
                     % (tbl, cl, cl, tbl), (tid,))
        conn.execute("DELETE FROM main.%s WHERE task_id=?" % tbl, (tid,))
    conn.commit()
    conn.execute("DETACH DATABASE march")
    for tbl in ("task_comments", "task_runs"):
        assert conn.execute("SELECT count(*) FROM %s WHERE task_id=?" % tbl, (tid,)).fetchone()[0] == 0
    return arch


def _done_card(conn, title="old done card") -> str:
    tid = kb.create_task(conn, title=title, assignee="daedalus")
    kb.claim_task(conn, tid)
    kb.add_comment(conn, tid, "apollo", "thread note kept across the move")
    kb.complete_task(conn, tid, summary="handoff: shipped the parser",
                     metadata={"pr_url": PR_URL})
    return tid


def test_parent_handoff_survives_move(conn):
    parent = _done_card(conn)
    _move_out(conn, parent)
    child = kb.create_task(conn, title="new child", assignee="daedalus", parents=[parent])
    ctx = kb.build_worker_context(conn, child)
    assert f"### {parent}" in ctx
    assert "handoff: shipped the parser" in ctx
    assert PR_URL in ctx   # the run's metadata line


def test_prior_attempts_and_comments_survive_move(conn):
    tid = _done_card(conn)
    _move_out(conn, tid)
    ctx = kb.build_worker_context(conn, tid)
    assert "## Prior attempts on this task" in ctx
    assert "handoff: shipped the parser" in ctx
    assert "## Comment thread" in ctx
    assert "thread note kept across the move" in ctx


def test_pr_cards_finds_moved_card(conn):
    tid = _done_card(conn)   # PR named only in run metadata, not the title
    _move_out(conn, tid)
    assert [c[0] for c in po.pr_cards(conn, TARGET)] == [tid]
    assert po.pr_owner_card(conn, TARGET) == tid
    assert TARGET in po.card_pr_targets(conn, tid, archived=True)
    other = kb.create_task(conn, title="follow-up", assignee="daedalus")
    kb.claim_task(conn, other)
    kb.complete_task(conn, other, summary="done", metadata={"pr_url": PR_URL})
    assert po.pr_card_map(conn, other) == {
        "ang-ventures/hermes-agent#4242": [{"id": tid, "status": "done", "assignee": "daedalus"}]}


def test_live_row_beats_stale_archived_copy(conn):
    tid = _done_card(conn)
    arch = _move_out(conn, tid)
    # Put the rows back live (the window where R8 committed the archive but has not deleted), then edit live.
    a = sqlite3.connect(arch)
    for tbl in ("task_comments", "task_runs"):
        cols = [r[1] for r in conn.execute("PRAGMA main.table_info(%s)" % tbl)]
        for row in a.execute("SELECT %s FROM %s WHERE task_id=?" % (", ".join(cols), tbl), (tid,)).fetchall():
            conn.execute("INSERT INTO %s (%s) VALUES (%s)" % (tbl, ", ".join(cols), ",".join("?" * len(cols))), row)
    a.close()
    conn.execute("UPDATE task_runs SET summary='LIVE summary' WHERE task_id=?", (tid,))
    conn.execute("UPDATE task_comments SET body='LIVE comment' WHERE task_id=?", (tid,))
    conn.commit()
    assert [r.summary for r in kar.runs_with_archive(conn, tid)] == ["LIVE summary"]
    assert [c.body for c in kar.comments_with_archive(conn, tid)] == ["LIVE comment"]
    ctx = kb.build_worker_context(conn, tid)
    assert "LIVE summary" in ctx and "LIVE comment" in ctx
    assert "handoff: shipped the parser" not in ctx and "thread note kept" not in ctx


def test_unreadable_archive_raises(conn, monkeypatch):
    tid = _done_card(conn)
    arch = _move_out(conn, tid)
    monkeypatch.setattr(kar, "_TIMEOUT_S", 0.2)
    holder = sqlite3.connect(arch, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(kar.ArchiveUnreadable):
            kb.build_worker_context(conn, tid)
        with pytest.raises(kar.ArchiveUnreadable):
            po.pr_cards(conn, TARGET)
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_non_file_at_archive_path_is_unreadable_not_absent(conn):
    # Only a MISSING archive is absent; a directory there must reach sqlite and fail loudly (t_78dbef10).
    tid = _done_card(conn)
    main = next(p for _s, n, p in conn.execute("PRAGMA database_list") if n == "main")
    (Path(main).parent / kar.ARCHIVE_NAME).mkdir()
    with pytest.raises(kar.ArchiveUnreadable):
        kar.full_rows(conn, "task_runs", tid)
    with pytest.raises(kar.ArchiveUnreadable):
        po.pr_cards(conn, TARGET)
    assert kar.archived_rows(conn, tid).get("error")


def test_pr_cards_survives_a_move_between_archive_and_live_reads(conn, monkeypatch):
    # R8 lands its move right after the archive read: the live read must already have the card (t_78dbef10).
    tid = _done_card(conn)
    real = kar.task_ids_with_run_metadata_like

    def archive_then_move(c, repo, n):
        out = real(c, repo, n)
        _move_out(c, tid)
        return out

    monkeypatch.setattr(kar, "task_ids_with_run_metadata_like", archive_then_move)
    assert [c[0] for c in po.pr_cards(conn, TARGET)] == [tid]


def _index_archive(arch: Path, expr: str = kar.PR_EXPR, where: str = "metadata IS NOT NULL") -> None:
    a = sqlite3.connect(arch)
    a.execute("CREATE INDEX %s ON task_runs(%s, task_id) WHERE %s" % (kar.PR_INDEX, expr, where))
    a.commit()
    a.close()


def _archive_statements(monkeypatch) -> list:
    """Every statement the archive connections run."""
    ran, real = [], kar._connect_ro

    def traced(c):
        arch = real(c)
        if arch is not None:
            arch.set_trace_callback(ran.append)
        return arch

    monkeypatch.setattr(kar, "_connect_ro", traced)
    return ran


@pytest.mark.parametrize("metadata", [
    {"pr_url": PR_URL}, {"pr_urls": ["https://x.test/1", PR_URL]}, {"pr": "ANG-Ventures/hermes-agent#4242"}])
def test_pr_index_finds_what_the_scan_finds(conn, monkeypatch, metadata):
    tid = kb.create_task(conn, title="old", assignee="daedalus")
    kb.claim_task(conn, tid)
    kb.complete_task(conn, tid, summary="s", metadata=metadata)
    other = kb.create_task(conn, title="names it in prose only", assignee="daedalus")
    kb.claim_task(conn, other)
    kb.complete_task(conn, other, summary="s", metadata={"note": "see " + PR_URL})
    for t in (tid, other):
        arch = _move_out(conn, t)
    scanned = po.pr_cards(conn, TARGET)
    _index_archive(arch)
    ran = _archive_statements(monkeypatch)
    assert po.pr_cards(conn, TARGET) == scanned == [(tid, "done", "daedalus")]
    lookups = [q for q in ran if "DISTINCT task_id" in q]
    assert len(lookups) == 1 and "INDEXED BY " + kar.PR_INDEX in lookups[0]   # never fell back to the scan


@pytest.mark.parametrize("raw", [
    # a bare ref in the PR field, the qualified spelling only elsewhere in the metadata
    '{"pr": "ANG-Ventures/hermes-agent#4241, stacked on #4242", "note": "base ANG-Ventures/hermes-agent#4242"}',
    # json.dumps writes NaN, json.loads reads it, sqlite's json_valid does not
    '{"pr_url": "%s", "coverage": NaN}' % PR_URL])
def test_pr_index_keeps_what_the_scan_found_in_odd_metadata(conn, raw):
    tid = _done_card(conn)
    conn.execute("UPDATE task_runs SET metadata=? WHERE task_id=? AND metadata IS NOT NULL", (raw, tid))
    conn.commit()
    arch = _move_out(conn, tid)
    scanned = po.pr_cards(conn, TARGET)
    _index_archive(arch)
    assert [c[0] for c in scanned] == [tid] and po.pr_cards(conn, TARGET) == scanned


def test_pr_index_tolerates_metadata_that_is_not_json(conn):
    tid = _done_card(conn)
    arch = _move_out(conn, tid)
    a = sqlite3.connect(arch)
    a.execute("INSERT INTO task_runs (id, task_id, metadata, moved_at) VALUES (999999, 't_bad', 'not json', 1)")
    a.commit()
    a.close()
    _index_archive(arch)
    assert [c[0] for c in po.pr_cards(conn, TARGET)] == [tid]


@pytest.mark.parametrize("expr,where", [("metadata", "metadata IS NOT NULL"), (kar.PR_EXPR, "task_id = 't_x'")])
def test_a_same_named_index_of_another_shape_never_hides_a_card(conn, monkeypatch, expr, where):
    tid = _done_card(conn)
    _index_archive(_move_out(conn, tid), expr, where)
    ran = _archive_statements(monkeypatch)
    assert [c[0] for c in po.pr_cards(conn, TARGET)] == [tid]
    if where != "metadata IS NOT NULL":   # rows outside the index: sqlite refuses it, the lookup scans
        assert any("DISTINCT task_id" in q and "INDEXED BY" not in q for q in ran)


def test_card_whose_title_holds_the_pull_url_is_found(conn):
    tid = kb.create_task(conn, title="review " + PR_URL, assignee="daedalus")
    assert [c[0] for c in po.pr_cards(conn, TARGET)] == [tid]


def test_checks_of_a_card_closed_lately_read_its_moved_run(conn, tmp_path):
    """On a Linear board a run leaves two days after the close; these three look back further (t_9265c862)."""
    from hermes_cli import kanban_open_pr, kanban_receipt, kanban_reclaim
    from hermes_cli import kanban_survivor as ks

    tid = _done_card(conn)
    tree = tmp_path / "left"
    tree.mkdir()
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET host = 'ci-box', metadata = ? WHERE task_id = ?",
                     (json.dumps({"pr_url": "https://github.com/ANG-Ventures/hermes-agent/pull/7"}), tid))
        conn.execute("UPDATE tasks SET completed_at = ?, workspace_kind = 'scratch', workspace_path = ? WHERE id = ?",
                     (int(time.time()) - 3 * 86400, str(tree), tid))
        ks._hold(conn, tid, "survivor_unavailable: no durable survivor")

    def seen():
        return (kanban_receipt.lint(conn),
                [h["open_prs"] for h in kanban_open_pr.find_done_with_open_pr(conn, query_fn=lambda *_: {"state": "OPEN"})],
                [c.host for c in kanban_reclaim.candidates(conn)])
    before = seen()
    assert before == ([], [["ANG-Ventures/hermes-agent#7"]], ["ci-box"])
    _move_out(conn, tid)
    assert not conn.execute("SELECT 1 FROM task_runs WHERE task_id = ?", (tid,)).fetchone()
    assert seen() == before
