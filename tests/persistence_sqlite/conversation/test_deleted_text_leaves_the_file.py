"""The text of a deleted chat is in neither ``state.db`` nor its ``-wal`` after the delete.

SQLite frees a deleted row's pages without clearing them, so the text stayed readable in the file until they were
reused. Its words leave the full-text index later, on the gateway's tick (``housekeeping/test_index_scrub.py``)."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import session_retention
import sqlite_support
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.authority.runtime import SessionGone
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence.sqlite._state.repair import _connect_repair_durable
from persistence.sqlite.admin import _backup
from persistence.sqlite.admin._doctor import _header_mode
from persistence.sqlite.housekeeping import maintenance
from persistence_assembly import open_persistence, open_store_admin, profile_scope
from session_retention import after_sessions_removed, session_gone
from tests.fixtures.storage_holder import raw_holder
from tui_gateway import server
from hermes_cli import sqlite_safe_read
from hermes_cli.backup_restore import _restore_db_pages

SAID = "the heron walked past the lighthouse"
KEPT = "a bittern stayed"
#: One row inside a page, one over a few pages, one over many: the text of the last two is on overflow pages.
REPEATS = (1, 40, 600)


def _said(text):
    return [NewMessage(role="user", content=" ".join(f"{turn}.{i} {text}" for i in range(REPEATS[turn % 3])))
            for turn in range(30)]


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for session_id, text in (("kept", KEPT), ("gone", SAID), ("gone too", SAID)):
            store.sessions.create(NewSession(session_id=session_id, source="cli"))
            for message in _said(text):
                store.messages.append(session_id, message)
        # Pages an ordinary write freed before the delete.
        store.messages.replace_transcript("gone", _said(SAID)[:9], ReplaceMode.DESTRUCTIVE)
        yield store


def _copies(store, tmp_path, text):
    raw_holder(store)._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return sum(path.read_bytes().count(text.encode()) for path in tmp_path.glob("state.db*"))


@pytest.mark.parametrize("delete", [
    lambda sessions, ids, **where: [sessions.delete(session_id, **where) for session_id in ids],
    lambda sessions, ids, **where: sessions.delete_many(ids, **where),
], ids=["one by one", "bulk"])
def test_a_deleted_chats_sentences_are_not_in_the_files(store, tmp_path, delete):
    kept = _copies(store, tmp_path, KEPT)
    assert _copies(store, tmp_path, SAID) > 0 and kept > 0
    delete(store.sessions, ["gone", "gone too"], media_root=str(tmp_path / "media"))
    assert store.maintenance.drop_deleted_rows(budget_s=600)
    assert _copies(store, tmp_path, SAID) == 0
    assert _copies(store, tmp_path, KEPT) == kept


def _held(tmp_path, text):
    return [path.name for path in tmp_path.glob("state.db*") if text.encode() in path.read_bytes()]


def test_a_users_delete_empties_the_wal_itself(store, tmp_path):
    assert "state.db-wal" in _held(tmp_path, SAID)
    removed = store.sessions.delete_many(["gone", "gone too"], media_root=str(tmp_path / "media")).removed_ids
    after_sessions_removed(store, tmp_path, removed, reason="delete")
    assert _held(tmp_path, SAID) == [] and _held(tmp_path, KEPT)
    assert not store.maintenance.scrub_due()


@pytest.mark.parametrize("reason", ["delete", "prune"])
def test_the_dashboards_delete_empties_the_wal_and_a_prune_does_not_ask_for_it(store, tmp_path, reason):
    """``session.mutate`` owes its cleanup through ``session_gone``."""
    removed = store.sessions.delete_many(["gone", "gone too"], media_root=str(tmp_path / "media")).removed_ids
    assert "state.db-wal" in _held(tmp_path, SAID)
    session_gone(store, SessionGone(removed, reason))
    assert (_held(tmp_path, SAID) == []) is (reason == "delete")


@pytest.mark.parametrize("cleanup", ["never ran", "died before the log was emptied"])
def test_a_delete_whose_process_died_is_finished_by_the_gateways_tick(store, tmp_path, monkeypatch, cleanup):
    removed = store.sessions.delete_many(["gone", "gone too"], media_root=str(tmp_path / "media")).removed_ids
    if cleanup != "never ran":
        with monkeypatch.context() as killed:
            killed.setattr(session_retention, "_scrub_wal", lambda store, **kwargs: None)
            after_sessions_removed(store, tmp_path, removed, reason="delete")
    assert "state.db-wal" in _held(tmp_path, SAID)
    housekeeping_settled_results()
    assert _held(tmp_path, SAID) == [] and not store.maintenance.scrub_due()


def test_the_repair_connection_zeroes_what_it_frees(store, tmp_path):
    with closing(_connect_repair_durable(tmp_path / "state.db")) as conn:
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1


@pytest.mark.parametrize("write", [
    lambda live, copy: _backup._restore_db_pages(copy, live),
    lambda live, copy: _restore_db_pages(copy, live),
    lambda live, copy: open_store_admin(live, read_only=False).set_journal_mode("delete" if _header_mode(live) == "wal" else "wal"),
], ids=["restore", "snapshot restore", "journal mode"])
def test_a_writer_outside_the_store_zeroes_what_it_frees_too(tmp_path, monkeypatch, write):
    live, copy, ran = tmp_path / "state.db", tmp_path / "copy.db", []
    with open_persistence(profile_scope(home=tmp_path), eager=True):
        pass
    with closing(sqlite3.connect(live)) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    connect = sqlite_safe_read.connect_tracked

    def traced(path, **kwargs):
        conn = connect(path, **kwargs)
        if "mode=ro" not in str(path):
            conn.set_trace_callback(ran.append)
        return conn
    monkeypatch.setattr(sqlite_safe_read, "connect_tracked", traced)
    assert write(live, copy)
    assert ran[0] == "PRAGMA secure_delete=ON"


def test_a_delete_during_the_scrub_of_another_stays_due(store, tmp_path, monkeypatch):
    """Its text can have reached the ``-wal`` after the checkpoint that answers the first."""
    checkpoint = maintenance.truncating_checkpoint

    def then_another_delete(conn, db_path):
        done = checkpoint(conn, db_path)
        store.sessions.delete("gone too", media_root=str(tmp_path / "media"))
        return done
    store.sessions.delete("gone", media_root=str(tmp_path / "media"))
    with monkeypatch.context() as raced:
        raced.setattr(maintenance, "truncating_checkpoint", then_another_delete)
        assert store.maintenance.scrub_wal()
    assert store.maintenance.scrub_due()
    assert store.maintenance.scrub_wal() and not store.maintenance.scrub_due()


def test_a_damaged_wal_is_not_brought_into_the_store(store, tmp_path):
    """A handle that never read the damage would copy it over the main file."""
    store.sessions.delete("gone", media_root=str(tmp_path / "media"))
    wal = tmp_path / "state.db-wal"
    good, before = wal.read_bytes(), (tmp_path / "state.db").read_bytes()
    with open(wal, "r+b") as fh:
        fh.write(b"\0" * 32)
    try:
        assert not store.maintenance.scrub_wal() and store.maintenance.scrub_due()
        assert (tmp_path / "state.db").read_bytes() == before and wal.stat().st_size == len(good)
    finally:
        with open(wal, "r+b") as fh:
            fh.write(good[:32])
    assert store.maintenance.scrub_wal() and not store.maintenance.scrub_due()


def test_no_truncating_checkpoint_on_a_sqlite_with_the_wal_reset_bug(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / "any.db", isolation_level=None)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE said (text)")
        size = (tmp_path / "any.db-wal").stat().st_size
        assert size
        with monkeypatch.context() as old:
            old.setattr(sqlite_support, "is_sqlite_wal_reset_vulnerable", lambda: True)
            assert not sqlite_support.empty_wal(conn, wait_ms=0)
            assert (tmp_path / "any.db-wal").stat().st_size == size
        assert sqlite_support.empty_wal(conn, wait_ms=0) and not (tmp_path / "any.db-wal").stat().st_size


@pytest.mark.parametrize("gone", ["hook", "session.mutate"])
def test_a_deleted_chats_delegation_snapshots_go_too(store, tmp_path, monkeypatch, gone):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for session_id in ("one", "other"):
        store.sessions.create(NewSession(session_id=session_id, source="tui"))
        saved = server._methods["spawn_tree.save"](1, {"session_id": session_id, "subagents": [{"goal": SAID}]})
        assert "error" not in saved
    removed = store.sessions.delete("one", media_root=str(tmp_path / "media"))
    if gone == "hook":
        after_sessions_removed(store, tmp_path, removed, reason="delete")
    else:
        session_gone(store, SessionGone(removed, "delete"))
    assert [path.name for path in (tmp_path / "spawn-trees").iterdir()] == ["other"]


def test_a_chat_that_shares_the_folder_of_a_deleted_one_keeps_its_snapshots(store, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for finished_at, (session_id, goal) in enumerate((("chat.one", KEPT), ("chat_one", SAID)), start=1):
        store.sessions.create(NewSession(session_id=session_id, source="tui"))
        server._methods["spawn_tree.save"](1, {"session_id": session_id, "label": goal, "finished_at": finished_at,
                                               "subagents": [{"goal": goal}]})
    after_sessions_removed(store, tmp_path, store.sessions.delete("chat_one", media_root=str(tmp_path / "media")), reason="delete")
    listed = server._methods["spawn_tree.list"](1, {"session_id": "chat.one"})["result"]["entries"]
    assert [entry["session_id"] for entry in listed] == ["chat.one"]
    assert not any(SAID in path.read_text() for path in (tmp_path / "spawn-trees" / "chat_one").iterdir())


def test_a_snapshot_folder_that_leads_to_another_profile_is_left_alone(store, tmp_path, caplog):
    """The same chat id can be in both profiles."""
    theirs = tmp_path / "profiles" / "b" / "spawn-trees"
    (theirs / "one").mkdir(parents=True)
    (theirs / "one" / "1.json").write_text(json.dumps({"session_id": "one", "subagents": [{"goal": KEPT}]}))
    (tmp_path / "spawn-trees").symlink_to(theirs)
    store.sessions.create(NewSession(session_id="one", source="tui"))
    after_sessions_removed(store, tmp_path, store.sessions.delete("one", media_root=str(tmp_path / "media")), reason="delete")
    assert [path.name for path in (theirs / "one").iterdir()] == ["1.json"]
    assert "behind a symbolic link" in caplog.text


def test_a_home_that_is_itself_a_symlink_loses_the_snapshots_too(store, tmp_path, monkeypatch):
    """The link leads to the profile's own folder, and nowhere else."""
    home = tmp_path.with_name(tmp_path.name + "-link")
    home.symlink_to(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    store.sessions.create(NewSession(session_id="one", source="tui"))
    assert "error" not in server._methods["spawn_tree.save"](1, {"session_id": "one", "subagents": [{"goal": SAID}]})
    after_sessions_removed(store, home, store.sessions.delete("one", media_root=str(tmp_path / "media")), reason="delete")
    assert not (tmp_path / "spawn-trees" / "one").exists()


def test_the_list_names_every_snapshot_left_after_a_delete_in_a_shared_folder(store, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    save, listing = server._methods["spawn_tree.save"], server._methods["spawn_tree.list"]

    def saved(session_id, finished_at):
        assert "error" not in save(1, {"session_id": session_id, "finished_at": finished_at, "subagents": [{"goal": "x"}]})
    store.sessions.create(NewSession(session_id="a_b", source="tui"))
    for finished_at, session_id in enumerate(("a.b", "a_b", "a.b"), start=1):
        saved(session_id, finished_at)
    after_sessions_removed(store, tmp_path, store.sessions.delete("a_b", media_root=str(tmp_path / "media")), reason="delete")
    saved("a.b", 4)
    entries = listing(1, {"session_id": "a.b"})["result"]["entries"]
    assert [(entry["session_id"], entry["finished_at"], entry["count"]) for entry in entries] == [
        ("a.b", 4, 1), ("a.b", 3, 1), ("a.b", 1, 1)]


@pytest.mark.parametrize("other", ["half written", "saved during the cleanup", "behind a symlink"])
def test_only_a_snapshot_that_names_the_deleted_chat_goes(store, tmp_path, monkeypatch, other):
    store.sessions.create(NewSession(session_id="chat_one", source="tui"))
    folder, elsewhere = tmp_path / "spawn-trees" / "chat_one", tmp_path / "elsewhere"
    (elsewhere if other == "behind a symlink" else folder).mkdir(parents=True)
    if other == "behind a symlink":
        folder.parent.mkdir()
        folder.symlink_to(elsewhere)
    (folder / "1.json").write_text(json.dumps({"session_id": "chat_one", "subagents": [{"goal": SAID}]}))
    kept = folder / ("1.json" if other == "behind a symlink" else "2.json")
    if other == "half written":
        kept.write_text('{"session_id": "chat.o')
    elif other == "saved during the cleanup":
        unlink = Path.unlink

        def then_a_save(path, missing_ok=False):
            unlink(path, missing_ok=missing_ok)
            if path.name == "_index.jsonl":
                kept.write_text(json.dumps({"session_id": "chat.one"}))
        monkeypatch.setattr(Path, "unlink", then_a_save)
    after_sessions_removed(store, tmp_path, store.sessions.delete("chat_one", media_root=str(tmp_path / "media")), reason="delete")
    assert [path.name for path in folder.iterdir()] == [kept.name]
