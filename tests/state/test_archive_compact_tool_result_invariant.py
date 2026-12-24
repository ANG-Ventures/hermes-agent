"""One ACTIVE result row per (session_id, tool_call_id) across archive_and_compact (t_aace5343).

In-place compaction archives the live rows (active=0, compacted=1) and inserts
the compacted set as fresh active rows, so a carried tool exchange legitimately
exists once per compaction GENERATION on disk. The live set must still hold one
result per tool call — a second active copy replays the exchange on resume.
"""

from __future__ import annotations

import pytest

from persistence.core.errors import TranscriptInvariantError
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    append_message, archive_and_compact, get_active_message_watermark,
)
from persistence.sqlite.conversation._store.sessions import create_session


def _call(tc_id: str) -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": tc_id, "type": "function",
                        "function": {"name": "terminal", "arguments": "{}"}}],
    }


def _result(tc_id: str, text: str = "ok") -> dict:
    return {"role": "tool", "tool_call_id": tc_id, "content": text}


@pytest.fixture()
def db(tmp_path):
    d = StoreHolder(db_path=tmp_path / "state.db")
    create_session(d, "S", source="test")
    yield d
    d.close()


def _execute(db, sql, params=()):
    with db._read_ctx() as conn:
        return conn.execute(sql, params)


def _append(db, msgs):
    for m in msgs:
        append_message(db, "S", m["role"], content=m.get("content"),
                       tool_calls=m.get("tool_calls"), tool_call_id=m.get("tool_call_id"))


def _rows(db, active=None):
    sql = "SELECT role, tool_call_id, active, compacted FROM messages WHERE session_id = 'S'"
    if active is not None:
        sql += f" AND active = {int(active)}"
    return [tuple(r) for r in _execute(db, sql + " ORDER BY id").fetchall()]


def _active_results(db, tc_id):
    return _execute(db, 
        "SELECT COUNT(*) FROM messages WHERE session_id='S' AND active=1 "
        "AND role='tool' AND tool_call_id=?", (tc_id,)).fetchone()[0]


def test_carried_tail_keeps_one_active_result_per_tool_call(db):
    """The 2026-09-24 shape: the carried tail re-inserts the exchange; the old copy is archived."""
    _append(db, [{"role": "user", "content": "go"}, _call("t1"), _result("t1")])

    archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1"), _result("t1")])

    assert _active_results(db, "t1") == 1
    # Both generations stay on disk: that is the design, not the defect.
    assert _execute(db, 
        "SELECT COUNT(*) FROM messages WHERE session_id='S' AND role='tool' AND tool_call_id='t1'"
    ).fetchone()[0] == 2


def test_compaction_that_introduces_duplicate_result_rolls_back(db):
    _append(db, [{"role": "user", "content": "go"}, _call("t1"), _result("t1")])
    before = _rows(db)

    with pytest.raises(TranscriptInvariantError, match="t1"):
        archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1"),
                                     _result("t1"), _result("t1")])

    assert _rows(db) == before, "the invariant must fire inside the txn so nothing is archived"
    assert _execute(db, "SELECT message_count FROM sessions WHERE id='S'").fetchone()[0] == 3


def test_concurrent_tail_clone_cannot_double_carry_a_result(db):
    """A row after the watermark is re-sequenced by clone; carrying it in the compacted set too is a dup."""
    _append(db, [{"role": "user", "content": "go"}, _call("t1")])
    watermark = get_active_message_watermark(db, "S")
    _append(db, [_result("t1")])  # arrived during the slow summary

    with pytest.raises(TranscriptInvariantError):
        archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1"), _result("t1")],
                               watermark=watermark)
    assert _active_results(db, "t1") == 1

    # Without the double carry the same compaction commits and keeps exactly one result.
    archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1")], watermark=watermark)
    assert _active_results(db, "t1") == 1


def test_preexisting_duplicate_key_does_not_wedge_compaction(db):
    """Providers that reuse index ids (``terminal:0``) left legacy dup keys; they must not block compaction."""
    _append(db, [_call("terminal:0"), _result("terminal:0", "a"), _call("terminal:0"), _result("terminal:0", "b")])
    assert _active_results(db, "terminal:0") == 2

    archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("terminal:0"),
                                 _result("terminal:0", "a"), _call("terminal:0"), _result("terminal:0", "b")])
    assert _active_results(db, "terminal:0") == 2


def test_extra_copy_of_an_already_duplicated_id_still_rolls_back(db):
    """FleetReview #1054: a set difference let a THIRD copy of an id that was already
    duplicated in the live set through (the id is in both sets)."""
    _append(db, [{"role": "user", "content": "go"}, _call("t1"), _result("t1"), _result("t1")])
    assert _active_results(db, "t1") == 2
    with pytest.raises(TranscriptInvariantError, match="t1"):
        archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1"),
                                     _result("t1"), _result("t1"), _result("t1")])
    assert _active_results(db, "t1") == 2


def test_preexisting_duplicate_carried_unchanged_is_allowed(db):
    _append(db, [{"role": "user", "content": "go"}, _call("t1"), _result("t1"), _result("t1")])
    archive_and_compact(db, "S", [{"role": "user", "content": "[summary]"}, _call("t1"),
                                 _result("t1"), _result("t1")])
    assert _active_results(db, "t1") == 2
