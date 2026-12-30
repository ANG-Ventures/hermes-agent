"""A large chat's delete: the chat is gone at once, and its message rows leave in short writes that any process finishes."""
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path

import pytest

from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence.sqlite.conversation._store import deleted_rows, sessions as store_sessions
from persistence_assembly import open_persistence, profile_scope
from session_retention import finish_deletes
from tests.fixtures.storage_holder import raw_holder

REPO = Path(__file__).resolve().parents[3]
SPILLED = "/x/cache/spillover/heron_0123456789abcdef.txt"


def _chat(store, session_id, word, messages=12, tail=""):
    store.sessions.create(NewSession(session_id=session_id, source="cli"))
    store.messages.replace_transcript(session_id, [
        NewMessage(role=("user", "assistant")[n % 2], content=f"the {word} number {n} walked past{tail}")
        for n in range(messages)], ReplaceMode.DESTRUCTIVE)


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        yield store


@pytest.fixture
def rows_stay(monkeypatch):
    """The deleting process stops right after the commit that deletes the chat."""
    with monkeypatch.context() as patch:
        patch.setattr(store_sessions, "drop_deleted_rows_now", lambda holder: None)
        yield


def _delete(store, home, session_id="gone"):
    assert store.sessions.delete(session_id, media_root=str(home / "media")) == (session_id,)


def _assert_whole(home, gone="heron"):
    """No row, mark or indexed word of the deleted chat is left, and the file and both indexes agree with the messages."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='gone'").fetchone() == (0,)
        assert conn.execute("SELECT key FROM state_meta WHERE key GLOB 'delete.rows.*'").fetchall() == []
        for index in ("messages_fts", "messages_fts_trigram"):
            conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)")
            assert conn.execute(f"SELECT COUNT(*) FROM {index} WHERE {index} MATCH ?", (gone,)).fetchone() == (0,)


def test_no_write_of_a_large_delete_holds_the_lock_for_long(store, tmp_path, monkeypatch):
    """Measured in CPU seconds, so that a busy machine does not fail it: in one write this delete takes several."""
    _chat(store, "gone", "heron", messages=4000, tail=" " + " ".join(f"{n * 7919:x}" for n in range(400)))
    holder, held = raw_holder(store), []
    write = holder._execute_write

    def timed(fn, *args, **kwargs):
        def measured(conn):
            began = time.thread_time()
            try:
                return fn(conn)
            finally:
                held.append(time.thread_time() - began)
        return write(measured, *args, **kwargs)
    monkeypatch.setattr(holder, "_execute_write", timed)
    _delete(store, tmp_path)
    while store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    assert max(held) < 0.5
    _assert_whole(tmp_path)


def test_no_read_finds_a_deleted_chat_whose_rows_are_still_there(store, tmp_path, rows_stay):
    _chat(store, "gone", "heron")
    ids = store.messages.active_message_ids("gone")
    _delete(store, tmp_path)
    assert raw_holder(store)._read_one("SELECT COUNT(*) FROM messages WHERE session_id='gone'")[0] == len(ids)
    messages = store.messages
    found = [
        messages.read_transcript("gone"), messages.read_conversation("gone"), messages.read_resume_conversations("gone"),
        messages.read_resume_with_prefix("gone"), messages.read_session_timeline("gone"), messages.read_around("gone", ids[3]),
        messages.read_anchored_view("gone", ids[3]), messages.read_prompt_page("gone", ids[2]),
        messages.read_display_message("gone", ids[2]), messages.latest_dialogue_message("gone"),
        messages.get_messages_by_ids("gone", ids), messages.transcript_segment_page("gone", latest=True, after=None, count=50),
        messages.transcript_handoff_rows(ids, ["gone"]), store.search.search_messages("heron", limit=50),
        store.search.search_messages("ero", limit=50), list(store.maintenance.export_all()),
    ]
    assert "heron" not in repr(found) and "bittern" in repr(found)


def test_the_id_stays_taken_until_the_rows_are_gone(store, tmp_path, rows_stay):
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    peer = {"source": "telegram", "session_key": "k", "chat_id": "c", "chat_type": "dm"}
    store.routing.record_session_peer("gone", **peer)
    assert store.sessions.get("gone") is None
    with pytest.raises(sqlite3.IntegrityError, match="still being removed"):
        raw_holder(store)._execute_write(
            lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('gone', 'cli', 1)"))
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    _assert_whole(tmp_path)


def test_the_gateways_tick_finishes_the_delete_and_keeps_what_the_rows_pointed_at(store, tmp_path, rows_stay):
    _chat(store, "gone", "heron", tail=f" <persisted-output> {SPILLED}")
    _delete(store, tmp_path)
    noted = "gateway.spillover.retired.v1." + SPILLED.rsplit("/", 1)[1]
    with raw_holder(store)._read_ctx() as conn:
        assert conn.execute("SELECT 1 FROM state_meta WHERE key=?", (noted,)).fetchone() is None
    store.maintenance.drop_deleted_rows(budget_s=0)
    assert raw_holder(store).get_meta_committed(noted) is not None
    housekeeping_settled_results()
    assert store.maintenance.drop_deleted_rows(budget_s=0) is None
    assert finish_deletes(store)
    _assert_whole(tmp_path)
    assert b"heron" not in (tmp_path / "state.db").read_bytes().replace(b"heron_0123456789abcdef", b"")


def test_a_prune_and_a_bulk_delete_leave_no_rows(store, tmp_path):
    for n in range(3):
        _chat(store, f"old {n}", "heron")
        store.sessions.end(f"old {n}", "done")
    _chat(store, "gone", "heron")
    assert store.sessions.delete_many(["gone"], media_root=str(tmp_path / "media")).deleted == 1
    assert len(store.maintenance.prune_sessions(older_than_days=0, media_root=str(tmp_path / "media")).deleted_ids) == 3
    assert store.maintenance.drop_deleted_rows(budget_s=0) is None
    _assert_whole(tmp_path)


KILLED = """
    import os, signal, sys, time
    from persistence.sqlite.conversation._store import deleted_rows as rows, sessions
    from persistence_assembly import open_persistence, profile_scope
    def die(*_a, **_k): os.kill(os.getpid(), signal.SIGKILL)
    rows.STEP_S, point, step, calls = 0, sys.argv[2], rows._step, [0]
    if point == "after the chat is gone":
        sessions.drop_deleted_rows_now = die
    def counted(conn, limit_s):
        calls[0] += 1
        done = step(conn, limit_s)
        if calls[0] == 5 and point == "inside a step":
            die()
        if calls[0] == 6 and point == "between two steps":
            conn.execute("COMMIT")
            die()
        return done
    rows._step = counted
    with open_persistence(profile_scope(home=__import__("pathlib").Path(sys.argv[1]))) as store:
        store.sessions.delete("gone", media_root=sys.argv[1] + "/media")
"""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("point, left", [("after the chat is gone", 40), ("inside a step", 36), ("between two steps", 34)])
def test_a_killed_delete_is_finished_by_the_next_process(tmp_path, point, left):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        _chat(store, "gone", "heron", messages=40)
    killed = subprocess.run([sys.executable, "-c", textwrap.dedent(KILLED), str(tmp_path), point], cwd=REPO,
                            env={**os.environ, "HERMES_HOME": str(tmp_path)}, capture_output=True, text=True, timeout=120)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='gone'").fetchone() == (left,)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        assert store.messages.read_transcript("gone") == () and store.search.search_messages("heron", limit=5) == ()
        assert store.maintenance.drop_deleted_rows(budget_s=60)
        assert len(store.messages.read_transcript("kept")) == 12
    _assert_whole(tmp_path)


def test_a_busy_store_or_a_short_budget_leaves_the_rest_to_the_next_call(store, tmp_path, monkeypatch, rows_stay):
    monkeypatch.setattr(deleted_rows, "_PATIENCE_S", 0.05)
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert store.maintenance.drop_deleted_rows(budget_s=1) is False
        other.execute("ROLLBACK")
    assert store.maintenance.drop_deleted_rows(budget_s=0) is False
    assert not finish_deletes(store, rows_budget_s=0)
    assert store.maintenance.drop_deleted_rows(budget_s=60) is True
    _assert_whole(tmp_path)


def test_a_recovered_store_does_not_bring_the_chat_back(store, tmp_path, rows_stay):
    from persistence.sqlite.admin._recovery import recover_session_database
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    store.close()
    (out := tmp_path / "out").mkdir()
    recover_session_database(tmp_path / "state.db", out / "state.db", allow_partial=True)
    with closing(sqlite3.connect(out / "state.db")) as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM sessions")] == ["kept"]
    _assert_whole(out)
