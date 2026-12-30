"""The three ``StoreAdmin`` verbs an import, a snapshot restore and the update guard use on a home with session files
(card t_e0bc2d9b, design step 3 of t_8dae51a1): which sessions a ``state.db`` names, set the files of a replaced
registry aside, and whether a file is a session's own by its own word."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

import persistence_assembly
from persistence.core.errors import CopyNotWhole
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def lab():
    """``(home, door)`` of a prepared profile holding the sessions ``one`` and ``two``, closed."""
    home = profile_home("aside")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    scope = persistence_assembly.profile_scope(home=home)
    with persistence_assembly.open_persistence(scope) as store:
        for session_id in ("one", "two"):
            seed_session(store, session_id, "telegram")
            seed_messages(store, session_id, {"role": "user", "content": f"{session_id} before the heat"})
    door = persistence_assembly.open_profile_repair(scope, read_only=False)
    door.prepare_session_files()
    yield home, door
    persistence_assembly.close_all_stores()


def _file_admin(path, *, read_only=True):
    return persistence_assembly.open_store_admin(path, read_only=read_only, provider="sqlite")


def _sides(path) -> list[str]:
    return sorted(side for side in ("-wal", "-shm") if path.with_name(path.name + side).exists())


def test_the_registry_of_a_copy_is_read_and_nothing_is_left_beside_it_and_a_live_stores_sides_stay(lab, tmp_path):
    home, door = lab
    door.heat_session("one")
    persistence_assembly.close_all_stores()
    copy = tmp_path / "copy" / "state.db"
    copy.parent.mkdir()
    assert _file_admin(home / "state.db").backup_to(copy)
    assert _file_admin(copy).sessions_named_in_files() == ["one"] and _sides(copy) == []
    for side in ("-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)
    assert _file_admin(home / "state.db").sessions_named_in_files(live=True) == ["one"]
    assert _sides(home / "state.db") == ["-shm", "-wal"]


def test_a_registry_that_cannot_be_read_is_an_error_and_a_store_without_the_column_names_none(lab, tmp_path):
    home, door = lab
    door.heat_session("one")
    persistence_assembly.close_all_stores()
    plain = tmp_path / "plain.db"
    with closing(sqlite3.connect(plain)) as conn:
        conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        conn.commit()
    assert _file_admin(plain).sessions_named_in_files() == []
    damaged = tmp_path / "damaged" / "state.db"
    damaged.parent.mkdir()
    assert _file_admin(home / "state.db").backup_to(damaged)
    with closing(sqlite3.connect(damaged)) as conn:
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'sessions'").fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    with damaged.open("r+b") as stream:
        stream.seek((page - 1) * size)
        stream.write(b"\xff" * size)
    with pytest.raises(CopyNotWhole) as refused:
        _file_admin(damaged).sessions_named_in_files()
    assert refused.value.reason == "registry"


def test_the_files_of_a_replaced_registry_are_set_aside_with_every_turn_and_the_rest_are_named(lab):
    home, door = lab
    door.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('one', 'user', 'only in the file', 9.0, 'u1')")
        conn.commit()
    persistence_assembly.close_all_stores()

    done = _file_admin(home / "state.db").set_session_files_aside(["one", "two", "../not a name"])
    assert [session_id for session_id, _why in done.left] == ["../not a name"]
    (kept,) = done.moved
    assert kept.parent == home / "sessions" / ".trash" and kept.name.endswith(".replaced")
    assert not session_file.path_for(home, "one").exists() and _sides(kept) == []
    with closing(sqlite3.connect(kept)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")] == [
            "one before the heat", "only in the file"]
    # The registry is not this verb's: it still names the file, as the caller's replaced store did.
    assert door.sessions_in_files() == ["one"]


def test_a_file_whose_place_leads_out_of_the_home_is_not_set_aside(lab, tmp_path):
    """Prism 7e2c89126ea4: a shard folder that is a link leads to another home's file; it is named and left."""
    home, door = lab
    door.heat_session("one")
    persistence_assembly.close_all_stores()
    shard = session_file.path_for(home, "one").parent
    shard.rename(tmp_path / "elsewhere")
    shard.symlink_to(tmp_path / "elsewhere")

    done = _file_admin(home / "state.db").set_session_files_aside(["one"])
    assert done.moved == () and [session_id for session_id, _why in done.left] == ["one"]
    assert (tmp_path / "elsewhere" / "one.db").exists()


def test_a_file_is_a_sessions_own_by_its_own_word_not_by_its_place(lab):
    home, door = lab
    door.heat_session("one")
    persistence_assembly.close_all_stores()
    theirs = session_file.path_for(home, "two")
    with closing(sqlite3.connect(theirs)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    assert _file_admin(session_file.path_for(home, "one")).is_session_file() is True
    assert _file_admin(theirs).is_session_file() is False
    assert _file_admin(home / "state.db").is_session_file() is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only file")
def test_a_file_that_cannot_be_written_is_named_and_the_rest_are_still_set_aside(lab):
    """Reader of #2277, B2: SQLite's own error for a read-only file is a reason to leave that file, not the end
    of the call: the caller has replaced ``state.db`` by then."""
    home, door = lab
    for session_id in ("one", "two"):
        door.heat_session(session_id)
        with closing(sqlite3.connect(session_file.path_for(home, session_id))) as conn:
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                         "VALUES (?, 'user', 'only in the file', 9.0, ?)", (session_id, f"u-{session_id}"))
            conn.commit()
    persistence_assembly.close_all_stores()
    stuck = session_file.path_for(home, "one")
    stuck.chmod(0o444)
    stuck.parent.chmod(0o555)
    try:
        done = _file_admin(home / "state.db").set_session_files_aside(["one", "two"])
    finally:
        stuck.parent.chmod(0o700)
    assert [session_id for session_id, _why in done.left] == ["one"] and stuck.exists()
    assert [kept.name.split(".")[0] for kept in done.moved] == ["two"]


def test_a_session_file_no_registry_names_is_kept_in_the_trash_of_a_home_that_has_none(lab, tmp_path):
    """Reader of #2277, B1: what an import or a restore does with a session's file that came with no registry
    naming it. The home may never have had a session file."""
    home, door = lab
    door.heat_session("one")
    persistence_assembly.close_all_stores()
    taken, fresh = tmp_path / "one.db", tmp_path / "fresh"
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as source, closing(sqlite3.connect(taken)) as target:
        source.backup(target)

    kept = _file_admin(taken, read_only=False).keep_aside(fresh)
    assert kept.parent == fresh / "sessions" / ".trash" and kept.name.startswith("one.db.") and kept.name.endswith(".replaced")
    assert not taken.exists()
    with closing(sqlite3.connect(kept)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages")] == ["one before the heat"]
