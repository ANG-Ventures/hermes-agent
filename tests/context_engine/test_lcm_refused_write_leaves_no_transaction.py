"""A write SQLite refuses leaves its connection outside any transaction (t_18e89bb6).

Python opens a deferred BEGIN before a write statement. When the statement was refused, the transaction stayed
open: the next read pinned its snapshot, and after any other commit each retry failed at once with
SQLITE_BUSY_SNAPSHOT, with the lock free.
"""

import sqlite3
import time

import pytest

from plugins.context_engine.lcm.dag import SummaryDAG, SummaryNode
from plugins.context_engine.lcm.lifecycle_state import LifecycleStateStore
from plugins.context_engine.lcm.sqlite_util import guard_connection
from plugins.context_engine.lcm.store import MessageStore


def _node() -> SummaryNode:
    return SummaryNode(session_id="s", depth=0, summary="x", token_count=1, source_token_count=1, source_ids=[1],
                       source_type="messages", created_at=time.time())


_USER = {"role": "user", "content": "hello"}

WRITERS = {
    "store.append": (MessageStore, lambda s: s.append("s", _USER)),
    "store.append_batch": (MessageStore, lambda s: s.append_batch("s", [_USER])),
    "store.reassign_session_messages": (MessageStore, lambda s: s.reassign_session_messages("s", "t")),
    "store.delete_session_messages": (MessageStore, lambda s: s.delete_session_messages("s")),
    "store.gc_externalized_tool_result": (MessageStore, lambda s: s.gc_externalized_tool_result(2, "gone")),
    "store.pin": (MessageStore, lambda s: s.pin(1)),
    "store.unpin": (MessageStore, lambda s: s.unpin(1)),
    "store.write_metadata_json": (MessageStore, lambda s: s.write_metadata_json(["k"], "1")),
    "store.write_compaction_telemetry": (MessageStore, lambda s: s.write_compaction_telemetry("c", {"a": 1})),
    "store.normalize_legacy_blank_sources": (MessageStore, lambda s: s.normalize_legacy_blank_sources()),
    "dag.add_node": (SummaryDAG, lambda d: d.add_node(_node())),
    "dag.reassign_session_nodes": (SummaryDAG, lambda d: d.reassign_session_nodes("s", "t")),
    "dag.delete_session_nodes": (SummaryDAG, lambda d: d.delete_session_nodes("s")),
    "lifecycle.bind_session": (LifecycleStateStore, lambda c: c.bind_session("new", conversation_id="c")),
    "lifecycle.finalize_session": (LifecycleStateStore, lambda c: c.finalize_session("c", "s")),
    "lifecycle.record_rollover": (LifecycleStateStore, lambda c: c.record_rollover(
        "c", old_session_id="s", new_session_id="t")),
    "lifecycle.record_debt": (LifecycleStateStore, lambda c: c.record_debt(
        "c", kind="raw_backlog", size_estimate=5)),
    "lifecycle.clear_debt": (LifecycleStateStore, lambda c: c.clear_debt("c")),
    "lifecycle.record_maintenance_attempt": (LifecycleStateStore, lambda c: c.record_maintenance_attempt("c")),
    "lifecycle.record_reset": (LifecycleStateStore, lambda c: c.record_reset("c")),
    "lifecycle.advance_frontier": (LifecycleStateStore, lambda c: c.advance_frontier("c", "s", 5)),
    "lifecycle.prune_empty_sessions": (LifecycleStateStore, lambda c: c.prune_empty_sessions(max_age_hours=0)),
    "lifecycle.delete_safe_rows_for_sessions": (
        LifecycleStateStore, lambda c: c.delete_safe_rows_for_sessions(["orphan"])),
}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    path = tmp_path / "lcm.db"
    store, dag, cycle = MessageStore(path), SummaryDAG(path), LifecycleStateStore(path)
    store.append("s", _USER)
    store.append("s", {"role": "tool", "tool_call_id": "c1", "content": "a long tool result"})
    dag.add_node(_node())
    cycle.bind_session("s", conversation_id="c")
    cycle.record_debt("c", kind="raw_backlog", size_estimate=3)
    cycle.bind_session("orphan", conversation_id="orphan")
    for opened in (store, dag, cycle):
        opened.close()
    return path


@pytest.mark.parametrize("name", WRITERS)
def test_a_refused_writer_can_write_again_once_the_lock_is_free(db, name):
    cls, write = WRITERS[name]
    owner = cls(db)
    owner._conn.execute("PRAGMA busy_timeout=20")
    other = sqlite3.connect(db)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        write(owner)
    assert not owner._conn.in_transaction
    # What the engine does next: it reads on that connection, and somebody else commits a write.
    owner._conn.execute("SELECT count(*) FROM metadata").fetchone()
    other.execute("INSERT INTO metadata VALUES ('other writer', '1')")
    other.commit()
    write(owner)
    assert not owner._conn.in_transaction
    owner.close()
    other.close()


def test_a_refused_statement_does_not_undo_the_callers_own_transaction(tmp_path):
    conn = guard_connection(sqlite3.connect(tmp_path / "x.db"))
    conn.execute("CREATE TABLE messages(a)")
    conn.execute("INSERT INTO messages VALUES (1)")
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO no_such_table VALUES (1)")
    conn.commit()
    assert conn.execute("SELECT a FROM messages").fetchall() == [(1,)]
