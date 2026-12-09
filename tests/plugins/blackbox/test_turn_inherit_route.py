"""t_8e5ac5a5: an inheriting subagent's turn row records its route (``turns.inherit_route``).

``fork`` / ``fold`` / ``fold_live_parent`` (the counted fault), NULL for a turn that inherited
nothing. The first call's cache read against prompt size is ``turn_api_calls`` seq 0 of that turn.
"""
from __future__ import annotations

import sqlite3

import pytest


@pytest.fixture
def bb(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    import plugins.blackbox as bb

    bb._sessions.clear()
    monkeypatch.setattr(bb, "_config", lambda: {
        "enabled": True, "cost_alert_threshold_usd": 999.0, "alerts_enabled": False,
        "store_text": False, "record_subagents": True,
    })
    monkeypatch.setattr(bb, "_observe_pricing_sentinel", lambda *a, **k: None)
    return bb


def _end(bb, turn_id, **extra):
    call = dict(input_tokens=100, output_tokens=10, cache_read_tokens=9000, cache_write_tokens=50)
    usage = {"api_calls": 1, "input_tokens": 100, "output_tokens": 10, "cache_read_tokens": 9000,
             "cache_write_tokens": 50, "latency_s": 1.0, "calls": [call], "is_subagent": True}
    bb._on_session_end(
        session_id="s1", completed=True, interrupted=False, model="claude-haiku-4-5", platform="subagent",
        provider="claude-apr", user_message="hi", final_response="ok", turn_usage=usage,
        turn_id=turn_id, chat_id="42", chat_name="c", **extra,
    )
    from plugins.blackbox import store

    return store.get_turn(turn_id)


@pytest.mark.parametrize("route", ["fork", "fold", "fold_live_parent"])
def test_inherit_route_is_recorded(bb, route):
    assert _end(bb, f"turn_{route}", inherit_route=route)["inherit_route"] == route


def test_no_inheritance_leaves_the_column_null(bb):
    assert _end(bb, "turn_plain")["inherit_route"] is None


def test_existing_store_gains_the_column(bb):
    from plugins.blackbox import store

    db = store._db_path()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE turns (turn_id TEXT PRIMARY KEY, ts_start REAL, ts_end REAL, provider TEXT, "
                 "model TEXT, platform TEXT, chat_id TEXT, input_tokens INT, output_tokens INT, "
                 "cost_usd REAL, cost_status TEXT)")
    conn.execute("INSERT INTO turns (turn_id, model) VALUES ('turn_old', 'm')")
    conn.commit()
    conn.close()
    c = store._connect()
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(turns)").fetchall()}
        old = c.execute("SELECT inherit_route FROM turns WHERE turn_id='turn_old'").fetchone()
    finally:
        c.close()
    assert "inherit_route" in cols and tuple(old) == (None,)
    store._connect().close()   # idempotent re-open
