"""A session created together with a long transcript (the API's fork): short writes, and there whole or not at all."""
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from persistence import Conflict, PermanentStoreError, StoreContention
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession, SessionLineageKind, SessionQuery
from persistence.sqlite.conversation._store import stepped_create
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder

REPO = Path(__file__).resolve().parents[3]
FORK = NewSession(session_id="fork", source="api_server", parent_session_id="source", lineage_kind=SessionLineageKind.BRANCH)


def _said(count, tail=""):
    """Turns of four rows: a prompt, a tool call with its sidecars, its result, an answer. Texts and call ids repeat."""
    def row(n):
        call = {"id": f"call-{n // 8}", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
        return (
            NewMessage(role="user", content=f"the heron again{tail}", timestamp=1000.0 + n, platform_message_id=f"p{n}", origin="human"),
            NewMessage(role="assistant", content="", timestamp=1000.0 + n, tool_calls=(call,), finish_reason="tool_calls", reasoning="look",
                       codex_reasoning_items=[{"type": "compaction", "encrypted_content": f"c{n}"}, {"type": "reasoning", "id": f"r{n}"}]),
            NewMessage(role="tool", content=f"output {n}{tail}", timestamp=1000.0 + n, tool_name="terminal", tool_call_id=call["id"]),
            NewMessage(role="assistant", content=f"walked {n}{tail}", timestamp=1000.0 + n, token_count=n, api_content=f"sent {n}"),
        )[n % 4]
    return [row(n) for n in range(count)]


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession(session_id="source", source="cli"))
        store.messages.replace_transcript("source", _said(24), ReplaceMode.DESTRUCTIVE)
        yield store


def _pause(monkeypatch, pause):
    """*pause* in place of the wait between two steps, and of no other wait in the process."""
    monkeypatch.setattr(stepped_create, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=pause))


@pytest.fixture
def between(monkeypatch):
    """One message a step; the returned list's callables run between two steps, off the write lock."""
    calls = []
    monkeypatch.setattr(stepped_create, "STEP_S", 0)
    _pause(monkeypatch, lambda _seconds: [call() for call in calls])
    return calls


def _copy_of_source(store):
    return [NewMessage.from_live(row.as_wire_row()) for row in store.messages.read_transcript("source")]


def _rows(home, session_id):
    """Every stored column but the row's own ids. ``display_order`` is the row's id, so only that it is."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute("SELECT * FROM messages WHERE session_id=? ORDER BY id", (session_id,))]
    return [{**row, "display_order": row["display_order"] == row["id"], "id": None, "session_id": None} for row in rows]


def _session(home, session_id):
    """Its row, without what counts the rewrites of its messages: one write put the older checkpoints in and out again."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    return {key: value for key, value in dict(row).items() if key not in ("id", "started_at", "transcript_revision")}


def _assert_sound(home, *sessions):
    """These sessions and nothing of another: no row, no mark; the file and both indexes agree with the messages."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {row[0] for row in conn.execute("SELECT id FROM sessions")} == set(sessions)
        assert {row[0] for row in conn.execute("SELECT session_id FROM messages")} == set(sessions)
        assert conn.execute("SELECT key FROM state_meta WHERE key GLOB 'delete.rows.*' OR key GLOB 'create.rows.*'").fetchall() == []
        for index, source in (("messages_fts", "messages_fts_src"), ("messages_fts_trigram", "messages_fts_trigram_src")):
            conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)")
            assert conn.execute(f"SELECT id FROM {index}_docsize EXCEPT SELECT id FROM {source}").fetchall() == []
            assert conn.execute(f"SELECT id FROM {source} EXCEPT SELECT id FROM {index}_docsize").fetchall() == []


def test_the_copy_equals_the_source_and_a_copy_in_one_write(store, tmp_path, between):
    steps = []
    between.append(lambda: steps.append(1))
    assert store.sessions.create_with_transcript(FORK, _copy_of_source(store)) == "fork"
    assert len(steps) == 23
    assert _rows(tmp_path, "fork") == _rows(tmp_path, "source")
    # What the fork did before: the row first, then all messages in one write. Fresh messages, whose uids are minted.
    store.sessions.create(NewSession(session_id="whole", source="api_server", parent_session_id="source", lineage_kind=SessionLineageKind.BRANCH))
    store.messages.replace_transcript("whole", _said(24), ReplaceMode.DESTRUCTIVE)
    store.sessions.create_with_transcript(NewSession(
        session_id="stepped", source="api_server", parent_session_id="source", lineage_kind=SessionLineageKind.BRANCH), _said(24))
    assert _session(tmp_path, "stepped") == _session(tmp_path, "whole") == _session(tmp_path, "fork")

    def without_uids(rows):
        return [{key: bool(value) if "uid" in key else value for key, value in row.items()} for row in rows]
    assert without_uids(_rows(tmp_path, "stepped")) == without_uids(_rows(tmp_path, "whole"))
    _assert_sound(tmp_path, "source", "fork", "whole", "stepped")


def test_no_step_holds_the_lock_for_long_and_another_writer_gets_in_after_each(store, tmp_path, monkeypatch):
    """Measured in CPU seconds, so that a busy machine does not fail it: in one write these messages take about two."""
    holder, held, got_in = raw_holder(store), [], []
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
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        def write_now(_seconds):
            other.execute("INSERT INTO state_meta(key, value) VALUES(?, '1')", (f"other.{len(got_in)}",))
            got_in.append(1)
        _pause(monkeypatch, write_now)
        store.sessions.create_with_transcript(FORK, _said(2000, " " + " ".join(f"{n * 7919:x}" for n in range(400))))
    assert max(held) < 0.5
    assert len(got_in) == len(held) - 1 >= 2000 // stepped_create._STEP_ROWS
    _assert_sound(tmp_path, "source", "fork")


def test_nothing_finds_the_session_while_it_is_written_and_no_tick_takes_it(store, tmp_path, between):
    looks = []

    def look():
        assert store.maintenance.drop_deleted_rows(budget_s=0) is None
        assert store.sessions.get("fork") is None and store.messages.read_transcript("fork") == ()
        assert store.messages.count_all() == 24
        with pytest.raises(Conflict):
            store.sessions.create_with_transcript(FORK, _said(4))
        found = store.search.search_messages("heron", limit=50) + store.search.search_messages("ero", limit=50)
        looks.append("'fork'" not in repr(found) + repr(store.sessions.list_sessions(SessionQuery(include_children=True))) + repr(list(store.maintenance.export_all())))
    between.append(look)
    store.sessions.create_with_transcript(FORK, _said(8))
    assert looks == [True] * 7
    assert "'fork'" in repr(store.search.search_messages("ero", limit=50))
    with pytest.raises(Conflict):
        store.sessions.create_with_transcript(FORK, _said(4))
    _assert_sound(tmp_path, "source", "fork")


KILLED = """
    import os, signal, sys
    from pathlib import Path
    from persistence.sqlite.conversation._store import stepped_create
    from persistence_assembly import open_persistence, profile_scope
    from tests.persistence_sqlite.conversation.test_create_with_transcript import FORK, _said
    def die(*_a): os.kill(os.getpid(), signal.SIGKILL)
    steps, insert, sleeps = [0], stepped_create._insert_message_rows, [0]
    stepped_create.STEP_S, stepped_create.CLAIM_S, point = 0, float(sys.argv[3]), sys.argv[2]
    def counted(*args, **kwargs):
        steps[0] += 1
        insert(*args, **kwargs)
        if steps[0] == 5 and point == "inside a step":
            die()
    def slept(_seconds):
        sleeps[0] += 1
        if sleeps[0] == 5 and point == "between two steps":
            die()
    def publish(self, conn):
        real(self, conn)
        if point == "inside the last step":
            die()
    real, stepped_create._Copy._publish = stepped_create._Copy._publish, publish
    stepped_create._insert_message_rows, stepped_create.time.sleep = counted, slept
    with open_persistence(profile_scope(home=Path(sys.argv[1]))) as store:
        store.sessions.create_with_transcript(FORK, _said(12))
"""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("point, left", [("inside a step", 4), ("between two steps", 5), ("inside the last step", 11)])
@pytest.mark.parametrize("claim_s", [0, 3600])
def test_a_killed_copy_is_no_session_and_the_next_tick_removes_it(store, tmp_path, monkeypatch, point, left, claim_s):
    store.close()
    killed = subprocess.run([sys.executable, "-c", textwrap.dedent(KILLED), str(tmp_path), point, str(claim_s)], cwd=REPO,
                            env={**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=120)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='fork'").fetchone() == (left,)
    with open_persistence(profile_scope(home=tmp_path)) as again:
        assert again.sessions.get("fork") is None and again.messages.read_transcript("fork") == ()
        if claim_s:  # it may still be running, for all this process knows, until the claim has run out
            assert again.maintenance.drop_deleted_rows(budget_s=60) is None
            now = time.time()
            monkeypatch.setattr(time, "time", lambda: now + claim_s)
        assert again.maintenance.drop_deleted_rows(budget_s=60) is True
        _assert_sound(tmp_path, "source")
        again.sessions.create_with_transcript(FORK, _said(12))
    _assert_sound(tmp_path, "source", "fork")


def test_a_copy_that_fails_leaves_nothing(store, tmp_path, between):
    def full():
        raise sqlite3.OperationalError("database or disk is full")
    between.append(full)
    with pytest.raises(Exception, match="full"):
        store.sessions.create_with_transcript(FORK, _said(8))
    _assert_sound(tmp_path, "source")


def test_a_parent_deleted_meanwhile_leaves_the_copy_whole_and_without_one(store, tmp_path, between):
    copied, said = _copy_of_source(store), _rows(tmp_path, "source")
    between.append(lambda: between.clear() or store.sessions.delete("source", media_root=str(tmp_path / "media")))
    store.sessions.create_with_transcript(FORK, copied)
    while store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    assert store.sessions.get("source") is None and store.sessions.get("fork").parent_session_id is None
    assert _rows(tmp_path, "fork") == said
    _assert_sound(tmp_path, "fork")


def test_a_parent_that_never_was_is_refused(store, tmp_path, between):
    with pytest.raises(PermanentStoreError):
        store.sessions.create_with_transcript(NewSession(session_id="fork", source="cli", parent_session_id="nobody"), _said(3))
    _assert_sound(tmp_path, "source")


@pytest.mark.parametrize("release", ["this", "older"])
def test_a_copy_whose_rows_were_taken_out_does_not_go_on(store, tmp_path, between, monkeypatch, release):
    """A process that stood still past its claim; and one beside a process of a release that knows no claim."""
    def taken():
        between.clear()
        if release == "this":
            now = time.time()
            with monkeypatch.context() as later:
                later.setattr(time, "time", lambda: now + stepped_create.CLAIM_S + 1)
                assert store.maintenance.drop_deleted_rows(budget_s=0)
        else:
            raw_holder(store)._execute_write(lambda conn: conn.execute(
                "DELETE FROM messages WHERE id=(SELECT MAX(id) FROM messages WHERE session_id='fork' AND role='tool')"))
    steps = []
    between.append(lambda: steps.append(1) or (len(steps) == 3 and taken()))
    with pytest.raises(StoreContention):
        store.sessions.create_with_transcript(FORK, _said(8))
    _assert_sound(tmp_path, "source")


def test_a_copy_does_not_go_on_in_another_session_that_took_its_id(store, tmp_path, between, monkeypatch):
    """An older release's tick removed the rows and their mark but not the claim, and the id was used again."""
    def taken():
        between.clear()
        write, now = raw_holder(store)._execute_write, time.time()
        claim = write(lambda conn: conn.execute("SELECT key, value FROM state_meta WHERE key='create.rows.v1:fork'").fetchone()[:])
        with monkeypatch.context() as later:
            later.setattr(time, "time", lambda: now + stepped_create.CLAIM_S + 1)
            assert store.maintenance.drop_deleted_rows(budget_s=0)
        write(lambda conn: conn.execute("INSERT INTO state_meta(key, value) VALUES(?, ?)", claim))
        store.sessions.create(NewSession(session_id="fork", source="cli"))
        store.messages.append("fork", NewMessage(role="user", content="bittern"))
    between.append(taken)
    with pytest.raises(StoreContention):
        store.sessions.create_with_transcript(FORK, _said(2))
    assert [row.content for row in store.messages.read_transcript("fork")] == ["bittern"]
    assert store.sessions.get("fork").source == "cli"
    _assert_sound(tmp_path, "source", "fork")


def test_an_empty_parent_id_is_refused_as_by_create(store, tmp_path):
    spec = NewSession(session_id="fork", source="cli", parent_session_id="")
    for create in (store.sessions.create, lambda spec: store.sessions.create_with_transcript(spec, _said(2))):
        with pytest.raises(PermanentStoreError):
            create(spec)
    _assert_sound(tmp_path, "source")


def test_an_index_rebuilt_between_two_steps_holds_the_copy(store, tmp_path, between):
    """The trigram index reads through ``sessions``: a rebuild leaves out the rows that have none yet."""
    between.append(lambda: raw_holder(store)._execute_write(lambda conn: conn.execute(
        "INSERT INTO messages_fts_trigram(messages_fts_trigram) VALUES('rebuild')")))
    store.sessions.create_with_transcript(FORK, _said(8))
    _assert_sound(tmp_path, "source", "fork")


def test_a_recovery_of_a_store_with_an_unfinished_copy_leaves_it_out(store, tmp_path, between):
    from persistence.sqlite.admin._recovery import recover_session_database
    (out := tmp_path / "out").mkdir()

    def recover():
        between.clear()
        with closing(sqlite3.connect(tmp_path / "state.db")) as live, closing(sqlite3.connect(tmp_path / "copy.db")) as copy:
            live.backup(copy)
        verified = recover_session_database(tmp_path / "copy.db", out / "state.db")["verification"]
        assert (verified["healthy"], verified["errors"], verified["loss_detected"]) == (True, [], False)
    between.append(recover)
    store.sessions.create_with_transcript(FORK, _said(8))
    _assert_sound(out, "source")
    _assert_sound(tmp_path, "source", "fork")
