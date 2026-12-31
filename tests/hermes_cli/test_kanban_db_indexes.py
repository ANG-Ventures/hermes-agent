"""Per-tick kanban scans (t_f6296902, census t_5915b209).

Pinned on a real sqlite board:

* ``idx_events_kind_created`` and ``idx_runs_ended`` exist on a fresh board, come back on an existing board
  that lacks them, and a second init is a no-op;
* the three tick queries plan as ``SEARCH ... USING INDEX`` on them (the SQL is captured from the real
  functions, not copied here);
* the after-merge PR-less release starts from the open children and returns the same rows as the old
  parent-first query on a board with closed parents and children in every status;
* ``card_home_fields`` looks a card's creator up in that card's events (t_a5dfbca5).
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_after_merge as am
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_parser import live_priority_band
from tools import async_delegation_kanban as akb

NEW_INDEXES = {"idx_events_kind_created": "task_events", "idx_runs_ended": "task_runs"}


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _indexes(conn) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)", tuple(NEW_INDEXES))}


def _captured(conn, fn, needle: str) -> str:
    """The one SELECT ``fn`` runs whose text contains ``needle``, with its bound values expanded."""
    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    try:
        fn()
    finally:
        conn.set_trace_callback(None)
    hits = [s for s in seen if needle in s and s.lstrip().upper().startswith("SELECT")]
    assert len(hits) == 1, hits
    return hits[0]


def _plan(conn, sql: str) -> list[str]:
    return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def test_fresh_board_has_both_indexes(kanban_home):
    with kb.connect() as conn:
        assert _indexes(conn) == NEW_INDEXES


def test_existing_board_without_the_indexes_gains_them_idempotently(kanban_home):
    with kb.connect() as conn:
        for name in NEW_INDEXES:
            conn.execute(f"DROP INDEX {name}")
        conn.commit()
        assert _indexes(conn) == {}
    # A new process sees the DDL-bumped schema_version, so its receipt is stale and init re-runs.
    kbc._INITIALIZED_PATHS.clear()
    with kb.connect() as conn:
        assert _indexes(conn) == NEW_INDEXES
    kbc._INITIALIZED_PATHS.clear()
    token = kbc._FORCE_INITIALIZATION.set(True)
    try:
        with kb.connect() as conn:  # re-running the whole init on a migrated board is a no-op
            assert _indexes(conn) == NEW_INDEXES
    finally:
        kbc._FORCE_INITIALIZATION.reset(token)


def test_live_band_tick_query_searches_the_kind_index(kanban_home):
    with kb.connect() as conn:
        sql = _captured(conn, lambda: live_priority_band(conn), "task_events")
        plan = _plan(conn, sql)
    assert any(p.startswith("SEARCH e USING INDEX idx_events_kind_created") for p in plan), plan


def test_orphaned_terminal_runs_tick_query_searches_the_ended_index(kanban_home):
    with kb.connect() as conn:
        sql = _captured(conn, lambda: kb.end_orphaned_terminal_runs(conn), "ended_at IS NULL")
        plan = _plan(conn, sql)
    assert plan[0].startswith("SEARCH r USING INDEX idx_runs_ended"), plan


def test_rate_limit_circuit_tick_query_searches_the_ended_index(kanban_home):
    with kb.connect() as conn:
        sql = _captured(conn, lambda: kb.rate_limit_circuits(conn, now=int(time.time()), trip=3),
                        "rate_limited")
        plan = _plan(conn, sql)
    assert plan[0].startswith("SEARCH r USING INDEX idx_runs_ended"), plan
    assert not any("TEMP B-TREE" in p for p in plan), plan


def test_ended_cards_cost_per_card_does_not_grow_with_the_board(kanban_home):
    """The card-end watcher's 5 s read (t_cab93b5e): by kind, each ended card walks every drained event."""
    def add(conn, ids, drained=True):
        conn.executemany("INSERT INTO tasks (id, title, status, created_at) VALUES (?, 'u', 'archived', 1)",
                         [(i,) for i in ids])
        kinds = ("created", akb.DRAINED_EVENT if drained else "completed")
        conn.executemany("INSERT INTO task_events (task_id, kind, created_at) VALUES (?, ?, ?)",
                         [(i, kind, at) for i in ids for at, kind in enumerate(kinds, 1)])

    def steps(conn):
        ticks = []
        conn.set_progress_handler(lambda: ticks.append(1), 1)
        try:
            rows = akb._ended_cards(conn)
        finally:
            conn.set_progress_handler(None, 0)
        assert [(r["id"], r["ended_at"]) for r in rows] == [("open", 2)]
        return len(ticks)

    with kb.connect() as conn:
        add(conn, ["open"], drained=False)
        add(conn, [f"a{i}" for i in range(50)])
        small = steps(conn)
        add(conn, [f"b{i}" for i in range(350)])
        assert steps(conn) < small * 8 * 1.5  # eight times the cards, about eight times the work


OLD_AFTER_MERGE = (
    "SELECT l.parent_id, l.child_id FROM task_links l "
    "JOIN tasks p ON p.id = l.parent_id JOIN tasks c ON c.id = l.child_id "
    "WHERE l.kind = ? AND p.status IN ('done', 'archived') "
    "AND c.status NOT IN ('done', 'archived') ORDER BY l.parent_id, l.child_id"
)


def _set_status(conn, task_id: str, status: str) -> None:
    conn.execute("UPDATE tasks SET status = ?, next_eligible_at = ? WHERE id = ?",
                 (status, int(time.time()) + 3600 if status == "scheduled" else None, task_id))


def test_after_merge_rewrite_returns_the_old_rows_from_the_open_children(kanban_home, monkeypatch):
    # Every parent reads as having a PR, so the release only reads (it leaves PR'd parents to the merge path).
    monkeypatch.setattr(am, "_fleet_refs", lambda conn, pid: ["ANG-Ventures/hermes-agent#1"])
    with kb.connect() as conn:
        parents = {}
        for status in ("done", "archived", "running", "review"):
            for i in range(2):
                pid = kb.create_task(conn, title=f"parent {status} {i}", assignee="daedalus")
                parents[pid] = status
        children = {}
        for status in sorted(kb.VALID_STATUSES):
            cid = kb.create_task(conn, title=f"child {status}", assignee="daedalus")
            children[cid] = status
        for pid in parents:
            for cid in children:
                kb.link_tasks(conn, pid, cid, kind="after-merge")
        # Non-after-merge edges from closed parents to open children must not appear.
        extra_parent = kb.create_task(conn, title="blocks parent", assignee="daedalus")
        extra_child = kb.create_task(conn, title="blocks child", assignee="daedalus")
        kb.link_tasks(conn, extra_parent, extra_child, kind="blocks")
        for tid, status in {**parents, **children, extra_parent: "done"}.items():
            _set_status(conn, tid, status)
        conn.commit()

        new_sql = _captured(conn, lambda: am.release_prless_closed_parents(conn), "task_links")
        old_rows = [tuple(r) for r in conn.execute(OLD_AFTER_MERGE, (kb.LINK_KIND_AFTER_MERGE,))]
        new_rows = [tuple(r) for r in conn.execute(new_sql)]
        plan = _plan(conn, new_sql)

    closed = [p for p, s in parents.items() if s in ("done", "archived")]
    open_children = [c for c, s in children.items() if s not in ("done", "archived")]
    assert len(old_rows) == len(closed) * len(open_children) == 4 * 7
    assert new_rows == old_rows
    assert plan[0].startswith("SEARCH c USING INDEX idx_tasks_status"), plan


def test_prless_release_releases_only_the_open_child(kanban_home):
    """End to end: a closed PR-less parent releases its open after-merge child, never its closed one."""
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="closed, no PR", assignee="daedalus")
        open_child = kb.create_task(conn, title="open child", assignee="daedalus")
        done_child = kb.create_task(conn, title="done child", assignee="daedalus")
        kb.link_tasks(conn, parent, open_child, kind="after-merge")
        kb.link_tasks(conn, parent, done_child, kind="after-merge")
        _set_status(conn, parent, "archived")
        _set_status(conn, done_child, "done")
        conn.commit()
        assert am.release_prless_closed_parents(conn) == [(parent, open_child)]
        assert kb.parent_links(conn, open_child) == [(parent, kb.LINK_KIND_DERIVED_FROM)]
        assert kb.parent_links(conn, done_child) == [(parent, kb.LINK_KIND_AFTER_MERGE)]


# The creator lookup of ``card_home_fields`` before t_a5dfbca5: the reference for its values.
_OLD_CREATOR = ("SELECT COALESCE(creator_session_id, (SELECT actor_session_id FROM task_events "
                "WHERE task_id = tasks.id AND kind = 'created' ORDER BY id LIMIT 1)) FROM tasks WHERE id = ?")


def _bare_cards(conn, ids) -> list[SimpleNamespace]:
    conn.executemany("INSERT INTO tasks (id, title, status, created_at) VALUES (?, 'card', 'ready', 1)",
                     [(i,) for i in ids])
    return [SimpleNamespace(id=i) for i in ids]


def _event(conn, task_id: str, kind: str, actor: str | None) -> None:
    conn.execute("INSERT INTO task_events (task_id, kind, actor_session_id, created_at) VALUES (?, ?, ?, 1)",
                 (task_id, kind, actor))


@pytest.mark.parametrize("partial_index", [True, False], ids=["current-board", "no-partial-index"])
def test_card_home_fields_reads_events_per_card(kanban_home, partial_index):
    """The creator lookup seeks one card's events; it never walks every ``created`` event per card."""
    with kb.connect_closing() as conn:
        cards = _bare_cards(conn, [f"t_{n:08x}" for n in range(3000)])
        for card in cards:
            _event(conn, card.id, "created", f"session-{card.id}")
        if not partial_index:
            conn.execute("DROP INDEX idx_events_non_heartbeat")
        sql = _captured(conn, lambda: kb.card_home_fields(conn, cards[:900]), "FROM task_events")
        steps = [s for s in _plan(conn, sql) if "task_events" in s]
        assert len(steps) == 1 and steps[0].startswith("SEARCH") and "(task_id=?" in steps[0], steps
        homes = kb.card_home_fields(conn, cards)
    assert {i: h["creator_session_id"] for i, h in homes.items()} == {c.id: f"session-{c.id}" for c in cards}


@pytest.mark.parametrize("partial_index", [True, False], ids=["current-board", "no-partial-index"])
def test_task_actors_backfill_reads_events_per_card(kanban_home, partial_index, monkeypatch):
    from hermes_cli import kanban_task_actors
    monkeypatch.setattr(kb._actors, "current_registry", lambda: kb._actors.FALLBACK)
    with kb.connect_closing() as conn:
        if not partial_index:
            conn.execute("DROP INDEX idx_events_non_heartbeat")
        sql = _captured(conn, lambda: kanban_task_actors.backfill(conn), "FROM task_events")
        steps = [s for s in _plan(conn, sql) if s.startswith(("SEARCH", "SCAN")) and not s.startswith("SCAN t")]
    assert len(steps) == 2 and "(rowid=?)" in steps[0] and "(task_id=?" in steps[1], steps


@pytest.mark.parametrize("partial_index", [True, False], ids=["current-board", "no-partial-index"])
def test_card_home_fields_creator_is_the_first_created_event(kanban_home, partial_index):
    with kb.connect_closing() as conn:
        cards = _bare_cards(conn, ["t_once", "t_twice", "t_null_first", "t_no_created", "t_no_events", "t_column"])
        for task_id, kind, actor in (
            ("t_twice", "heartbeat", "beat"), ("t_twice", "claimed", "claimer"), ("t_twice", "created", "first"),
            ("t_once", "created", "only"), ("t_twice", "created", "second"), ("t_null_first", "created", None),
            ("t_null_first", "created", "late"), ("t_no_created", "claimed", "claimer"),
            ("t_column", "created", "event"),
        ):
            _event(conn, task_id, kind, actor)
        conn.execute("UPDATE tasks SET creator_session_id = 'column' WHERE id = 't_column'")
        if not partial_index:
            conn.execute("DROP INDEX idx_events_non_heartbeat")
        old = {c.id: conn.execute(_OLD_CREATOR, (c.id,)).fetchone()[0] for c in cards}
        got = {i: h["creator_session_id"] for i, h in kb.card_home_fields(conn, cards).items()}
        assert got == old == {"t_once": "only", "t_twice": "first", "t_null_first": None, "t_no_created": None,
                              "t_no_events": None, "t_column": "column"}


def test_card_home_fields_without_the_event_actor_column(kanban_home):
    with kb.connect_closing() as conn:
        cards = _bare_cards(conn, ["t_event", "t_column"])
        _event(conn, "t_event", "created", "event")
        conn.execute("UPDATE tasks SET creator_session_id = 'column' WHERE id = 't_column'")
        conn.execute("ALTER TABLE task_events DROP COLUMN actor_session_id")
        homes = kb.card_home_fields(conn, cards)
    assert {i: h["creator_session_id"] for i, h in homes.items()} == {"t_event": None, "t_column": "column"}
