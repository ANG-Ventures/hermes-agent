"""Which chats still name a retained image: answered from ``message_inputs``, which a store from before it fills in short reads."""
import argparse
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager

import pytest

import session_retention
from gateway.session_ingress_media import native_inputs_root
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import archive_names, input_names
from persistence_assembly import open_persistence, profile_scope
from session_retention import after_sessions_removed, finish_deletes
from tests.fixtures.storage_holder import raw_holder


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def store(home):
    with open_persistence(profile_scope(home=home)) as store:
        for sid in ("kept", "gone"):
            store.sessions.create(NewSession(sid, "cli"))
        yield store


@pytest.fixture
def one_row_reads(monkeypatch):
    monkeypatch.setattr(archive_names, "READ_S", 0)
    monkeypatch.setattr(session_retention, "CALLER_ARCHIVES_BUDGET_S", 0)


def _image(name):
    data = name.encode()
    path = native_inputs_root() / hashlib.sha256(data).hexdigest() / f"{name} 1.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    return path


def _ref(path):
    return {"path": str(path), "sha256": path.parent.name, "size": 1}


def _say(store, sid, content):
    return store.messages.append(sid, NewMessage("user", content))


def _write(home, sql, params=()):
    """As any other process does, an older release too."""
    with closing(sqlite3.connect(home / "state.db")) as conn, conn:
        return conn.execute(sql, params).rowcount


def _older(home):
    """The store as the release with ``message_archives`` alone left it."""
    _write(home, "DELETE FROM message_inputs")


def _delete(store, home, *images):
    store.admissions.record_retired_media([_ref(path) for path in images])  # as its admissions' end does
    after_sessions_removed(store, home, store.sessions.delete("gone", media_root=str(native_inputs_root())), reason="delete", primary="gone")


def _mentioned(store, *paths):
    found = store.admissions.history_mentions([_ref(path) for path in paths])
    return None if found is None else found[1]


def test_a_delete_reads_no_other_chats_messages(store, home, monkeypatch):
    own, shared = _image("own"), _image("shared")
    _say(store, "kept", f"It is saved at: {shared}")
    _say(store, "gone", f"It is saved at: {own} and {shared}")
    assert store.maintenance.index_archives(budget_s=60)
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
    _delete(store, home, own, shared)
    assert not own.exists() and shared.exists()
    with closing(sqlite3.connect(home / "state.db")) as conn:
        plans = [(plan[3], sql) for sql in seen if "messages" in sql for plan in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    assert any("message_inputs" in sql for _plan, sql in plans)
    whole = ("SCAN messages", "SCAN m ", "SEARCH messages USING INTEGER PRIMARY KEY (rowid<?)")
    assert [sql for plan, sql in plans if f"{plan} ".startswith(whole)] == []


def test_a_store_without_the_names_keeps_every_image_until_its_messages_are_read(store, home, one_row_reads):
    """Its archives are known. One message a read: the chat is gone at once, and its image in a later tick."""
    own, shared = _image("own"), _image("shared")
    _say(store, "kept", f"It is saved at: {shared}")
    for n in range(20):
        _say(store, "kept", f"the bittern number {n} walked past")
    _say(store, "gone", f"It is saved at: {own} and {shared}")
    _older(home)
    assert _mentioned(store, own) is None and store.messages.archives_named(["x.txt"]) == frozenset()
    _delete(store, home, own, shared)
    assert raw_holder(store)._read_one("SELECT COUNT(*) FROM messages")[0] == 21 and own.exists()
    assert session_retention.waiting_archives(store) == 2
    ticks = 0
    while own.exists():
        finish_deletes(store, index_budget_s=0)
        ticks += 1
        assert shared.exists() and ticks < 30
    assert ticks > 5 and shared.exists() and session_retention.waiting_archives(store) == 0
    assert [ref["path"] for _key, ref in store.admissions.retired_candidates("media")] == [str(shared)]


def test_optimize_reads_on_and_says_how_many_images_wait(store, home, monkeypatch, capsys, one_row_reads):
    from hermes_cli import sessions_cmd
    own = _image("own")
    for n in range(10):
        _say(store, "kept", f"the bittern number {n} walked past")
    store.admissions.record_retired_media([_ref(own)])
    _older(home)
    monkeypatch.setattr(sessions_cmd, "_ARCHIVES_BUDGET_S", 0)
    runs = []
    while own.exists():
        sessions_cmd._cmd_optimize(argparse.Namespace(), persistence=store)
        runs.append("1 file(s) of saved tool output or media" in capsys.readouterr().out)
        assert len(runs) < 20
    assert len(runs) > 2 and runs == [True] * (len(runs) - 1) + [False]


@pytest.mark.parametrize("read", [True, False])
def test_every_spelling_of_a_mention_is_found(store, home, read):
    """Read into the table, or by the lookup itself above what the table covers."""
    images = [_image(name) for name in ("slash", "windows", "escaped", "parts", "damaged", "bare", "after hex")]
    slash, windows, escaped, parts, damaged, bare, after_hex = (f"{path.parent.name}/{path.name}" for path in images)
    _say(store, "kept", "heron " * 20_000 + f"/root/.hermes/cache/documents/native-inputs/{slash}")
    _say(store, "kept", "C:\\native-inputs\\" + windows.replace("/", "\\"))
    _say(store, "kept", json.dumps({"path": "C:\\native-inputs\\" + escaped.replace("/", "\\")}))
    _say(store, "kept", [{"type": "text", "text": f"at {parts}"}])  # stored behind a NUL
    _say(store, "kept", "damaged")
    _write(home, "UPDATE messages SET content=CAST(x'ff' || CAST(? AS BLOB) AS TEXT) WHERE content='damaged'", (damaged,))
    _say(store, "kept", f"notes {bare}")
    _say(store, "kept", "0123456789abcdef" * 5 + after_hex)
    if read:
        assert store.maintenance.index_archives(budget_s=60)
    other_name = images[0].with_name("other.png")
    assert _mentioned(store, *images, other_name) == {str(path) for path in images}


def test_a_changed_removed_or_late_message_is_followed_whoever_writes_it(store, home):
    """Also when a release that knows only ``message_archives`` takes back its own notes and names."""
    first, second, third = (_image(name) for name in ("first", "second", "third"))
    row = _say(store, "kept", f"see {first}, spillover/x.txt")
    _say(store, "kept", "the newest")
    assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, first, second) == {str(first)}
    _write(home, "UPDATE messages SET content=? WHERE id=?", (f"see {second}, spillover/y.txt", int(row)))
    _write(home, "DELETE FROM message_archives WHERE name=''")
    assert _mentioned(store, first, second) == {str(second)}
    assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, first, second) == {str(second)}
    _write(home, "DELETE FROM messages WHERE id=?", (int(row),))
    assert _mentioned(store, first, second) == set()
    _write(home, "INSERT INTO messages(id, session_id, role, content, timestamp) VALUES(?, 'kept', 'user', ?, 1)", (int(row), str(third)))
    assert _mentioned(store, third) == {str(third)}


@pytest.mark.parametrize("how", ["edit_before_its_page", "edit_after_its_page", "copy"])
def test_a_chat_that_comes_to_name_an_image_between_two_pages_keeps_it(store, home, monkeypatch, one_row_reads, how):
    own = _image("own")
    for n in range(20):
        _say(store, "kept", f"the bittern number {n} walked past")
    _say(store, "gone", f"see {own}")
    _older(home)
    _delete(store, home, own)
    page, pages = input_names._page, []

    def then_named(holder, which, bound):
        found = page(holder, which, bound)
        pages.append(bound)
        if len(pages) == 5:  # the pages go down from the newest message
            if how == "copy":
                store.sessions.create_with_transcript(NewSession("branch", "cli"), [NewMessage("user", f"see {own}")])
            else:
                target = bound - 3 if how == "edit_before_its_page" else bound + 1
                assert _write(home, "UPDATE messages SET content=? WHERE id=?", (f"see {own}", target)) == 1
        return found
    monkeypatch.setattr(input_names, "_page", then_named)
    for _ in range(40):
        finish_deletes(store, index_budget_s=0)
    assert len(pages) > 10 and _mentioned(store, own) == {str(own)} and own.exists()


def test_an_image_named_after_the_lookup_is_not_removed(store, home, monkeypatch):
    """An older message is edited once the lookup for all files has answered: the one right before the file goes sees it."""
    own = _image("own")
    row = _say(store, "kept", "the bittern walked past")
    _say(store, "gone", f"see {own}")
    repository = type(store.admissions)
    unheld = repository.unheld_media

    def then_named(self, *args, **kwargs):
        found = unheld(self, *args, **kwargs)
        assert [ref["path"] for ref in found.candidates] == [str(own)]
        _write(home, "UPDATE messages SET content=? WHERE id=?", (f"see {own}", int(row)))
        return found
    monkeypatch.setattr(repository, "unheld_media", then_named)
    _delete(store, home, own)
    assert own.exists()


def test_the_log_can_be_emptied_between_two_reads(store, home, monkeypatch, one_row_reads):
    for n in range(5):
        _say(store, "kept", f"the bittern number {n} walked past")
    _older(home)
    page, emptied = input_names._page, []

    def then_empty_the_log(*args):
        found = page(*args)
        with closing(sqlite3.connect(home / "state.db", timeout=0)) as conn:
            emptied.append(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0)
        return found
    monkeypatch.setattr(input_names, "_page", then_empty_the_log)
    assert store.maintenance.index_archives(budget_s=60) and emptied == [True] * 5


def test_a_lookup_gives_up_on_many_unread_messages(store, monkeypatch):
    own = _image("own")
    for n in range(50):
        _say(store, "kept", f"the bittern number {n} walked past")
    read, clock = [], iter(range(100))  # a second for each text
    monkeypatch.setattr(input_names.time, "monotonic", lambda: next(clock) if read else 0)
    monkeypatch.setattr(input_names, "_digests", lambda text: read.append(1) or set())
    monkeypatch.setattr(archive_names, "READ_S", 3)
    assert _mentioned(store, own) is None and len(read) < 10


@pytest.mark.parametrize("ids", [(3,), (4, 5), (5,)], ids=["gap", "again in order", "newest again"])
def test_a_message_that_gets_a_removed_id_is_read(store, home, ids):
    """Below the end of what is read, and the newest there is when it comes."""
    own = _image("own")
    for n in range(5):
        _say(store, "kept", f"the bittern number {n} walked past")
    assert store.maintenance.index_archives(budget_s=60)
    _write(home, "DELETE FROM messages WHERE id>=?", (ids[0] if len(ids) > 1 else 3,))
    for message_id in ids:
        _write(home, "INSERT INTO messages(id, session_id, role, content, timestamp) VALUES(?, 'kept', 'user', ?, 1)",
               (message_id, f"see {own}" if message_id == ids[0] else "the heron"))
    assert _mentioned(store, own) == {str(own)}
    assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, own) == {str(own)}


@pytest.mark.parametrize("counted", [False, True], ids=["no count", "a count that stands still"])
def test_a_store_from_before_autoincrement_gives_its_newest_id_out_again(home, counted):
    own = _image("own")
    with closing(sqlite3.connect(home / "state.db")) as conn, conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT, "
                     "timestamp REAL NOT NULL, tool_name TEXT, tool_calls TEXT, tool_call_id TEXT)")
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession("kept", "cli"))
        if counted:
            _write(home, "INSERT INTO sqlite_sequence(name, seq) VALUES('messages', 1)")
        for n in range(3):
            last = int(_say(store, "kept", f"the bittern number {n} walked past"))
        assert store.maintenance.index_archives(budget_s=60)
        _write(home, "DELETE FROM messages WHERE id=?", (last,))
        assert int(_say(store, "kept", f"see {own}")) == last
        assert _mentioned(store, own) == {str(own)}
        assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, own) == {str(own)}


def test_a_lookup_takes_both_ends_of_what_is_read_at_once(store, home, monkeypatch):
    """A second reader, which began before the first was through, writes its first page while a lookup is under way."""
    own = _image("own")
    _say(store, "kept", "the bittern walked past")
    assert store.maintenance.index_archives(budget_s=60)
    row = int(_say(store, "kept", f"see {own}"))
    _say(store, "kept", "the newest")
    so_far, sql, done = input_names._read_so_far, input_names._NAMED_SQL, []

    def first_page_of_another():
        if not done:
            done.append(True)
            _write(home, "UPDATE message_inputs SET message_id=CASE name WHEN '*' THEN ? ELSE ? END WHERE name IN ('*', '^')",
                   (-row, -(row + 1)))

    def then_written(conn):
        found = so_far(conn)
        first_page_of_another()
        return found

    class Lookup:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, text, *params):
            if text == sql:
                first_page_of_another()
            return self.conn.execute(text, *params)
    named = input_names.inputs_named
    monkeypatch.setattr(input_names, "_read_so_far", then_written)
    monkeypatch.setattr("persistence.sqlite.authority._admission_media.inputs_named", lambda conn, asked: named(Lookup(conn), asked))
    assert _mentioned(store, own) is None and done
    assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, own) == {str(own)}


@pytest.mark.parametrize("marker", ["*", "^"])
def test_a_store_with_one_of_its_two_markers_does_not_know(store, home, marker):
    own = _image("own")
    _write(home, "DELETE FROM message_inputs WHERE name=?", (marker,))
    _say(store, "kept", f"see {own}")
    assert _mentioned(store, own) is None
    assert store.maintenance.index_archives(budget_s=60) and _mentioned(store, own) == {str(own)}


def test_the_tick_removes_the_waiting_images_of_a_profile_that_is_not_bound(home, monkeypatch, one_row_reads):
    """The gateway's tick goes over the stores of all its profiles under the launch profile."""
    profile = home / "profiles" / "heron"
    profile.mkdir(parents=True)
    with monkeypatch.context() as bound:
        bound.setenv("HERMES_HOME", str(profile))
        own = _image("own")
    assert profile in own.parents
    with open_persistence(profile_scope(home=profile)) as store:
        store.sessions.create(NewSession("kept", "cli"))
        for n in range(3):
            _say(store, "kept", f"the bittern number {n} walked past")
        store.admissions.record_retired_media([_ref(own)])
        _older(profile)
        for _ in range(10):
            finish_deletes(store, index_budget_s=0)
    assert not own.exists()
