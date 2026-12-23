"""D2 records (slice S01): waits, attributes, actors, landing; and boards shared with code that predates them."""
from __future__ import annotations

import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def home(tmp_path, monkeypatch):
    return rec.isolate(tmp_path, monkeypatch)


def _raw_status(db, tid, status):
    """A writer that is not the kernel: plain sqlite3, no hook, no event."""
    conn = sqlite3.connect(db)
    conn.execute("UPDATE tasks SET status = ?, next_eligible_at = 9999999999 WHERE id = ?", (status, tid))
    conn.commit()
    conn.close()


def _waits(conn, tid):
    return [tuple(r) for r in conn.execute("SELECT scope, kind, source, state FROM task_waits WHERE task_id = ? "
                                           "ORDER BY id", (tid,))]


def test_a_card_blocked_by_raw_sql_gets_one_open_unknown_wait(home):
    rec.switch(home, waits="shadow")
    db = kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.missing(conn, rec.D2_TABLES, rec.D2_COLUMNS) == {}
        tid = kb.create_task(conn, title="t")
        opened = [("park", "unknown", "trigger", "open")]
        _raw_status(db, tid, "blocked")
        _raw_status(db, tid, "blocked")
        assert _waits(conn, tid) == opened
        _raw_status(db, tid, "scheduled")
        assert _waits(conn, tid) == opened
        _raw_status(db, tid, "ready")
        assert _waits(conn, tid) == [("park", "unknown", "trigger", "released")]


def test_the_triggers_follow_the_switch_on_a_live_board(home):
    db = kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t")
        _raw_status(db, tid, "blocked")
        assert _waits(conn, tid) == []
        rec.switch(home, waits="shadow")
        other = kb.create_task(conn, title="any kernel write picks the switch up")
        assert kbc._initialization_is_current(conn)
        _raw_status(db, other, "blocked")
        assert len(_waits(conn, other)) == 1
        rec.switch(home, waits="off")
        third = kb.create_task(conn, title="and drops them again")
        _raw_status(db, third, "blocked")
        assert _waits(conn, third) == [] and kbc._initialization_is_current(conn)
        rec.switch(home, waits="shadow")
        with kb.connect_closing() as short_lived:
            kb.create_task(short_lived, title="another process installs them")
        rec.switch(home, waits="off")
        fourth = kb.create_task(conn, title="and a connection that never saw them drops them")
        _raw_status(db, fourth, "blocked")
        assert _waits(conn, fourth) == []


def test_open_close_and_read_waits(home):
    from hermes_cli import kanban_db_waits as kw

    kb.init_db()
    with kb.connect_closing() as conn:
        pr = kw.open_wait(conn, "t_1", scope="park", kind="pr_merged", target="O/R#1")
        turn = kw.open_wait(conn, "t_1", scope="review", kind="verdict", target="o/r#1", on_actor="apollo")
        assert [w.target for w in kw.open_waits(conn, "t_1")] == ["o/r#1", "o/r#1"]
        assert kw.card_turn(conn, "t_1").id == turn and kw.find_open(conn, kind="pr_merged")[0].id == pr
        assert kw.close_waits(conn, "t_1", state="satisfied", scope="review") == 1
        assert kw.card_turn(conn, "t_1") is None and [w.id for w in kw.open_waits(conn, "t_1")] == [pr]
        for bad in (dict(scope="park", kind="verdict", target="o/r#1"), dict(scope="park", kind="time"),
                    dict(scope="park", kind="nope")):
            with pytest.raises(kw.WaitRefused):
                kw.open_wait(conn, "t_1", **bad)


def test_attributes_and_requirements(home):
    from hermes_cli import kanban_db_attrs as ka

    kb.init_db()
    with kb.connect_closing() as conn:
        ka.set_attr(conn, "t_1", "requires", "docker", source="flag")
        ka.set_attr(conn, "t_1", "requires", "gpu", source="skill", strength="soft")
        ka.set_attr(conn, "t_1", "requires", "docker", source="operator", reason="again")
        ka.set_attr(conn, "t_1", "host", "ci-box", source="flag")
        assert ka.requirements(conn, "t_1") == ka.Requirements(("docker",), ("gpu",), "ci-box", (), False)
        assert ka.read_attrs(conn, "t_1", "requires")[0].source == "operator"
        assert ka.remove_attr(conn, "t_1", "requires", "docker") == 1
        assert ka.requirements(conn, "t_1").hard == ()


def test_a_d2_read_without_its_table_raises(home):
    from hermes_cli import kanban_db_attrs as ka
    from hermes_cli import kanban_db_waits as kw
    from hermes_cli.kanban_records import RecordsAbsent

    db = kb.init_db()
    rec.make_legacy(db)
    conn = sqlite3.connect(db)
    for read in (lambda: kw.open_waits(conn, "t_1"), lambda: kw.find_open(conn), lambda: kw.card_turn(conn, "t_1"),
                 lambda: ka.read_attrs(conn, "t_1"), lambda: ka.requirements(conn, "t_1")):
        with pytest.raises(RecordsAbsent):
            read()


def test_only_a_proof_lets_an_operator_rule():
    from hermes_cli.kanban_actors import may_rule, resolve

    assert may_rule(resolve("apollo"), "token") and not may_rule(resolve("apollo"), "none")
    assert not may_rule(resolve("unverified:apollo"), "token") and resolve(None).kind == "unknown"


# --- code that knows nothing of the records ------------------------------------------------------

def _older_code_opens_and_writes(db):
    """What a process started before the deploy does to a board: its own schema script and triggers, then its writes,
    in its own shapes (``kanban_continuation`` inserts a link by position, obligations are read as ``cls(**row)``)."""
    from hermes_cli import kanban_lifecycle_guards as guards
    from hermes_cli import kanban_records_schema as krs
    from hermes_cli.kanban_work_obligations import Obligation

    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    old_schema = kb.SCHEMA_SQL.replace(krs.TABLES_SQL, "")
    assert "task_waits" not in old_schema
    conn.executescript(old_schema)
    guards.install(conn)
    conn.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_old', 'old', 'ready', 1)")
    conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES ('t_old', 'ace', 'b', 1)")
    conn.execute("INSERT INTO task_events (task_id, kind, created_at) VALUES ('t_old', 'commented', 1)")
    conn.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES ('t_old', 'running', 1)")
    conn.execute("INSERT INTO kanban_notify_subs (task_id, platform, chat_id, created_at) VALUES ('t_old', 'x', '1', 1)")
    conn.execute("INSERT OR IGNORE INTO task_links VALUES(?,?,'derived-from')", ("t_old", "t_child"))
    conn.execute("INSERT INTO obligations (id, task_id, source_key, class, holder_kind, state, state_since, created_at, "
                 "updated_at) VALUES ('ob', 't_old', 'blocked:1', 'decision', 'operator', 'open_unclaimed', 1, 1, 1)")
    assert Obligation.from_row(conn.execute("SELECT * FROM obligations").fetchone()).task_id == "t_old"
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = 't_old'")
    conn.execute("UPDATE kanban_initialization SET signature = 'older code'")
    conn.close()
    kbc._INITIALIZED_PATHS.discard(str(db.resolve()))


@pytest.mark.parametrize("waits", ["off", "shadow"])
def test_older_code_keeps_working_on_a_migrated_board(home, waits):
    rec.switch(home, waits=waits)
    db = kb.init_db()
    _older_code_opens_and_writes(db)
    with kb.connect_closing() as conn:   # current code again: nothing lost, nothing to repair
        for tables, added in ((rec.D1_TABLES, {}), (rec.D2_TABLES, rec.D2_COLUMNS), (rec.D3_TABLES, rec.D3_COLUMNS)):
            assert rec.missing(conn, tables, added) == {}
        assert kb.get_task(conn, "t_old").status == "blocked"
        assert [w[1] for w in _waits(conn, "t_old")] == ([] if waits == "off" else ["unknown"])
        assert kb.unblock_task(conn, "t_old") and len(kb.list_comments(conn, "t_old")) == 1


def test_tables_older_code_uses_by_position_are_not_widened(home):
    from dataclasses import fields

    from hermes_cli.kanban_work_obligations import Obligation

    kb.init_db()
    with kb.connect_closing() as conn:
        assert rec.columns(conn, "task_links") == ["parent_id", "child_id", "kind"]
        assert {"class" if f.name == "cls" else f.name for f in fields(Obligation)} == set(rec.columns(conn, "obligations"))
