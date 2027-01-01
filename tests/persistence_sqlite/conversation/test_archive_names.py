"""Which chats still name an archived file: answered from ``message_archives``, which a store from before it fills in short reads."""
import argparse
import json
import sqlite3
import time
from contextlib import closing, contextmanager

import pytest

import session_retention
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import MESSAGE_ARCHIVE_TRIGGERS
from persistence.sqlite.conversation._store import archive_names
from persistence_assembly import open_persistence, profile_scope
from session_retention import after_sessions_removed, finish_deletes
from tests.fixtures.storage_holder import raw_holder


def _older(store):
    """The store as a release from before the table left it: its messages are there, and nothing says what they name."""
    raw_holder(store)._execute_write(lambda conn: conn.execute("DELETE FROM message_archives"))


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for sid in ("kept", "gone"):
            store.sessions.create(NewSession(sid, "cli"))
        yield store


@pytest.fixture
def one_row_reads(monkeypatch):
    monkeypatch.setattr(archive_names, "READ_S", 0)
    monkeypatch.setattr(session_retention, "CALLER_ARCHIVES_BUDGET_S", 0)


def _say(store, sid, content, **more):
    store.messages.append(sid, NewMessage("tool", content, tool_call_id="c", **more))


def _archive(home, name):
    (path := home / "cache/spillover" / name).parent.mkdir(parents=True, exist_ok=True)
    path.write_text("the heron walked past")
    return path


def _delete(store, home, sid="gone"):
    after_sessions_removed(store, home, store.sessions.delete(sid, media_root=str(home / "media")), reason="delete", primary=sid)


@pytest.fixture
def full_scans(store, tmp_path, monkeypatch):
    """The statements run on a read connection of any handle that go through all of ``messages``."""
    seen, read_ctx = [], StoreHolder._read_ctx

    @contextmanager
    def traced(self, *args, **kwargs):
        with read_ctx(self, *args, **kwargs) as conn:
            conn.set_trace_callback(seen.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)
    monkeypatch.setattr(StoreHolder, "_read_ctx", traced)

    def found():
        with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
            return [sql for sql in seen if "messages" in sql and any(
                plan[3].startswith("SCAN messages") or plan[3] == "SCAN m" for plan in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))]
    return found


def test_a_delete_reads_no_other_chats_messages(store, tmp_path, full_scans):
    own, shared = _archive(tmp_path, "own.txt"), _archive(tmp_path, "shared.txt")
    _say(store, "kept", f"see {shared}")
    _say(store, "gone", f"see {own} and {shared}")
    _delete(store, tmp_path)
    assert finish_deletes(store) and full_scans() == []
    assert not own.exists() and shared.exists() and store.admissions.retired_candidates("spillover") == []


def test_an_older_store_keeps_every_file_until_its_messages_are_read(store, tmp_path, one_row_reads):
    """One message a read: the chat is gone at once, and its file when a later tick has read what the others name."""
    own, shared = _archive(tmp_path, "own.txt"), _archive(tmp_path, "shared.txt")
    _say(store, "kept", f"see {shared}")
    for n in range(20):
        _say(store, "kept", f"the bittern number {n} walked past")
    _say(store, "gone", f"see {own} and {shared}")
    _older(store)
    assert store.messages.archives_named(["own.txt"]) is None
    _delete(store, tmp_path)
    assert raw_holder(store)._read_one("SELECT COUNT(*) FROM messages")[0] == 21 and own.exists()
    ticks = 0
    while own.exists():
        finish_deletes(store, index_budget_s=0)
        ticks += 1
        assert shared.exists() and ticks < 30
    assert ticks > 15 and shared.exists() and store.admissions.retired_candidates("spillover") == []


def test_the_log_can_be_emptied_between_two_reads_of_an_older_store(store, tmp_path, monkeypatch, one_row_reads):
    for n in range(5):
        _say(store, "kept", f"the bittern number {n} walked past")
    _older(store)
    read_down, emptied = archive_names.read_down, []

    def then_empty_the_log(*args):
        rows = read_down(*args)
        with closing(sqlite3.connect(tmp_path / "state.db", timeout=0)) as conn:
            emptied.append(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0)
        return rows
    monkeypatch.setattr(archive_names, "read_down", then_empty_the_log)
    assert store.maintenance.index_archives(budget_s=60) and emptied == [True] * 5


def test_what_an_older_stores_messages_name_is_found_wherever_it_stands(store, tmp_path):
    """Past what the search index holds of a tool's output, in ``api_content``, and in a text that is not UTF-8."""
    _say(store, "kept", "heron " * 5000 + "/x/cache/spillover/late.txt")
    _say(store, "kept", "short", api_content="/x/cache/pruned/sent.json")
    _say(store, "kept", "damaged")
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "UPDATE messages SET content=CAST(x'ff' || CAST(' spillover/damaged.txt' AS BLOB) AS TEXT) WHERE content='damaged'"))
    names = {"late.txt", "cache/pruned/sent.json", "damaged.txt"}
    assert store.messages.archives_named([*names, "other.txt"]) == names  # noted, and not read yet
    _older(store)
    assert store.maintenance.index_archives(budget_s=60)
    assert store.messages.archives_named([*names, "other.txt"]) == names


def test_a_message_that_changes_while_an_older_store_is_read_is_read_again(store, tmp_path, monkeypatch):
    _say(store, "kept", "see spillover/before.txt")
    _older(store)
    read_down = archive_names.read_down

    def then_changed(*args):
        rows = read_down(*args)
        with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:  # any writer, an older release too
            conn.execute("UPDATE messages SET content='see spillover/after.txt'")
            conn.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES('kept', 'tool', 'spillover/new.txt', 1)")
        return rows
    monkeypatch.setattr(archive_names, "read_down", then_changed)
    assert store.maintenance.index_archives(budget_s=60)
    assert store.messages.archives_named(["after.txt", "new.txt"]) == {"after.txt", "new.txt"}


def test_an_edit_during_the_lookup_hides_no_name(store, tmp_path, monkeypatch):
    """The edit takes the name out of the table and leaves a note: one of the two has to be seen, whenever it lands."""
    _say(store, "kept", "see spillover/a.txt")
    assert store.maintenance.index_archives(budget_s=60)
    read_ctx, answers = StoreHolder._read_ctx, []

    def edit():
        with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
            conn.execute("UPDATE messages SET content=content || '.'")

    @contextmanager
    def edited_after(self, *args, **kwargs):
        with read_ctx(self, *args, **kwargs) as conn:
            yield conn
        edit()
    with monkeypatch.context() as patch:
        patch.setattr(StoreHolder, "_read_ctx", edited_after)
        answers.append(store.messages.archives_named(["a.txt"]))
    assert answers == [{"a.txt"}]


def test_a_lookup_gives_up_on_a_long_list_of_unread_messages(store, monkeypatch):
    """A copied chat can leave thousands: the delete does not wait for them, and the file stays."""
    for n in range(50):
        _say(store, "kept", f"see spillover/{n}.txt")
    read = []
    clock = iter(range(100))  # a second for each text
    monkeypatch.setattr(archive_names.time, "monotonic", lambda: next(clock) if read else 0)
    monkeypatch.setattr(archive_names, "_names", lambda texts: read.append(1) or set())
    monkeypatch.setattr(archive_names, "READ_S", 3)
    assert store.messages.archives_named(["other.txt"]) is None and len(read) < 10


def test_a_store_that_lost_the_table_reads_its_messages_again(store, tmp_path):
    _say(store, "kept", "see spillover/x.txt")
    assert store.maintenance.index_archives(budget_s=60)
    raw_holder(store)._execute_write(lambda conn: conn.execute("DROP TABLE message_archives"))
    store.close()
    with open_persistence(profile_scope(home=tmp_path)) as again:
        assert again.messages.archives_named(["x.txt"]) is None
        assert again.maintenance.index_archives(budget_s=60) and again.messages.archives_named(["x.txt"]) == {"x.txt"}


def test_the_images_a_chat_mentions_are_looked_for_in_short_reads(store, monkeypatch, one_row_reads):
    digest = "a" * 64
    _say(store, "kept", f"native-inputs/{digest}/heron.png")
    for n in range(5):
        _say(store, "kept", f"the bittern number {n} walked past")
    reads, read_down = [], archive_names.read_down
    monkeypatch.setattr("persistence.sqlite.authority._admission_media.read_down", lambda *args: reads.append(args[-1]) or read_down(*args))
    paths = [f"/x/native-inputs/{digest}/{name}" for name in ("heron.png", "other.png")]
    assert store.admissions.history_mentions([{"path": path, "sha256": digest} for path in paths]) == (6, {paths[0]})
    assert reads == [6, 5, 4, 3, 2, 1]


@pytest.mark.parametrize("running", [True, False])
def test_a_delete_command_leaves_a_long_chats_rows_to_a_running_gateway(store, tmp_path, monkeypatch, running):
    from hermes_cli import profiles, sessions_cmd
    budgets = []
    monkeypatch.setattr(profiles, "_check_gateway_running", lambda home: home == tmp_path and running)
    monkeypatch.setattr(session_retention, "finish_deletes", lambda _store, **budget: budgets.append(budget["rows_budget_s"]))
    sessions_cmd._clear_search_index(store)
    assert budgets == [2.0 if running else float("inf")]


def _before_the_table(store, tmp_path):
    """What an older release leaves of a delete that died: the file is noted, the rows are gone, and there is no table."""
    own, shared = _archive(tmp_path, "own.txt"), _archive(tmp_path, "shared.txt")
    _say(store, "kept", f"see {shared}")
    for n in range(20):
        _say(store, "kept", f"the bittern number {n} walked past")

    def old_shape(conn):
        conn.execute("DROP TABLE message_archives")
        for name in MESSAGE_ARCHIVE_TRIGGERS:
            conn.execute(f"DROP TRIGGER {name}")
        conn.executemany("INSERT INTO state_meta(key, value) VALUES(?, ?)",
                         [(f"gateway.spillover.retired.v1.{name}", json.dumps(name)) for name in ("own.txt", "shared.txt")])
    raw_holder(store)._execute_write(old_shape)
    store.close()
    return own, shared


@pytest.mark.parametrize("entry", ["delete", "optimize", "tick"])
def test_files_an_older_release_noted_are_found_and_removed(store, tmp_path, monkeypatch, capsys, entry):
    """Each entry reads on for its budget and says what is left; no call waits for the whole reading."""
    from hermes_cli import profiles, sessions_cmd
    own, shared = _before_the_table(store, tmp_path)
    monkeypatch.setattr(archive_names, "READ_S", 0)
    monkeypatch.setattr(session_retention, "CALLER_ARCHIVES_BUDGET_S", 0)
    monkeypatch.setattr(profiles, "_check_gateway_running", lambda home: False)
    for name in ("_INDEX_BUDGET_S", "_ARCHIVES_BUDGET_S"):
        monkeypatch.setattr(sessions_cmd, name, 0)
    with open_persistence(profile_scope(home=tmp_path)) as again:
        run = {"delete": lambda: sessions_cmd._clear_search_index(again),
               "optimize": lambda: sessions_cmd._cmd_optimize(argparse.Namespace(), persistence=again),
               "tick": lambda: finish_deletes(again, index_budget_s=0)}[entry]
        run()
        said = capsys.readouterr().out
        assert own.exists() and (entry == "tick" or "2 file(s) of saved tool output" in said and "run: hermes sessions optimize" in said)
        calls = 1
        while own.exists():
            run()
            calls += 1
            assert calls < 40
        assert calls > 5 and shared.exists() and again.admissions.retired_candidates("spillover") == []
        capsys.readouterr()
        run()
        assert "saved tool output" not in capsys.readouterr().out


@pytest.mark.parametrize("how", ["edit_before_its_page", "edit_after_its_page", "copy"])
def test_a_chat_that_comes_to_name_a_file_between_two_pages_keeps_it(store, tmp_path, monkeypatch, one_row_reads, how):
    own = _archive(tmp_path, "own.txt")
    for n in range(20):
        _say(store, "kept", f"the bittern number {n} walked past")
    _say(store, "gone", f"see {own}")
    _older(store)
    _delete(store, tmp_path)  # has read the newest messages
    read_down, pages = archive_names.read_down, []

    def then_named(*args):
        found = read_down(*args)
        pages.append(args[-1])
        if len(pages) == 5:  # the pages go down from the newest message
            if how == "copy":
                store.sessions.create_with_transcript(NewSession("branch", "cli"), [NewMessage("user", f"see {own}")])
            else:
                with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
                    target = args[-1] - 3 if how == "edit_before_its_page" else args[-1] + 1
                    assert conn.execute("UPDATE messages SET content=? WHERE id=?", (f"see {own}", target)).rowcount == 1
        return found
    monkeypatch.setattr(archive_names, "read_down", then_named)
    while store.admissions.retired_candidates("spillover"):
        finish_deletes(store, index_budget_s=0)
        assert len(pages) < 40
    assert len(pages) > 10 and own.exists() and store.messages.archives_named(["own.txt"]) == {"own.txt"}


@pytest.mark.parametrize("sweep", [False, True])
def test_a_file_named_after_the_lookup_is_not_removed(store, tmp_path, monkeypatch, sweep):
    """The lookup for all files has answered; the one for this file, right before it goes, sees the new message."""
    from tools import results
    own = _archive(tmp_path, "own.txt")
    _say(store, "gone", f"see {own}")
    lookup, asked = results.referenced_spillover_names, []

    def then_named(*args):
        found = lookup(*args)
        if not asked:
            _say(store, "kept", f"see {own}")
        asked.append(args)
        return found
    monkeypatch.setattr(results, "referenced_spillover_names", then_named)
    if sweep:
        raw_holder(store)._execute_write(lambda conn: conn.execute("DELETE FROM messages"))
        assert results._sweep_archive_dir(own.parent, time.time() + 60) == 0
    else:
        _delete(store, tmp_path)
    assert asked and own.exists()


def test_a_deletes_first_write_does_not_read_every_session(store, tmp_path):
    """Its subagents go with it, found by the marker alone or by the parent."""
    holder, seen = raw_holder(store), []
    holder._execute_write(lambda conn: conn.executemany(
        "INSERT INTO sessions(id, source, started_at, parent_session_id, model_config) VALUES(?, 'subagent', 1, ?, ?)",
        [("by-marker", None, '{"_delegate_from": "gone"}'), ("by-parent", "gone", '{"_delegate_from": "by-marker"}'), ("damaged", None, "{")]))
    holder._conn.set_trace_callback(seen.append)
    removed = store.sessions.delete("gone", media_root=str(tmp_path / "media"))
    holder._conn.set_trace_callback(None)
    assert set(removed) == {"gone", "by-marker", "by-parent"}
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        plans = [plan[3] for sql in seen if sql.startswith("SELECT id FROM sessions") for plan in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    assert plans and not [plan for plan in plans if plan.startswith("SCAN sessions")]
