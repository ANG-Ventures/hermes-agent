"""Step 2c of session files (card t_b3219f37): what a delete, a sweep and a cross-profile move do with a session that
has, or had, a file of its own."""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from contextlib import closing

import pytest

import persistence_assembly
from persistence.authority.runtime import SessionGone
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file
from session_retention import after_sessions_removed, prune_with_cleanup, run_auto_prune_and_vacuum, session_gone
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.admin.test_session_files import _files, _home, _registry, _seeded
from tests.persistence_sqlite.conftest import profile_home

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"


@pytest.fixture
def real():
    """``(home, store, session-file door)`` of a profile opened as the application opens it, holding the ended
    sessions ``one``, ``two`` and ``three`` of one old message each: the work after a delete finds the door itself."""
    home = profile_home("removal")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    scope = persistence_assembly.profile_scope(home=home)
    store = persistence_assembly.open_persistence(scope)
    for session_id in ("one", "two", "three"):
        seed_session(store, session_id, "telegram", end_reason="done")
        seed_messages(store, session_id, {"role": "user", "content": "hello"})
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE messages SET timestamp = 1.0")
        conn.execute("UPDATE sessions SET started_at = 1.0, ended_at = 2.0, effective_last_active = 2.0, last_activity_at = 2.0")
        conn.commit()
    door = persistence_assembly.open_profile_repair(scope, read_only=False)
    door.prepare_session_files()
    yield home, store, door
    persistence_assembly.close_all_stores()


def _shards(home) -> list[str]:
    return sorted(path.name for path in (home / "sessions").glob("??/*.db"))


def _trash(home) -> list[str]:
    return sorted(entry.name.split(".")[0] for entry in (home / "sessions" / ".trash").iterdir()
                  if not entry.name.endswith(("-wal", "-shm")))


def _delete(home, store, session_id, tmp_path) -> None:
    removed = store.sessions.delete(session_id, media_root=str(tmp_path))
    after_sessions_removed(store, home, removed, reason="delete", primary=session_id, sessions_dir=home / "sessions")


# ── F: a deleted session leaves no transcript in a session file ──


def test_a_session_deleted_after_its_fold_leaves_no_transcript_in_its_shard_and_nothing_deletes_it(real, tmp_path):
    """Prism bd1f7ff8ce7e: heat, fold, delete reported the session deleted and left ``sessions/<shard>/<id>.db``
    readable for good: nothing called the sweep. The delete moves the file to the trash. No maintenance pass
    deletes it from there (operator ruling S1), and the purge keeps it: nothing else holds its messages."""
    home, store, door = real
    door.heat_session("one")
    door.fold_session("one")
    assert _shards(home) == ["one.db"]  # the file the fold left
    _delete(home, store, "one", tmp_path)
    assert _shards(home) == [] and _trash(home) == ["one"]
    for entry in (home / "sessions" / ".trash").iterdir():
        os.utime(entry, (time.time() - 2 * session_file.TRASH_KEEP_S,) * 2)
    run_auto_prune_and_vacuum(store, None, store_home=home, media_root=str(tmp_path), retention_days=10 ** 6)
    assert _trash(home) == ["one"]
    assert [entry["deleted"] for entry in door.purge_session_files()] == [False] and _trash(home) == ["one"]


def test_a_session_deleted_while_it_is_in_its_file_gives_the_file_up_first(real, tmp_path):
    """The delete is the owner's: it is not refused by the guards. The registry row goes in the deleting
    transaction, then the file, which held rows the store never had, goes to the trash."""
    home, store, door = real
    door.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        conn.execute(INSERT, ("only in the file", "u1"))
        conn.commit()
    _delete(home, store, "one", tmp_path)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT id FROM sessions ORDER BY id").fetchall() == [("three",), ("two",)]
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'one'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM session_file_positions").fetchone()[0] == 0
    assert _shards(home) == [] and _trash(home) == ["one"]


def test_the_file_of_an_id_that_was_made_again_and_heated_is_not_trashed(backend, scope_a):
    """The cleanup after a delete runs after the commit: by then the id may name a new session in a new file."""
    admin = _seeded(backend, scope_a, "one")
    admin.heat_session("one")
    assert admin.remove_session_files(["one", "nobody", "../escape"]) == 0
    assert _files(scope_a) == ["one.db"] and _registry(scope_a, "one")[0] == "file"


def test_a_sweep_leaves_a_session_in_a_file_out_and_says_how_many(real, tmp_path, caplog):
    """Operator ruling of 12-27, point (c): a retention delete does not abort whole on a heated session and does not
    delete it either; it reports the count."""
    home, store, door = real
    door.heat_session("one")
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        outcome = prune_with_cleanup(store, home, home / "sessions", older_than_days=1, media_root=str(tmp_path))
    assert sorted(outcome.deleted_ids) == ["three", "two"]
    assert [record.getMessage()[:40] for record in caplog.records if "left out of this sweep" in record.getMessage()] == [
        "1 session(s) were left out of this sweep"]
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT id, file_state FROM sessions").fetchall() == [("one", "file")]
    assert _shards(home) == ["one.db"] and door.fold_session("one").status == "folded"


def test_the_canonical_delete_moves_the_file_too_and_an_archive_leaves_it(real, tmp_path):
    """Prism 455e19b56f71: the gateway's ``session.mutate`` delete fired the hook and collected media, and left the
    transcript readable in its shard; with ``sessions.auto_prune: false`` no sweep ever came for it."""
    home, store, door = real
    for session_id in ("one", "two"):
        door.heat_session(session_id)
        door.fold_session(session_id)
    session_gone(store, SessionGone(("two",), "archive"), primary="two")
    assert _shards(home) == ["one.db", "two.db"]
    session_gone(store, SessionGone(store.sessions.delete("one", media_root=str(tmp_path)), "delete"), primary="one")
    assert _shards(home) == ["two.db"] and _trash(home) == ["one"]


def test_an_empty_session_cleanup_keeps_what_only_the_file_holds(real, tmp_path):
    """Prism 3a6056004623: the quit-time cleanup of one empty session read the stale home rows of a session in a
    file, found none, gave the file up and deleted the session with the messages its file held."""
    home, store, door = real
    seed_session(store, "fresh", "telegram")
    door.heat_session("fresh")
    with closing(sqlite3.connect(session_file.path_for(home, "fresh"))) as conn:
        conn.execute(INSERT.replace("'one'", "'fresh'"), ("only in the file", "u1"))
        conn.commit()
    assert store.sessions.is_empty_candidate("fresh") is False
    assert store.sessions.delete_if_empty("fresh", media_root=str(tmp_path)) == ()
    assert door.sessions_in_files() == []  # folded first: the check read the message from ``state.db``
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'fresh'").fetchone()[0] == 1


def test_the_file_at_the_name_of_a_deleted_id_is_kept_while_an_id_of_another_case_is_in_it(backend, scope_a):
    """Prism d98227936f54: on a volume that folds case two ids that differ in case only are one path, and the
    cleanup after the delete of one moved the live file of the other to the trash. The link stands in for that
    volume: one file under both names."""
    def shard(name: str) -> str:
        return hashlib.sha256(name.encode()).hexdigest()[:2]

    lower = next(f"s{index}" for index in range(100_000) if shard(f"s{index}") == shard(f"S{index}"))
    admin = _seeded(backend, scope_a, lower)
    admin.heat_session(lower)
    path = session_file.path_for(_home(scope_a), lower)
    alias = path.with_name(f"{lower.upper()}.db")
    if not alias.exists():  # it does on a disk that ignores case, where the two are one name
        os.link(path, alias)
    assert admin.remove_session_files([lower.upper()]) == 0
    assert admin.sweep_session_files(now=time.time() + 10 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 0}
    assert alias.exists() and admin.fold_session(lower).status == "folded"


def test_an_id_of_another_case_in_another_shard_does_not_keep_a_deleted_file(backend, scope_a):
    """Prism 76cf6b9fcc5b: any registered id that differed in case only was taken to own the file, in whatever
    shard its own file is: the transcript of the deleted id stayed in its shard for as long as the other was heated."""
    admin = _seeded(backend, scope_a, "A", "a")
    assert session_file.path_for(_home(scope_a), "A").parent != session_file.path_for(_home(scope_a), "a").parent
    admin.heat_session("A")
    admin.fold_session("A")
    admin.heat_session("a")
    assert admin.remove_session_files(["A"]) == 1 and _files(scope_a) == ["a.db"]


def test_a_sweep_takes_only_a_file_at_the_path_of_a_session(real):
    """Prism 1f77296df735: every ``*.db`` in a shard was the sweep's, so a database someone kept there was trashed
    after a day and deleted after another."""
    home, _store, door = real
    shard = home / "sessions" / ("00" if session_file.path_for(home, "stray").parent.name != "00" else "01")
    shard.mkdir(exist_ok=True)
    kept = [shard / "notes.backup.db", shard / "stray.db"]  # no session id, and a session id in another's shard
    for path in kept:
        path.write_bytes(b"not a session")
    for days in (10, 20):
        done = door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S)
        assert done == {"trashed": 0, "deleted": 0, "kept": 0} and all(path.exists() for path in kept)


def test_a_never_active_prune_leaves_a_session_whose_rows_are_in_its_file(real, tmp_path):
    """Prism e438bcab21e2: a session made and heated before its first turn has no row at home and looked never
    active there; the prune deleted it and trashed the only transcript."""
    home, store, door = real
    seed_session(store, "fresh", "telegram", session_key="agent:main:telegram:dm:100")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET started_at = 1.0 WHERE id = 'fresh'")
        conn.commit()
    assert [row.session_id for row in store.routing.never_active_keyed_sessions(older_than_days=30)] == ["fresh"]
    door.heat_session("fresh")
    with closing(sqlite3.connect(session_file.path_for(home, "fresh"))) as conn:
        conn.execute(INSERT.replace("'one'", "'fresh'"), ("only in the file", "u1"))
        conn.commit()
    assert store.routing.prune_never_active(older_than_days=30, media_root=str(tmp_path)).sessions_deleted == 0
    assert _shards(home) == ["fresh.db"] and door.fold_session("fresh").status == "folded"


def test_a_never_active_prune_leaves_a_parent_whose_delegate_child_is_in_its_file(real, tmp_path):
    """Prism a10d7aaa3326: the prune looked at the keyed session alone, and its delete takes the delegate children
    along: a child in a file of its own was given up and its transcript trashed."""
    home, store, door = real
    seed_session(store, "parent", "telegram", session_key="agent:main:telegram:dm:101")
    seed_session(store, "child", "telegram")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET started_at = 1.0 WHERE id = 'parent'")
        conn.execute("UPDATE sessions SET parent_session_id = 'parent', model_config = ? WHERE id = 'child'",
                     ('{"_delegate_from": "parent"}',))
        conn.commit()
    assert [row.session_id for row in store.routing.never_active_keyed_sessions(older_than_days=30)] == ["parent"]
    door.heat_session("child")
    with closing(sqlite3.connect(session_file.path_for(home, "child"))) as conn:
        conn.execute(INSERT.replace("'one'", "'child'"), ("only in the file", "u1"))
        conn.commit()
    assert store.routing.prune_never_active(older_than_days=30, media_root=str(tmp_path)).sessions_deleted == 0
    assert _shards(home) == ["child.db"] and door.fold_session("child").status == "folded"


def test_a_delete_from_a_dashboard_with_no_gateway_moves_the_file_too(real, monkeypatch):
    """Prism 3db06dba837c: the standalone dashboard runs the same ``session.mutate`` and only fired the hook."""
    from gateway.owner_identity import host_owner_subject
    from gateway.session_contract import SessionActor
    from hermes_cli import web_server_sessions

    home, store, door = real
    monkeypatch.setenv("HERMES_HOME", str(home))
    door.heat_session("one")
    door.fold_session("one")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        revision, generation = conn.execute("SELECT runtime_revision, runtime_generation FROM sessions WHERE id = 'one'").fetchone()
    persistence_assembly.close_all_stores()
    actor = SessionActor(host_owner_subject(), str(home), frozenset({"session:read", "session:control"}), "http")
    web_server_sessions._mutate_offline_store(None, actor, {
        "session_id": "one", "request_id": "delete", "expected_revision": revision,
        "expected_generation": generation, "operation": "delete", "payload": {}})
    assert _shards(home) == [] and _trash(home) == ["one"]


def test_a_sweep_goes_on_past_a_file_it_cannot_move(real, monkeypatch):
    """Prism 9be58ee9bc5a: one refused file ended the pass before the rest were trashed and before anything in
    the trash was deleted, on every pass for as long as that file stayed as it was."""
    home, _store, door = real
    for session_id in ("one", "two"):
        door.heat_session(session_id)
        door.fold_session(session_id)
    first = sorted((home / "sessions").glob("??/*.db"))[0]
    monkeypatch.setattr(session_file, "has_live_connection", lambda path: str(path) == str(first))
    done = door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)
    assert done == {"trashed": 1, "deleted": 0, "kept": 0} and _shards(home) == [first.name]
    done = door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)
    assert done == {"trashed": 0, "deleted": 0, "kept": 0} and len(_trash(home)) == 1
    assert [entry["deleted"] for entry in door.purge_session_files()] == [True] and _trash(home) == []


# ── G: a cross-profile move does not take the stale rows of a session in a file ──


def test_a_move_refuses_a_session_in_a_file_and_never_carries_the_registry_column(backend, scope_a):
    """Prism 2fdf9d476f6d: ``repair-profiles`` exported the rows ``state.db`` held, which are stale while the session
    is in its file, checked the destination against that count, and deleted the source row."""
    admin = _seeded(backend, scope_a, "one")
    assert "file_state" not in admin.export_session_for_move("one")["session"]
    admin.heat_session("one")
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one") as refused:
        admin.export_session_for_move("one")
    assert refused.value.reason == "state"
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one"):
        admin.delete_moved_session("one")  # read again before the source row goes
    assert "file_state" not in admin.export_session_row("one")["session"]  # a row alone, for a parent link, is served
    assert _registry(scope_a, "one")[0] == "file" and _files(scope_a) == ["one.db"]
    admin.fold_session("one")
    assert len(admin.export_session_for_move("one")["messages"]) == 3


def test_a_never_active_prune_keeps_a_child_heated_between_its_look_and_its_delete(real, tmp_path, monkeypatch):
    """Reader F2 (card t_9efd679a): the prune looked for sessions in files in one transaction and deleted in the
    next, so a delegate child heated between the two was given up with its parent and its file went to the trash.
    The delete looks again inside its own transaction."""
    home, store, door = real
    seed_session(store, "parent", "telegram", session_key="agent:main:telegram:dm:102")
    seed_session(store, "child", "telegram")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET started_at = 1.0 WHERE id = 'parent'")
        conn.execute("UPDATE sessions SET parent_session_id = 'parent', model_config = ? WHERE id = 'child'",
                     ('{"_delegate_from": "parent"}',))
        conn.commit()
    routing = type(store.routing)
    look = routing._routing_entries_for_sessions

    def heated_in_between(self, ids):  # after the prune's own look, before its delete
        door.heat_session("child")
        with closing(sqlite3.connect(session_file.path_for(home, "child"))) as conn:
            conn.execute(INSERT.replace("'one'", "'child'"), ("only in the file", "u1"))
            conn.commit()
        return look(self, ids)

    monkeypatch.setattr(routing, "_routing_entries_for_sessions", heated_in_between)
    outcome = store.routing.prune_never_active(older_than_days=30, media_root=str(tmp_path))
    assert (outcome.sessions_deleted, outcome.sessions_skipped, outcome.removed_ids) == (0, 1, ())
    assert _shards(home) == ["child.db"] and _trash(home) == [] and door.fold_session("child").status == "folded"
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = 'child'").fetchone()[0] == 1


def test_the_two_empty_session_sweeps_leave_a_session_whose_messages_are_in_its_file(real, tmp_path):
    """The reader undid ``files=`` in both sweeps of ``maintenance.py`` and every test stayed green: an ended
    session and a stale open one, each empty in ``state.db`` and with a message in its file."""
    home, store, door = real
    for session_id, source, ended in (("ghost", "tui", "done"), ("ghost-at-home", "tui", "done"),
                                      ("open", "cron", None), ("open-at-home", "cron", None)):
        seed_session(store, session_id, source, **({"end_reason": ended} if ended else {}))
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET started_at = 1.0, last_activity_at = NULL, effective_last_active = 1.0, "
                     "ended_at = CASE WHEN ended_at IS NULL THEN NULL ELSE 2.0 END WHERE id LIKE 'ghost%' OR id LIKE 'open%'")
        conn.commit()
    for session_id in ("ghost", "open"):
        door.heat_session(session_id)
        with closing(sqlite3.connect(session_file.path_for(home, session_id))) as conn:
            conn.execute(INSERT.replace("'one'", f"'{session_id}'"), ("only in the file", session_id))
            conn.commit()
    removed = [*store.maintenance.prune_empty_ghost_sessions(media_root=str(tmp_path)),
               *store.maintenance.prune_stale_open_empty_sessions(media_root=str(tmp_path))]
    assert sorted(removed) == ["ghost-at-home", "open-at-home"]
    assert _shards(home) == ["ghost.db", "open.db"]
    for session_id in ("ghost", "open"):
        assert door.fold_session(session_id).status == "folded"
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content = 'only in the file'").fetchone()[0] == 2
