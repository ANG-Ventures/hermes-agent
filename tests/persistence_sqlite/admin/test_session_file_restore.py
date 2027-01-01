"""Step 2d of session files (card t_9efd679a): a ``state.db`` put back from before a heat does not cost the turns
since that heat, and a release keeps what was in the file's WAL."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file, session_move
from tests.fixtures.storage_seed import seed_messages, seed_session

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, 9.0, ?)"


class _Home:
    """A profile opened as the application opens it under ``sqlite-sessions``, holding session ``one`` with one
    message, whose ``state.db`` can be copied and put back."""

    def __init__(self) -> None:
        from tests.persistence_sqlite.conftest import profile_home

        self.home = profile_home("restore")
        (self.home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
        self.open()
        seed_session(self.store, "one", "telegram")
        seed_messages(self.store, "one", {"role": "user", "content": "before the heat"})
        self.door.prepare_session_files()

    def open(self) -> None:
        scope = persistence_assembly.profile_scope(home=self.home)
        self.store = persistence_assembly.open_persistence(scope)
        self.door = persistence_assembly.open_profile_repair(scope, read_only=False)

    def backup(self) -> Path:
        """A faithful copy of ``state.db`` as it is now."""
        copy = self.home / "state.before"
        with closing(sqlite3.connect(self.home / "state.db")) as source, closing(sqlite3.connect(copy)) as target:
            source.backup(target)
        return copy

    def put_back(self, copy: Path) -> None:
        persistence_assembly.close_all_stores()
        for side in ("-wal", "-shm"):
            Path(f"{self.home / 'state.db'}{side}").unlink(missing_ok=True)
        shutil.copy(copy, self.home / "state.db")
        self.open()

    def file(self, session_id: str = "one") -> Path:
        return session_file.path_for(self.home, session_id)

    def write_file(self, count: int, session_id: str = "one") -> None:
        with closing(sqlite3.connect(self.file(session_id))) as conn:
            for index in range(count):
                conn.execute(INSERT, (session_id, f"since the heat {index}", f"{session_id}-{index}"))
            conn.commit()

    def texts(self, session_id: str = "one") -> list[str]:
        with closing(sqlite3.connect(self.home / "state.db")) as conn:
            return [row[0] for row in conn.execute(
                "SELECT content FROM messages WHERE session_id = ? ORDER BY id", (session_id,))]

    def state(self, session_id: str = "one"):
        with closing(sqlite3.connect(self.home / "state.db")) as conn:
            return conn.execute("SELECT file_state FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]

    def shards(self) -> list[str]:
        return sorted(path.name for path in (self.home / "sessions").glob("??/*.db"))

    def trash(self) -> list[str]:
        return sorted(entry.name for entry in (self.home / "sessions" / ".trash").iterdir()
                      if not entry.name.endswith(("-wal", "-shm")))


@pytest.fixture
def at():
    yield _Home()
    persistence_assembly.close_all_stores()


def _restored_before_the_heat(at: _Home, rows: int = 5) -> None:
    """``state.db`` copied, the session heated and given ``rows`` messages, then the copy put back: the registry
    does not name the file, which holds every turn since the heat."""
    before = at.backup()
    at.door.heat_session("one")
    at.write_file(rows)
    at.put_back(before)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file(), (old, old))
    assert at.state() is None and at.texts() == ["before the heat"]


def _kept_pages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno == logging.ERROR and "is kept where it is" in record.getMessage()]


# ── F1: the sweep and the heat ──


def test_a_file_that_holds_turns_a_restored_state_db_lacks_is_never_swept_and_is_said_once(at, caplog):
    """Reader F1: the automatic sweep moved the file to the trash after a day and deleted it a day later, and it
    held the only copy of every turn since the heat."""
    _restored_before_the_heat(at)
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        for days in (2, 4, 40):
            done = at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S)
            assert done == {"trashed": 0, "deleted": 0, "kept": 1}
    assert at.shards() == ["one.db"] and at.trash() == []
    said = _kept_pages(caplog)
    assert len(said) == 1 and "5 message(s)" in said[0] and "hermes sessions heat one" in said[0]


def test_a_heat_names_that_file_again_and_a_fold_brings_its_turns_home(at):
    """The heat used to move the file to the trash, where the sweep deleted it, and copy the older rows of
    ``state.db`` into a new one."""
    _restored_before_the_heat(at)
    with closing(sqlite3.connect(at.file())) as conn:
        generation = conn.execute("SELECT first_id FROM session_file_block").fetchone()[0]
    done = at.door.heat_session("one")
    assert (done.status, done.rows) == ("adopted", 6) and at.state() == "file" and at.trash() == []
    assert at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", *(f"since the heat {index}" for index in range(5))]
    # The block the file had is the session's again: the next heat, of any session, numbers above it.
    seed_session(at.store, "two", "telegram")
    for session_id in ("one", "two"):
        assert at.door.heat_session(session_id).status == "heated"
        with closing(sqlite3.connect(at.file(session_id))) as conn:
            later = conn.execute("SELECT first_id FROM session_file_block").fetchone()[0]
        assert later > generation
        generation = later


def test_a_heat_is_refused_when_each_side_holds_messages_the_other_lacks(at):
    """A fold deletes the rows of ``state.db`` the file lacks, so a file is named again only when it holds them
    all. The way out keeps both: ``state.db`` its rows, and the file in the trash, never swept."""
    _restored_before_the_heat(at)
    seed_messages(at.store, "one", {"role": "user", "content": "written after the restore"})
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and "release one --discard-file" in str(refused.value)
    assert at.state() is None and at.shards() == ["one.db"]
    held = at.door.release_session_file("one", dry_run=True, discard_file=True)
    assert (held.file_rows, held.only_in_file, held.only_in_store) == (6, 5, 1) and at.shards() == ["one.db"]
    at.door.release_session_file("one", discard_file=True)
    assert at.shards() == [] and len(at.trash()) == 1 and at.trash()[0].endswith(".released")
    at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S)
    assert len(at.trash()) == 1 and at.texts() == ["before the heat", "written after the restore"]
    assert at.door.heat_session("one").status == "heated"


def test_a_heat_is_refused_when_the_ids_of_the_file_went_to_another_session_since(at):
    """After the restore ``state.db`` does not know the block, and hands the same ids to the next heat."""
    _restored_before_the_heat(at)
    seed_session(at.store, "two", "telegram")
    at.door.heat_session("two")
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.state() is None and at.shards() == ["one.db", "two.db"]
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}


def test_a_heat_is_refused_when_a_row_the_file_took_along_is_now_another_sessions(at):
    """A message written between the backup and the heat went into the file under the id ``state.db`` gave it. The
    restored ``state.db`` gives that id out again: a fold would stop on it with the session already in its file."""
    before = at.backup()
    seed_messages(at.store, "one", {"role": "user", "content": "after the backup"})
    at.door.heat_session("one")
    at.write_file(1)
    at.put_back(before)
    seed_session(at.store, "two", "telegram")
    seed_messages(at.store, "two", {"role": "user", "content": "takes the id"})
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.state() is None and at.shards() == ["one.db"]
    seed_messages(at.store, "one", {"role": "user", "content": "state.db still takes its turns"})


def test_a_heat_is_refused_when_state_db_gave_an_id_of_the_file_to_another_message_of_the_session(at):
    """Prism e5add394efe4, dbcea5e14cb1: the restored ``state.db`` numbers from its old counter, so a message the
    session is given after the restore takes the id of one written between the backup and the heat. Both sides
    then hold that id, the heat named the file again, and the fold wrote the file's row over the new message."""
    before = at.backup()
    seed_messages(at.store, "one", {"role": "user", "content": "after the backup"})
    at.door.heat_session("one")
    at.write_file(1)
    at.put_back(before)
    seed_messages(at.store, "one", {"role": "assistant", "content": "after the restore, under the same id"})
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.state() is None and at.shards() == ["one.db"]
    assert at.texts() == ["before the heat", "after the restore, under the same id"]
    held = at.door.release_session_file("one", dry_run=True, discard_file=True)
    assert (held.file_rows, held.only_in_file, held.only_in_store) == (3, 2, 1)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file(), (old, old))
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}


def test_a_heat_is_refused_when_state_db_holds_other_content_for_a_message_of_the_file(at):
    """Prism cd76e9be9765: a user row rewritten in place after the restore keeps its id, uid, role and timestamp,
    so the heat named the file again and the fold wrote the file's older text over the rewrite."""
    _restored_before_the_heat(at)
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        row_id = conn.execute("SELECT id FROM messages WHERE session_id = 'one'").fetchone()[0]
    assert at.store.messages.set_user_message_content("one", row_id, "rewritten after the restore")
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.state() is None and at.shards() == ["one.db"]
    assert at.texts() == ["rewritten after the restore"]
    held = at.door.release_session_file("one", dry_run=True, discard_file=True)
    assert (held.file_rows, held.only_in_file, held.only_in_store) == (6, 6, 1)


def test_a_heat_is_refused_when_state_db_holds_another_provider_text_for_a_message_of_the_file(at):
    """Prism cd76e9be9765, round 3: ``api_content`` is rewritten in place too and was not compared, so the heat
    named the file again and the fold wrote the file's older value over the new one. Every column a fold writes
    is compared now."""
    _restored_before_the_heat(at)
    assert at.store.messages.set_latest_user_api_content("one", "before the heat", "new provider prompt")
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.state() is None and at.shards() == ["one.db"]
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        assert conn.execute("SELECT api_content FROM messages WHERE session_id = 'one'").fetchall() == [
            ("new provider prompt",)]
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}


def test_a_file_of_a_heat_state_db_has_no_record_of_is_kept_even_when_it_holds_no_new_message(at):
    """``state.db`` cannot say it holds what such a file holds (a turn changes more than message rows), so the
    record of the heat decides, not a compare of the messages."""
    _restored_before_the_heat(at, rows=0)
    for days in (2, 4):
        assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}
    assert at.shards() == ["one.db"]
    assert at.door.heat_session("one").status == "adopted" and at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat"]


def _heat_of(path: Path) -> tuple[int, int]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT first_id, heat FROM session_file_block").fetchone()


def _two_histories(at: _Home) -> tuple[Path, Path]:
    """Two heats of ``one`` that were handed the same block: ``(a state.db that knows only the first, one that
    names the first as the session's file)``, with the file of the SECOND at the path, holding ``since the heat
    0`` that no ``state.db`` has. A ``state.db`` put back from before the first heat hands its block out again."""
    before = shutil.copy(at.backup(), at.home / "state.first")  # ``backup`` writes one path
    at.door.heat_session("one")
    first = _heat_of(at.file())
    during = shutil.copy(at.backup(), at.home / "state.during")
    assert at.door.fold_session("one").status == "folded"
    after = shutil.copy(at.backup(), at.home / "state.after")
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    at.put_back(Path(before))
    assert at.door.heat_session("one").status == "heated"
    at.write_file(1)
    second = _heat_of(at.file())
    assert second[0] == first[0] and None not in (first[1], second[1]) and second[1] != first[1]
    return Path(after), Path(during)


def test_a_file_of_another_heat_that_was_given_the_same_block_is_never_swept(at, caplog):
    """Prism 96d13a17bd44: ``state.db`` took the block for a record of the heat. Put back from a history in which
    another heat had that block, it took the later heat's file for what a fold left, and two sweeps deleted the
    only copy of its turns without a word."""
    after, _during = _two_histories(at)
    at.put_back(after)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file(), (old, old))
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        for days in (2, 4, 40):
            assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S)["trashed"] == 0
    assert at.shards() == ["one.db"] and len(_kept_pages(caplog)) == 1
    with closing(sqlite3.connect(at.file())) as conn:
        assert conn.execute("SELECT content FROM messages ORDER BY id").fetchall()[-1] == ("since the heat 0",)
    # Nor does a heat take its place, nor a delete of the session move it.
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "differs" and at.shards() == ["one.db"] and at.state() is None
    # A delete of the session sets it aside, and nothing deletes it from there: the purge keeps it and says why.
    assert at.door.remove_session_files(["one"]) == 1 and at.shards() == []
    at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S)
    (entry,) = [entry for entry in at.door.purge_session_files(dry_run=True) if entry["path"].endswith(".deleted")]
    assert not entry["deleted"] and "neither state.db nor the session's file holds" in entry["kept"]
    assert Path(entry["path"]).name in at.trash()


def test_a_fold_does_not_bring_home_the_file_of_another_heat_with_the_registered_block(at):
    """The registry named a file by its block alone, so a ``state.db`` put back from while the first heat was
    registered took the second heat's file for the session's and a fold would have brought it home."""
    _after, during = _two_histories(at)
    at.put_back(during)
    assert at.state() == "file"
    with pytest.raises(SessionFileRefused) as refused:
        at.door.fold_session("one")
    assert refused.value.reason == "state" and "another heat" in str(refused.value)
    assert at.state() == "file" and at.texts() == ["before the heat"] and at.shards() == ["one.db"]


def test_a_delete_by_the_restored_state_db_sets_the_only_copy_aside_and_nothing_deletes_it(at, tmp_path):
    """Prism 939136cda597: to the restored ``state.db`` the session is old, open and empty, so the automatic prune
    deletes it, and the cleanup after a delete moved its file to the trash, where the sweep deleted it a day
    later. The sweep's own check never saw it."""
    from session_retention import after_sessions_removed

    seed_session(at.store, "fresh", "cron")
    before = at.backup()
    at.door.heat_session("fresh")
    at.write_file(2, "fresh")
    at.put_back(before)
    removed = at.store.sessions.delete("fresh", media_root=str(tmp_path))
    after_sessions_removed(at.store, at.home, removed, reason="prune", primary="fresh", sessions_dir=at.home / "sessions")
    (name,) = at.trash()
    assert at.shards() == [] and name.endswith(".deleted")
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 0}
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and "2 message(s)" in entry["kept"] and "no such session" in entry["kept"]
    assert at.trash() == [name] and _trashed_texts(at, name)[-1] == "since the heat 1"


def test_the_only_copy_of_a_session_made_after_the_backup_is_kept(at, caplog):
    before = at.backup()
    at.door.heat_session("later", source="telegram")
    at.write_file(2, "later")
    at.put_back(before)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file("later"), (old, old))
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}
    assert at.shards() == ["later.db"] and "its only copy" in _kept_pages(caplog)[0]


def test_a_fold_left_file_that_holds_a_row_state_db_no_longer_has_is_kept(at):
    """Operator rule R-C: what the file HOLDS decides, not the record that a fold finished there. ``state.db``
    has since lost a row the file still holds (a rewind, or a salvage that came back without it: the two look
    the same from here), so the file is kept and counted."""
    at.door.heat_session("one")
    at.write_file(2)
    at.door.fold_session("one")
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        conn.execute("DELETE FROM messages WHERE content = 'since the heat 1'")
        conn.commit()
    done = at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)
    assert done == {"trashed": 0, "deleted": 0, "kept": 1} and len(at.shards()) == 1
    # And what a heat that stopped before it registered left: nothing at the session's path, so the heat after it
    # makes a new file (the one that died with its file published: the step 2e tests below).
    class Stop(BaseException):
        pass

    def die(step: str) -> None:
        if step == "heat:2":
            raise Stop

    with pytest.raises(Stop):
        at.door.heat_session("one", on_step=die)
    assert at.shards() == [] and at.state() is None and not list((at.home / "sessions").glob("??/.*"))
    # In the trash: the file the fold left (the row state.db dropped since is taken for a rewind: the heat does not
    # bring it back, and sets the file aside), and the copy the stopped heat made (it holds messages).
    assert at.door.heat_session("one").status == "heated" and len(at.trash()) == 2


# ── declined (d): a release and the file's WAL ──


def test_a_release_killed_between_its_two_renames_has_kept_what_was_in_the_wal(at, monkeypatch):
    """Reader F3: the file and its WAL are renamed one after the other, and a kill between the two left a
    ``.released`` file without the rows that were only in the WAL, which the next heat then destroyed."""
    at.door.heat_session("one")
    with closing(sqlite3.connect(at.file(), isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        for index in range(5):
            writer.execute(INSERT, ("one", f"in the wal {index}", f"w{index}"))
        assert Path(f"{at.file()}-wal").stat().st_size
        rename, renamed = os.rename, []

        def killed(source, target, **folders):
            renamed.append(source)
            if len(renamed) == 2:
                raise KeyboardInterrupt
            rename(source, target, **folders)

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(os, "rename", killed)
            at.door.release_session_file("one", discard_file=True)
    kept = at.home / "sessions" / ".trash" / at.trash()[0]
    assert len(at.trash()) == 1 and kept.name.endswith(".released") and at.state() == "file"
    with closing(sqlite3.connect(kept)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE content LIKE 'in the wal %'").fetchone()[0] == 5


def test_a_release_is_refused_while_another_connection_keeps_the_wal_from_emptying(at):
    at.door.heat_session("one")
    at.write_file(1)
    with closing(sqlite3.connect(at.file(), isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM messages").fetchone()
        with closing(sqlite3.connect(at.file(), isolation_level=None)) as writer:
            writer.execute(INSERT, ("one", "after the reader began", "w"))
            with pytest.raises(SessionFileRefused) as refused:
                at.door.release_session_file("one", discard_file=True)
    assert refused.value.reason == "in_use" and at.state() == "file" and at.shards() == ["one.db"] and at.trash() == []
    assert at.door.fold_session("one").status == "folded"


# ── F7: usage for a session in its file ──


def test_usage_for_a_session_in_its_file_is_raised_and_not_dropped(at):
    """Reader F7: the delta was queued, refused by the guards on the queue's thread, logged as a warning and
    dropped, and ``flush_usage`` still returned True. It is raised to the caller, as a message is."""
    from tests.fixtures.storage_seed import seed_usage

    seed_session(at.store, "two", "telegram")
    at.door.heat_session("one")
    with pytest.raises(SessionFileRefused) as refused:
        seed_usage(at.store, "one", model="m1", input_tokens=5)
    assert refused.value.reason == "state" and "hermes sessions fold one" in str(refused.value)
    seed_usage(at.store, "two", model="m1", input_tokens=5)  # a session state.db holds is counted as before
    assert at.door.fold_session("one").status == "folded"
    seed_usage(at.store, "one", model="m1", input_tokens=7)
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        assert conn.execute("SELECT session_id, input_tokens FROM session_model_usage ORDER BY session_id").fetchall() == [
            ("one", 7), ("two", 5)]


def test_usage_under_the_default_provider_for_a_session_left_in_its_file_is_logged_and_the_rest_counted(at, caplog):
    """Under ``sqlite`` a turn runs no statement for the pieces (operator ruling on t_6bd54766, pinned in
    ``test_sqlite_sessions_provider``), so the delta of a session left in its file is refused by the guards on the
    queue's thread and said there. Nothing else is lost, and a fold makes the session count again."""
    from tests.fixtures.storage_seed import seed_usage

    seed_session(at.store, "two", "telegram")
    at.door.heat_session("one")
    at.store.close()  # the provider is read when a profile's store is first opened
    persistence_assembly.close_all_stores()
    (at.home / "config.yaml").write_text("persistence:\n  provider: sqlite\n", encoding="utf-8")
    at.open()
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        seed_usage(at.store, "one", model="m1", input_tokens=5)
        seed_usage(at.store, "two", model="m1", input_tokens=5)
    assert [record for record in caplog.records if "apply failed (session=one)" in record.getMessage()]
    assert at.door.fold_session("one").status == "folded"
    seed_usage(at.store, "one", model="m1", input_tokens=7)
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        assert conn.execute("SELECT session_id, input_tokens FROM session_model_usage ORDER BY session_id").fetchall() == [
            ("one", 7), ("two", 5)]


# ── Step 2e (card t_7a997dfd): a record of a heat is not a record of what its file holds ──


def _aged(at: _Home) -> None:
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    for path in (at.home / "sessions").glob("??/*.db"):
        os.utime(path, (old, old))


def _swept_twice(at: _Home, kept: int = 1) -> None:
    _aged(at)
    for days in (2, 4):
        assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": kept}


def test_a_file_written_after_the_fold_state_db_recorded_is_not_a_leftover(at, caplog):
    """Reader N2: a snapshot S taken in the heat, the fold, a snapshot A; S put back, a turn, A put back. A's
    ``state.db`` has the record of the heat, and took the file for what its fold left: two sweeps deleted the
    only copy of the turn, with no line."""
    at.door.heat_session("one")
    at.write_file(1)
    in_the_heat = shutil.copy(at.backup(), at.home / "state.S")
    assert at.door.fold_session("one").status == "folded"
    after_the_fold = shutil.copy(at.backup(), at.home / "state.A")
    at.put_back(Path(in_the_heat))
    with closing(sqlite3.connect(at.file())) as conn:
        conn.execute(INSERT, ("one", "written after S", "after-S"))
        conn.commit()
    at.put_back(Path(after_the_fold))
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        _swept_twice(at)
    assert at.shards() == ["one.db"] and at.trash() == [] and len(_kept_pages(caplog)) == 1
    assert at.door.heat_session("one").status == "adopted" and at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", "since the heat 0", "written after S"]


def test_a_tool_attempt_written_after_the_fold_state_db_recorded_keeps_the_file(at, caplog):
    """Prism 8d8e3ef16df3: a tool attempt is written with no message written, and did not move the file's version
    on. The file then stood at the version the fold recorded and was swept with the only copy of the attempt."""
    at.door.heat_session("one")
    at.write_file(1)
    in_the_heat = shutil.copy(at.backup(), at.home / "state.S")
    assert at.door.fold_session("one").status == "folded"
    after_the_fold = shutil.copy(at.backup(), at.home / "state.A")
    at.put_back(Path(in_the_heat))
    with closing(sqlite3.connect(at.file())) as conn:
        conn.execute("INSERT INTO tool_attempts SELECT MAX(id), 'call', 'attempt' FROM messages")
        conn.commit()
    at.put_back(Path(after_the_fold))
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        _swept_twice(at)
    assert at.shards() == ["one.db"] and at.trash() == [] and len(_kept_pages(caplog)) == 1
    with closing(sqlite3.connect(at.file())) as conn:
        assert conn.execute("SELECT call_uid FROM tool_attempts").fetchall() == [("call",)]


def _what_a_heat_killed_after_its_copy_left(at: _Home) -> Path:
    """The whole copy a heat made under its own name, a day old, with the heat gone before it registered."""
    left = []

    def killed(step: str) -> None:
        if step == "heat:2":
            (made,) = at.file().parent.glob(".one.db.*.heating")
            left.append((made, made.read_bytes()))
            raise _Died

    with pytest.raises(_Died):
        at.door.heat_session("one", on_step=killed)
    made, data = left[0]
    for aside in (at.home / "sessions" / ".trash").glob(".one.db.*.unfinished*"):
        aside.unlink()  # a heat that raised set its copy aside; one that was killed did nothing
    made.write_bytes(data)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(made, (old, old))
    return made


def test_what_a_killed_heat_left_is_kept_when_state_db_was_put_back_from_before_its_rows(at, caplog):
    """Prism 32ead28e3979: the sweep deleted a killed heat's own file by its age alone. After a ``state.db`` put
    back from before a message the heat copied, that file was the only one that held it."""
    before = at.backup()
    seed_messages(at.store, "one", {"role": "user", "content": "after the copy of state.db"})
    made = _what_a_heat_killed_after_its_copy_left(at)
    at.put_back(before)
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        for days in (2, 4):
            assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = (at.home / "sessions" / ".trash").glob("*.unfinished")
    with closing(sqlite3.connect(kept)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")] == [
            "before the heat", "after the copy of state.db"]
    # Said twice: by the heat that raised (the helper) and by the sweep.
    assert not made.exists() and sum("left unfinished" in record.getMessage() for record in caplog.records) == 2


def test_what_a_killed_heat_left_is_set_aside_by_the_sweep_and_deleted_by_the_purge_when_state_db_holds_all_of_it(at):
    made = _what_a_heat_killed_after_its_copy_left(at)
    seed_messages(at.store, "one", {"role": "user", "content": "state.db went on"})
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (name,) = at.trash()
    assert not made.exists() and name.endswith(".unfinished")
    (entry,) = at.door.purge_session_files()
    assert entry["deleted"] and entry["why"] == "a heat that did not finish left it" and at.trash() == []


def test_the_sweep_deletes_what_a_killed_heat_left_only_when_it_holds_no_message(at):
    """The one thing the sweep deletes: a heat's staging file that holds no message."""
    made = _what_a_heat_killed_after_its_copy_left(at)
    with closing(sqlite3.connect(made)) as conn:
        conn.execute("DROP TRIGGER IF EXISTS session_file_block_delete")
        conn.execute("DELETE FROM tool_attempts")
        conn.execute("DELETE FROM messages")
        conn.commit()
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 1
    assert not made.exists() and at.trash() == []


def test_what_a_killed_heat_left_is_kept_when_only_it_holds_the_later_session_row(at, caplog):
    """Prism d0abe03ec9e1: the copy was compared with ``state.db`` by its message rows alone. After a ``state.db``
    put back from before a new title, the messages were alike and the copy was the only file with that title."""
    before = at.backup()
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET title = 'the later title' WHERE id = 'one'")
        conn.commit()
    made = _what_a_heat_killed_after_its_copy_left(at)
    at.put_back(before)
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = (at.home / "sessions" / ".trash").glob("*.unfinished")
    with closing(sqlite3.connect(kept)) as conn:
        assert conn.execute("SELECT title FROM sessions").fetchall() == [("the later title",)]
    # Said twice: by the heat that raised (the helper) and by the sweep.
    assert not made.exists() and sum("left unfinished" in record.getMessage() for record in caplog.records) == 2


def test_a_heat_refused_because_state_db_was_put_back_keeps_the_copy_it_made(at, caplog):
    """Prism 79dd862f5226: a heat that did not register unlinked its own copy whatever it held. With ``state.db``
    put back, while the heat ran, from before a message the heat had copied, that copy was the only file that
    held it."""
    before = at.backup()
    seed_messages(at.store, "one", {"role": "user", "content": "after the copy of state.db"})

    def put_back(step: str) -> None:
        if step == "heat:2":  # as a restore does it: through SQLite, into the live file
            with closing(sqlite3.connect(before)) as source, closing(sqlite3.connect(at.home / "state.db")) as live:
                source.backup(live)

    with caplog.at_level(logging.WARNING, logger="hermes_state"), pytest.raises(SessionFileRefused):
        at.door.heat_session("one", on_step=put_back)
    assert at.texts() == ["before the heat"] and at.shards() == [] and not list(at.file().parent.glob(".*.heating"))
    (kept,) = (at.home / "sessions" / ".trash").glob("*.unfinished")
    with closing(sqlite3.connect(kept)) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")] == [
            "before the heat", "after the copy of state.db"]
    assert sum("left unfinished" in record.getMessage() for record in caplog.records) == 1
    at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S)
    assert kept.exists()


def test_a_heat_refused_because_the_session_was_written_meanwhile_leaves_a_copy_the_purge_deletes(at):
    """The same refusal with ``state.db`` gone on, not put back. The heat cannot tell the two apart without a
    record, and a record decides nothing: the copy is set aside, and the purge, which goes through it, deletes
    it because ``state.db`` holds every message of it."""
    def written(step: str) -> None:
        if step == "heat:2":
            seed_messages(at.store, "one", {"role": "user", "content": "written during the heat"})

    with pytest.raises(SessionFileRefused):
        at.door.heat_session("one", on_step=written)
    (name,) = at.trash()
    assert name.endswith(".unfinished") and not list(at.file().parent.glob(".*.heating"))
    assert at.texts() == ["before the heat", "written during the heat"]
    assert [entry["deleted"] for entry in at.door.purge_session_files(dry_run=True)] == [True] and at.trash() == [name]
    assert [entry["deleted"] for entry in at.door.purge_session_files()] == [True] and at.trash() == []


def test_the_sweep_leaves_a_hidden_heating_file_no_heat_of_this_store_made(at):
    """Prism ba8f6d3c2f0d: every hidden ``*.heating`` file in a shard was taken for a killed heat's. One that is
    a database with no session in it was "empty", and deleted."""
    def a_database(path: Path) -> Path:
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE notes (x)")
            conn.execute("INSERT INTO notes VALUES ('mine')")
            conn.commit()
        old = time.time() - 2 * session_file.TRASH_KEEP_S
        os.utime(path, (old, old))
        return path

    shard = at.file().parent
    other = next(path for path in sorted((at.home / "sessions").glob("[0-9a-f][0-9a-f]")) if path != shard)
    theirs = [a_database(shard / ".notes.heating"),  # not a name a heat gives
              a_database(other / ".one.db.7.heating"),  # a heat's name, in a shard the session's id does not give
              a_database(shard / ".one.db.seven.heating")]
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 0}
    assert all(path.exists() for path in theirs) and at.trash() == []


def test_a_kept_file_someone_moved_out_of_its_shard_is_no_longer_counted(at):
    _restored_before_the_heat(at)
    at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)
    assert at.door.kept_session_files()["kept"] == 1
    at.file().rename(at.home / "recovered.db")
    assert at.door.kept_session_files()["kept"] == 0


def test_the_file_a_fold_checked_in_is_still_swept_while_it_is_as_the_fold_left_it(at):
    at.door.heat_session("one")
    at.write_file(2)
    assert at.door.fold_session("one").status == "folded"
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    assert at.shards() == [] and at.door.kept_session_files()["kept"] == 0


def test_a_state_db_copied_in_the_middle_of_a_heat_does_not_cost_the_turns_since(at, caplog):
    """Reader N3: the copy has the heat's block and no registry row. Put back later, it took the file, with every
    turn since the heat, for the leftover of a heat that died."""
    copies = []
    at.door.heat_session("one", on_step=lambda step: copies.append(shutil.copy(at.backup(), at.home / "state.mid"))
                         if step == "heat:2" else None)
    at.write_file(1)
    at.put_back(Path(copies[0]))
    assert at.state() is None
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        _swept_twice(at)
    assert at.shards() == ["one.db"] and len(_kept_pages(caplog)) == 1
    assert at.door.heat_session("one").status == "adopted" and at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", "since the heat 0"]


class _Died(Exception):
    pass


def _heat_that_dies_before_it_registers(at: _Home, monkeypatch) -> None:
    """The heat's file has the session's name and the transaction that registers it never commits."""
    publish = session_file.publish

    def then_dies(made: Path, path: Path, which: tuple[int, int]) -> None:
        publish(made, path, which)
        raise _Died

    monkeypatch.setattr(session_file, "publish", then_dies)
    with pytest.raises(_Died):
        at.door.heat_session("one")
    monkeypatch.undo()
    assert at.state() is None and at.shards() == ["one.db"]


def test_the_file_of_a_heat_that_died_does_not_stand_in_the_way_of_the_next(at, monkeypatch):
    """It holds a copy of what ``state.db`` held, was never written, and ``state.db`` went on: it is a leftover,
    not a file to adopt or to refuse on."""
    _heat_that_dies_before_it_registers(at, monkeypatch)
    seed_messages(at.store, "one", {"role": "user", "content": "after the heat died"})
    assert at.door.heat_session("one").status == "heated"
    assert len(at.trash()) == 1 and at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", "after the heat died"]


def test_the_file_of_a_heat_that_died_is_swept_after_a_day(at, monkeypatch):
    _heat_that_dies_before_it_registers(at, monkeypatch)
    _aged(at)
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["trashed"] == 1
    assert at.shards() == []


def test_the_loser_of_two_heats_at_once_leaves_the_winners_registered_file(at, monkeypatch):
    """Reader N4: heat A made its file at the session's path and stopped; heat B moved it to the trash, made its
    own there and registered it; A then failed on B's file and unlinked it by name: an acknowledged turn was gone.
    Each heat now makes its file under a name of its own, and the session's name is given once, to a whole file."""
    connect, stopped, go, lost = session_file._connect, threading.Event(), threading.Event(), []

    def paused(path, session_id, **options):
        if options.get("new") and threading.current_thread().name == "heat-A":
            stopped.set()
            assert go.wait(30)
        return connect(path, session_id, **options)

    def heat_a() -> None:
        try:
            at.door.heat_session("one")
        except SessionFileRefused as exc:
            lost.append(exc.reason)

    monkeypatch.setattr(session_file, "_connect", paused)
    first = threading.Thread(target=heat_a, name="heat-A")
    first.start()
    assert stopped.wait(30)
    assert at.door.heat_session("one").status == "heated"
    at.write_file(1)
    go.set()
    first.join(30)
    assert lost == ["state"] and at.state() == "file" and at.file().exists()
    assert not list((at.home / "sessions").glob("??/.*"))  # the loser took its own file away
    assert at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", "since the heat 0"]


def test_a_heat_whose_own_file_cannot_be_finished_leaves_the_file_another_heat_registered(at, monkeypatch):
    """The loser's clean-up unlinked the path by name. By then the path is the winner's registered file."""
    sync, stopped, go, lost = session_file._fsync_dir, threading.Event(), threading.Event(), []

    def fails_for_a(directory):
        if threading.current_thread().name == "heat-A":
            stopped.set()
            assert go.wait(30)
            raise OSError(5, "the directory could not be synced")
        sync(directory)

    def heat_a() -> None:
        try:
            at.door.heat_session("one")
        except OSError as exc:
            lost.append(exc.errno)

    monkeypatch.setattr(session_file, "_fsync_dir", fails_for_a)
    first = threading.Thread(target=heat_a, name="heat-A")
    first.start()
    assert stopped.wait(30)
    assert at.door.heat_session("one").status == "heated"
    at.write_file(1)
    go.set()
    first.join(30)
    assert lost == [5] and at.state() == "file" and at.file().exists()
    assert at.door.fold_session("one").status == "folded"
    assert at.texts() == ["before the heat", "since the heat 0"]


def test_an_older_copy_of_the_file_written_up_to_the_folded_version_is_not_a_leftover(at):
    """The version a fold finished at is a count: an older copy of the file, written again, reaches the same
    number. The random mark of that version tells the two apart."""
    at.door.heat_session("one")
    in_the_heat = shutil.copy(at.backup(), at.home / "state.S")
    with closing(sqlite3.connect(at.file())) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    older = shutil.copy(at.file(), at.home / "file.S")
    at.write_file(1)
    assert at.door.fold_session("one").status == "folded"
    after_the_fold = shutil.copy(at.backup(), at.home / "state.A")
    persistence_assembly.close_all_stores()
    for side in ("-wal", "-shm"):
        Path(f"{at.file()}{side}").unlink(missing_ok=True)
    shutil.copy(older, at.file())
    at.put_back(Path(in_the_heat))
    with closing(sqlite3.connect(at.file())) as conn:
        conn.execute(INSERT, ("one", "another turn, the same version", "other"))
        conn.commit()
    at.put_back(Path(after_the_fold))
    _swept_twice(at)
    assert at.shards() == ["one.db"] and at.door.kept_session_files()["kept"] == 1


def test_a_heat_never_has_a_half_made_file_at_the_sessions_path(at):
    """What is at ``sessions/<2 hex>/<id>.db`` is a whole file from its first moment there: a snapshot, a sweep
    or another heat that looks in the middle of a heat finds none, and a heat that was killed leaves its own name,
    which the sweep deletes after a day."""
    seen = []
    at.door.heat_session("one", on_step=lambda step: seen.append((step, at.shards())))
    assert seen == [("heat:1", []), ("heat:2", []), ("heat:3", ["one.db"])]
    left = session_file.heating_path(at.file("two"), 7)
    left.write_bytes(b"")  # killed before its first commit
    _aged(at)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert at.door.sweep_session_files()["deleted"] == 1 and not left.exists() and at.shards() == ["one.db"]


def _damage_a_message_page(path: Path) -> None:
    data = bytearray(path.read_bytes())
    middle = (len(data) // 4096 // 2) * 4096
    data[middle:middle + 4096] = os.urandom(4096)
    path.write_bytes(data)


def test_a_damaged_file_of_a_heat_state_db_did_not_let_go_is_kept_and_said(at, caplog):
    """Reader N5: one damaged page made it a leftover: trashed, deleted a day later, no line, with every other
    message still readable in it."""
    before = at.backup()
    at.door.heat_session("one")
    with closing(sqlite3.connect(at.file())) as conn:
        conn.executemany(INSERT, [("one", f"bulk {index} " + "y" * 500, f"bulk-{index}") for index in range(400)])
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    at.put_back(before)
    _damage_a_message_page(at.file())
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        _swept_twice(at, kept=0)
        assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S)["deleted"] == 0
    assert at.shards() == [] and len(at.trash()) == 1 and at.trash()[0].endswith(".damaged")
    assert any("cannot be read as the file of session one" in record.getMessage() for record in caplog.records)


def test_the_sweep_goes_through_a_kept_file_once_and_not_under_the_write_lock(at, monkeypatch):
    """Reader N12: every pass read every kept file in full inside a ``state.db`` write transaction (another writer
    waited 8.8 s behind 2,001 kept files)."""
    from persistence.sqlite.admin import session_move

    _restored_before_the_heat(at)
    read, gone_through = session_move._messages, []

    def counted(conn, session_id, names):
        with closing(sqlite3.connect(at.home / "state.db", timeout=0)) as other:
            other.execute("BEGIN IMMEDIATE")  # raises while the sweep holds the write lock
            other.execute("ROLLBACK")
        gone_through.append(session_id)
        return read(conn, session_id, names)

    monkeypatch.setattr(session_move, "_messages", counted)
    for days in (2, 4, 6):
        at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S)
    assert gone_through == ["one", "one"] and at.shards() == ["one.db"]  # the file's rows and state.db's, once


def test_what_no_sweep_deletes_is_counted_and_said_in_the_maintenance_pass(at, caplog):
    from session_retention import sweep_session_stores

    _restored_before_the_heat(at)
    with caplog.at_level(logging.INFO, logger="hermes_state"):
        sweep_session_stores(at.store)
    assert at.door.kept_session_files() == {**dict.fromkeys(session_move.KEPT_KEYS, 0), "kept": 1}
    assert any("1 kept in the shards" in record.getMessage() and record.levelno == logging.WARNING
               for record in caplog.records)
    assert at.door.release_session_file("one", discard_file=True).rows == 1
    held = at.door.kept_session_files()
    assert held["kept"] == 0 and held["files"] == 1 and held["bytes"] > 0


def test_the_count_reads_nothing_of_a_home_that_was_never_prepared(monkeypatch):
    """Every home on the default provider: the maintenance pass asks for the count each day, and with no
    ``sessions/.trash`` it answers without a read of ``state.db`` or a look through ``sessions/``."""
    from tests.persistence_sqlite.conftest import profile_home

    scope = persistence_assembly.profile_scope(home=profile_home("never-prepared"))
    with persistence_assembly.open_persistence(scope) as store:
        seed_session(store, "one", "telegram")
    door = persistence_assembly.open_profile_repair(scope, read_only=False)

    def read(*args, **kwargs):
        raise AssertionError("an unprepared home was read")

    monkeypatch.setattr(door, "_reader", read)
    monkeypatch.setattr(session_move, "_staging", read)
    assert door.kept_session_files() == dict.fromkeys(session_move.KEPT_KEYS, 0)


def test_what_is_set_aside_is_never_removed_and_is_warned_of_once_it_passes_the_size(at, caplog, monkeypatch):
    """Reader N11: nothing bounds the set-aside files or the staging files of killed heats. Nothing is removed
    for them: they are counted, and warned of past a size."""
    import session_retention

    at.door.heat_session("one")
    assert at.door.release_session_file("one", discard_file=True).rows == 1  # one file set aside
    held = at.door.kept_session_files()
    assert held["files"] == 1 and held["bytes"] > 0 and not held["kept"]

    def warned() -> bool:
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="hermes_state"):
            session_retention.sweep_session_stores(at.store)
        return any("session files nothing deletes" in record.getMessage() and record.levelno == logging.WARNING
                   for record in caplog.records)

    assert not warned()
    monkeypatch.setattr(session_retention, "SET_ASIDE_WARN_BYTES", held["bytes"] - 1)
    assert warned() and len(at.trash()) == 1


def test_a_fold_refuses_the_file_of_another_heat_that_was_made_long_after(at, monkeypatch):
    """Two heats that were handed the same block, the second made a minute after the first: every version of its
    file is then above what ``state.db`` was brought up to, so the version compare lets it through, and only the
    heat number says it is not the file ``state.db`` names. Made milliseconds apart the version compare refuses
    it too (``stale``), which hid a fold without the heat compare."""
    before = shutil.copy(at.backup(), at.home / "state.first")
    at.door.heat_session("one")
    during = shutil.copy(at.backup(), at.home / "state.during")
    assert at.door.fold_session("one").status == "folded"
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    at.put_back(Path(before))
    now = time.time_ns
    monkeypatch.setattr(time, "time_ns", lambda: now() + 60 * 10**9)
    assert at.door.heat_session("one").status == "heated"
    monkeypatch.undo()
    at.write_file(1)
    at.put_back(Path(during))
    with pytest.raises(SessionFileRefused) as refused:
        at.door.fold_session("one")
    assert refused.value.reason == "state" and "another heat" in str(refused.value)
    assert at.texts() == ["before the heat"]


def test_a_store_an_earlier_build_prepared_gets_the_columns_it_lacks(at):
    """No test opened one: the heat number and the let-go record are added to a store that has the tables."""
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        for table, column in (("session_id_blocks", "settled_version"), ("session_id_blocks", "settled_mark"),
                              ("session_id_blocks", "heat"), ("session_file_positions", "heat")):
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.commit()
    with pytest.raises(SessionFileRefused) as refused:
        at.door.heat_session("one")
    assert refused.value.reason == "unprepared"
    at.door.prepare_session_files()
    assert at.door.heat_session("one").status == "heated"
    at.write_file(1)
    assert at.door.fold_session("one").status == "folded" and at.texts() == ["before the heat", "since the heat 0"]


# ── Review round 4 (card t_7a997dfd; the reader of #2001 at 559e5561, operator rules R-C and R-D): what a file
#    HOLDS decides what the sweep deletes; a heat has no connection on its file when it gets the session's name ──


def _folded_and_trashed(at: _Home) -> str:
    """Two turns in the session's file, folded, and the file swept into the trash: its name there."""
    at.door.heat_session("one")
    at.write_file(2)
    at.door.fold_session("one")
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S) == {"trashed": 1, "deleted": 0, "kept": 0}
    (name,) = at.trash()
    return name


def _trashed_texts(at: _Home, name: str) -> list[str]:
    with closing(sqlite3.connect(at.home / "sessions" / ".trash" / name)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")]


def test_no_sweep_deletes_a_set_aside_file_and_the_purge_does_once_state_db_holds_every_message_of_it(at):
    """Operator ruling S1: nothing deletes a file that holds messages on its own, whatever its name and age."""
    name = _folded_and_trashed(at)
    for days in (2, 400):
        assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 0}
    assert at.trash() == [name]
    (entry,) = at.door.purge_session_files()
    assert entry["deleted"] and entry["why"] == "a fold or a newer heat left it behind" and at.trash() == []


@pytest.mark.parametrize("name", ["one.db", "one.db.bak", "one.db.17.old", "notes.txt"])
def test_a_file_in_the_trash_under_a_name_hermes_does_not_give_is_never_opened_or_deleted(at, name):
    """Reader N3: a kept file someone moved into the trash by hand under another name was deleted by the sweep a
    day later with no compare."""
    at.door.heat_session("one")
    at.write_file(2)
    with closing(sqlite3.connect(at.file())) as live, closing(sqlite3.connect(at.home / "sessions" / ".trash" / name)) as copy:
        live.backup(copy)
    old = time.time() - 400 * session_file.TRASH_KEEP_S
    os.utime(at.home / "sessions" / ".trash" / name, (old, old))
    at.door.sweep_session_files()
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and "not a file Hermes set aside" in entry["kept"] and at.trash() == [name]


def test_the_purge_keeps_a_set_aside_file_that_holds_turns_a_put_back_state_db_lacks(at):
    """Reader fault 4 (the 67 and the 18 of the history runs): fold, sweep to the trash, then ``state.db`` put
    back from before the turns. The trash held their last copy and the sweep deleted it a day later on its
    name and age."""
    before = at.backup()
    name = _folded_and_trashed(at)
    at.put_back(before)
    for days in (2, 4):
        assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 0}
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and "2 message(s) of session one that neither state.db nor the session's file holds" in entry["kept"]
    assert at.trash() == [name]
    assert _trashed_texts(at, name) == ["before the heat", "since the heat 0", "since the heat 1"]
    assert at.door.kept_session_files()["files"] == 1


def test_the_purge_deletes_a_set_aside_copy_whose_turns_the_sessions_live_file_holds(at):
    """``state.db`` lacks every turn of a session that is in its file: an older copy of that file in the trash
    (what a restore's undo leaves) is held by the live file, and one with a turn of its own is not."""
    at.door.heat_session("one")
    at.write_file(2)
    trash = at.home / "sessions" / ".trash"
    for name, extra in (("one.db.1", False), ("one.db.2", True)):
        with closing(sqlite3.connect(at.file())) as live, closing(sqlite3.connect(trash / name)) as copy:
            live.backup(copy)
            if extra:
                copy.execute(INSERT, ("one", "only in the trashed copy", "one-only"))
                copy.commit()
        old = time.time() - 2 * session_file.TRASH_KEEP_S
        os.utime(trash / name, (old, old))
    assert at.door.sweep_session_files()["deleted"] == 0 and at.trash() == ["one.db.1", "one.db.2"]
    first, second = at.door.purge_session_files()
    assert first["deleted"] and not second["deleted"] and "1 message(s)" in second["kept"] and at.trash() == ["one.db.2"]


@pytest.mark.parametrize("put_back", [False, True])
def test_a_deleted_sessions_file_is_set_aside_and_no_sweep_or_purge_deletes_it(at, tmp_path, put_back):
    """Reader N1: the delete renamed the file ``*.deleted`` and the sweep then deleted it on that name, also when
    the session only LOOKED empty to a ``state.db`` put back from before its turns. Now the name only says why
    the file is there."""
    from session_retention import after_sessions_removed

    before = at.backup()
    at.door.heat_session("one")
    at.write_file(2)
    removed = at.store.sessions.delete("one", media_root=str(tmp_path))
    after_sessions_removed(at.store, at.home, removed, reason="delete", primary="one", sessions_dir=at.home / "sessions")
    (name,) = at.trash()
    assert name.endswith(".deleted") and at.shards() == []
    if put_back:
        at.put_back(before)
    done = at.door.sweep_session_files(now=time.time() + 400 * session_file.TRASH_KEEP_S)
    assert done == {"trashed": 0, "deleted": 0, "kept": 0}
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and entry["why"] == "its session was deleted" and at.trash() == [name]


def test_a_file_a_fold_left_in_the_trash_stays_when_its_session_is_deleted(at, tmp_path):
    from session_retention import after_sessions_removed

    name = _folded_and_trashed(at)
    removed = at.store.sessions.delete("one", media_root=str(tmp_path))
    after_sessions_removed(at.store, at.home, removed, reason="delete", primary="one", sessions_dir=at.home / "sessions")
    assert at.trash() == [name]  # not renamed: no name makes a file deletable
    assert at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    assert [entry["deleted"] for entry in at.door.purge_session_files()] == [False] and at.trash() == [name]


_HOLD_THE_WRITE_LOCK = ("import sqlite3, sys\nconn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
                        "conn.execute('BEGIN IMMEDIATE')\nprint('held', flush=True)\nsys.stdin.read()\n")


def test_a_connection_opened_at_the_sessions_name_while_a_heat_publishes_shares_its_locks(at, monkeypatch):
    """Reader fault 5: the heat held a reader on its own name for the file while it gave the file the session's
    name. A connection this process opened at the session's name in that window shared the shared-memory file
    of the heat's name, which the heat then unlinked; every other process used the session's. Two writers then
    each held "the" write lock."""
    opened = []
    publish = session_file.publish

    def publish_then_a_turn_opens_it(made, path, which):
        publish(made, path, which)
        conn = sqlite3.connect(path, isolation_level=None, timeout=0)
        conn.execute("SELECT COUNT(*) FROM messages").fetchone()
        opened.append(conn)

    monkeypatch.setattr(session_file, "publish", publish_then_a_turn_opens_it)
    assert at.door.heat_session("one").status == "heated"
    (conn,) = opened
    other = subprocess.Popen([sys.executable, "-c", _HOLD_THE_WRITE_LOCK, str(at.file())], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "held"
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            conn.execute("BEGIN IMMEDIATE")
    finally:
        other.stdin.close()
        other.wait(timeout=30)
        conn.close()


def test_the_sweep_only_unlinks_the_second_name_of_a_file_a_killed_heat_had_registered(at):
    """A heat killed after its registry commit and before it took its own name away leaves the session's live
    file under two names. Opened by the heat's name (to go through it as a leftover), this process would use
    another shared-memory file than every writer of the session; and its turns made it look like a copy to keep."""
    at.door.heat_session("one")
    at.write_file(1)
    with closing(sqlite3.connect(at.file())) as conn:
        (heat,) = conn.execute("SELECT heat FROM session_file_block").fetchone()
    made = session_file.heating_path(at.file(), heat)
    os.link(at.file(), made)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(made, (old, old))
    assert at.door.sweep_session_files()["deleted"] == 1
    assert not made.exists() and not Path(f"{made}-shm").exists() and at.trash() == [] and at.state() == "file"
    assert at.door.fold_session("one").status == "folded" and at.texts() == ["before the heat", "since the heat 0"]






# ── Round 6, rule 3: what the purge never deletes, and the locks it holds ──


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("side", ["-wal", "-journal"])
def test_the_purge_keeps_a_set_aside_file_that_has_a_wal_or_journal_beside_it(at, side, empty):
    """Third reader A9: a file of 0 bytes with a WAL beside it counted as holding no message and was deleted with
    the WAL. A file state.db holds every message of is kept the same way: what its WAL holds was not compared."""
    name = _folded_and_trashed(at)
    path = at.home / "sessions" / ".trash" / name
    if empty:
        path.write_bytes(b"")
    beside = path.with_name(name + side)
    beside.write_bytes(b"x" * 4096)
    for dry_run in (True, False):
        (entry,) = at.door.purge_session_files(dry_run=dry_run)
        assert not entry["deleted"] and f"{name}{side} is beside it" in entry["kept"]
    assert path.exists() and beside.stat().st_size == 4096
    beside.unlink()
    assert [entry["deleted"] for entry in at.door.purge_session_files()] == [True] and at.trash() == []


def test_the_purge_keeps_a_file_whose_wal_was_left_in_its_shard(at):
    """Third reader A10: a move to the trash killed between its two renames leaves the WAL at the session's place
    and the file in the trash without it; the purge deleted that half."""
    name = _folded_and_trashed(at)
    wal = Path(f"{at.file()}-wal")
    wal.write_bytes(b"x" * 4096)
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and "one.db-wal, which it was written with, is still in its shard" in entry["kept"]
    assert at.trash() == [name] and wal.stat().st_size == 4096


def test_a_deleted_sessions_file_goes_to_the_trash_with_its_wal_brought_in(at, tmp_path):
    """Third reader A10, at its source: the delete moved the file and its WAL one after the other with turns
    still in the WAL."""
    from session_retention import after_sessions_removed

    at.door.heat_session("one")
    writer = sqlite3.connect(at.file())
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute(INSERT, ("one", "only in the WAL", "wal-1"))
    writer.commit()
    assert Path(f"{at.file()}-wal").stat().st_size > 0
    keep_open = sqlite3.connect(at.file())  # the WAL outlives the writer's close
    keep_open.execute("SELECT COUNT(*) FROM messages").fetchone()
    writer.close()
    removed = at.store.sessions.delete("one", media_root=str(tmp_path))
    after_sessions_removed(at.store, at.home, removed, reason="delete", primary="one", sessions_dir=at.home / "sessions")
    keep_open.close()
    (name,) = at.trash()
    assert name.endswith(".deleted")
    with closing(sqlite3.connect(f"file:{at.home / 'sessions' / '.trash' / name}?mode=ro&immutable=1", uri=True)) as conn:
        assert "only in the WAL" in [row[0] for row in conn.execute("SELECT content FROM messages")]


def test_the_purge_keeps_a_file_that_does_not_read_whole(at):
    """Rule 3: every message of the file is in state.db, and a page of another table of it is damaged."""
    name = _folded_and_trashed(at)
    path = at.home / "sessions" / ".trash" / name
    with closing(sqlite3.connect(path)) as conn:
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'session_model_usage'").fetchone()[0]
    with open(path, "r+b") as raw:
        raw.seek((root - 1) * size)
        raw.write(b"\xff" * size)
    (entry,) = at.door.purge_session_files()
    assert not entry["deleted"] and at.trash() == [name]
    assert "does not read whole" in entry["kept"] or "cannot be read" in entry["kept"]


def test_a_purge_leaves_no_wal_or_shm_beside_a_file_it_keeps(at):
    """Third reader A12: a dry run left ``-wal`` and ``-shm`` beside a set-aside file that had none."""
    before = at.backup()
    name = _folded_and_trashed(at)
    at.put_back(before)
    for side in ("-wal", "-shm"):
        (at.home / "sessions" / ".trash" / (name + side)).unlink(missing_ok=True)
    for dry_run in (True, False):
        assert [entry["deleted"] for entry in at.door.purge_session_files(dry_run=dry_run)] == [False]
        assert sorted(entry.name for entry in (at.home / "sessions" / ".trash").iterdir()) == [name]


def test_the_purge_compares_and_deletes_under_the_write_lock_of_state_db_and_a_dry_run_takes_none(at):
    """Rule 3: a heat and a fold change what state.db holds only under its write lock, so the purge holds that
    lock from a file's compare to its unlink."""
    name = _folded_and_trashed(at)
    holder = sqlite3.connect(at.home / "state.db", timeout=0)
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert [entry["deleted"] for entry in at.door.purge_session_files(dry_run=True)] == [True]
        done: list = []
        purge = threading.Thread(target=lambda: done.append(at.door.purge_session_files()))
        purge.start()
        purge.join(1.0)
        assert purge.is_alive() and at.trash() == [name]  # waiting for the lock, nothing deleted
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    purge.join(60)
    assert [entry["deleted"] for entry in done[0]] == [True] and at.trash() == []


def test_a_second_purge_at_once_does_not_stop_on_a_file_the_first_took(at):
    """Third reader A12: the purge stopped with an exception when a file vanished between its two looks."""
    name = _folded_and_trashed(at)
    path = at.home / "sessions" / ".trash" / name
    looked = session_move._beside

    def gone_after_the_look(found: Path) -> str:
        said = looked(found)
        path.unlink(missing_ok=True)
        return said

    session_move._beside = gone_after_the_look
    try:
        (entry,) = at.door.purge_session_files()
    finally:
        session_move._beside = looked
    assert at.trash() == [] and entry["path"] == str(path)


def test_what_a_killed_heat_left_goes_to_the_trash_with_its_wal_brought_in(at):
    """A heat that was killed leaves its staging file with a WAL that holds bytes. Moved aside with that WAL beside
    it, the purge would keep the file for good and a backup would stay refused, though state.db holds all of it."""
    made = _what_a_heat_killed_after_its_copy_left(at)
    write = ("import os, sqlite3, sys; conn = sqlite3.connect(sys.argv[1]); conn.execute('PRAGMA wal_autocheckpoint = 0'); "
             "conn.execute('UPDATE messages SET content = content'); conn.commit(); os._exit(0)")
    subprocess.run([sys.executable, "-c", write, str(made)], check=True)
    assert Path(f"{made}-wal").stat().st_size > 0
    at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)
    (name,) = at.trash()
    assert name.endswith(".unfinished") and not made.exists()
    assert [entry["deleted"] for entry in at.door.purge_session_files()] == [True] and at.trash() == []
