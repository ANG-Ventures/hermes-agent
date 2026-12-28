"""Step 2d of session files (card t_9efd679a): a ``state.db`` put back from before a heat does not cost the turns
since that heat, and a release keeps what was in the file's WAL."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file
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
            assert done == {"trashed": 0, "deleted": 0}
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
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}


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
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}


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
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}


def test_a_file_of_a_heat_state_db_has_no_record_of_is_kept_even_when_it_holds_no_new_message(at):
    """``state.db`` cannot say it holds what such a file holds (a turn changes more than message rows), so the
    record of the heat decides, not a compare of the messages."""
    _restored_before_the_heat(at, rows=0)
    for days in (2, 4):
        assert at.door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}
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
    assert at.door.remove_session_files(["one"]) == 0 and at.shards() == ["one.db"]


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


def test_a_delete_by_the_restored_state_db_does_not_trash_the_only_copy(at, caplog, tmp_path):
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
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        after_sessions_removed(at.store, at.home, removed, reason="prune", primary="fresh",
                               sessions_dir=at.home / "sessions")
    assert at.shards() == ["fresh.db"] and at.trash() == []
    assert len(said := _kept_pages(caplog)) == 1 and "2 message(s)" in said[0] and "its only copy" in said[0]
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file("fresh"), (old, old))
    assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}


def test_the_only_copy_of_a_session_made_after_the_backup_is_kept(at, caplog):
    before = at.backup()
    at.door.heat_session("later", source="telegram")
    at.write_file(2, "later")
    at.put_back(before)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(at.file("later"), (old, old))
    with caplog.at_level(logging.ERROR, logger="hermes_state"):
        assert at.door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}
    assert at.shards() == ["later.db"] and "its only copy" in _kept_pages(caplog)[0]


def test_a_leftover_the_store_has_a_record_of_is_still_swept(at):
    """What a fold left is the sweep's even when ``state.db`` has since deleted a row the file still holds (a
    rewind): ``state.db`` handed out that file's block, so it was the truth when the fold ended."""
    at.door.heat_session("one")
    at.write_file(2)
    at.door.fold_session("one")
    with closing(sqlite3.connect(at.home / "state.db")) as conn:
        conn.execute("DELETE FROM messages WHERE content = 'since the heat 1'")
        conn.commit()
    done = at.door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)
    assert done == {"trashed": 1, "deleted": 0} and at.shards() == []
    # And the copy a heat that died left: the heat after it makes a new file.
    class Stop(BaseException):
        pass

    def die(step: str) -> None:
        if step == "heat:2":
            raise Stop

    with pytest.raises(Stop):
        at.door.heat_session("one", on_step=die)
    assert at.shards() == ["one.db"] and at.state() is None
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

        def killed(source, target):
            renamed.append(source)
            if len(renamed) == 2:
                raise KeyboardInterrupt
            rename(source, target)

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
