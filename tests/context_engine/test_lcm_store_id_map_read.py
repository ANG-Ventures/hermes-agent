"""The store-id map reads its stored rows in a few large results, and maps exactly as the row-by-row read did.

2026-12-28: a compaction stood in one read of up to 10,000 rows for 58 s on a busy gateway. ``sqlite3`` gives the GIL up
for every result row, so each row waited for the other threads.
"""
from __future__ import annotations

from functools import partial

import pytest

from plugins.context_engine.lcm import host_uid, reconcile
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine

SIDS = ("S", "other")


def _rows() -> list[dict]:
    odd = ['nul \x00 and \x1f', 'quote " back\\slash \\u0041', "line\u2028sep \u007f", "emoji \U0001f600 é", "", "{not json"]
    rows: list[dict] = []
    for i in range(60):
        rows += [
            {"role": "user", "content": f"question {i}"},
            {"role": "user", "content": "ok"},  # the same text 60 times
            {"role": "assistant", "content": odd[i % len(odd)], "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "t", "arguments": '{"b": 1, "a": "\\u00e9"}'}}]},
            {"role": "tool", "content": odd[-1 - i % len(odd)] + str(i % 7), "tool_call_id": f"c{i}"},
            {"role": "assistant", "content": [{"type": "text", "text": f"part {i % 5}"}]},
        ]
    return [{**row, "message_uid": f"u{n}"} if n % 3 else row for n, row in enumerate(rows)]


def _old_rows(engine):
    found, after = [], engine._last_compacted_store_id
    while page := engine._store.get_session_messages_after(engine._session_id, after_store_id=after):
        found.extend(page)
        after = page[-1]["store_id"]
    return found


def _old_stored_ids(store, session_id, after=0):
    return dict(store.connection.execute(
        "SELECT store_id, host_uid FROM messages WHERE session_id = ? AND host_uid IS NOT NULL AND store_id > ? "
        "AND superseded_by IS NULL ORDER BY host_uid, store_id", (session_id, after)).fetchall())


@pytest.fixture(params=["shadow", "uid", "content"])
def engine(tmp_path, request):
    engine = LCMEngine(config=LCMConfig(replay_identity=request.param), hermes_home=str(tmp_path))
    engine._bind_storage(str(tmp_path / "lcm.db"))
    engine._session_id = "S"
    for row in _rows():
        for sid in SIDS:
            engine._store.append(sid, dict(row))
    yield engine
    engine.shutdown()


@pytest.mark.parametrize("frontier", [0, 151])
def test_map_equals_the_map_from_full_rows(engine, monkeypatch, frontier):
    monkeypatch.setattr(reconcile, "match_rows_after", partial(reconcile.match_rows_after, limit=7))
    conn = engine._store._conn
    conn.execute("UPDATE messages SET content = 'edited' WHERE store_id IN (203, 205)")
    conn.execute("UPDATE messages SET tool_calls = '[broken' WHERE store_id = 165")
    conn.execute("UPDATE messages SET superseded_by = 1 WHERE store_id BETWEEN 301 AND 320")
    conn.commit()
    engine._last_compacted_store_id = frontier
    live = [dict(row) for row in _rows()[40:]] + [{"role": "user", "content": "edited"}, {"role": "user", "content": "new"}]

    full, read = _old_rows(engine), engine._stored_rows_after_frontier()
    assert read == [{key: row[key] for key in read[0]} for row in full]
    ids = host_uid.stored_ids(engine._store, "S", frontier)
    assert list(ids.items()) == list(_old_stored_ids(engine._store, "S", frontier).items())

    new = engine._get_store_id_map_for_messages(live)
    engine._stored_row_identity_cache = {}
    monkeypatch.setattr(reconcile.ReconcileMixin, "_stored_rows_after_frontier", _old_rows)
    monkeypatch.setattr(host_uid, "stored_ids", _old_stored_ids)
    assert new == engine._get_store_id_map_for_messages(live)
    assert len(new) > 50


def test_map_waits_for_a_few_results_not_one_per_stored_row(engine):
    results = []
    engine._store._conn.row_factory = lambda _cursor, row: results.append(1) or row
    live = [dict(row) for row in _rows()]
    assert len(engine._get_store_id_map_for_messages(live)) == len(live)
    assert len(results) < len(live) / 10
