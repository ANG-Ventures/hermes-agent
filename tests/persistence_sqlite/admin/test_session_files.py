"""A session's own file (``sqlite-sessions``): its schema, who may make it, how it is opened, the cap on open files,
and the two verbs ``heat`` and ``fold`` that move a session between ``state.db`` and its file."""

from __future__ import annotations

import hashlib
import logging
import os
import resource
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from persistence.core.admin import SESSION_ID_BLOCK
from persistence.core.errors import NotFound, SessionFileDamaged, SessionFileMissing, SessionFileRefused
from persistence.sqlite._schema_ddl import (
    SCHEMA_SQL, SESSION_FILE_GUARD, TURN_OWNED_COLUMNS, add_session_file_home, has_session_file_home,
)
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session, seed_usage
from tests.persistence_sqlite.conftest import store_for

TURN = ({"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}, {"role": "user", "content": "more"})
# A file as each version's release made it; the next version adds one line.
FIXTURES = {1: "session_file_v1.sql", 2: "session_file_v2.sql", 3: "session_file_v3.sql", 4: "session_file_v4.sql"}


def _home(scope) -> Path:
    return store_for(scope).parent


def _seeded(backend, scope, *session_ids, prepare=True):
    """The profile-repair door of a store holding each session with one turn and a usage row."""
    store = backend.open(scope)
    for session_id in session_ids:
        seed_session(store, session_id, "telegram", system_prompt=f"prompt of {session_id}")
        seed_messages(store, session_id, *TURN)
        seed_usage(store, session_id, model="m1", input_tokens=7, output_tokens=3)
    admin = backend.open_profile_repair(scope, read_only=False)
    if prepare:
        admin.prepare_session_files()
    return admin


def _digests(scope, session_id=None) -> dict[str, str]:
    """A digest of every row of the three tables a session's turn data is in; ``file_state`` is left out on purpose."""
    where, params = (" WHERE {} = ?", (session_id,)) if session_id else ("", ())
    with closing(sqlite3.connect(store_for(scope))) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)") if row[1] != "file_state"]
        reads = {"messages": ("SELECT * FROM messages" + where.format("session_id") + " ORDER BY id"),
                 "sessions": (f"SELECT {', '.join(columns)} FROM sessions" + where.format("id") + " ORDER BY id"),
                 "session_model_usage": ("SELECT * FROM session_model_usage" + where.format("session_id")
                                         + " ORDER BY session_id, model, billing_provider, billing_base_url, billing_mode, task")}
        return {table: hashlib.sha256(repr(conn.execute(sql, params).fetchall()).encode()).hexdigest()
                for table, sql in reads.items()}


def _registry(scope, session_id):
    with closing(sqlite3.connect(store_for(scope))) as conn:
        return (conn.execute("SELECT file_state FROM sessions WHERE id = ?", (session_id,)).fetchone()[0],
                conn.execute("SELECT device, inode FROM session_file_positions WHERE session_id = ?",
                             (session_id,)).fetchone())


def _files(scope) -> list[str]:
    return sorted(path.name for path in (_home(scope) / "sessions").glob("??/*.db"))


def _pool(admin, scope, cap=session_file.OPEN_FILES_CAP):
    from persistence.sqlite.admin import session_move

    return session_file.SessionFilePool(_home(scope), lambda sid: session_move.generation_of(admin, sid), cap)


# ── the schema ──


def test_every_sessions_column_is_turn_owned_or_control_owned():
    """A new column of ``sessions`` fails here until someone decides whose it is."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(SCHEMA_SQL)
        add_session_file_home(conn)  # the registry column is the home file's own, added only where session files are
        columns = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    assert not TURN_OWNED_COLUMNS & session_file.CONTROL_OWNED_COLUMNS
    assert TURN_OWNED_COLUMNS | session_file.CONTROL_OWNED_COLUMNS == columns


def test_a_session_file_holds_its_tables_five_message_indexes_and_no_full_text(backend, scope_a):
    admin = _seeded(backend, scope_a)
    admin.heat_session("empty", source="cli")
    path = session_file.path_for(_home(scope_a), "empty")
    assert path == _home(scope_a) / "sessions" / hashlib.sha256(b"empty").hexdigest()[:2] / "empty.db"
    with closing(sqlite3.connect(path)) as conn:
        found = conn.execute("SELECT type, name, tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchall()
        assert conn.execute("PRAGMA page_size").fetchone()[0] == 4096
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("SELECT version FROM schema_version").fetchall() == [(session_file.FILE_VERSION,)]
        assert conn.execute("SELECT id, source FROM sessions").fetchall() == [("empty", "cli")]
    assert {name for kind, name, _ in found if kind == "table"} == {
        "schema_version", "system_prompts", "sessions", "messages", "tool_attempts", "session_model_usage",
        "compression_locks", "session_turn_leases", "session_file_retired", "session_file_block", "session_copy_format",
        "session_copy_clock", "session_copy_rows", "session_copy_sessions", "session_copy_marks"}
    assert {name for kind, name, table in found if kind == "index" and table in ("messages", "sessions")} == {
        "idx_messages_session_uid", "idx_messages_session_any_uid", "idx_messages_platform_msg_id",
        "idx_messages_display_identity", "idx_messages_display_page"}
    triggers = {name for kind, name, _ in found if kind == "trigger"}
    assert {"messages_transcript_revision_update", "messages_display_revision_update", "messages_message_uid_insert",
            "messages_display_order_insert", "messages_display_identity_delete", "messages_id_block"} <= triggers
    assert not [name for name in triggers if "fts" in name or "list_revision" in name]
    assert not [name for _, name, _ in found if "fts" in name]
    # The spec measured 135,168 bytes (33 pages of 4 KB) for this schema. This file is 38: the retired mark and the
    # block record are a page each, and the schema's own text (stored as declared, comments included) takes 9 pages,
    # the last of them for the three triggers that move the version on at a tool attempt.
    assert abs(path.stat().st_size - 135_168) <= 5 * 4096


# ── heat and fold ──


def test_heat_then_fold_leaves_the_three_tables_of_the_home_file_as_they_were(backend, scope_a):
    admin = _seeded(backend, scope_a, "one", "two")
    before = _digests(scope_a)
    heated = admin.heat_session("one")
    assert (heated.status, heated.rows) == ("heated", 3) and admin.sessions_in_files() == ["one"]
    path = session_file.path_for(_home(scope_a), "one")
    state, position = _registry(scope_a, "one")
    assert state == "file" and position == (path.stat().st_dev, path.stat().st_ino)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT content FROM messages ORDER BY id").fetchall() == [(m["content"],) for m in TURN]
        assert conn.execute("SELECT prompt FROM system_prompts").fetchall() == [("prompt of one",)]
        assert conn.execute("SELECT input_tokens FROM session_model_usage").fetchall() == [(7,)]
    folded = admin.fold_session("one")
    assert (folded.status, folded.rows) == ("folded", 0)
    assert _registry(scope_a, "one") == (None, None) and admin.sessions_in_files() == []
    assert _digests(scope_a) == before
    assert not Path(f"{path}-wal").exists() or Path(f"{path}-wal").stat().st_size == 0  # checkpointed and closed


def test_what_the_file_was_given_comes_home_by_id(backend, scope_a):
    """Rows written to the file take ids from its block; a fold inserts them, updates what changed, deletes what the
    file no longer has, and brings the turn-owned columns, the usage rows and a new prompt text."""
    admin = _seeded(backend, scope_a, "one", "two")
    other = _digests(scope_a, "two")
    first, second, third = [row[0] for row in sqlite3.connect(store_for(scope_a)).execute(
        "SELECT id FROM messages WHERE session_id = 'one' ORDER BY id")]
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        new_id = conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                              "VALUES ('one', 'assistant', 'from the file', 9.0, 'uid-new')").lastrowid
        conn.execute("UPDATE messages SET content = 'rewritten' WHERE id = ?", (second,))
        conn.execute("DELETE FROM messages WHERE id = ?", (third,))
        conn.execute("INSERT INTO system_prompts (hash, prompt) VALUES (?, 'a new prompt')", ("f" * 64,))
        conn.execute("UPDATE sessions SET message_count = 3, input_tokens = 99, system_prompt_hash = ?, "
                     "title = 'a control column the file does not own'", ("f" * 64,))
        conn.execute("UPDATE session_model_usage SET input_tokens = 99")
    pool.close()
    assert new_id == SESSION_ID_BLOCK and admin.session_for_message_id(new_id) == "one"
    assert admin.fold_session("one").rows == 3
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT id, content FROM messages WHERE session_id = 'one' ORDER BY id").fetchall() == [
            (first, "hello"), (second, "rewritten"), (new_id, "from the file")]
        assert conn.execute("SELECT message_count, input_tokens, title, file_state FROM sessions WHERE id = 'one'"
                            ).fetchone() == (3, 99, None, None)
        assert conn.execute("SELECT p.prompt FROM sessions s JOIN system_prompts p ON p.hash = s.system_prompt_hash "
                            "WHERE s.id = 'one'").fetchone() == ("a new prompt",)
        assert conn.execute("SELECT input_tokens FROM session_model_usage WHERE session_id = 'one'").fetchall() == [(99,)]
        # The home file numbers its own next message above the block.
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'messages'").fetchone()[0] == 2 * SESSION_ID_BLOCK - 1
    assert _digests(scope_a, "two") == other
    assert admin.heat_session("one").rows == 3  # and again: the file the fold left is put aside


def test_heat_is_refused_for_a_session_that_has_a_file_and_makes_a_new_session_only_with_a_source(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("one")
    assert refused.value.reason == "state"
    with pytest.raises(NotFound):
        admin.heat_session("nobody")
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("../escape", source="cli")
    assert refused.value.reason == "name"
    assert _files(scope_a) == ["one.db"]
    admin.fold_session("one")
    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "state"


def test_a_home_that_was_not_prepared_gets_no_file_and_no_directory(backend, scope_a):
    admin = _seeded(backend, scope_a, "one", prepare=False)
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("one")
    assert refused.value.reason == "unprepared" and "hermes sessions prepare" in str(refused.value)
    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("new", source="cli")
    assert refused.value.reason == "unprepared" and backend.open(scope_a).sessions.get("new") is None
    for verb in (lambda: admin.fold_session("one"), lambda: admin.take_session_id_block("one")):
        with pytest.raises(SessionFileRefused) as refused:
            verb()
        assert refused.value.reason == "unprepared"
    assert admin.sessions_in_files() == [] and admin.sweep_session_files() == {"trashed": 0, "deleted": 0, "kept": 0}
    assert not (_home(scope_a) / "sessions").exists()
    with closing(sqlite3.connect(store_for(scope_a))) as conn:  # no verb but prepare gives the store its pieces
        assert not has_session_file_home(conn)
    admin.prepare_session_files()
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert has_session_file_home(conn)
    assert admin.heat_session("one").status == "heated" and _registry(scope_a, "one")[0] == "file"


def test_heat_issues_one_full_flush_on_the_new_file(backend, scope_a, monkeypatch):
    """On macOS that is the F_FULLFSYNC a power cut needs; elsewhere the helper does nothing."""
    admin = _seeded(backend, scope_a, "one")
    flushed = []
    monkeypatch.setattr(session_file, "full_flush", flushed.append)
    admin.heat_session("one")
    # The file the heat made, before it is given the session's name.
    assert [path.parent for path in flushed] == [session_file.path_for(_home(scope_a), "one").parent]


@pytest.mark.platforms("macos")
def test_full_flush_is_f_fullfsync_on_macos(tmp_path, monkeypatch):
    import fcntl

    calls = []
    monkeypatch.setattr(fcntl, "fcntl", lambda descriptor, command: calls.append(command))
    (tmp_path / "f").write_bytes(b"x")
    session_file.full_flush(tmp_path / "f")
    assert calls == [fcntl.F_FULLFSYNC]


def test_a_fold_that_finds_the_file_being_written_changes_nothing(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"), isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert admin.fold_session("one").status == "busy" and time.monotonic() - started < 1.0
        writer.execute("ROLLBACK")
    assert _registry(scope_a, "one")[0] == "file"
    assert admin.fold_session("one").status == "folded"


def test_a_fold_whose_two_sides_differ_stops_and_leaves_the_session_in_its_file(backend, scope_a, caplog):
    """The home file holds another session's row under an id of this session's block, so the file's row cannot come
    home: the fold stops before it writes it, the registry still names the file, and the mark is cleared."""
    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('one', 'user', 'late', 9.0)")
        conn.commit()
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (?, 'two', 'user', 'x', 9.0)",
                     (SESSION_ID_BLOCK,))
        conn.commit()
    with caplog.at_level(logging.ERROR, logger="hermes_state"), pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "differs" and f"message {SESSION_ID_BLOCK}" in str(refused.value)
    assert len([record for record in caplog.records if "fold of session one stopped" in record.getMessage()]) == 1
    assert _registry(scope_a, "one")[0] == "file"
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session_file_retired").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4


def test_a_fold_refuses_to_delete_a_message_written_to_the_home_file_after_the_heat(backend, scope_a, caplog):
    """A store that lost its guard triggers takes a turn on a heated session: the fold stops instead of deleting its
    row (Prism f22488055840). With the triggers the row is refused when it is written (``test_session_file_guards``)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE ?", (f"{SESSION_FILE_GUARD}%",)).fetchall():
            conn.execute(f"DROP TRIGGER {name}")
        conn.commit()
    seed_messages(backend.open(scope_a), "one", {"role": "user", "content": "written at home"})
    admin.take_session_id_block("one")  # a later block does not move the line: it is the file's own block
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        # Nor does the file's id counter, here at the block's last id: the line is the block the file recorded.
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'messages'", (2 * SESSION_ID_BLOCK - 1,))
        conn.commit()
    with caplog.at_level(logging.ERROR, logger="hermes_state"), pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one")
    assert refused.value.reason == "home_written"
    assert len([record for record in caplog.records if "fold of session one stopped" in record.getMessage()]) == 1
    assert _registry(scope_a, "one")[0] == "file"
    assert not session_file.retired(session_file.path_for(_home(scope_a), "one"), "one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id").fetchall()[-1] == ("written at home",)


def test_a_fold_overtaken_by_another_changes_nothing(backend, scope_a):
    """Between this fold's mark and its apply another fold gave the session back to the home file, which then took a
    message: this fold must not apply the file over it (Prism 9b7970e0f7a6)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")

    def overtaken(step):
        if step == "fold:1":
            with closing(sqlite3.connect(store_for(scope_a))) as conn:
                conn.execute("UPDATE sessions SET file_state = NULL WHERE id = 'one'")
                conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp) VALUES (7, 'one', 'user', 'at home', 9.0)")
                conn.commit()

    with pytest.raises(SessionFileRefused) as refused:
        admin.fold_session("one", on_step=overtaken)
    assert refused.value.reason == "state"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT content FROM messages WHERE id = 7").fetchone() == ("at home",)


def test_a_fold_brings_home_the_display_slot_the_home_triggers_cleared(backend, scope_a):
    """A row rewritten in the file and then given its display slot again (as transcript pruning does): the home
    file's trigger clears the slot when the rewrite is applied, so the fold puts the file's back after every message
    change and compares every column before it settles (Prism 7a69b9b1e555)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        row_id, identity, order = conn.execute(
            "SELECT id, display_identity, display_order FROM messages ORDER BY id DESC LIMIT 1").fetchone()
        assert identity is not None and order is not None
        conn.execute("UPDATE messages SET content = 'rewritten' WHERE id = ?", (row_id,))
        conn.execute("UPDATE messages SET display_identity = ?, display_order = ? WHERE id = ?", (identity, order, row_id))
        expected = [tuple(row) for row in conn.execute("SELECT * FROM messages ORDER BY id")]
    pool.close()
    assert admin.fold_session("one").status == "folded"
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        assert conn.execute("SELECT * FROM messages WHERE session_id = 'one' ORDER BY id").fetchall() == expected


def test_a_file_refuses_an_id_outside_the_block_it_recorded(backend, scope_a):
    """The file's block is the one it recorded when it was made. A row numbered past it is undone before it is
    committed, with a typed error that says how the session gets a new block (Prism ddee6fe8be18)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    insert = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        assert session_file.block_of(conn) == SESSION_ID_BLOCK
        conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'messages'", (2 * SESSION_ID_BLOCK - 2,))
        assert conn.execute(insert, ("the last of the block", "u1")).lastrowid == 2 * SESSION_ID_BLOCK - 1
    with pytest.raises(SessionFileRefused, match="fold the session and heat it again") as refused, pool.use("one") as conn:
        conn.execute(insert, ("one too many", "u2"))
    assert refused.value.reason == "block_full"
    with pool.use("one") as conn:
        assert tuple(conn.execute("SELECT MAX(id), COUNT(*) FROM messages").fetchone()) == (2 * SESSION_ID_BLOCK - 1, 4)
    pool.close()
    assert admin.fold_session("one").status == "folded" and admin.heat_session("one").status == "heated"
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        assert session_file.block_of(conn) == 2 * SESSION_ID_BLOCK  # the next heat took the next block


def test_a_recovery_of_a_home_with_a_heated_session_is_not_complete_and_names_it(backend, scope_a, tmp_path):
    """Recovery copies ``state.db`` and not the session's file: it says so instead of reporting a whole store
    (Prism 3b8157a6aca3)."""
    from persistence.sqlite.admin import SQLiteStoreAdmin

    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('one', 'user', 'in the file', 9.0)")
    pool.close()
    backend.close()
    report = SQLiteStoreAdmin.recover_transcripts(store_for(scope_a), tmp_path / "recovered.db")
    assert report["complete"] is False and report["verification"]["sessions_in_files"] == ["one"]
    assert any("one" in warning and "not copied" in warning for warning in report["verification"]["warnings"])


def test_a_writer_the_pool_kept_is_refused_once_the_session_is_folded(backend, scope_a):
    """Every write entry reads the registry under the file's write lock, a file the pool already has open included:
    after a fold the kept writer writes nothing and is closed (Prism f6c02108266e)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    pool = _pool(admin, scope_a)
    with pool.use("one"):
        pass
    assert admin.fold_session("one").status == "folded" and pool.open_ids() == ["one"]
    with pytest.raises(SessionFileRefused) as refused, pool.use("one") as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES ('one', 'user', 'lost', 9.0)")
    assert refused.value.reason == "state" and pool.open_ids() == []
    with closing(sqlite3.connect(session_file.path_for(_home(scope_a), "one"))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'lost'").fetchone()[0] == 0
    pool.close()


@pytest.mark.parametrize("change, named", [
    ("UPDATE messages SET timestamp = timestamp + 1 WHERE session_id = 'one'", "messages"),
    ("DELETE FROM tool_attempts", "tool attempts")])
def test_a_heat_refuses_a_session_changed_while_it_was_copied(backend, scope_a, change, named):
    """Every column of every message and the tool attempts are compared before the registry names the file (Prism
    da7b67bb8856, 31296c247fdf)."""
    admin = _seeded(backend, scope_a, "one")
    with closing(sqlite3.connect(store_for(scope_a))) as conn:
        conn.execute("INSERT INTO tool_attempts SELECT MIN(id), 'call', 'attempt' FROM messages")
        conn.commit()

    def changed(step):
        if step == "heat:2":
            with closing(sqlite3.connect(store_for(scope_a))) as conn:
                conn.execute(change)
                conn.commit()

    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("one", on_step=changed)
    assert refused.value.reason == "changed" and named in str(refused.value)
    assert _registry(scope_a, "one") == (None, None) and _files(scope_a) == []
    assert admin.heat_session("one").status == "heated"


def test_a_refused_heat_leaves_the_file_another_heat_registered(backend, scope_a):
    """While this heat was between its copy and the registry, another heat put its own file at the path and
    registered it: this one is refused and trashes nothing (Prism 07d70c181d83)."""
    admin = _seeded(backend, scope_a, "one")
    path = session_file.path_for(_home(scope_a), "one")

    def other_heat(step):
        if step == "heat:2":
            (ours,) = path.parent.glob(".one.db.*.heating")  # this heat's file, under its own name
            theirs = path.with_suffix(".theirs")
            theirs.write_bytes(ours.read_bytes())
            os.replace(theirs, path)  # another heat's file at the session's path
            with closing(sqlite3.connect(store_for(scope_a))) as conn:
                conn.execute("UPDATE sessions SET file_state = 'file' WHERE id = 'one'")
                with closing(sqlite3.connect(path)) as made:
                    heat = made.execute("SELECT heat FROM session_file_block").fetchone()[0]
                conn.execute("INSERT INTO session_file_positions (session_id, device, inode, version, mark, generation, heat) "
                             "VALUES ('one', ?, ?, 1, NULL, ?, ?)", (path.stat().st_dev, path.stat().st_ino, SESSION_ID_BLOCK, heat))
                conn.commit()

    with pytest.raises(SessionFileRefused) as refused:
        admin.heat_session("one", on_step=other_heat)
    assert refused.value.reason == "state" and _files(scope_a) == ["one.db"]
    assert not list(path.parent.glob(".one.db.*"))
    assert _registry(scope_a, "one") == ("file", (path.stat().st_dev, path.stat().st_ino))
    assert admin.fold_session("one").status == "folded"


def test_an_offline_fold_does_not_mark_the_file(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    before = _digests(scope_a)
    admin.heat_session("one")
    assert admin.fold_session("one", offline=True).status == "folded"
    assert _registry(scope_a, "one") == (None, None) and _digests(scope_a) == before
    assert not session_file.retired(session_file.path_for(_home(scope_a), "one"), "one")


# ── only heat makes a file ──


def test_an_open_of_a_missing_file_is_a_typed_error_and_makes_nothing(backend, scope_a, caplog):
    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    admin.heat_session("two")
    path = session_file.path_for(_home(scope_a), "one")
    path.unlink()
    with pytest.raises(SessionFileMissing):
        session_file.open_writer(path, "one")
    with pytest.raises(SessionFileMissing):
        session_file.open_reader(path, "one")
    pool = _pool(admin, scope_a)
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        with pytest.raises(SessionFileMissing), pool.use("one"):
            pass
        assert len([record for record in caplog.records if "is not there" in record.getMessage()]) == 1
        with pytest.raises(SessionFileMissing):
            admin.fold_session("one")
    assert _files(scope_a) == ["two.db"] and _registry(scope_a, "one")[0] == "file"
    with pool.use("two") as conn:  # the other session is as it was
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
    pool.close()
    assert admin.fold_session("two").status == "folded"


def test_a_file_cut_to_half_is_refused_kept_in_the_trash_and_the_session_keeps_the_home_rows(backend, scope_a, caplog):
    admin = _seeded(backend, scope_a, "one", "two")
    before = _digests(scope_a)
    admin.heat_session("one")
    admin.heat_session("two")
    path = session_file.path_for(_home(scope_a), "one")
    os.truncate(path, path.stat().st_size // 2)
    with caplog.at_level(logging.ERROR, logger="hermes_state"), pytest.raises(SessionFileDamaged):
        admin.fold_session("one")
    assert len([record for record in caplog.records if "is damaged and was kept" in record.getMessage()]) == 1
    kept = [entry.name for entry in (_home(scope_a) / "sessions" / ".trash").iterdir()]
    assert len(kept) == 1 and kept[0].startswith("one.db.") and kept[0].endswith(".damaged")
    assert _files(scope_a) == ["two.db"] and _registry(scope_a, "one") == (None, None)
    assert admin.fold_session("two").status == "folded" and _digests(scope_a) == before
    admin.sweep_session_files(now=time.time() + 10 * session_file.TRASH_KEEP_S)
    assert kept[0] in [entry.name for entry in (_home(scope_a) / "sessions" / ".trash").iterdir()]  # never deleted


def test_a_file_that_is_not_a_database_is_damaged(backend, scope_a):
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    session_file.path_for(_home(scope_a), "one").write_bytes(b"not a database, and long enough to be read as a header" * 4)
    with pytest.raises(SessionFileDamaged):
        admin.fold_session("one")
    assert _registry(scope_a, "one") == (None, None)


def test_release_gives_back_a_session_whose_file_is_gone_and_refuses_any_other(backend, scope_a, caplog):
    admin = _seeded(backend, scope_a, "one", "two")
    before = _digests(scope_a)
    admin.heat_session("one")
    for session_id, reason in (("one", "present"), ("two", "state")):
        with pytest.raises(SessionFileRefused) as refused:
            admin.release_session_file(session_id)
        assert refused.value.reason == reason
    session_file.path_for(_home(scope_a), "one").unlink()
    with pytest.raises(SessionFileMissing, match="hermes sessions release one --accept-loss"):
        admin.fold_session("one")
    told = admin.release_session_file("one", dry_run=True)
    assert _registry(scope_a, "one")[0] == "file"  # asked what a release would leave: nothing changed
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        released = admin.release_session_file("one")
    assert released == told
    assert released.rows == 3 and released.version and released.last_id
    assert len([record for record in caplog.records if "without its file" in record.getMessage()]) == 1
    assert _registry(scope_a, "one") == (None, None) and _digests(scope_a) == before


# ── versions ──


@pytest.mark.platforms("posix")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads through a directory's missing search permission")
def test_a_file_that_cannot_be_looked_at_is_not_taken_as_gone(backend, scope_a):
    """Prism 820830c99c5a: without search permission on its directory the file is neither there nor gone. Nothing is
    cleared or moved on that; with the permission back the session folds."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    shard, before = session_file.path_for(_home(scope_a), "one").parent, _registry(scope_a, "one")
    os.chmod(shard, 0o600)
    try:
        for verb in (admin.release_session_file, admin.fold_session):  # release: the repro of Prism 820830c99c5a
            with pytest.raises(SessionFileRefused) as refused:
                verb("one")
            assert refused.value.reason == "unknown"
        assert admin.sweep_session_files(now=time.time() + 10 ** 6) == {"trashed": 0, "deleted": 0, "kept": 0}
    finally:
        os.chmod(shard, 0o700)
    assert _registry(scope_a, "one") == before and _files(scope_a) == ["one.db"]
    assert admin.fold_session("one").status == "folded"


@pytest.mark.platforms("posix")
def test_a_link_to_nothing_and_a_directory_that_is_not_there_are_not_a_file_that_is_gone(backend, scope_a, tmp_path):
    """Operator ruling on the reader's S6: a file is gone only when its directory is there and does not hold it. A
    dangling link at the file, and a shard directory that is a link to a volume that is not mounted or is missing,
    answer ``unknown``; nothing is cleared, moved or made on that."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path, before = session_file.path_for(_home(scope_a), "one"), _registry(scope_a, "one")
    shard, pool = path.parent, _pool(admin, scope_a)

    def refused_as_unknown():
        for attempt in (lambda: admin.fold_session("one"), lambda: admin.fold_session("one", offline=True),
                        lambda: admin.release_session_file("one"), lambda: admin.release_session_file("one", dry_run=True),
                        lambda: session_file.open_reader(path, "one"), lambda: pool.use("one").__enter__()):
            with pytest.raises(SessionFileRefused) as refused:
                attempt()
            assert refused.value.reason == "unknown"
        assert admin.sweep_session_files(now=time.time() + 10 ** 6) == {"trashed": 0, "deleted": 0, "kept": 0}
        assert _registry(scope_a, "one") == before

    os.rename(path, tmp_path / "held.db")
    os.symlink(tmp_path / "nowhere.db", path)
    refused_as_unknown()
    os.unlink(path)
    os.rename(tmp_path / "held.db", path)
    os.rename(shard, tmp_path / "shard")
    refused_as_unknown()  # the directory is missing
    os.symlink(tmp_path / "unmounted", shard)
    refused_as_unknown()  # the directory is a link to nothing
    os.unlink(shard)
    os.rename(tmp_path / "shard", shard)
    assert session_file.look(path.with_name("other.db")) is None  # its directory is there and does not hold it
    assert admin.fold_session("one").status == "folded"


def test_a_file_cut_to_nothing_is_refused_and_the_session_is_not_given_up(backend, scope_a):
    """Operator ruling on the reader's S6: an empty file is not proof the rows are gone. No verb clears the registry
    or moves the file on it without a flag (``release_session_file`` with the loss accepted)."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    path, before = session_file.path_for(_home(scope_a), "one"), _registry(scope_a, "one")
    os.truncate(path, 0)
    for attempt in (lambda: admin.fold_session("one"), lambda: admin.fold_session("one", offline=True),
                    lambda: session_file.open_writer(path, "one"), lambda: session_file.open_reader(path, "one")):
        with pytest.raises(SessionFileRefused) as refused:
            attempt()
        assert refused.value.reason == "empty"
    assert _registry(scope_a, "one") == before and _files(scope_a) == ["one.db"] and path.stat().st_size == 0
    assert not list((_home(scope_a) / "sessions" / ".trash").iterdir())


def test_the_module_loads_where_fcntl_is_absent():
    """Prism 2303a26a6d71: the backend loads this module on every system, and Windows has no ``fcntl``. Only the
    macOS flush imports it. The module's own imports are run again with ``fcntl`` barred."""
    import subprocess
    import sys

    code = ("import importlib, sys\n"
            "import persistence.sqlite.admin.session_file as module\n"
            "sys.modules['fcntl'] = None\n"
            "module = importlib.reload(module)\n"
            "if sys.platform != 'darwin':\n"
            "    module.full_flush(module.Path('no-such-file'))\n")
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parents[3], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_no_file_is_taken_as_gone_without_a_stat():
    """Operator ruling on Prism 820830c99c5a: in the two modules a file is absent only when ``stat`` raises
    FileNotFoundError (``session_file.look``). ``exists()`` and its kin answer False for a file that cannot be
    looked at, so none of them may be in either module."""
    import inspect
    import re

    from persistence.sqlite.admin import session_move

    for module in (session_file, session_move):
        found = re.findall(r"\b(?:exists|lexists|is_file|is_dir|is_symlink|isfile|isdir|islink)\(", inspect.getsource(module))
        assert not found, (module.__name__, found)


@pytest.mark.parametrize("version", sorted(FIXTURES))
def test_a_file_of_each_version_opens_read_only_as_it_is_and_read_write_at_this_version(tmp_path, version):
    path = tmp_path / "s.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript((Path(__file__).parent / FIXTURES[version]).read_text())
    with closing(session_file.open_reader(path, "s")) as reader:
        assert reader.execute("SELECT version FROM schema_version").fetchone()[0] == version
        assert reader.execute("SELECT content FROM messages").fetchall()[0][0] == "hello"
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("UPDATE schema_version SET version = 99")
    with closing(session_file.open_writer(path, "s")) as writer:
        assert writer.execute("SELECT version FROM schema_version").fetchone()[0] == session_file.FILE_VERSION
        assert writer.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
    assert session_file.FILE_VERSION == max(FIXTURES)


def test_a_file_of_a_later_release_is_refused(tmp_path):
    path = tmp_path / "s.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript((Path(__file__).parent / FIXTURES[1]).read_text())
        conn.execute("UPDATE schema_version SET version = ?", (session_file.FILE_VERSION + 1,))
        conn.commit()
    for opener in (session_file.open_reader, session_file.open_writer):
        with pytest.raises(SessionFileRefused) as refused:
            opener(path, "s")
        assert refused.value.reason == "version"


# ── the cap ──


def test_the_cap_closes_the_least_recently_used_file_and_never_one_in_use(backend, scope_a):
    names = [f"s{index:02d}" for index in range(66)]
    admin = _seeded(backend, scope_a, *names)
    for name in names:
        admin.heat_session(name)
    pool = _pool(admin, scope_a)
    assert pool.cap == 64
    with pool.use(names[0]) as held:
        for name in names[1:64]:
            with pool.use(name):
                pass
        assert pool.open_ids() == names[:64]
        with pool.use(names[64]):  # the 65th: the least recently used that is not in use goes
            assert names[0] in pool.open_ids() and names[1] not in pool.open_ids() and len(pool.open_ids()) == 64
        assert held.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 3
    with pool.use(names[65]):
        assert names[0] not in pool.open_ids()  # no longer in use, and now the oldest
    pool.close()
    small = _pool(admin, scope_a, cap=1)
    with small.use(names[0]), pytest.raises(SessionFileRefused) as refused, small.use(names[1]):
        pass
    assert refused.value.reason == "in_use"
    small.close()


def test_an_open_for_writing_clears_the_mark_a_dead_fold_left_and_refuses_a_session_without_a_file(backend, scope_a):
    admin = _seeded(backend, scope_a, "one", "two")
    admin.heat_session("one")
    path = session_file.path_for(_home(scope_a), "one")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO session_file_retired VALUES (1.0)")
        conn.commit()
    pool = _pool(admin, scope_a)
    with pool.use("one") as conn:
        assert conn.execute("SELECT COUNT(*) FROM session_file_retired").fetchone()[0] == 0
    with pytest.raises(SessionFileRefused) as refused, pool.use("two"):
        pass
    assert refused.value.reason == "state"
    pool.close()


# ── prepare ──


def test_prepare_makes_the_directories_once(backend, scope_a):
    admin = _seeded(backend, scope_a, prepare=False)
    assert admin.prepare_session_files() == 257 and admin.prepare_session_files() == 0
    made = sorted(entry.name for entry in (_home(scope_a) / "sessions").iterdir())
    assert made == sorted([".trash", *(f"{byte:02x}" for byte in range(256))])
    limit, used = admin.session_file_descriptors()
    assert limit == resource.getrlimit(resource.RLIMIT_NOFILE)[0] and 0 < used < limit


def test_prepare_refuses_a_network_home_a_sqlite_without_wal_and_too_few_descriptors(backend, scope_a, monkeypatch):
    admin = _seeded(backend, scope_a, prepare=False)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (admin.session_file_descriptors()[1] + 399, hard))
    try:
        with pytest.raises(SessionFileRefused) as refused:
            admin.prepare_session_files()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert refused.value.reason == "host" and "descriptors are free" in str(refused.value) and "400" in str(refused.value)
    monkeypatch.setattr(session_file, "is_sqlite_wal_reset_vulnerable", lambda: True)
    monkeypatch.setattr(session_file, "apply_wal_with_fallback", lambda conn, db_label: "delete")
    with pytest.raises(SessionFileRefused) as refused:
        admin.prepare_session_files()
    assert "t_b61f9f3b" in str(refused.value) and "3.51.3" in str(refused.value)
    monkeypatch.setattr(session_file, "network_file_system", lambda home: "an nfs mount, which is not local")
    with pytest.raises(SessionFileRefused) as refused:
        admin.prepare_session_files()
    assert "local file system" in str(refused.value)
    assert not list((_home(scope_a) / "sessions").glob("[0-9a-f][0-9a-f]"))


@pytest.mark.platforms("linux")
def test_the_test_home_is_on_a_local_file_system(tmp_path):
    assert session_file.network_file_system(tmp_path) is None


# ── sweep ──


def test_sweep_trashes_a_folded_file_after_ten_minutes_an_unnamed_one_after_a_day_and_deletes_nothing(backend, scope_a):
    admin = _seeded(backend, scope_a, "kept", "folded")
    admin.heat_session("kept")
    admin.heat_session("folded")
    admin.fold_session("folded")
    stray = session_file.path_for(_home(scope_a), "stray")
    stray.write_bytes(b"")  # left by a heat that died before its first commit
    junk = session_file.path_for(_home(scope_a), "junk")
    junk.write_bytes(b"not a database, or one whose first page is gone")
    now = time.time()
    assert admin.sweep_session_files(now=now + 60) == {"trashed": 0, "deleted": 0, "kept": 0}
    assert admin.sweep_session_files(now=now + session_file.TRASH_GRACE_S + 60) == {"trashed": 1, "deleted": 0, "kept": 0}
    assert _files(scope_a) == ["kept.db", "stray.db"]
    trash = _home(scope_a) / "sessions" / ".trash"
    assert {entry.name.split(".")[0] for entry in trash.iterdir()} == {"folded", "junk"}
    # A day on: the unnamed file goes to the trash, and what the trash holds by then has been there a day.
    assert admin.sweep_session_files(now=now + session_file.TRASH_KEEP_S + 60) == {"trashed": 1, "deleted": 0, "kept": 0}  # the unnamed one
    assert {entry.name.split(".")[0] for entry in trash.iterdir()} == {"folded", "junk", "stray"}  # no sweep deletes
    # The purge deletes what state.db holds whole and what holds nothing; what cannot be read as a session's file stays.
    assert sorted(Path(entry["path"]).name.split(".")[0] for entry in admin.purge_session_files() if entry["deleted"]) == ["folded", "stray"]
    assert [entry.name.split(".")[0] + entry.suffix for entry in trash.iterdir()] == ["junk.damaged"]
    assert _files(scope_a) == ["kept.db"] and _registry(scope_a, "kept")[0] == "file"
