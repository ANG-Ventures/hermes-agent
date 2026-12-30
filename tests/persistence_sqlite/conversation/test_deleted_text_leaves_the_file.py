"""The text of a deleted chat is in neither ``state.db`` nor its ``-wal`` after the delete.

SQLite frees a deleted row's pages without clearing them, so the text stayed readable in the file until they were
reused. Single words of it can stay in the full-text index until its segments merge; its sentences do not."""
import sqlite3
from contextlib import closing

import pytest

import session_retention
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.authority.runtime import SessionGone
from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence.sqlite._state.repair import _connect_repair_durable
from persistence.sqlite.admin import _backup
from persistence.sqlite.admin._doctor import _header_mode
from persistence_assembly import open_persistence, open_store_admin, profile_scope
from session_retention import after_sessions_removed, session_gone
from tests.fixtures.storage_holder import raw_holder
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
