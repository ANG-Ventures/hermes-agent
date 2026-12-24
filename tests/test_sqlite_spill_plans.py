"""Hot listing queries must not sort whole rows into SQLite temp files (t_d24713d3).

On the Studio, ``kanban list`` sorted every task row (bodies, results): 198 MB of etilqs_* temp files per
call; the gateway's channel directory sorted every keyed session row with its ~100 KB resolved system
prompt: 117 MB per call. Both now rank (keys, id) in a subquery and join the full rows by primary key, so
no top-level step of the statement may be a temp B-tree or an automatic index.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from persistence.sqlite.conversation._store.gateway import list_gateway_sessions
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import open_persistence, profile_scope
from tests._fixtures import sqlite_plan_guard as guard
from tests.fixtures.storage_holder import raw_holder
from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_list_tasks_sorts_keys_not_rows(kanban_home):
    with kb.connect() as conn:
        low = kb.create_task(conn, title="low", body="x" * 5000, priority=1)
        high = kb.create_task(conn, title="high", body="y" * 5000, priority=9)
        mid = kb.create_task(conn, title="mid", priority=5)
        rec = guard.Recorder(conn)
        assert [t.id for t in kb.list_tasks(rec)] == [high, mid, low]
        assert [t.id for t in kb.list_tasks(rec, order_by="title")] == [high, low, mid]
        assert [t.id for t in kb.list_tasks(rec, limit=2)] == [high, mid]
        assert kb.list_tasks(rec, order_by="priority-desc")[0].body.endswith("x" * 5000)
        for order in kb.VALID_SORT_ORDERS:
            kb.list_tasks(rec, order_by=order)
        listing = [s for s in rec.statements if "FROM tasks" in s[0]]
        # --sort title reads keys, then the selected rows: two statements per call (t_188b19e8).
        assert len(listing) == 4 + len(kb.VALID_SORT_ORDERS) + 2
        assert guard.spills(conn, listing, outer_only=True) == []


def test_list_tasks_title_sort_has_no_sql_sort(kanban_home):
    """--sort title sorted (title, id) in SQL: long titles spilled 4.1 MB per call on the Studio board even
    as bare keys (t_ba5a93d0). It now sorts in Python, with SQLite's BINARY order for the same rows."""
    titles = ["Fix forward main red mt-1: " + "x" * 300 + "b", "Fix forward main red mt-1: " + "x" * 300 + "a",
              "Ärger", "Zeta", "zeta", "émoji 🚀", "Fix forward main red mt-1: " + "x" * 300 + "a"]
    with kb.connect() as conn:
        for t in titles:
            kb.create_task(conn, title=t, body="b" * 2000)
        rec = guard.Recorder(conn)
        got = [t.id for t in kb.list_tasks(rec, order_by="title")]
        want = [r[0] for r in conn.execute(
            "SELECT id FROM tasks WHERE status != 'archived' ORDER BY title ASC, id ASC")]
        assert got == want
        assert [t.id for t in kb.list_tasks(rec, order_by="title", limit=3)] == want[:3]
        assert guard.spills(conn, rec.statements) == []


def test_list_tasks_title_limit_reads_only_selected_rows(kanban_home):
    """--sort title with a limit read every full row (bodies, results) before cutting to the limit (Prism P2
    e880279c7cf3 on hermes-agent#401). It now sorts (title, id) keys and reads only the rows it returns."""
    with kb.connect() as conn:
        ids = [kb.create_task(conn, title=f"t{n:02d}", body="b" * 5000) for n in range(30, 0, -1)]
        rec = guard.Recorder(conn)
        got = kb.list_tasks(rec, order_by="title", limit=4)
        assert [t.title for t in got] == ["t01", "t02", "t03", "t04"]
        assert got[0].body.endswith("b" * 5000)
        full = [s for s in rec.statements if "FROM tasks" in s[0] and "SELECT *" in s[0]]
        assert full and all("WHERE id IN" in sql for sql, _ in full), full
        assert sum(len(params) for _, params in full) == 4
        assert {t.id for t in kb.list_tasks(rec, order_by="title")} == set(ids)
        assert guard.spills(conn, rec.statements) == []


def test_list_gateway_sessions_sorts_keys_not_rows(tmp_path, monkeypatch):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        holder = raw_holder(store)
        for sid, src in (("gw-a", "discord"), ("gw-b", "discord"), ("gw-c", "telegram")):
            create_session(holder, sid, src, session_key=f"agent:main:{src}:dm:{sid}", chat_id=sid, chat_type="dm",
                           system_prompt="p" * 20000)
        stamps = [(100, "gw-a"), (300, "gw-b"), (200, "gw-c")]
        holder._execute_write(lambda conn: conn.executemany(
            "UPDATE sessions SET last_activity_at = ? WHERE id = ?", stamps))
        recorded = []
        real_read_all = holder._read_all

        def _recording_read_all(sql, params=()):
            recorded.append((sql, tuple(params)))
            return real_read_all(sql, params)

        monkeypatch.setattr(holder, "_read_all", _recording_read_all)
        rows = list_gateway_sessions(holder, active_only=False)
        assert [r["id"] for r in rows] == ["gw-b", "gw-c", "gw-a"]
        assert rows[0]["system_prompt"] == "p" * 20000
        assert "_gateway_list_rn" not in rows[0]
        assert [r["id"] for r in list_gateway_sessions(holder, platform="discord", active_only=False)] == ["gw-b", "gw-a"]
        listing = [s for s in recorded if "system_prompts" in s[0]]
        assert len(listing) == 2
        with holder._read_ctx() as conn:
            assert guard.spills(conn, listing, outer_only=True) == []
