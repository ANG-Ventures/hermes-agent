"""seat_history (t_6bc0c975): per-call serving-seat receipts of one conversation, read-only."""
import sqlite3

import pytest

from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import store


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store._connect().close()
    return store._db_path()


def _turn(db, turn_id, platform="discord", chat_id="c1", is_subagent=0):
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO turns (turn_id, platform, chat_id, is_subagent, ts_start, ts_end)"
                 " VALUES (?, ?, ?, ?, 1, 2)", (turn_id, platform, chat_id, is_subagent))
    conn.commit()
    conn.close()


def _call(turn_id, seq, ts, **kw):
    args = dict(ts=ts, provider="claude-apr", model="m", usage=CanonicalUsage(10, 1, 0, 0, 0),
                sub_key=None, attribution="wire")
    args.update(kw)
    store.insert_api_call(turn_id, seq, **args)


def _snapshot(db):
    conn = sqlite3.connect(str(db))
    try:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2").fetchall()
                for t in ("turns", "turn_api_calls")}
    finally:
        conn.close()


RID_A, RID_B = "a" * 32, "b" * 32


def test_seat_switching_retry_lists_each_attempt_with_its_own_receipt(db):
    _turn(db, "s1:t1")
    _call("s1:t1", 1, 10.0, http_status=429, sub_key="sub-vps-3", route_id=RID_A)
    _call("s1:t1", 2, 11.0, http_status=200, sub_key="sub-vps-7", route_id=RID_B)
    _turn(db, "s1:t2")
    _call("s1:t2", 1, 20.0, provider="cpa", served_by_receipt="0123456789abcdef", route_id="c" * 32)
    _call("s1:t2", 2, 21.0, provider="cpa", served_by_receipt="none")
    rows = store.seat_history("discord", "c1")
    assert [(r["turn_id"], r["seq"], r["sub_key"], r["served_by_receipt"], r["route_id"], r["http_status"])
            for r in rows] == [
        ("s1:t1", 1, "sub-vps-3", None, RID_A, 429),
        ("s1:t1", 2, "sub-vps-7", None, RID_B, 200),
        ("s1:t2", 1, None, "0123456789abcdef", "c" * 32, None),
        ("s1:t2", 2, None, "none", None, None),
    ]


def test_missing_receipt_is_none_never_guessed(db):
    _turn(db, "s1:t1")
    _call("s1:t1", 1, 10.0)
    (row,) = store.seat_history("discord", "c1")
    assert row["sub_key"] is None and row["served_by_receipt"] is None and row["route_id"] is None


def test_scoped_to_the_conversation_and_finished_turns(db):
    _turn(db, "s1:t1")
    _call("s1:t1", 1, 10.0, sub_key="local")
    _turn(db, "s2:t1", chat_id="other")
    _call("s2:t1", 1, 11.0, sub_key="sub-vps-1")
    _call("s3:inflight", 1, 12.0, sub_key="sub-vps-2")  # no turns row yet
    assert [r["turn_id"] for r in store.seat_history("discord", "c1")] == ["s1:t1"]
    assert store.seat_history("telegram", "c1") == []


def test_limit_keeps_newest_in_chronological_order(db):
    _turn(db, "s1:t1")
    for seq in range(1, 6):
        _call("s1:t1", seq, 10.0 + seq, sub_key=f"sub-vps-{seq}")
    assert [r["seq"] for r in store.seat_history("discord", "c1", limit=2)] == [4, 5]


def test_moa_virtual_parent_skipped_children_listed(db):
    _turn(db, "s1:t1")
    conn = sqlite3.connect(str(db))
    conn.executemany(
        "INSERT INTO turn_api_calls (turn_id, seq, ts, provider, sub_key, sub_harness, parent_call_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        [("s1:t1", 1, 10.0, "moa", None, "moa:x", None),
         ("s1:t1", 2, 10.1, "claude-apr", "sub-vps-4", "moa:x", 1)])
    conn.commit()
    conn.close()
    assert [(r["seq"], r["sub_key"]) for r in store.seat_history("discord", "c1")] == [(2, "sub-vps-4")]


def test_read_only(db):
    _turn(db, "s1:t1")
    _call("s1:t1", 1, 10.0, sub_key="local")
    before = _snapshot(db)
    store.seat_history("discord", "c1")
    assert _snapshot(db) == before
