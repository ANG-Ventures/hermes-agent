"""The skill-load report counts calls from turns.db and characters from state.db, and never writes either."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime

from evals.skill_loads import report

DAY = datetime(2026, 1, 10, 12).timestamp()
NEXT = datetime(2026, 1, 11, 12).timestamp()


def _turns(home, turns):
    (home / "blackbox").mkdir(parents=True)
    with closing(sqlite3.connect(home / "blackbox" / "turns.db")) as conn, conn:
        conn.execute("CREATE TABLE turns (turn_id TEXT, ts_start REAL, tools TEXT)")
        conn.execute("CREATE TABLE turn_tool_calls (turn_id TEXT, seq INT, name TEXT)")  # empty: store_text is off
        conn.executemany("INSERT INTO turns VALUES (?, ?, ?)", [(t, ts, json.dumps(names)) for t, ts, names in turns])


def _state(home, messages):
    home.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "state.db")) as conn, conn:
        conn.execute("CREATE TABLE sessions (id TEXT)")
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT,"
                     " tool_call_id TEXT, tool_name TEXT, timestamp REAL)")
        conn.executemany("INSERT INTO sessions VALUES (?)", [(s,) for s in sorted({m[0] for m in messages})])
        conn.executemany("INSERT INTO messages (session_id, role, content, tool_call_id, tool_name, timestamp)"
                         " VALUES (?, ?, ?, ?, ?, ?)", messages)


def test_counts_per_profile_and_day(tmp_path):
    _turns(tmp_path, [("a", DAY, ["skill_view", "terminal", "skill_view"]), ("b", DAY, []),
                      ("c", NEXT, ["terminal"]), ("old", DAY - 86400, ["skill_view"])])
    _state(tmp_path, [
        ("s1", "tool", "é" * 9000, "call_1", "skill_view", DAY),
        ("s1", "tool", "[pruned]", "call_1", "skill_view", NEXT),  # compaction's copy of the same call
        ("s2", "tool", "y" * 1000, "call_1", "skill_view", DAY),  # ids repeat across sessions
        ("s2", "tool", "z" * 5000, "call_2", "terminal", DAY),
    ])
    worker = tmp_path / "profiles" / "worker"
    _state(worker, [("w", "tool", "w" * 40, "call_1", "skill_view", NEXT)])  # no turns.db here
    before = {p: p.read_bytes() for p in tmp_path.rglob("*.db")}

    assert report.rows(tmp_path, DAY - 3600) == [
        {"profile": "default", "day": "2026-01-10", "turns": 2, "calls": 2, "stored": 2, "chars": 10000,
         "calls_per_turn": 1.0, "chars_per_result": 5000},
        {"profile": "default", "day": "2026-01-11", "turns": 1, "calls": 0, "stored": 0, "chars": 0,
         "calls_per_turn": 0.0, "chars_per_result": None},
        {"profile": "worker", "day": "2026-01-11", "turns": None, "calls": None, "stored": 1, "chars": 40,
         "calls_per_turn": None, "chars_per_result": 40},
    ]
    # A window that opens between a result and its compacted copy: the load belongs to the day before it.
    assert [(r["day"], r["stored"], r["chars"]) for r in report.rows(tmp_path, NEXT - 3600, {"default"})] == [
        ("2026-01-11", 0, 0)]
    assert [r["profile"] for r in report.rows(tmp_path, DAY - 3600, {"worker"})] == ["worker"]
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.db")} == before
