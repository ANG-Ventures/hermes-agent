"""archive_and_compact's work under the write lock follows the live rows, not the history (t_f50434a9).

Live telemetry (2026-12-24): 191 compaction holds of 2 s or more in 7 days, up to 82 s, mostly in the display
re-fold that listed every row of the session inside the transaction. Work is counted in SQLite VM steps and
ordering, never in seconds. The parity half pins that moving the re-fold out changes no stored display column.
"""

from __future__ import annotations

import json
import random
import shutil
import sqlite3
from pathlib import Path

import pytest

from persistence.sqlite import _holder
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import messages as store, packed_read
from persistence.sqlite.conversation._store.messages_sql import _DISPLAY_FOLD_NAMES
from persistence.sqlite.conversation._store.mutation_transcript import deactivate_message
from persistence.sqlite.conversation._store.sessions import create_session

SID = "s"
LIVE = 60


def _turns(start: int, count: int) -> list[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i}", "timestamp": 1000.0 + i}
            for i in range(start, start + count)]


def _live_shaped(start: int, count: int) -> list[dict]:
    """Rows shaped like a live agent session: 2 to 3 KB bodies, a tool call and its result on most rows, a 50 KB
    result per 100 rows, and a steer per 100 rows keyed on its ``api_content``."""
    def text(i: int, size: int) -> str:
        return (f"{i} " + "lorem ipsum dolor sit amet " * (size // 27 + 1))[:size]

    rows = []
    for i in range(start, start + count):
        kind = i % 10
        if i % 100 == 10:
            row = {"role": "user", "content": text(i, 300), "display_kind": "steer",
                   "api_content": f"{text(i, 2600)} {text(i, 300)}"}
        elif kind == 0:
            row = {"role": "user", "content": text(i, 2500), "api_content": text(i, 2800)}
        elif kind == 9:
            row = {"role": "assistant", "content": text(i, 2500)}
        elif kind % 2:
            row = {"role": "assistant", "content": text(i, 2200), "tool_calls": [
                {"id": f"call_{i}", "type": "function",
                 "function": {"name": "terminal", "arguments": json.dumps({"command": text(i, 400)})}}]}
        else:
            row = {"role": "tool", "content": text(i, 50_000 if i % 100 == 2 else 3000),
                   "tool_call_id": f"call_{i - 1}", "tool_name": "terminal"}
        rows.append({**row, "timestamp": 1000.0 + i})
    return rows


def _rows(db: StoreHolder, where: str = "1") -> list[sqlite3.Row]:
    with db._read_ctx() as conn:
        return conn.execute(f"SELECT * FROM messages WHERE session_id = ? AND {where} ORDER BY id", (SID,)).fetchall()


def _carry(rows) -> list[dict]:
    keep = ("role", "content", "timestamp", "message_uid", "display_kind", "api_content", "tool_call_id", "tool_name")
    return [{**{k: row[k] for k in keep if row[k] is not None},
             **({"tool_calls": json.loads(row["tool_calls"])} if row["tool_calls"] else {})} for row in rows]


def _compaction(db: StoreHolder, tag: str, tail: int = 4) -> dict:
    """The arguments of one in-place compaction carrying the last *tail* live rows verbatim."""
    carried = _carry(_rows(db, "active = 1")[-tail:])
    summary = [{"role": "user", "content": f"[CONTEXT COMPACTION] {tag}", "_compressed_summary": True,
                "message_uid": f"summary-{tag}", "timestamp": 900.0},
               {"role": "assistant", "content": f"Continuing {tag}.", "message_uid": f"ack-{tag}", "timestamp": 901.0}]
    return {"compacted_messages": [*summary, *carried], "tail_count": len(carried),
            "watermark": store.get_active_message_watermark(db, SID)}


def _session(path: Path, total: int, turns=_turns) -> StoreHolder:
    """About *total* rows: a history archived by several compactions, then ``LIVE`` live rows. The
    index is one the live store has and no current build creates: it offers the planner a walk over the history."""
    db = StoreHolder(path)
    _sql(db, "CREATE INDEX idx_messages_session_role_ts ON messages(session_id, role, timestamp)")
    create_session(db, SID, source="test")
    step = max(1, (total - LIVE) // 5)
    for start in range(0, total - LIVE, step):
        store.append_messages_batch(db, SID, turns(start, min(step, total - LIVE - start)))
        store.archive_and_compact(db, SID, **_compaction(db, f"g{start}"))
    store.append_messages_batch(db, SID, turns(total - LIVE, LIVE))
    return db


def _steps_under_lock(db: StoreHolder, monkeypatch, write) -> int:
    """SQLite VM steps on the writer connection between BEGIN IMMEDIATE and the end of the commit of *write*."""
    steps = [0]
    started, ended = _holder.hold_started, _holder.hold_ended

    def tick():
        steps[0] += 1
        return 0

    def on_start(db_path, op, **kw):
        db._conn.set_progress_handler(tick, 1)
        return started(db_path, op, **kw)

    def on_end(token):
        db._conn.set_progress_handler(None, 0)
        return ended(token)

    with monkeypatch.context() as patched:
        patched.setattr(_holder, "hold_started", on_start)
        patched.setattr(_holder, "hold_ended", on_end)
        write()
    return steps[0]


@pytest.mark.parametrize("turns", [_turns, _live_shaped])
def test_work_under_the_write_lock_does_not_grow_with_the_history(tmp_path, monkeypatch, turns):
    steps = {}
    for total in (2_000, 20_000):
        db = _session(tmp_path / f"{total}.db", total, turns)
        try:
            assert len(_rows(db)) >= total
            args = _compaction(db, "measured")
            steps[total] = _steps_under_lock(db, monkeypatch, lambda: store.archive_and_compact(db, SID, **args))
        finally:
            db.close()
    print(f"VM steps under the write lock ({turns.__name__}):", steps)
    assert steps[2_000] > 0
    assert steps[20_000] < 1.5 * steps[2_000], steps


def test_a_compaction_steps_few_rows_of_a_long_history(tmp_path, monkeypatch):
    """Each row the driver steps hands the GIL over, which took minutes on 135,000 rows in a busy gateway (t_a01318bd)."""
    db = _session(tmp_path / "state.db", 20_000, _live_shaped)
    stepped = [0]

    def counting(cursor, row):
        stepped[0] += 1
        return sqlite3.Row(cursor, row)

    checkout = db._checkout_read_conn

    def counted_checkout():
        conn = checkout()
        if conn is not None:
            conn.row_factory = counting
        return conn

    try:
        assert len(_rows(db, "active = 0")) > 19_000
        args = _compaction(db, "measured")
        monkeypatch.setattr(db, "_checkout_read_conn", counted_checkout)
        db._conn.row_factory = counting
        store.archive_and_compact(db, SID, **args)
    finally:
        db.close()
    print("rows stepped by one compaction:", stepped[0])
    assert 0 < stepped[0] < 2_000


def test_a_plain_append_that_seeds_its_tail_does_not_walk_the_history(tmp_path, monkeypatch):
    """A tool result without a ``tool_call_uid`` looks its call up in the live tail, on every such append."""
    steps, plans = {}, {}
    for total in (2_000, 20_000):
        db = _session(tmp_path / f"{total}.db", total, _live_shaped)
        try:
            store.append_messages_batch(db, SID, [
                {"role": "user", "content": "go"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call_x", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]}])
            ran: list[str] = []
            db._conn.set_trace_callback(ran.append)
            try:
                steps[total] = _steps_under_lock(db, monkeypatch, lambda: store.append_messages_batch(
                    db, SID, [{"role": "tool", "content": "ok", "tool_call_id": "call_x", "tool_name": "terminal"}]))
            finally:
                db._conn.set_trace_callback(None)
            call, result = _rows(db, "active = 1")[-2:]
            assert result["tool_call_uid"] == json.loads(call["tool_call_uids"])["call_x"]
            [seed] = [sql for sql in ran if sql.startswith("SELECT tool_calls, tool_call_uids FROM messages")]
            plans[total] = [row[3] for row in db._conn.execute(f"EXPLAIN QUERY PLAN {seed}")]
        finally:
            db.close()
    print("VM steps under the write lock (append):", steps, plans[20_000])
    assert steps[2_000] > 0
    assert steps[20_000] < 1.5 * steps[2_000], (steps, plans)
    for plan in plans.values():
        assert not [step for step in plan if "idx_messages_session_role_ts" in step], plan


@pytest.mark.requires_wal  # in DELETE mode any open read blocks a commit, whoever holds it
@pytest.mark.parametrize("planned", [True, False])
def test_another_writer_lands_while_the_history_is_reconciled(tmp_path, monkeypatch, planned):
    """At the moment the whole history has been listed, a second connection appends. It lands, because the lock is
    not taken yet, and survives the compaction. ``planned=False`` is the control: listed under the lock, it cannot."""
    from persistence.sqlite.conversation._store import display_plan

    db, other = _session(tmp_path / "state.db", 20_000), None
    listed, outcome = [], []
    try:
        other = StoreHolder(tmp_path / "state.db")
        other._TRANSCRIPT_WRITE_PATIENCE_S = 0.05
        args = _compaction(db, "raced")
        real = store._list_display_rows

        def list_then_append(conn, session_id, after=0):
            rows = real(conn, session_id, after)
            if after == 0 and not outcome:
                listed.append(len(rows))
                try:
                    store.append_messages_batch(other, SID, [{"role": "user", "content": "raced append"}])
                    outcome.append("landed")
                except sqlite3.OperationalError as exc:
                    outcome.append(str(exc))
            return rows

        monkeypatch.setattr(store, "_list_display_rows", list_then_append)
        monkeypatch.setattr(display_plan, "_list_display_rows", list_then_append)
        if not planned:
            monkeypatch.setattr(display_plan, "plan_display_orders", lambda *a: None)
        store.archive_and_compact(db, SID, **args)
        assert listed[0] >= 20_000
        if planned:
            assert outcome == ["landed"]
            assert [row["content"] for row in _rows(db, "active = 1")][-1] == "raced append"
        else:
            assert "locked" in outcome[0]
    finally:
        if other is not None:
            other.close()
        db.close()


# --- parity ------------------------------------------------------------------------------------------------------

def _sql(db: StoreHolder, sql: str, *params) -> None:
    db._execute_write(lambda conn: conn.execute(sql, params))


def _steers(db):
    store.append_messages_batch(db, SID, [
        {"role": "user", "content": "go left", "display_kind": "steer", "timestamp": 5000.0 + i} for i in range(3)])
    first, second, _third = [row["id"] for row in _rows(db, "display_kind = 'steer'")]
    # A removed steer still holding a foreign identity, whose id is also the slot of a live row.
    _sql(db, "UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", first)
    _sql(db, "UPDATE messages SET display_identity = zeroblob(32) WHERE id = ?", first)
    _sql(db, "UPDATE messages SET display_order = ? WHERE id = ?", first, second)


def _duplicate_uids(db):
    archived, live = _rows(db, "compacted = 1"), _rows(db, "active = 1")
    _sql(db, "UPDATE messages SET message_uid = ? WHERE id = ?", live[1]["message_uid"], live[2]["id"])
    _sql(db, "UPDATE messages SET message_uid = ? WHERE id = ?", live[3]["message_uid"], archived[5]["id"])
    _sql(db, "UPDATE messages SET message_uid = ? WHERE id = ?", archived[6]["message_uid"], archived[9]["id"])


def _drifted(db):
    for row in _rows(db, "compacted = 1")[3:9]:
        _sql(db, "UPDATE messages SET display_order = id, display_identity = zeroblob(32) WHERE id = ?", row["id"])
    _sql(db, "UPDATE messages SET display_order = NULL, display_identity = NULL WHERE id = ?",
         _rows(db, "compacted = 1")[12]["id"])


def _linked(db):
    archived, live = _rows(db, "compacted = 1"), _rows(db, "active = 1")
    _sql(db, "UPDATE messages SET display_order = ? WHERE id = ?", live[-1]["id"], archived[4]["id"])
    _sql(db, "UPDATE messages SET display_order = ? WHERE id = ?", archived[8]["id"], archived[7]["id"])


def _foreign_identity(db):
    """The last live row still stores the identity two archived messages share: rewinding it makes the visibility
    trigger put both in one slot, though nothing else relates them to it. The re-fold parts them again."""
    archived, live = _rows(db, "compacted = 1"), _rows(db, "active = 1")[-1]
    first, second = archived[2], archived[4]
    assert first["message_uid"] != second["message_uid"]
    _sql(db, "UPDATE messages SET role = ?, content = ?, timestamp = ? WHERE id = ?",
         first["role"], first["content"], first["timestamp"], second["id"])
    _reconcile_race(db)
    _sql(db, "UPDATE messages SET display_identity = ? WHERE id = ?", first["display_identity"], live["id"])


def _odd_bodies(db):
    """Bodies and times a JSON text cannot carry, or carries only when it is written with care."""
    archived = _rows(db, "compacted = 1")
    for row, content in zip(archived[2:], (b"\x00\xff", "nul \x00 inside", 'é "quoted" \\ \U0001f600\n', "", "\x00json:[1]", None)):
        _sql(db, "UPDATE messages SET content = ? WHERE id = ?", content, row["id"])
    for row, stamp in zip(archived[9:], (1798476723.9301231, 0.1 + 0.2, 5e-324, 1.7976931348623157e308, -0.0)):
        _sql(db, "UPDATE messages SET timestamp = ? WHERE id = ?", stamp, row["id"])
    _reconcile_race(db)


def _append(db):
    store.append_messages_batch(db, SID, [{"role": "user", "content": "late", "message_uid": "late", "timestamp": 9000.0}])


def _append_archived_twin(db):
    """A concurrent row that belongs to a group the plan had settled."""
    twin = _rows(db, "compacted = 1")[2]
    store.append_messages_batch(db, SID, [dict(_carry([twin])[0])])


def _edit_archived(db):
    rows = _rows(db, "compacted = 1")
    _sql(db, "UPDATE messages SET content = ?, timestamp = ? WHERE id = ?",
         rows[0]["content"], rows[0]["timestamp"], rows[2]["id"])


def _edit_live(db):
    _sql(db, "UPDATE messages SET content = 'edited' WHERE id = ?", _rows(db, "active = 1")[0]["id"])


def _undo(db):
    deactivate_message(db, SID, _rows(db, "active = 1")[-1]["id"])


def _reconcile_race(db):
    db._execute_write(lambda conn: store._reconcile_display_orders(db, conn, SID))


def _nothing(db):
    pass


def _seed(path: Path) -> StoreHolder:
    db = StoreHolder(path)
    create_session(db, SID, source="test")
    for gen in range(3):
        store.append_messages_batch(db, SID, _turns(gen * 12, 12))
        store.archive_and_compact(db, SID, **_compaction(db, f"g{gen}"))
    store.append_messages_batch(db, SID, _turns(36, 8))
    return db


def _display_columns(db: StoreHolder) -> list[tuple]:
    return [(r["id"], r["active"], r["compacted"], r["message_uid"], r["display_order"], r["display_identity"])
            for r in _rows(db)]


def _compact_both_ways(tmp_path, monkeypatch, shape, race, *, covered: bool = False):
    """The display columns after one compaction with the plan and with the full in-transaction re-fold, from byte
    copies of one store, *race* landing between the plan and the transaction; and whether the plan was used."""
    from persistence.sqlite.conversation._store import display_plan

    seed = _seed(tmp_path / "seed.db")
    shape(seed)
    seed.close()
    real_plan, real_full = display_plan.plan_display_orders, display_plan._reconcile_display_orders
    columns, full = {}, []
    for name in ("planned", "full"):
        shutil.copy(tmp_path / "seed.db", tmp_path / f"{name}.db")
        db = StoreHolder(tmp_path / f"{name}.db")

        def plan_then_race(holder, session_id, prescan, name=name, db=db):
            plan = real_plan(holder, session_id, prescan)
            assert plan is not None
            race(db)
            return plan if name == "planned" else None

        def counted(*args, name=name):
            full.append(name)
            return real_full(*args)

        args = _compaction(db, "final")
        if covered:
            args["covered_ids"] = [row["id"] for row in _rows(db, "active = 1")][:-1]
        with monkeypatch.context() as patched:
            patched.setattr(display_plan, "plan_display_orders", plan_then_race)
            patched.setattr(display_plan, "_reconcile_display_orders", counted)
            patched.setattr(store.time, "time", lambda: 7000.0)
            store.archive_and_compact(db, SID, **args)
        columns[name] = _display_columns(db)
        db.close()
    assert "full" in full
    return columns["planned"], columns["full"], "planned" not in full


@pytest.mark.parametrize("covered", [False, True], ids=["watermark", "covered"])
@pytest.mark.parametrize("race, uses_plan", [
    (_nothing, True), (_append, True), (_append_archived_twin, True),
    (_edit_archived, False), (_edit_live, False), (_undo, False)])
@pytest.mark.parametrize("shape", [_nothing, _steers, _duplicate_uids, _drifted, _linked, _foreign_identity, _odd_bodies])
def test_display_columns_equal_the_full_refold(tmp_path, monkeypatch, shape, race, uses_plan, covered):
    planned, full, used = _compact_both_ways(tmp_path, monkeypatch, shape, race, covered=covered)
    assert planned == full
    assert used is uses_plan


@pytest.mark.parametrize("batch", [3, 500])
@pytest.mark.parametrize("shape", [_nothing, _steers, _duplicate_uids, _drifted, _linked, _foreign_identity, _odd_bodies])
def test_packed_reads_equal_row_by_row_reads(tmp_path, monkeypatch, shape, batch):
    """Same identities, same rows and, after a compaction, the same display columns."""
    seed = _seed(tmp_path / "seed.db")
    shape(seed)
    seed.close()
    monkeypatch.setattr(store, "PACKED_ROWS", batch)
    monkeypatch.setattr(packed_read, "PACKED_ROWS", batch)
    monkeypatch.setattr(store.time, "time", lambda: 7000.0)
    read = {}
    for name in ("packed", "plain"):
        shutil.copy(tmp_path / "seed.db", tmp_path / f"{name}.db")
        db = StoreHolder(tmp_path / f"{name}.db")
        if name == "plain":
            for module in (store, packed_read):
                monkeypatch.setattr(module, "packed_batch", lambda conn, _columns, sql, params: conn.execute(sql, params).fetchall())
        prescan = store._prescan_display_identities(db, SID)
        with db._read_ctx() as conn:
            listing = [tuple(row[key] for key in _DISPLAY_FOLD_NAMES) for row in store._list_display_rows(conn, SID)]
        store.archive_and_compact(db, SID, **_compaction(db, "final"))
        read[name] = prescan, listing, _display_columns(db)
        db.close()
    assert read["packed"][0]
    assert read["packed"] == read["plain"]


def test_a_racing_backfill_of_settled_rows_drops_the_plan(tmp_path, monkeypatch):
    planned, full, used = _compact_both_ways(tmp_path, monkeypatch, _drifted, _reconcile_race)
    assert planned == full
    assert not used


@pytest.mark.parametrize("seed", range(25))
def test_display_columns_equal_the_full_refold_on_scrambled_stores(tmp_path, monkeypatch, seed):
    """Random shared identities, uids and slots, so rows chain into groups no hand-written case names."""
    rng = random.Random(seed)

    def scramble(db):
        rows = _rows(db)
        ids = [row["id"] for row in rows]
        for _ in range(14):
            row, peer = rng.choice(rows), rng.choice(rows)
            kind = rng.choice(["slot", "identity", "uid", "body", "null", "hide", "steer"])
            if kind == "slot":
                _sql(db, "UPDATE messages SET display_order = ? WHERE id = ?", rng.choice(ids), row["id"])
            elif kind == "identity":
                _sql(db, "UPDATE messages SET display_identity = ? WHERE id = ?", peer["display_identity"], row["id"])
            elif kind == "uid":
                _sql(db, "UPDATE messages SET message_uid = ? WHERE id = ?", peer["message_uid"], row["id"])
            elif kind == "body":
                _sql(db, "UPDATE messages SET role = ?, content = ?, timestamp = ? WHERE id = ?",
                     peer["role"], peer["content"], peer["timestamp"], row["id"])
            elif kind == "null":
                _sql(db, "UPDATE messages SET display_order = NULL, display_identity = NULL WHERE id = ?", row["id"])
            elif kind == "hide":
                _sql(db, "UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", row["id"])
            else:
                _sql(db, "UPDATE messages SET display_kind = 'steer' WHERE id = ? AND role = 'user'", row["id"])

    planned, full, used = _compact_both_ways(
        tmp_path, monkeypatch, scramble, rng.choice([_nothing, _append, _append_archived_twin]))
    assert planned == full
    assert used
